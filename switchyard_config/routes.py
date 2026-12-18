"""Route loading, TOML/env generation, validation, and routing logic."""

from __future__ import annotations

import graphlib
import math
import os
import re
import tomllib
import tomli_w
from .validation import ValidationError
from pathlib import Path

from .constants import (
    CANNED_API_KEY_ENV,
    CANNED_BASE_URL_ENV,
    CANNED_DEFAULT_BASE_URL,
    CANNED_PROVIDER_NAME,
    ENV_FILE,
    SELF_PROVIDER_NAME,
    SWITCHYARD_DEFAULT_PORT,
)
from .models import (
    DECISION_DEFAULT_TIMEOUT_MS,
    REF_SEP,
    ROUTE_TYPE_KEYS,
    ConfigState,
    DecisionClient,
    DecisionTarget,
    Provider,
    Route,
    parse_ref,
    qualify_ref,
)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

# generate_toml uses tomli_w (which handles escaping correctly), but model
# IDs, route names, and endpoints with double quotes, backslashes, or control
# chars are almost certainly typos. These validators catch such inputs at
# form-submit time, before anything is written to disk.

# Characters that would break an f-string-emitted TOML double-quoted string.
_TOML_STRING_BANNED = re.compile(r'["\\\x00-\x1f]')

# Env var names per POSIX: letter or underscore, then letters/digits/underscore.
_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Values that are safe to emit unquoted in a docker-compose .env file.
_ENV_VALUE_SAFE = re.compile(r"[A-Za-z0-9_./:+-]+")


def validate_toml_identifier(name: str, label: str) -> None:
    """Validate *name* is safe as a TOML bare key (table name).

    TOML bare keys allow only ``A-Za-z0-9_-``. A ``.`` would create a
    nested table and ``]`` would terminate the table header, so both are
    rejected. ``|`` is reserved as the provider separator in model target
    references, so it's rejected too. Empty strings are reported by the
    caller.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValidationError(field=label, message=f"{label} '{name}' may only contain letters, digits, '_' and '-'")


def validate_toml_string_value(value: str, label: str) -> None:
    """Validate *value* is safe as a TOML string value.

    Rejects double quotes, backslashes, and control characters (incl.
    newlines) — while ``tomli_w`` would escape these correctly, such
    values in model IDs or URLs are almost always typos.
    """
    if _TOML_STRING_BANNED.search(value):
        raise ValidationError(field=label, message=f"{label} may not contain double quotes, backslashes, or control characters")


def validate_env_var_name(name: str, label: str) -> None:
    """Validate *name* is a valid env var name, or empty (meaning no auth)."""
    if not name:
        return None
    if not _ENV_VAR_NAME.fullmatch(name):
        raise ValidationError(
            field=label,
            message=f"{label} '{name}' must be a valid env var name "
            "(letters, digits, or underscore; must start with a "
            "letter or underscore)",
        )


def quote_env_value(value: str) -> str:
    """Quote *value* for a docker-compose ``.env`` file, only if needed.

    Docker compose parses ``.env`` lines as ``KEY=VALUE`` with ``#`` starting
    comments and whitespace splitting the value. Values containing any of
    those, plus ``$`` (variable substitution) or quote characters, are
    wrapped in double quotes with ``\\``, ``\"``, and ``$$`` escaped.
    Safe alphanumeric values pass through unquoted to keep the file
    readable.
    """
    if not value:
        return '""'
    if _ENV_VALUE_SAFE.fullmatch(value):
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "$$")
    )
    return f'"{escaped}"'


def validate_int_field(
    value: str,
    label: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> None:
    """Validate *value* is a valid int, or empty (meaning 'use default').

    ``minimum`` / ``maximum`` are inclusive bounds. Empty input is OK —
    the numeric fields are optional and ``generate_toml`` substitutes a
    default when blank.
    """
    s = value.strip()
    if not s:
        return None
    try:
        n = int(s)
    except ValueError:
        raise ValidationError(field=label, message=f"{label} must be a whole number (got '{s}')")
    if minimum is not None and n < minimum:
        raise ValidationError(field=label, message=f"{label} must be >= {minimum} (got {n})")
    if maximum is not None and n > maximum:
        raise ValidationError(field=label, message=f"{label} must be <= {maximum} (got {n})")
    return None


def validate_float_field(
    value: str,
    label: str,
    minimum: float | None = None,
    maximum: float | None = None,
) -> None:
    """Validate *value* is a finite float, or empty (meaning 'use default')."""
    s = value.strip()
    if not s:
        return None
    try:
        x = float(s)
    except ValueError:
        raise ValidationError(field=label, message=f"{label} must be a number (got '{s}')")
    if not math.isfinite(x):
        raise ValidationError(field=label, message=f"{label} must be a finite number (got '{s}')")
    if minimum is not None and x < minimum:
        raise ValidationError(field=label, message=f"{label} must be >= {minimum} (got {x})")
    if maximum is not None and x > maximum:
        raise ValidationError(field=label, message=f"{label} must be <= {maximum} (got {x})")
    return None


def validate_weights(
    value: str, label: str, expected_count: int | None = None
) -> None:
    """Validate a comma-separated list of non-negative floats.

    When *expected_count* is given (e.g., the number of targets in a
    random route), the count of weights must match — switchyard rejects
    a mismatched list at startup.
    """
    s = value.strip()
    if not s:
        return None
    parts = [p.strip() for p in s.split(",") if p.strip()]
    if not parts:
        return None
    weights: list[float] = []
    for p in parts:
        try:
            w = float(p)
        except ValueError:
            raise ValidationError(field=label, message=f"{label} entry '{p}' is not a number")
        if not math.isfinite(w):
            raise ValidationError(field=label, message=f"{label} entry '{p}' must be finite")
        if w < 0:
            raise ValidationError(field=label, message=f"{label} entry '{p}' must be >= 0")
        weights.append(w)
    if expected_count is not None and len(weights) != expected_count:
        raise ValidationError(
            field=label,
            message=f"{label} has {len(weights)} value(s) but the route has "
            f"{expected_count} target(s) — counts must match",
        )


# ---------------------------------------------------------------------------
# TOML loading
# ---------------------------------------------------------------------------

# Keys consumed by the loader at each level. Anything *not* listed (or
# present with an unexpected type) is captured as round-trip extras and
# re-emitted verbatim on save, so hand-authored content — e.g. v0.4.0
# [decision_clients]/[decision_targets] tables or composite profile
# sub-tables — survives edits made through the UI.
_KNOWN_TOP_KEYS = frozenset({
    "schema_version", "llm_clients", "targets", "routes",
    "decision_clients", "decision_targets",
})
_KNOWN_CLIENT_KEYS = frozenset(
    {"base_url", "api_key_env", "max_retries", "forward_auth", "format"}
)
_KNOWN_TARGET_KEYS = frozenset({"id", "llm_client", "extra_body"})
_KNOWN_ROUTE_KEYS = frozenset({
    "id", "type", "mode", "context_window", "target", "targets", "weights",
    "seed", "classifier_target", "weak_target", "strong_target",
    "default_target", "base_threshold", "threshold_step", "classify_trigger",
    "message_hash_fallback", "prompt", "response_format_type",
    "max_output_tokens", "recent_turn_window", "response_schema", "policy",
    "escalation", "capable_target", "efficient_target", "picker",
    "confidence_threshold", "capable_system_prompt", "efficient_system_prompt",
    "handoff_notes", "classifier", "executor_target", "advisor_target",
    "max_reviews", "gate_stall_turns", "gate_trigger", "gate_trigger_pattern",
    "gate_min_tool_results", "advisor_max_tokens", "advisor_temperature",
    "transcript_max_chars", "fail_open", "reviewer_system_prompt",
    "redo_feedback_prefix", "stage", "decision",
    "unmatched_steps", "capable_first_threshold",
    "hold_turns", "capable_sticky", "efficient_sticky", "pool",
    "cache_aware", "max_cache_penalty",
    # alias spellings normalized onto confidence_threshold / recent_turn_window
    "efficient_first_threshold", "recent_window", "threshold",
    # vgr (flat keys, all in the route table)
    "judge_target", "capable_judge_target", "active_approval",
    "deadline_seconds", "bounded_efficient", "task_typing",
    "breaker_threshold", "breaker_cooldown_seconds",
    "confirmed_recovery_min_clean_tail", "agentic_handoff", "compact_handoff",
    "efficient_turn_budget_seconds", "latch_escalation",
    "efficient_supports_attachments",
    "verifier_reasoning_tokens", "turn_judge_single_message",
})
# Keys read inside the modeled sub-tables (classifier / stage_router judge
# block, escalation table, handoff_notes table, policy table, composite
# stage sub-table). Other keys of those tables become block extras.
_CLASSIFIER_KEYS = frozenset({
    "target", "base_threshold", "threshold_step", "recent_turn_window",
    "prompt", "response_format_type", "classify_trigger",
    "message_hash_fallback", "decision",
})
_ESCALATION_KEYS = frozenset({"confirmations", "recent_turn_window", "window_message_chars"})
_HANDOFF_KEYS = frozenset({
    "escalation_note", "deescalation_note", "only_on_wrong_signal_escalation",
})
_POLICY_KEYS = frozenset({"type", "selector"})
_STAGE_KEYS = frozenset({
    "capable_target", "efficient_target", "picker", "confidence_threshold",
    "recent_turn_window", "capable_system_prompt", "efficient_system_prompt",
    "handoff_notes", "classifier", "capable_first_threshold",
    "hold_turns", "capable_sticky", "efficient_sticky", "pool",
    # serde aliases / docs spellings the loader normalizes onto the modeled
    # fields; consuming them keeps them out of stage_extra (emitting both an
    # alias and its canonical key would be a duplicate field).
    "efficient_first_threshold", "recent_window", "threshold",
})
# v0.4.0 decision-model tables. The decision sub-table's choices list is
# not modeled by the UI and rides in Route.decision_extra.
_KNOWN_DECISION_CLIENT_KEYS = frozenset({
    "format", "endpoint", "api_key_env", "timeout_ms",
})
_KNOWN_DECISION_TARGET_KEYS = frozenset({"id", "decision_client"})
_DECISION_KEYS = frozenset({
    "cutoff", "instructions", "apply_cutoff_to",
})


def _handoff_source_block(rcfg: dict, internal_type: str) -> dict | None:
    """The handoff_notes block the loader reads for a raw route table.

    Composite routes carry it inside the ``stage`` sub-table; every other
    type reads it from the route table itself.
    """
    parent = rcfg
    if internal_type == "composite" and isinstance(rcfg.get("stage"), dict):
        parent = rcfg["stage"]
    hb = parent.get("handoff_notes")
    return hb if isinstance(hb, dict) else None


# Notes from load-time config migrations (see _migrate_legacy_cache_key).
# The configurator drains these after each config load and shows them in
# the UI, so the one-time renames are visible instead of silent.
MIGRATION_NOTES: list[str] = []


def drain_migration_notes() -> list[str]:
    """Return and clear the notes collected by load-time migrations."""
    notes = list(MIGRATION_NOTES)
    MIGRATION_NOTES.clear()
    return notes


def _migrate_legacy_cache_key(container: dict, where: str) -> None:
    """Rename max_switch_cost_overhead to max_cache_penalty in *container*.

    Upstream renamed the stage route's switch-cost key when the cache-aware
    check shipped (Switchyard v0.5). The old name existed on upstream main
    for a few days and shipped in no release, but a config built from main
    in that window must not be re-emitted with a key the new server
    rejects (the route config denies unknown fields).
    """
    if "max_switch_cost_overhead" not in container:
        return
    value = container.pop("max_switch_cost_overhead")
    if "max_cache_penalty" in container:
        MIGRATION_NOTES.append(
            f"{where}: dropped max_switch_cost_overhead "
            "(max_cache_penalty was already set)"
        )
    else:
        container["max_cache_penalty"] = value
        MIGRATION_NOTES.append(
            f"{where}: renamed max_switch_cost_overhead to "
            "max_cache_penalty (key renamed upstream in Switchyard v0.5)"
        )


def _migrate_stage_holds(container: dict, where: str) -> None:
    """Rewrite the per-tier hold keys onto v0.5's hold_turns + stickies.

    v0.5 unified capable_hold_turns/efficient_hold_turns into hold_turns
    (whatever tier was just switched into) and rejects the old pair. The
    per-tier pin value -1 becomes the matching sticky flag; finite values
    keep their meaning, so both old values mapping onto one key take the
    maximum.
    """
    cap = container.pop("capable_hold_turns", None)
    eff = container.pop("efficient_hold_turns", None)
    if cap is None and eff is None:
        return
    finite: list[int] = []
    for value, sticky, label in (
        (cap, "capable_sticky", "capable"),
        (eff, "efficient_sticky", "efficient"),
    ):
        if value is None:
            continue
        try:
            num = int(value)
        except (TypeError, ValueError):
            MIGRATION_NOTES.append(
                f"{where}: dropped unparseable {label}_hold_turns {value!r}"
            )
            continue
        if num < 0:
            container.setdefault(sticky, True)
            MIGRATION_NOTES.append(
                f"{where}: {label}_hold_turns = {num} became "
                f"{sticky} = true (v0.5 pins with stickies)"
            )
        else:
            finite.append(num)
    if finite:
        hold = max(finite)
        if "hold_turns" not in container:
            container["hold_turns"] = hold
        note = f"{where}: merged per-tier hold turns into hold_turns = {hold}"
        if len(finite) == 2 and finite[0] != finite[1]:
            note += " (the larger of the two old values)"
        MIGRATION_NOTES.append(note)


# Sub-tables of a route table that carry stage settings (composite's stage
# table and the per-verdict profile tables).
_STAGE_SUBTABLES = ("stage", "efficient", "capable")


def _migrate_legacy_route_keys(rcfg: dict, where: str) -> None:
    """Apply all load-time renames to a raw route table and its sub-tables."""
    containers = [(rcfg, where)]
    containers += [
        (rcfg[key], f"{where} {key} table")
        for key in _STAGE_SUBTABLES
        if isinstance(rcfg.get(key), dict)
    ]
    for container, name in containers:
        _migrate_legacy_cache_key(container, name)
        _migrate_stage_holds(container, name)


def _route_extras(rcfg: dict, internal_type: str) -> dict:
    """Keys of a raw route table that the loader does not consume.

    Includes unknown keys (e.g. composite profile tables ``efficient`` /
    ``capable``, v0.4.0 ``eligibility``/``infra``) and known keys that were
    present with an unexpected type and therefore skipped. Route types the
    configurator does not model keep *everything* except the identity keys:
    their fields are not emitted by the serializer, so the raw payload is
    the only faithful representation.
    """
    if internal_type not in ROUTE_TYPE_KEYS:
        return {k: v for k, v in rcfg.items() if k not in ("id", "type", "mode")}
    consumed = set(_KNOWN_ROUTE_KEYS)
    checks = {
        "classifier": isinstance(rcfg.get("classifier"), dict),
        "escalation": isinstance(rcfg.get("escalation"), dict),
        "policy": isinstance(rcfg.get("policy"), dict),
        "targets": isinstance(rcfg.get("targets"), list),
        "stage": internal_type == "composite" and isinstance(rcfg.get("stage"), dict),
        # the serializer only emits a route-level decision table for
        # capability routes; elsewhere it must ride in route.extra
        "decision": internal_type == "llm_classifier_capability"
        and isinstance(rcfg.get("decision"), dict),
        # composite never reads a route-level handoff_notes table
        "handoff_notes": internal_type != "composite"
        and isinstance(rcfg.get("handoff_notes"), dict),
        # v0.5 stage keys: consumed only for the types that model them;
        # elsewhere they must ride in route.extra so a save is lossless.
        "pool": internal_type in ("stage_router", "composite")
        and isinstance(rcfg.get("pool"), dict),
        "hold_turns": internal_type in ("stage_router", "composite"),
        "capable_sticky": internal_type in ("stage_router", "composite"),
        "efficient_sticky": internal_type in ("stage_router", "composite"),
        # cache-aware switching is accepted on standalone stage routes only
        "cache_aware": internal_type == "stage_router",
        "max_cache_penalty": internal_type == "stage_router",
    }
    for key, ok in checks.items():
        if not ok:
            consumed.discard(key)
    return {k: v for k, v in rcfg.items() if k not in consumed}


def _is_target_ref_key(key: str) -> bool:
    return key == "target" or key.endswith("_target")


def _map_target_ref_values(obj: object, visit) -> object:
    """Copy *obj*, running ``visit(value)`` over target-reference strings.

    A value is treated as a target reference when it is a string under a
    ``target``/``*_target`` key, a string inside a dict-valued ``targets``
    table (the VGR-style ``targets = { efficient = ..., capable = ... }``
    shape), or a string inside a list-valued ``targets`` key (a target pool's
    ``targets = [...]`` array). Everything else — prompts, numbers, mode
    strings — is copied untouched.
    """
    if isinstance(obj, dict):
        out: dict = {}
        for k, v in obj.items():
            if isinstance(v, str) and _is_target_ref_key(k):
                out[k] = visit(v)
            elif k == "targets" and isinstance(v, dict):
                out[k] = {
                    kk: (visit(vv) if isinstance(vv, str) else _map_target_ref_values(vv, visit))
                    for kk, vv in v.items()
                }
            elif k == "targets" and isinstance(v, list):
                out[k] = [
                    visit(x) if isinstance(x, str) else _map_target_ref_values(x, visit)
                    for x in v
                ]
            else:
                out[k] = _map_target_ref_values(v, visit)
        return out
    if isinstance(obj, list):
        return [_map_target_ref_values(x, visit) for x in obj]
    return obj


def _extra_target_refs(route) -> list[str]:
    """Model references hidden inside a route's preserved extras payloads."""
    refs: list[str] = []

    def collect(value: str) -> str:
        refs.append(value)
        return value

    for field in ("extra", "classifier_extra", "escalation_extra",
                  "handoff_extra", "policy_extra", "stage_extra",
                  "decision_extra"):
        payload = getattr(route, field, None)
        if payload:
            _map_target_ref_values(payload, collect)
    return refs


def load_existing_routes(
    path: Path,
) -> tuple[
    list[Route],
    list[Provider],
    dict[str, dict],
    dict[str, dict],
    dict[str, object],
    list,
    list,
    str | None,
]:
    """Parse an existing routes.toml file into routes + providers + extras.

    Returns ``(routes, providers, model_extras, target_extras, top_extras,
    decision_clients, decision_targets, error)``. On a TOML parse error,
    returns empty collections plus the error message so the caller can
    surface the problem instead of silently treating a corrupt file as
    empty. A missing file is not an error.
    """
    if not path.exists():
        return [], [], {}, {}, {}, [], [], None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        return [], [], {}, {}, {}, [], [], f"{path.name}: {e}"
    return parse_routes_text(text, source=path.name)


def parse_routes_text(
    text: str, source: str = "routes.toml"
) -> tuple[
    list[Route],
    list[Provider],
    dict[str, dict],
    dict[str, dict],
    dict[str, object],
    list[DecisionClient],
    list[DecisionTarget],
    str | None,
]:
    """Parse routes.toml content into routes + providers + extras.

    Text-based twin of :func:`load_existing_routes` for sources that are not
    files (e.g. a Kubernetes ConfigMap). Each ``[llm_clients.*]`` block
    becomes a Provider. Models are pulled from targets and assigned to the
    provider referenced by each target's ``llm_client`` field, so the user
    can edit routes without re-fetching. Each target's ``extra_body`` (if
    any) is collected into a ``model id -> dict`` map. ``[decision_clients]``
    and ``[decision_targets]`` (v0.4.0) become decision clients/targets.

    Content the configurator does not model is captured for round-tripping:
    unknown client keys on ``Provider.extra``, unknown target keys in
    ``target_extras``, unknown route/sub-table keys on the ``Route`` extras
    fields, and unknown top-level tables/scalars in ``top_extras``.

    On a TOML parse error, returns empty collections plus the error message.
    """
    routes: list[Route] = []
    providers: list[Provider] = []
    model_extras: dict[str, dict] = {}
    target_extras: dict[str, dict] = {}
    top_extras: dict[str, object] = {}
    decision_clients: list[DecisionClient] = []
    decision_targets: list[DecisionTarget] = []
    provider_by_name: dict[str, Provider] = {}

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return (routes, providers, model_extras, target_extras, top_extras,
                decision_clients, decision_targets, f"{source}: {e}")

    # Anything the loader does not consume at the top level (decision
    # clients/targets, fallback_client, future tables ...) is preserved
    # verbatim and re-emitted on save.
    top_extras = {k: v for k, v in data.items() if k not in _KNOWN_TOP_KEYS}

    # LLM clients — one Provider per [llm_clients.*] block
    clients = data.get("llm_clients", {})
    for client_name, client_cfg in clients.items():
        provider = Provider(
            name=client_name,
            endpoint=client_cfg.get("base_url", ""),
            api_key_env=client_cfg.get("api_key_env", ""),
            max_retries=client_cfg.get("max_retries", 2),
            forward_auth=bool(client_cfg.get("forward_auth", False)),
            format=str(client_cfg.get("format", "openai_chat")),
            extra={k: v for k, v in client_cfg.items() if k not in _KNOWN_CLIENT_KEYS},
        )
        providers.append(provider)
        provider_by_name[client_name] = provider

    # Decision models (v0.4.0): [decision_clients.*] endpoints and
    # [decision_targets.*] named decisions. Routes name targets by table
    # key, so these are parsed before the routes pass.
    dclients_raw = data.get("decision_clients", {})
    if isinstance(dclients_raw, dict):
        for cname, ccfg in dclients_raw.items():
            if not isinstance(ccfg, dict):
                continue
            decision_clients.append(DecisionClient(
                name=cname,
                format=str(ccfg.get("format", "system_one")),
                endpoint=str(ccfg.get("endpoint", "")),
                api_key_env=str(ccfg.get("api_key_env", "")),
                timeout_ms=str(ccfg.get("timeout_ms", "")),
                extra={
                    k: v for k, v in ccfg.items()
                    if k not in _KNOWN_DECISION_CLIENT_KEYS
                },
            ))
    dtargets_raw = data.get("decision_targets", {})
    if isinstance(dtargets_raw, dict):
        for tname, tcfg in dtargets_raw.items():
            if not isinstance(tcfg, dict):
                continue
            decision_targets.append(DecisionTarget(
                name=tname,
                id=str(tcfg.get("id", "")),
                decision_client=str(tcfg.get("decision_client", "")),
                extra={
                    k: v for k, v in tcfg.items()
                    if k not in _KNOWN_DECISION_TARGET_KEYS
                },
            ))
    decision_names = {t.name for t in decision_targets if t.name}

    # Targets — collect model IDs and assign to the provider each target uses.
    # A target's reference is the bare model id when only one client serves
    # it, or ``<client>|<model id>`` when several providers offer the same
    # model (so routes keep which provider they meant).
    targets = data.get("targets", {})
    target_model_ids: dict[str, str] = {}
    target_client_for: dict[str, str] = {}
    client_models: dict[str, set[str]] = {}
    extra_per_target: dict[str, dict] = {}
    unknown_per_target: dict[str, dict] = {}
    for tname, tcfg in targets.items():
        mid = tcfg.get("id", "")
        client = tcfg.get("llm_client", "")
        if mid:
            target_model_ids[tname] = mid
            if client and client in provider_by_name:
                target_client_for[tname] = client
                p = provider_by_name[client]
                if mid not in p.selected_models:
                    p.selected_models.append(mid)
                if mid not in p.available_models:
                    p.available_models.append(mid)
                client_models.setdefault(client, set()).add(mid)
        extra = tcfg.get("extra_body")
        if mid and isinstance(extra, dict) and extra and client:
            extra_per_target[tname] = extra
        unknown = {k: v for k, v in tcfg.items() if k not in _KNOWN_TARGET_KEYS}
        if unknown and mid:
            unknown_per_target[tname] = unknown

    # Model ids offered by more than one provider need qualified refs.
    model_clients: dict[str, set[str]] = {}
    for client, mids in client_models.items():
        for mid in mids:
            model_clients.setdefault(mid, set()).add(client)
    multi_models = {m for m, cs in model_clients.items() if len(cs) > 1}

    target_to_model: dict[str, str] = {}
    for tname, mid in target_model_ids.items():
        client = target_client_for.get(tname)
        if client and mid in multi_models:
            target_to_model[tname] = qualify_ref(client, mid)
        else:
            target_to_model[tname] = mid
        extra = extra_per_target.get(tname)
        if extra is not None and client:
            model_extras[target_to_model[tname]] = extra
        unknown = unknown_per_target.get(tname)
        if unknown is not None:
            target_extras.setdefault(target_to_model[tname], {}).update(unknown)

    # Routes
    raw_routes = data.get("routes", {})
    for rname, rcfg in raw_routes.items():
        rid = rcfg.get("id", rname)
        rtype = rcfg.get("type", "passthrough")
        rmode = rcfg.get("mode", "")

        if rtype == "llm_classifier":
            if rmode == "escalation":
                internal_type = "llm_classifier_escalation"
            elif rmode == "custom":
                internal_type = "llm_classifier_custom"
            else:
                internal_type = "llm_classifier_capability"
        else:
            internal_type = rtype

        route = Route(name=rname, id=rid, type=internal_type)
        if internal_type not in ROUTE_TYPE_KEYS:
            # Unmodeled route type (e.g. one added after this configurator
            # was built): remember the raw TOML type/mode so a save re-emits
            # them, and carry the rest of the table through route.extra (see
            # _route_extras).
            route.raw_type = rtype
            if isinstance(rmode, str):
                route.raw_mode = rmode
        else:
            # v0.5 key renames (stage holds, cache penalty). Runs before the
            # field readers and the extras snapshot so the modeled fields
            # consume the new names and the legacy ones are never re-emitted.
            if internal_type in ("stage_router", "composite"):
                _migrate_legacy_route_keys(rcfg, f"route '{rname}'")

        def _resolve(key: str) -> str:
            """Resolve a target-name reference to a model ref (if known).

            The mapping carries bare model ids for single-provider models and
            ``<provider>|<model>`` refs for shared ones, so routes keep which
            provider's copy of a shared model they reference.
            """
            ref = rcfg.get(key, "")
            if not isinstance(ref, str):
                return ""
            return target_to_model.get(ref, ref)

        def _str_field(field: str, key: str) -> None:
            """Copy a scalar TOML value into the route field as a string."""
            if key in rcfg:
                setattr(route, field, str(rcfg[key]))

        # passthrough
        if "target" in rcfg:
            route.target = _resolve("target")

        # common to all route types: advertised context length
        _str_field("context_window", "context_window")

        # random (targets list also used by llm_classifier custom mode)
        if "targets" in rcfg and isinstance(rcfg["targets"], list):
            route.targets = [_resolve_target(t, target_to_model) for t in rcfg["targets"]]
            for m in route.targets:
                _ensure_model_in_providers(m, providers)
        if "weights" in rcfg:
            w = rcfg["weights"]
            if isinstance(w, list):
                route.weights = ", ".join(str(x) for x in w)
            else:
                route.weights = str(w)
        if "seed" in rcfg:
            route.seed = str(rcfg["seed"])

        # llm_classifier shared fields (capability, escalation, custom)
        if "classifier_target" in rcfg:
            route.classifier_target = _resolve("classifier_target")
        if "weak_target" in rcfg:
            route.weak_target = _resolve("weak_target")
        if "strong_target" in rcfg:
            route.strong_target = _resolve("strong_target")
        if "default_target" in rcfg:
            route.default_target = _resolve("default_target")
        _str_field("base_threshold", "base_threshold")
        _str_field("threshold_step", "threshold_step")
        _str_field("unmatched_steps", "unmatched_steps")
        _str_field("classify_trigger", "classify_trigger")
        if "message_hash_fallback" in rcfg:
            route.message_hash_fallback = str(rcfg["message_hash_fallback"]).lower()
        if "prompt" in rcfg:
            route.prompt = str(rcfg["prompt"])
        if "response_format_type" in rcfg:
            route.response_format_type = str(rcfg["response_format_type"])
        _str_field("max_output_tokens", "max_output_tokens")
        if "response_schema" in rcfg:
            route.response_schema = str(rcfg["response_schema"])
        if "policy" in rcfg and isinstance(rcfg["policy"], dict):
            pol = rcfg["policy"]
            route.policy_type = str(pol.get("type", "target_selector"))
            route.policy_selector = str(pol.get("selector", ""))

        # custom mode (v0.4+ server schema): the judge and routing groups
        # live in [routes.<name>.models]. Group names are the selector's
        # vocabulary; we emit them as model ids, and read the group's first
        # entry as the group's model (later entries stay upstream fallbacks
        # the UI does not edit). A hand-written group name that is not a
        # model id survives only as that first model's label on next save.
        if internal_type == "llm_classifier_custom" and isinstance(rcfg.get("models"), dict):
            mtbl = rcfg["models"]
            judge_list = mtbl.get("judge")
            if isinstance(judge_list, list) and judge_list:
                jref = _resolve_target(str(judge_list[0]), target_to_model)
                if jref:
                    route.classifier_target = jref
                    _ensure_model_in_providers(jref, providers)
            group_models: list[str] = []
            group_first: dict[str, str] = {}
            for gname, gvals in mtbl.items():
                if gname in ("judge", "any") or not isinstance(gvals, list) or not gvals:
                    continue
                gref = _resolve_target(str(gvals[0]), target_to_model)
                if not gref:
                    continue
                _ensure_model_in_providers(gref, providers)
                group_models.append(gref)
                group_first[str(gname)] = gref
            if group_models:
                route.targets = group_models
                dname = str(rcfg.get("default_target", ""))
                if dname in group_first:
                    route.default_target = group_first[dname]

        # capability: top-level recent_turn_window (escalation reads it from
        # the escalation block below).
        if internal_type == "llm_classifier_capability" and "recent_turn_window" in rcfg:
            route.recent_turn_window = str(rcfg["recent_turn_window"])

        # escalation-specific
        if "escalation" in rcfg and isinstance(rcfg["escalation"], dict):
            esc = rcfg["escalation"]
            if "confirmations" in esc:
                route.confirmations = str(esc["confirmations"])
            if "recent_turn_window" in esc:
                route.recent_turn_window = str(esc["recent_turn_window"])
            if "window_message_chars" in esc:
                route.window_message_chars = str(esc["window_message_chars"])

        # stage_router (and composite's stage sub-table)
        stage_cfg = rcfg
        if internal_type == "composite" and isinstance(rcfg.get("stage"), dict):
            stage_cfg = rcfg["stage"]
        if "capable_target" in stage_cfg:
            route.capable_target = _resolve_target(
                stage_cfg["capable_target"], target_to_model
            )
        if "efficient_target" in stage_cfg:
            route.efficient_target = _resolve_target(
                stage_cfg["efficient_target"], target_to_model
            )
        if "picker" in stage_cfg:
            route.picker = str(stage_cfg["picker"])
        if "confidence_threshold" in stage_cfg:
            route.confidence_threshold = str(stage_cfg["confidence_threshold"])
        else:
            # docs / serde alias spellings, normalized onto the modeled field
            # (emitting both would be a duplicate field to the server).
            for alias in ("efficient_first_threshold", "threshold"):
                if alias in stage_cfg:
                    route.confidence_threshold = str(stage_cfg[alias])
                    break
        if "recent_turn_window" in stage_cfg:
            route.recent_turn_window = str(stage_cfg["recent_turn_window"])
        elif "recent_window" in stage_cfg:
            route.recent_turn_window = str(stage_cfg["recent_window"])
        if "capable_first_threshold" in stage_cfg:
            route.capable_first_threshold = str(stage_cfg["capable_first_threshold"])
        if "hold_turns" in stage_cfg:
            route.hold_turns = str(stage_cfg["hold_turns"])
        if "capable_sticky" in stage_cfg:
            route.capable_sticky = str(stage_cfg["capable_sticky"]).lower()
        if "efficient_sticky" in stage_cfg:
            route.efficient_sticky = str(stage_cfg["efficient_sticky"]).lower()
        pool_cfg = stage_cfg.get("pool")
        if internal_type in ("stage_router", "composite") and isinstance(pool_cfg, dict):
            pool_refs = pool_cfg.get("targets")
            if isinstance(pool_refs, list):
                route.pool_targets = [
                    _resolve_target(t, target_to_model)
                    for t in pool_refs if isinstance(t, str) and t
                ]
            positions = pool_cfg.get("positions")
            if isinstance(positions, list):
                route.pool_positions = ", ".join(str(p) for p in positions)
        if internal_type == "stage_router":
            # cache-aware switching is a standalone-stage key only
            if "cache_aware" in rcfg:
                route.cache_aware = str(rcfg["cache_aware"]).lower()
            if "max_cache_penalty" in rcfg:
                route.max_cache_penalty = str(rcfg["max_cache_penalty"])
        if "capable_system_prompt" in stage_cfg:
            route.capable_system_prompt = str(stage_cfg["capable_system_prompt"])
        if "efficient_system_prompt" in stage_cfg:
            route.efficient_system_prompt = str(stage_cfg["efficient_system_prompt"])
        if "handoff_notes" in stage_cfg and isinstance(stage_cfg["handoff_notes"], dict):
            hn = stage_cfg["handoff_notes"]
            if "escalation_note" in hn:
                route.handoff_escalation_note = str(hn["escalation_note"])
            if "deescalation_note" in hn:
                route.handoff_deescalation_note = str(hn["deescalation_note"])
            if "only_on_wrong_signal_escalation" in hn:
                route.handoff_only_on_wrong_signal_escalation = str(
                    hn["only_on_wrong_signal_escalation"]
                ).lower()

        # vgr: flat keys; capable/efficient tiers were read by the block
        # above (stage_cfg is the route table for non-composite types).
        if internal_type == "vgr":
            if "judge_target" in rcfg:
                route.vgr_judge_target = _resolve("judge_target")
            if "capable_judge_target" in rcfg:
                route.vgr_capable_judge_target = _resolve("capable_judge_target")
            _str_field("vgr_mode", "mode")
            _str_field("vgr_active_approval", "active_approval")
            _str_field("vgr_deadline_seconds", "deadline_seconds")
            for field, key, default in (
                ("vgr_bounded_efficient", "bounded_efficient", "true"),
                ("vgr_task_typing", "task_typing", "true"),
                ("vgr_agentic_handoff", "agentic_handoff", "false"),
                ("vgr_compact_handoff", "compact_handoff", "false"),
                ("vgr_latch_escalation", "latch_escalation", "false"),
                ("vgr_efficient_supports_attachments",
                 "efficient_supports_attachments", "false"),
                ("vgr_turn_judge_single_message",
                 "turn_judge_single_message", "false"),
            ):
                if key in rcfg:
                    setattr(route, field, str(rcfg[key]).lower())
            _str_field("vgr_breaker_threshold", "breaker_threshold")
            _str_field("vgr_breaker_cooldown_seconds", "breaker_cooldown_seconds")
            _str_field("vgr_confirmed_recovery_min_clean_tail",
                       "confirmed_recovery_min_clean_tail")
            _str_field("vgr_efficient_turn_budget_seconds",
                       "efficient_turn_budget_seconds")
            _str_field("vgr_verifier_reasoning_tokens",
                       "verifier_reasoning_tokens")

        # stage_router / composite classifier fallback block
        cb = None
        if internal_type == "composite":
            cb = rcfg.get("classifier") if isinstance(rcfg.get("classifier"), dict) else None
        elif isinstance(stage_cfg.get("classifier"), dict):
            cb = stage_cfg["classifier"]
        if isinstance(cb, dict):
            route.stage_classifier_enabled = "true"
            if "target" in cb:
                route.stage_classifier_target = _resolve_target(
                    cb["target"], target_to_model
                )
            _str_field_into(route, "stage_classifier_base_threshold",
                            cb.get("base_threshold"), "0.5")
            _str_field_into(route, "stage_classifier_threshold_step",
                            cb.get("threshold_step"), "0.1")
            _str_field_into(route, "stage_classifier_recent_turn_window",
                            cb.get("recent_turn_window"), "3")
            if "prompt" in cb:
                route.stage_classifier_prompt = str(cb["prompt"])
            if "response_format_type" in cb:
                route.stage_classifier_response_format_type = str(
                    cb["response_format_type"]
                )
            # composite classifier also carries classify_trigger /
            # message_hash_fallback inside its block (stage_router's
            # classifier block does not), so load them unconditionally
            # when present.
            if "classify_trigger" in cb:
                route.classify_trigger = str(cb["classify_trigger"])
            if "message_hash_fallback" in cb:
                route.message_hash_fallback = str(cb["message_hash_fallback"]).lower()

        # Decision judge (v0.4.0). llm_classifier capability carries the
        # table at the route level; stage_router / composite inside the
        # classifier block. Same shape either way.
        decision_src: object = rcfg.get("decision")
        if not isinstance(decision_src, dict) and isinstance(cb, dict):
            decision_src = cb.get("decision")
        if isinstance(decision_src, dict):
            if "cutoff" in decision_src:
                route.decision_cutoff = str(decision_src["cutoff"])
            if "apply_cutoff_to" in decision_src:
                route.decision_apply_cutoff_to = str(decision_src["apply_cutoff_to"])
            if "instructions" in decision_src:
                route.decision_instructions = str(decision_src["instructions"])
            route.decision_extra = {
                k: v for k, v in decision_src.items() if k not in _DECISION_KEYS
            }

        # advisor
        if "executor_target" in rcfg:
            route.executor_target = _resolve("executor_target")
        if "advisor_target" in rcfg:
            route.advisor_target = _resolve("advisor_target")
        _str_field("max_reviews", "max_reviews")
        _str_field("gate_stall_turns", "gate_stall_turns")
        _str_field("gate_trigger", "gate_trigger")
        _str_field("gate_trigger_pattern", "gate_trigger_pattern")
        _str_field("gate_min_tool_results", "gate_min_tool_results")
        _str_field("advisor_max_tokens", "advisor_max_tokens")
        _str_field("advisor_temperature", "advisor_temperature")
        _str_field("transcript_max_chars", "transcript_max_chars")
        if "fail_open" in rcfg:
            route.fail_open = str(rcfg["fail_open"]).lower()
        if "reviewer_system_prompt" in rcfg:
            route.reviewer_system_prompt = str(rcfg["reviewer_system_prompt"])
        if "redo_feedback_prefix" in rcfg:
            route.redo_feedback_prefix = str(rcfg["redo_feedback_prefix"])

        # Also ensure classifier/stage/advisor model refs are in a provider list
        # (a judge named by a decision target is not a model).
        for m in route.model_refs():
            if m not in decision_names:
                _ensure_model_in_providers(m, providers)

        # Round-trip extras: everything the loader above did not consume.
        # Target-name references inside these payloads are resolved to model
        # refs now (target numbering is regenerated on save) and re-numbered
        # again at emit time.
        route.extra = _route_extras(rcfg, internal_type)
        if isinstance(rcfg.get("classifier"), dict):
            route.classifier_extra = {
                k: v for k, v in rcfg["classifier"].items() if k not in _CLASSIFIER_KEYS
            }
        if isinstance(rcfg.get("escalation"), dict):
            route.escalation_extra = {
                k: v for k, v in rcfg["escalation"].items() if k not in _ESCALATION_KEYS
            }
        hb_block = _handoff_source_block(rcfg, internal_type)
        if hb_block is not None:
            route.handoff_extra = {
                k: v for k, v in hb_block.items() if k not in _HANDOFF_KEYS
            }
        if isinstance(rcfg.get("policy"), dict):
            route.policy_extra = {
                k: v for k, v in rcfg["policy"].items() if k not in _POLICY_KEYS
            }
        if internal_type == "composite" and isinstance(rcfg.get("stage"), dict):
            # A pool dict is consumed by the stage reader above; a pool with
            # any other shape is not, so it must still ride in stage_extra.
            route.stage_extra = {
                k: v for k, v in rcfg["stage"].items()
                if k not in _STAGE_KEYS
                or (k == "pool" and not isinstance(v, dict))
            }
        resolve_target = lambda name: target_to_model.get(name, name)  # noqa: E731
        for attr in ("extra", "classifier_extra", "escalation_extra",
                     "handoff_extra", "policy_extra", "stage_extra",
                     "decision_extra"):
            payload = getattr(route, attr)
            if payload:
                setattr(route, attr, _map_target_ref_values(payload, resolve_target))
        for ref in _extra_target_refs(route):
            _ensure_model_in_providers(ref, providers)

        routes.append(route)

    return (routes, providers, model_extras, target_extras, top_extras,
            decision_clients, decision_targets, None)


def _ensure_model_in_providers(model_ref: str, providers: list[Provider]) -> None:
    """Add *model_ref* to the provider that serves it.

    Used when loading routes that reference models not directly tied to a
    target's llm_client. *model_ref* may be a bare model id (resolves to the
    first provider that serves it, else the first provider) or a qualified
    ``provider|model`` reference. Falls back to the first provider.
    """
    if not providers:
        return
    parsed = parse_ref(model_ref)
    if parsed:
        provider_name, model_id = parsed
        for p in providers:
            if p.name == provider_name:
                if model_id not in p.available_models:
                    p.available_models.append(model_id)
                if model_id not in p.selected_models:
                    p.selected_models.append(model_id)
                return
        # Provider not configured yet (shouldn't happen on a valid config).
        return
    for p in providers:
        if model_ref in p.available_models:
            if model_ref not in p.selected_models:
                p.selected_models.append(model_ref)
            return
    first = providers[0]
    if model_ref not in first.available_models:
        first.available_models.append(model_ref)
    if model_ref not in first.selected_models:
        first.selected_models.append(model_ref)


def _resolve_target(ref: object, mapping: dict[str, str]) -> str:
    """Resolve a target-name reference to a model ref.

    *ref* is usually a string target name; non-string or empty values resolve
    to an empty string. If the name is in *mapping* (target -> model ref, bare
    id or ``provider|model``), the ref is returned; otherwise the raw name is
    returned unchanged.
    """
    if not isinstance(ref, str) or not ref:
        return ""
    return mapping.get(ref, ref)


def _str_field_into(route: Route, field: str, value: object, default: str) -> None:
    """Set *route.field* from *value* as a string, falling back to *default*.

    Used when loading nested sub-table fields (e.g. the stage_router
    ``[classifier]`` block) where a missing key should keep the route's
    default rather than blanking it.
    """
    if value is None:
        setattr(route, field, default)
    else:
        setattr(route, field, str(value))


# ---------------------------------------------------------------------------
# Config generation
# ---------------------------------------------------------------------------

def _parse_bool(value: str, default: bool) -> bool:
    """Parse a form-string bool ("true"/"false"/"1"/"0"/...) to Python bool.

    Empty strings fall back to *default*. Used both at TOML emit time and
    when reading values back from a dict (route_from_dict).
    """
    if not value or not value.strip():
        return default
    return value.strip().lower() in ("true", "1", "yes", "on")


def _stage_classifier_block(route: Route, tn) -> dict | None:
    """Build the ``[routes.X.classifier]`` sub-table shared by stage_router
    and composite routes. Returns ``None`` when the block should be omitted.

    ``tn`` maps model refs to this save's target names (same as every other
    target reference). For a standalone stage_router the block is emitted
    only when ``stage_classifier_enabled`` is true. For composite the block
    is always present (the classifier is the point of the route), so the
    caller passes a route whose ``stage_classifier_enabled`` is forced true.
    """
    if not _parse_bool(route.stage_classifier_enabled, False):
        return None
    block: dict[str, object] = {
        "target": tn(route.stage_classifier_target),
        "base_threshold": float(route.stage_classifier_base_threshold or "0.5"),
    }
    step = route.stage_classifier_threshold_step.strip()
    if step:
        block["threshold_step"] = float(step)
    window = route.stage_classifier_recent_turn_window.strip()
    if window:
        block["recent_turn_window"] = int(window)
    if route.stage_classifier_prompt.strip():
        block["prompt"] = route.stage_classifier_prompt
    rft = route.stage_classifier_response_format_type.strip()
    if rft and rft != "json_schema":
        block["response_format_type"] = rft
    return block


def _decision_block(route: Route) -> dict | None:
    """Build the ``decision`` table for a decision-model judge, or None.

    Emitted at the route level for llm_classifier (capability) routes and
    inside the classifier block for stage_router / composite. Any modeled
    field set — or any preserved extras key (e.g. ``choices``) — emits the
    table; unset fields keep the server defaults (cutoff 0.6,
    apply_cutoff_to "capable_first").
    """
    has_value = (
        route.decision_cutoff.strip()
        or route.decision_apply_cutoff_to.strip()
        or route.decision_instructions.strip()
    )
    if not has_value and not route.decision_extra:
        return None
    block: dict[str, object] = dict(route.decision_extra)
    if route.decision_cutoff.strip():
        block["cutoff"] = float(route.decision_cutoff)
    if route.decision_apply_cutoff_to.strip():
        block["apply_cutoff_to"] = route.decision_apply_cutoff_to
    if route.decision_instructions.strip():
        block["instructions"] = route.decision_instructions
    return block


def _pool_block(route: Route, tn) -> dict | None:
    """Build the ``[routes.X.pool]`` (or composite stage) sub-table, or None.

    ``pool_positions`` is optional and parallel to ``pool_targets``; a
    trailing-comma or count mismatch was rejected at validation time, so
    the split here is exact.
    """
    if not route.pool_targets:
        return None
    block: dict[str, object] = {"targets": [tn(m) for m in route.pool_targets]}
    positions = [p.strip() for p in route.pool_positions.split(",") if p.strip()]
    if positions:
        block["positions"] = [float(p) for p in positions]
    return block


def _handoff_notes_block(route: Route) -> dict | None:
    """Build the ``[routes.X.handoff_notes]`` sub-table, or None to omit."""
    has_note = (
        route.handoff_escalation_note.strip()
        or route.handoff_deescalation_note.strip()
    )
    if not has_note:
        return None
    block: dict[str, object] = {}
    if route.handoff_escalation_note.strip():
        block["escalation_note"] = route.handoff_escalation_note
    if route.handoff_deescalation_note.strip():
        block["deescalation_note"] = route.handoff_deescalation_note
    only = route.handoff_only_on_wrong_signal_escalation.strip()
    if only and not _parse_bool(only, True):
        # Default is true; only emit when explicitly false.
        block["only_on_wrong_signal_escalation"] = False
    return block


def _apply_route_extras(r: dict, route: Route, remap) -> None:
    """Merge a route's preserved extras into its freshly built TOML dict.

    Extras sit *under* the modeled values: unknown keys are added only when
    absent, and unknown sub-table keys merge below the modeled ones. Block
    extras are dropped together with their block (e.g. a stage_router judge
    turned off in the UI), except the composite ``stage`` table, which is
    re-created when it only carries unmodeled keys. ``remap`` rewrites model
    refs inside the payloads to the freshly generated target names.
    """
    if route.extra:
        mapped = _map_target_ref_values(route.extra, remap)
        for key, value in mapped.items():
            if key not in r:
                r[key] = value
    # (block, extras field, parent table holding the block)
    stage = r.get("stage") if route.type == "composite" else None
    if route.type == "composite" and route.stage_extra:
        mapped_stage = _map_target_ref_values(route.stage_extra, remap)
        if isinstance(stage, dict):
            mapped_stage.update(stage)
            stage = r["stage"] = mapped_stage
        else:
            stage = r["stage"] = mapped_stage
    handoff_parent = stage if isinstance(stage, dict) else r
    for block, attr, parent in (
        ("classifier", "classifier_extra", r),
        ("escalation", "escalation_extra", r),
        ("policy", "policy_extra", r),
        ("handoff_notes", "handoff_extra", handoff_parent),
    ):
        ex = getattr(route, attr)
        if not ex:
            continue
        cur = parent.get(block)
        if isinstance(cur, dict):
            merged = _map_target_ref_values(ex, remap)
            merged.update(cur)
            parent[block] = merged


def generate_toml(s: ConfigState) -> str:
    """Generate routes.toml content from config state.

    Builds a dict and uses ``tomli_w`` to serialize, so string escaping
    is handled correctly by the library rather than f-string interpolation.

    Two-pass: first collect all model IDs and assign target names, then
    build target tables, then route tables. This keeps target tables from
    being interleaved inside route tables (which would break TOML parsing).
    """
    doc: dict[str, object] = {"schema_version": 1}

    # ---- llm_clients (one sub-table per provider) ----
    clients: dict[str, dict] = {}
    for provider in s.providers:
        # Preserved unknown keys go first; the modeled fields always win.
        entry: dict[str, object] = dict(provider.extra)
        entry["format"] = provider.format or "openai_chat"
        entry["base_url"] = provider.endpoint
        entry["max_retries"] = provider.max_retries
        if provider.api_key_env:
            entry["api_key_env"] = provider.api_key_env
        # Omitted when false: matches hand-written configs and the server
        # default, keeping generated TOML noise-free.
        if provider.forward_auth:
            entry["forward_auth"] = True
        clients[provider.name] = entry
    if clients:
        doc["llm_clients"] = clients

    # ---- decision_clients / decision_targets (v0.4.0) ----
    dclients: dict[str, dict] = {}
    for dc in s.decision_clients:
        if not dc.name:
            continue
        entry: dict[str, object] = dict(dc.extra)
        entry["format"] = dc.format or "system_one"
        entry["endpoint"] = dc.endpoint
        entry["api_key_env"] = dc.api_key_env
        tms = str(dc.timeout_ms).strip()
        try:
            entry["timeout_ms"] = int(tms) if tms else DECISION_DEFAULT_TIMEOUT_MS
        except ValueError:
            entry["timeout_ms"] = DECISION_DEFAULT_TIMEOUT_MS
        dclients[dc.name] = entry
    if dclients:
        doc["decision_clients"] = dclients
    dtargets: dict[str, dict] = {}
    for dt in s.decision_targets:
        if not dt.name:
            continue
        entry = dict(dt.extra)
        entry["id"] = dt.id
        entry["decision_client"] = dt.decision_client
        dtargets[dt.name] = entry
    if dtargets:
        doc["decision_targets"] = dtargets

    model_to_provider = s.model_to_provider()
    default_provider = s.providers[0].name if s.providers else ""
    # Canonical reference for every (provider, model) the state selects, so a
    # bare model id that is ambiguous resolves the same way the UI offered it.
    ref_map: dict[str, str] = {}  # canonical ref -> (model id, provider name)

    def register_models(provider: Provider) -> None:
        for m in provider.selected_models:
            ref = s.canonical_ref(provider.name, m)
            ref_map.setdefault(ref, (m, provider.name))

    for provider in s.providers:
        register_models(provider)

    def resolve_ref(ref: str) -> tuple[str, str]:
        """Map a route/model reference to its (model id, provider name)."""
        parsed = parse_ref(ref)
        if parsed:
            provider_name, model_id = parsed
            return model_id, provider_name
        # Bare model id: the canonical ref when ambiguous (the form always
        # emits the bare id when unique and provider|model when ambiguous),
        # else the first provider that serves it.
        return ref_map.get(ref, (ref, model_to_provider.get(ref, default_provider)))

    def llm_client_for(ref: str) -> str:
        return resolve_ref(ref)[1]

    # ---- Pass 1: collect model refs in route order, assign target names ----
    # Key targets by the resolved (llm client, model id) pair — the server's
    # own dedupe key (crates/switchyard-server/src/config.rs). A bare ref and
    # a qualified ref to the same provider+model must share one target table;
    # emitting two makes the server drop one (WARN at startup) and its
    # extra_body is silently lost.
    target_map: dict[tuple[str, str], str] = {}  # (model_id, client) -> target_name
    target_order: list[str] = []  # first-seen ref per target (for extras lookup)
    # Classifier judges named by a decision target (v0.4.0) are referenced by
    # the stable [decision_targets] table key, never by a regenerated
    # target_N name, so they bypass target assignment entirely.
    decision_names = {t.name for t in s.decision_targets if t.name}

    def assign_target(model_ref: str) -> None:
        if not model_ref or model_ref in decision_names:
            return
        key = resolve_ref(model_ref)
        if key not in target_map:
            target_map[key] = f"target_{len(target_order)}"
            target_order.append(model_ref)

    for route in s.routes:
        if not route.name or not route.id:
            continue
        for ref in route.model_refs():
            assign_target(ref)
        # Models referenced only from preserved extras payloads (e.g. a
        # composite profile table's stage knobs) still need a target table.
        for ref in _extra_target_refs(route):
            assign_target(ref)

    # ---- targets (all grouped together) ----
    targets: dict[str, dict] = {}
    for model_ref in target_order:
        model_id, client = resolve_ref(model_ref)
        tname = target_map[(model_id, client)]
        # Unmodeled [targets.*] keys are preserved under the modeled ones,
        # looked up like model_extras: canonical first, then every spelling.
        t_unknown: dict = {}
        for key in (
            s.canonical_ref(client, model_id),
            model_ref,
            f"{client}{REF_SEP}{model_id}",
            model_id,
        ):
            found = s.target_extras.get(key)
            if found:
                t_unknown = dict(found)
                break
        entry: dict[str, object] = dict(t_unknown)
        entry["id"] = model_id
        entry["llm_client"] = client
        # Per-model extra_body (capability flags, provider-specific request
        # params) — emitted as a sub-table; the server merges it into every
        # request body sent to this model's provider. Keyed by the canonical
        # provider|model ref so two providers serving the same model can each
        # carry their own extras; also accept the raw ref and both bare and
        # qualified spellings, since state may hold extras under any of them.
        extra = None
        for key in (
            s.canonical_ref(client, model_id),
            model_ref,
            f"{client}{REF_SEP}{model_id}",
            model_id,
        ):
            extra = s.model_extras.get(key)
            if extra:
                break
        if extra:
            entry["extra_body"] = extra
        targets[tname] = entry
    if targets:
        doc["targets"] = targets

    # Helper for the route pass: look up a target name.
    def tn(model_ref: str) -> str:
        if not model_ref:
            return ""
        if model_ref in decision_names:
            return model_ref
        return target_map.get(resolve_ref(model_ref), "")

# ---- Pass 2: build route tables ----
    routes: dict[str, dict] = {}
    for route in s.routes:
        if not route.name or not route.id:
            continue
        # Try to use a registered handler first.
        from .route_registry import ROUTE_REGISTRY
        handler = ROUTE_REGISTRY.get(route.type)
        if handler:
            r = handler.to_toml(route, tn)
        else:
            # Fallback to the original logic for historic route types.
            r: dict[str, object] = {"id": route.id, "type": route.toml_type()}
            mode = route.toml_mode()
            if mode:
                r["mode"] = mode

            if route.type == "passthrough":
                if route.target:
                    r["target"] = tn(route.target)

            elif route.type == "random":
                if len(route.targets) >= 2:
                    r["targets"] = [tn(m) for m in route.targets]
                    if route.weights.strip():
                        r["weights"] = [
                            float(w.strip())
                            for w in route.weights.split(",")
                            if w.strip()
                        ]
                    seed_val = route.seed.strip() or "42"
                    r["seed"] = int(seed_val)

            elif route.type == "llm_classifier_capability":
                if route.classifier_target:
                    r["classifier_target"] = tn(route.classifier_target)
                if route.weak_target:
                    r["weak_target"] = tn(route.weak_target)
                if route.strong_target:
                    r["strong_target"] = tn(route.strong_target)
                if route.base_threshold.strip():
                    r["base_threshold"] = float(route.base_threshold)
                if route.threshold_step.strip():
                    r["threshold_step"] = float(route.threshold_step)
                if route.unmatched_steps.strip():
                    r["unmatched_steps"] = int(route.unmatched_steps)
                if route.classify_trigger.strip() and route.classify_trigger != "every_request":
                    r["classify_trigger"] = route.classify_trigger
                if _parse_bool(route.message_hash_fallback, False):
                    r["message_hash_fallback"] = True
                if route.recent_turn_window.strip():
                    r["recent_turn_window"] = int(route.recent_turn_window)
                if route.prompt.strip():
                    r["prompt"] = route.prompt
                if route.response_format_type.strip() and route.response_format_type != "json_schema":
                    r["response_format_type"] = route.response_format_type
                if route.max_output_tokens.strip():
                    r["max_output_tokens"] = int(route.max_output_tokens)
                db = _decision_block(route)
                if db is not None:
                    r["decision"] = db

            elif route.type == "llm_classifier_escalation":
                if route.classifier_target:
                    r["classifier_target"] = tn(route.classifier_target)
                if route.weak_target:
                    r["weak_target"] = tn(route.weak_target)
                if route.strong_target:
                    r["strong_target"] = tn(route.strong_target)
                if route.prompt.strip():
                    r["prompt"] = route.prompt
                if route.response_format_type.strip() and route.response_format_type != "json_schema":
                    r["response_format_type"] = route.response_format_type
                if route.max_output_tokens.strip():
                    r["max_output_tokens"] = int(route.max_output_tokens)
                confirmations = (int(route.confirmations) if route.confirmations.strip() else 2)
                window = (int(route.recent_turn_window) if route.recent_turn_window.strip() else 28)
                msg_chars = (int(route.window_message_chars) if route.window_message_chars.strip() else 500)
                r["escalation"] = {"confirmations": confirmations, "recent_turn_window": window, "window_message_chars": msg_chars}

            elif route.type == "llm_classifier_custom":
                # Server schema (v0.4+): custom mode has no top-level
                # classifier_target/targets. The judge and every routing
                # group live in [routes.<name>.models]; the target_selector
                # policy reads a GROUP NAME from the verdict, so group names
                # are the served model ids (stable across saves, unlike the
                # regenerated target_N table names, and exactly what the
                # response_schema enum should list).
                def _group_name(m: str) -> str:
                    _p, sep, model = m.partition(REF_SEP)
                    return model if sep else m

                models_tbl: dict[str, object] = {}
                judge = tn(route.classifier_target)
                if judge:
                    models_tbl["judge"] = [judge]
                seen_groups: set[str] = set()
                for m in route.targets:
                    name = _group_name(m)
                    if not name or name in seen_groups:
                        continue
                    seen_groups.add(name)
                    models_tbl[name] = [tn(m)]
                if route.targets:
                    models_tbl["any"] = [tn(m) for m in route.targets]
                if models_tbl:
                    r["models"] = models_tbl
                if route.default_target:
                    r["default_target"] = _group_name(route.default_target)
                if route.prompt.strip():
                    r["prompt"] = route.prompt
                if route.response_schema.strip():
                    r["response_schema"] = route.response_schema
                if route.response_format_type.strip() and route.response_format_type != "json_schema":
                    r["response_format_type"] = route.response_format_type
                if route.classify_trigger.strip() and route.classify_trigger != "every_request":
                    r["classify_trigger"] = route.classify_trigger
                if route.max_output_tokens.strip():
                    r["max_output_tokens"] = int(route.max_output_tokens)
                # Windowing carries the anchor turn plus the last N turns -
                # including assistant and tool traffic - to the judge. Without
                # it the judge sees user messages only, so injections hidden
                # in tool output (pasted files, command results) are invisible.
                if route.recent_turn_window.strip():
                    r["recent_turn_window"] = int(route.recent_turn_window)
                if route.policy_selector.strip():
                    r["policy"] = {"type": route.policy_type or "target_selector", "selector": route.policy_selector}
                if r.get("mode") != "custom":
                    r["mode"] = "custom"

            elif route.type == "stage_router":
                if route.capable_target:
                    r["capable_target"] = tn(route.capable_target)
                if route.efficient_target:
                    r["efficient_target"] = tn(route.efficient_target)
                r["picker"] = route.picker
                if route.confidence_threshold.strip():
                    r["confidence_threshold"] = float(route.confidence_threshold)
                if route.capable_first_threshold.strip():
                    r["capable_first_threshold"] = float(route.capable_first_threshold)
                stw = route.recent_turn_window.strip()
                if stw:
                    r["recent_turn_window"] = int(stw)
                if route.hold_turns.strip():
                    r["hold_turns"] = int(route.hold_turns)
                if _parse_bool(route.capable_sticky, False):
                    r["capable_sticky"] = True
                if _parse_bool(route.efficient_sticky, False):
                    r["efficient_sticky"] = True
                pool_block = _pool_block(route, tn)
                if pool_block is not None:
                    r["pool"] = pool_block
                if _parse_bool(route.cache_aware, False):
                    r["cache_aware"] = True
                if route.max_cache_penalty.strip():
                    r["max_cache_penalty"] = float(route.max_cache_penalty)
                if route.capable_system_prompt.strip():
                    r["capable_system_prompt"] = route.capable_system_prompt
                if route.efficient_system_prompt.strip():
                    r["efficient_system_prompt"] = route.efficient_system_prompt
                hb = _handoff_notes_block(route)
                if hb is not None:
                    r["handoff_notes"] = hb
                cb = _stage_classifier_block(route, tn)
                if cb is not None:
                    db = _decision_block(route)
                    if db is not None:
                        cb["decision"] = db
                    r["classifier"] = cb

            elif route.type == "advisor":
                if route.executor_target:
                    r["executor_target"] = tn(route.executor_target)
                if route.advisor_target:
                    r["advisor_target"] = tn(route.advisor_target)
                r["max_reviews"] = int(route.max_reviews) if route.max_reviews.strip() else 3
                r["gate_stall_turns"] = (int(route.gate_stall_turns) if route.gate_stall_turns.strip() else 30)
                if route.gate_trigger.strip() and route.gate_trigger != "no_tool_call":
                    r["gate_trigger"] = route.gate_trigger
                if route.gate_trigger_pattern.strip():
                    r["gate_trigger_pattern"] = route.gate_trigger_pattern
                if route.gate_min_tool_results.strip():
                    r["gate_min_tool_results"] = int(route.gate_min_tool_results)
                if route.advisor_max_tokens.strip():
                    r["advisor_max_tokens"] = int(route.advisor_max_tokens)
                if route.advisor_temperature.strip():
                    try:
                        r["advisor_temperature"] = float(route.advisor_temperature)
                    except ValueError:
                        pass
                if route.transcript_max_chars.strip():
                    r["transcript_max_chars"] = int(route.transcript_max_chars)
                if not _parse_bool(route.fail_open, True):
                    r["fail_open"] = False
                if route.reviewer_system_prompt.strip():
                    r["reviewer_system_prompt"] = route.reviewer_system_prompt
                if route.redo_feedback_prefix.strip():
                    r["redo_feedback_prefix"] = route.redo_feedback_prefix

            elif route.type == "vgr":
                # All keys are flat in the route table; vgr accepts no
                # sub-tables and no picker/classifier/stage keys.
                if route.efficient_target:
                    r["efficient_target"] = tn(route.efficient_target)
                if route.capable_target:
                    r["capable_target"] = tn(route.capable_target)
                if route.vgr_judge_target.strip():
                    r["judge_target"] = tn(route.vgr_judge_target)
                if route.vgr_capable_judge_target.strip():
                    r["capable_judge_target"] = tn(route.vgr_capable_judge_target)
                if route.vgr_mode.strip() and route.vgr_mode != "off":
                    r["mode"] = route.vgr_mode
                if route.vgr_mode == "active" and route.vgr_active_approval.strip():
                    r["active_approval"] = route.vgr_active_approval
                if route.vgr_deadline_seconds.strip():
                    r["deadline_seconds"] = float(route.vgr_deadline_seconds)
                if not _parse_bool(route.vgr_bounded_efficient, True):
                    r["bounded_efficient"] = False
                if not _parse_bool(route.vgr_task_typing, True):
                    r["task_typing"] = False
                if route.vgr_breaker_threshold.strip():
                    r["breaker_threshold"] = int(route.vgr_breaker_threshold)
                if route.vgr_breaker_cooldown_seconds.strip():
                    r["breaker_cooldown_seconds"] = float(
                        route.vgr_breaker_cooldown_seconds
                    )
                if route.vgr_confirmed_recovery_min_clean_tail.strip():
                    r["confirmed_recovery_min_clean_tail"] = int(
                        route.vgr_confirmed_recovery_min_clean_tail
                    )
                if _parse_bool(route.vgr_agentic_handoff, False):
                    r["agentic_handoff"] = True
                if _parse_bool(route.vgr_compact_handoff, False):
                    r["compact_handoff"] = True
                if route.vgr_efficient_turn_budget_seconds.strip():
                    r["efficient_turn_budget_seconds"] = float(
                        route.vgr_efficient_turn_budget_seconds
                    )
                if _parse_bool(route.vgr_latch_escalation, False):
                    r["latch_escalation"] = True
                if _parse_bool(route.vgr_efficient_supports_attachments, False):
                    r["efficient_supports_attachments"] = True
                if route.vgr_verifier_reasoning_tokens.strip():
                    r["verifier_reasoning_tokens"] = int(
                        route.vgr_verifier_reasoning_tokens
                    )
                if _parse_bool(route.vgr_turn_judge_single_message, False):
                    r["turn_judge_single_message"] = True

            elif route.type == "composite":
                stage_block: dict[str, object] = {}
                if route.capable_target:
                    stage_block["capable_target"] = tn(route.capable_target)
                if route.efficient_target:
                    stage_block["efficient_target"] = tn(route.efficient_target)
                # No picker here: the composite stage table rejects it (the
                # classifier supplies the default tier); profiles may carry
                # their own. A hand-authored stage.picker is normalized away.
                if route.confidence_threshold.strip():
                    stage_block["confidence_threshold"] = float(route.confidence_threshold)
                if route.capable_first_threshold.strip():
                    stage_block["capable_first_threshold"] = float(route.capable_first_threshold)
                stw = route.recent_turn_window.strip()
                if stw:
                    stage_block["recent_turn_window"] = int(stw)
                if route.hold_turns.strip():
                    stage_block["hold_turns"] = int(route.hold_turns)
                if _parse_bool(route.capable_sticky, False):
                    stage_block["capable_sticky"] = True
                if _parse_bool(route.efficient_sticky, False):
                    stage_block["efficient_sticky"] = True
                pool_block = _pool_block(route, tn)
                if pool_block is not None:
                    stage_block["pool"] = pool_block
                if route.capable_system_prompt.strip():
                    stage_block["capable_system_prompt"] = route.capable_system_prompt
                if route.efficient_system_prompt.strip():
                    stage_block["efficient_system_prompt"] = route.efficient_system_prompt
                hb = _handoff_notes_block(route)
                if hb is not None:
                    stage_block["handoff_notes"] = hb
                if stage_block:
                    r["stage"] = stage_block
                comp_route = Route(
                    stage_classifier_enabled="true",
                    stage_classifier_target=route.stage_classifier_target or "",
                    stage_classifier_base_threshold=route.stage_classifier_base_threshold or "0.5",
                    stage_classifier_threshold_step=route.stage_classifier_threshold_step or "0.1",
                    stage_classifier_recent_turn_window=route.stage_classifier_recent_turn_window or "3",
                    stage_classifier_prompt=route.stage_classifier_prompt or "",
                    stage_classifier_response_format_type=route.stage_classifier_response_format_type or "json_schema",
                )
                cb = _stage_classifier_block(comp_route, tn)
                if cb is not None:
                    if route.classify_trigger.strip() and route.classify_trigger != "every_request":
                        cb["classify_trigger"] = route.classify_trigger
                    if _parse_bool(route.message_hash_fallback, False):
                        cb["message_hash_fallback"] = True
                    db = _decision_block(route)
                    if db is not None:
                        cb["decision"] = db
                    r["classifier"] = cb
        # context_window is a common route key in the server schema (every
        # route type may advertise it), so it is emitted here rather than in
        # each type's handler/fallback branch.
        cw = route.context_window.strip()
        if cw:
            r["context_window"] = int(cw)
        # Round-trip extras (unknown keys, sub-table keys, profile tables),
        # with their model refs re-numbered to this save's target names.
        _apply_route_extras(r, route, lambda ref: tn(ref) or ref)  # noqa: B023
        routes[route.name] = r
    if routes:
        doc["routes"] = routes

    # Unmodeled top-level content (decision_clients/decision_targets,
    # fallback_client, future tables) — emitted verbatim after the modeled
    # tables; tomli_w hoists scalar keys above tables in the output.
    for key, value in s.top_extras.items():
        doc.setdefault(key, value)


    header = "# Generated by configure.py - NeMo Switchyard route configuration\n"
    return header + tomli_w.dumps(doc)


def update_env_file(
    providers: list[Provider], decision_clients: list | None = None
) -> str:
    """Read existing .env, update all API keys, return new content.

    Decision-model clients (v0.4.0) share the same env plumbing as
    providers; pass them to have their keys written too.
    """
    keys_to_set: dict[str, str] = {}
    for p in list(providers) + list(decision_clients or []):
        if p.api_key_env and p.api_key:
            keys_to_set[p.api_key_env] = p.api_key

    lines: list[str] = []
    seen: set[str] = set()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            matched = False
            for env_name, value in keys_to_set.items():
                if line.startswith(f"{env_name}="):
                    lines.append(f"{env_name}={quote_env_value(value)}")
                    seen.add(env_name)
                    matched = True
                    break
            if not matched:
                lines.append(line)

    for env_name, value in keys_to_set.items():
        if env_name not in seen:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"# {env_name} (set by configure.py)")
            lines.append(f"{env_name}={quote_env_value(value)}")

    return "\n".join(lines) + "\n"


def read_env_var_from(path: Path, var_name: str) -> str:
    """Read a variable from a specific env file (not shell environment)."""
    if not path.exists():
        return ""
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith(f"{var_name}="):
            return line[len(var_name) + 1:].strip()
    return ""


# ---------------------------------------------------------------------------
# Self-referencing provider (route chaining)
# ---------------------------------------------------------------------------

def _switchyard_base_url() -> str:
    """Return the switchyard /v1 base URL used for self-referencing calls."""
    port = read_env_var_from(ENV_FILE, "SWITCHYARD_PORT") or SWITCHYARD_DEFAULT_PORT
    return f"http://localhost:{port}/v1"


def sync_self_provider(state: ConfigState) -> None:
    """Maintain the synthetic 'self' provider whose models are route ids.

    The self provider lets one route's target point at another route's id,
    enabling cascading escalation across more than two tiers. Its model
    list is derived from route ids that are not already served by another
    provider — a passthrough route whose id matches an upstream model id
    (e.g. ``GLM-5.2``) is served by that upstream provider directly, so it
    does not need a self-reference. A route with a synthetic id (e.g.
    ``switchyard/good``) is only reachable by calling switchyard itself,
    so it belongs in the self provider. This is called whenever routes
    change so the self provider's model list stays current.
    """
    # Collect all model ids served by non-self providers.
    upstream_model_ids: set[str] = set()
    for p in state.providers:
        if p.name != SELF_PROVIDER_NAME:
            upstream_model_ids.update(p.selected_models)

    # A route id belongs in the self provider when it is not also an
    # upstream model id — calling it requires routing through switchyard.
    route_ids = [
        r.id for r in state.routes
        if r.id and r.id not in upstream_model_ids
    ]
    self_provider: Provider | None = None
    for p in state.providers:
        if p.name == SELF_PROVIDER_NAME:
            self_provider = p
            break
    # Remove the self provider when there are no routes to chain to.
    if not route_ids:
        if self_provider is not None:
            state.providers = [
                p for p in state.providers if p.name != SELF_PROVIDER_NAME
            ]
        return
    if self_provider is None:
        self_provider = Provider(
            name=SELF_PROVIDER_NAME,
            endpoint=_switchyard_base_url(),
            api_key_env="",  # no auth on local self-calls
            api_key="",
            max_retries=0,  # avoid retry storms on cascading self-calls
        )
        state.providers.append(self_provider)
    self_provider.endpoint = _switchyard_base_url()
    self_provider.available_models = list(route_ids)
    self_provider.selected_models = list(route_ids)


# ---------------------------------------------------------------------------
# Canned-response provider (policy refusals)
# ---------------------------------------------------------------------------

def _canned_base_url() -> str:
    """OpenAI-compatible /v1 base URL of the configurator's canned endpoint."""
    return os.environ.get(CANNED_BASE_URL_ENV, "").strip() or CANNED_DEFAULT_BASE_URL


def canned_auth_enabled() -> bool:
    """True when a shared bearer token guards the canned endpoint.

    The chart sets ``CANNED_API_TOKEN`` on both deployments; the generated
    client then names the env var (the token itself never enters TOML).
    Unset means unauthenticated (local dev / compose)."""
    return bool(os.environ.get(CANNED_API_KEY_ENV, ""))


def sync_canned_provider(state: ConfigState) -> None:
    """Maintain the synthetic canned-response provider.

    The provider's model list is derived from the configured canned
    responses (sidecar state), so routes — classifiers with policy targets,
    stage routers, anything that names a target — can point a decision at a
    static decline exactly like at a real model. With at least one canned
    response the provider exists; without, it is removed and the stale
    passthrough filter in the state manager cleans up its direct routes.

    Also (re-)tags the canned models' auto passthrough routes with
    permissive capability flags: the server treats an omitted ``vision`` as
    false and answers such requests with HTTP 400 *before* dispatch, which
    would defeat the point — a decline must be a graceful message even for
    image- or tool-carrying agent requests.
    """
    model_ids = state.canned_model_ids
    canned_provider: Provider | None = None
    for p in state.providers:
        if p.name == CANNED_PROVIDER_NAME:
            canned_provider = p
            break
    if not model_ids:
        if canned_provider is not None:
            state.providers = [
                p for p in state.providers if p.name != CANNED_PROVIDER_NAME
            ]
        return
    if canned_provider is None:
        canned_provider = Provider(name=CANNED_PROVIDER_NAME)
        state.providers.append(canned_provider)
    canned_provider.display_name = "Canned responses"
    canned_provider.endpoint = _canned_base_url()
    canned_provider.api_key_env = CANNED_API_KEY_ENV if canned_auth_enabled() else ""
    canned_provider.api_key = ""  # the token comes from the pod env
    canned_provider.max_retries = 0  # static replies; nothing to recover
    canned_provider.available_models = list(model_ids)
    canned_provider.selected_models = list(model_ids)

    # Repair capability flags on the auto passthroughs (direct exposure).
    id_set = set(model_ids)
    for r in state.routes:
        if is_auto_passthrough(r) and r.id in id_set:
            r.extra.setdefault("tool_calling", True)
            r.extra.setdefault("vision", True)


def find_route_cycles(state: ConfigState) -> list[list[str]]:
    """Find cycles in the route dependency graph.

    A route depends on another route when one of its targets references a
    route id (served by the self provider). Returns a list containing at
    most one cycle (as a list of route ids where each element depends on
    the next, with the first element repeated at the end to close the loop).
    Returns an empty list if there are no cycles.

    Only the first cycle is reported — fix it and re-validate to surface
    any others.
    """
    route_ids = {r.id for r in state.routes if r.id}
    deps: dict[str, set[str]] = {rid: set() for rid in route_ids}
    for r in state.routes:
        if not r.id:
            continue
        for ref in r.model_refs():
            if ref in route_ids and ref != r.id:
                deps[r.id].add(ref)

    ts = graphlib.TopologicalSorter()
    for rid, deps_set in deps.items():
        ts.add(rid, *sorted(deps_set))
    try:
        ts.prepare()
    except graphlib.CycleError as e:
        # args[1] is the cycle as a list with the first node repeated at
        # the end. graphlib reports in reverse dependency order, so we
        # reverse to match the format where each element's successor is
        # its dependency.
        cycle = e.args[1]
        return [cycle[:0:-1] + [cycle[0]]]
    return []


# ---------------------------------------------------------------------------
# Passthrough route helpers
# ---------------------------------------------------------------------------

def auto_passthrough_name(model_id: str) -> str:
    """TOML table name of the auto-generated passthrough for *model_id*.

    The model ID is lowercased with ``/``, ``.``, ``-`` replaced by ``_``
    so it's a valid bare key.
    """
    safe = model_id.replace("/", "_").replace(".", "_").replace("-", "_").lower()
    return f"passthrough_{safe}"


def _passthrough_route_for(model_id: str, canned: bool = False) -> Route:
    """Build the auto-generated passthrough route for a model id.

    Canned models get permissive capability flags (see
    :func:`sync_canned_provider`): they ride as unmodeled route keys and
    round-trip through the route extras.
    """
    route = Route(
        name=auto_passthrough_name(model_id),
        id=model_id,
        type="passthrough",
        target=model_id,
    )
    if canned:
        route.extra = {"tool_calling": True, "vision": True}
    return route


def is_auto_passthrough(route: Route) -> bool:
    """True when *route* is an auto-generated passthrough, not a custom one.

    Auto passthroughs are created by :func:`ensure_passthrough_routes` with
    a name derived from the model id and ``id == target == model id``. A
    passthrough the user created by hand keeps its own name (or has a
    different id/target pair, e.g. a synthetic route id) and counts as a
    custom route in the UI.
    """
    if route.type != "passthrough" or not route.id:
        return False
    if route.target != route.id:
        return False
    return route.name == auto_passthrough_name(route.id)


def ensure_passthrough_routes(
    routes: list[Route], model_options: list
) -> list[Route]:
    """Create passthrough routes for unique models that don't have one.

    ``model_options`` is ``ConfigState.target_options()`` (each entry carries
    a ``ref`` and an ``ambiguous`` flag) — a model served by a single provider
    gets its own auto passthrough (exposed directly by model id, as before),
    while a model offered by several providers is *not* given one, because a
    bare-id passthrough can't pick which provider to use without routing
    logic (such models only appear as ``provider|model`` route targets).

    For backward compatibility a plain list of model id strings is also
    accepted, in which case every id is passed through unchanged.

    Returns the new routes added (does not mutate *routes*). A model is
    considered "covered" if any existing route already uses it as an ``id``.
    """
    existing_ids = {r.id for r in routes if r.id}
    new_routes: list[Route] = []
    for opt in model_options:
        if isinstance(opt, str):
            model_id = opt
            canned = False
        else:
            if opt.get("ambiguous"):
                continue
            model_id = opt["model"]
            canned = bool(opt.get("canned"))
        if model_id in existing_ids:
            continue
        new_routes.append(_passthrough_route_for(model_id, canned=canned))
    return new_routes