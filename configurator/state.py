"""Stateful engine for the Switchyard web configurator.

Reuses the same underlying logic from the ``switchyard_config`` package but without the ``textual`` dependency, so it can run headless inside a small web API.

All mutations are serialized behind a lock; synchronous FastAPI ``def``
endpoints run each call in a threadpool, so a long network probe won't
block other requests.
"""

from __future__ import annotations

# Applied from the same shell fallback chain as the TUI.
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from switchyard_config import constants as C
from switchyard_config import hints as model_hints
from switchyard_config import kube
from switchyard_config.canned import (
    canned_responses_from_text,
    canned_responses_json,
    canned_to_dict as canned_to_dict_core,
    load_canned_responses,
    save_canned_responses,
)
from switchyard_config.endpoints import (
    fetch_model_contexts,
    fetch_models_from_endpoint,
    is_switchyard_running,
    probe_endpoint,
    restart_switchyard,
)
from switchyard_config.files import clear_draft, rotate_backups, write_draft
from switchyard_config.models import (
    CANNED_FINISH_REASONS,
    DECISION_FORMATS,
    FORMATS_WITH_LOCKED_EFFORTS,
    LLM_CLIENT_FORMATS,
    LOCKED_EFFORTS,
    ROUTE_EXTRA_FIELDS,
    ROUTE_TYPE_KEYS,
    ROUTE_TYPES,
    VGR_ACTIVE_APPROVAL,
    CannedResponse,
    ConfigState,
    DecisionClient,
    DecisionTarget,
    Provider,
    Route,
    canned_model_id,
    parse_ref,
    qualify_ref,
)
from switchyard_config.providers import (
    apply_provider_meta,
    apply_provider_meta_dict,
    load_provider_meta,
    provider_display_name,
    provider_meta_json,
    save_provider_meta,
)
from switchyard_config.routes import (
    canned_auth_enabled,
    drain_migration_notes,
    ensure_passthrough_routes,
    find_route_cycles,
    generate_toml,
    is_auto_passthrough,
    load_existing_routes,
    parse_routes_text,
    read_env_var_from,
    sync_canned_provider,
    sync_self_provider,
    update_env_file,
    validate_env_var_name,
    validate_float_field,
    validate_int_field,
    validate_toml_identifier,
    validate_toml_string_value,
    validate_weights,
)


from switchyard_config.validation import ValidationError

def _run_validator(func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except ValidationError as e:
        return e.message
    return None

def display_path(p: str) -> str:
    """Show container paths as host-relative (the container mounts the repo at /app)."""
    if p.startswith("/app/"):
        return "./" + p[len("/app/"):]
    return p


# ---------------------------------------------------------------------------
# Canned-response served counters (process-lifetime, in-memory)
# ---------------------------------------------------------------------------
# The canned endpoint (configurator/canned.py) records every decline it
# serves here; the configurator UI surfaces the counts and /canned/metrics
# exports them as Prometheus counters. The proxy also counts the calls per
# model (switchyard_requests_total), so this is the live UI view.

_canned_served: dict[str, int] = {}
_canned_served_lock = threading.Lock()


def record_canned_served(model_id: str) -> None:
    with _canned_served_lock:
        _canned_served[model_id] = _canned_served.get(model_id, 0) + 1


def canned_served_counts() -> dict[str, int]:
    with _canned_served_lock:
        return dict(_canned_served)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------

def route_type_label(route_type: str) -> str:
    """Human-readable label for a route type key."""
    for key, (label, _, _) in zip(ROUTE_TYPE_KEYS, ROUTE_TYPES):
        if key == route_type:
            return label
    return route_type


def route_targets_summary(r: Route) -> str:
    """Compact one-line summary of a route's model targets."""
    if r.type == "passthrough":
        return r.target or "(none)"
    if r.type == "random":
        weights = f"  w={r.weights}" if r.weights.strip() else ""
        return ", ".join(r.targets) + weights if r.targets else "(none)"
    if r.type == "llm_classifier_capability":
        return f"cls={r.classifier_target}, weak={r.weak_target}, strong={r.strong_target}"
    if r.type == "llm_classifier_escalation":
        return (
            f"judge={r.classifier_target}, weak={r.weak_target}, "
            f"strong={r.strong_target}, conf={r.confirmations}"
        )
    if r.type == "llm_classifier_custom":
        n = len(r.targets)
        return f"cls={r.classifier_target}, {n} target(s), default={r.default_target}"
    if r.type == "stage_router":
        return f"cap={r.capable_target}, eff={r.efficient_target}"
    if r.type == "advisor":
        return f"exec={r.executor_target}, adv={r.advisor_target}"
    if r.type == "composite":
        return (
            f"judge={r.stage_classifier_target}, cap={r.capable_target}, "
            f"eff={r.efficient_target}"
        )
    if r.type == "vgr":
        judge = r.vgr_judge_target or r.efficient_target
        return f"eff={r.efficient_target}, cap={r.capable_target}, judge={judge}, mode={r.vgr_mode}"
    return "(unknown)"


def provider_to_dict(p: Provider) -> dict:
    return {
        "name": p.name,
        "display_name": p.display_name,
        "endpoint": p.endpoint,
        "api_key_env": p.api_key_env,
        "api_key": p.api_key,
        "max_retries": p.max_retries,
        "format": p.format or "openai_chat",
        "forward_auth": bool(p.forward_auth),
        "available_models": list(p.available_models),
        "selected_models": list(p.selected_models),
        "model_context": dict(p.model_context),
        "is_self": p.name == C.SELF_PROVIDER_NAME,
        "is_canned": p.name == C.CANNED_PROVIDER_NAME,
        "display_label": provider_display_name(p),
    }


def route_to_dict(r: Route) -> dict:
    return {
        "name": r.name,
        "id": r.id,
        "type": r.type,
        "raw_type": r.raw_type,
        "raw_mode": r.raw_mode,
        "context_window": r.context_window,
        "target": r.target,
        "targets": list(r.targets),
        "weights": r.weights,
        "seed": r.seed,
        "classifier_target": r.classifier_target,
        "weak_target": r.weak_target,
        "strong_target": r.strong_target,
        "base_threshold": r.base_threshold,
        "threshold_step": r.threshold_step,
        "classify_trigger": r.classify_trigger,
        "message_hash_fallback": r.message_hash_fallback,
        "prompt": r.prompt,
        "response_format_type": r.response_format_type,
        "max_output_tokens": r.max_output_tokens,
        "recent_turn_window": r.recent_turn_window,
        "confirmations": r.confirmations,
        "window_message_chars": r.window_message_chars,
        "default_target": r.default_target,
        "response_schema": r.response_schema,
        "policy_type": r.policy_type,
        "policy_selector": r.policy_selector,
        "capable_target": r.capable_target,
        "efficient_target": r.efficient_target,
        "picker": r.picker,
        "confidence_threshold": r.confidence_threshold,
        "capable_first_threshold": r.capable_first_threshold,
        "hold_turns": r.hold_turns,
        "capable_sticky": r.capable_sticky,
        "efficient_sticky": r.efficient_sticky,
        "pool_targets": list(r.pool_targets),
        "pool_positions": r.pool_positions,
        "cache_aware": r.cache_aware,
        "max_cache_penalty": r.max_cache_penalty,
        "unmatched_steps": r.unmatched_steps,
        "vgr_judge_target": r.vgr_judge_target,
        "vgr_capable_judge_target": r.vgr_capable_judge_target,
        "vgr_mode": r.vgr_mode,
        "vgr_active_approval": r.vgr_active_approval,
        "vgr_deadline_seconds": r.vgr_deadline_seconds,
        "vgr_bounded_efficient": r.vgr_bounded_efficient,
        "vgr_task_typing": r.vgr_task_typing,
        "vgr_breaker_threshold": r.vgr_breaker_threshold,
        "vgr_breaker_cooldown_seconds": r.vgr_breaker_cooldown_seconds,
        "vgr_confirmed_recovery_min_clean_tail": r.vgr_confirmed_recovery_min_clean_tail,
        "vgr_agentic_handoff": r.vgr_agentic_handoff,
        "vgr_compact_handoff": r.vgr_compact_handoff,
        "vgr_efficient_turn_budget_seconds": r.vgr_efficient_turn_budget_seconds,
        "vgr_latch_escalation": r.vgr_latch_escalation,
        "vgr_efficient_supports_attachments": r.vgr_efficient_supports_attachments,
        "vgr_verifier_reasoning_tokens": r.vgr_verifier_reasoning_tokens,
        "vgr_turn_judge_single_message": r.vgr_turn_judge_single_message,
        "decision_cutoff": r.decision_cutoff,
        "decision_apply_cutoff_to": r.decision_apply_cutoff_to,
        "decision_instructions": r.decision_instructions,
        "capable_system_prompt": r.capable_system_prompt,
        "efficient_system_prompt": r.efficient_system_prompt,
        "handoff_escalation_note": r.handoff_escalation_note,
        "handoff_deescalation_note": r.handoff_deescalation_note,
        "handoff_only_on_wrong_signal_escalation": r.handoff_only_on_wrong_signal_escalation,
        "stage_classifier_enabled": r.stage_classifier_enabled,
        "stage_classifier_target": r.stage_classifier_target,
        "stage_classifier_base_threshold": r.stage_classifier_base_threshold,
        "stage_classifier_threshold_step": r.stage_classifier_threshold_step,
        "stage_classifier_recent_turn_window": r.stage_classifier_recent_turn_window,
        "stage_classifier_prompt": r.stage_classifier_prompt,
        "stage_classifier_response_format_type": r.stage_classifier_response_format_type,
        "executor_target": r.executor_target,
        "advisor_target": r.advisor_target,
        "max_reviews": r.max_reviews,
        "gate_stall_turns": r.gate_stall_turns,
        "gate_trigger": r.gate_trigger,
        "gate_trigger_pattern": r.gate_trigger_pattern,
        "gate_min_tool_results": r.gate_min_tool_results,
        "advisor_max_tokens": r.advisor_max_tokens,
        "advisor_temperature": r.advisor_temperature,
        "transcript_max_chars": r.transcript_max_chars,
        "fail_open": r.fail_open,
        "reviewer_system_prompt": r.reviewer_system_prompt,
        "redo_feedback_prefix": r.redo_feedback_prefix,
        "type_label": route_type_label(r.type),
        "targets_summary": route_targets_summary(r),
        "is_passthrough": r.type == "passthrough",
    }


def _str(value: object, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _str_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _int(value: object, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _bool(value: object, default: bool = False) -> bool:
    # UI payloads carry real JSON booleans; anything else keeps the default.
    return value if isinstance(value, bool) else default


def provider_from_dict(d: dict) -> Provider:
    return Provider(
        name=_str(d.get("name")),
        display_name=_str(d.get("display_name")),
        endpoint=_str(d.get("endpoint")),
        api_key_env=_str(d.get("api_key_env")),
        api_key=_str(d.get("api_key")),
        max_retries=_int(d.get("max_retries"), 2),
        format=_str(d.get("format")) or "openai_chat",
        forward_auth=_bool(d.get("forward_auth")),
        available_models=_str_list(d.get("available_models")),
        selected_models=_str_list(d.get("selected_models")),
    )


def decision_client_to_dict(dc: DecisionClient) -> dict:
    return {
        "name": dc.name,
        "format": dc.format,
        "endpoint": dc.endpoint,
        "api_key_env": dc.api_key_env,
        "api_key": dc.api_key,
        "timeout_ms": dc.timeout_ms,
    }


def decision_client_from_dict(d: dict) -> DecisionClient:
    return DecisionClient(
        name=_str(d.get("name")),
        format=_str(d.get("format"), "system_one"),
        endpoint=_str(d.get("endpoint")),
        api_key_env=_str(d.get("api_key_env")),
        api_key=_str(d.get("api_key")),
        timeout_ms=_str(d.get("timeout_ms")),
    )


def decision_target_to_dict(dt: DecisionTarget) -> dict:
    return {
        "name": dt.name,
        "id": dt.id,
        "decision_client": dt.decision_client,
    }


def decision_target_from_dict(d: dict) -> DecisionTarget:
    return DecisionTarget(
        name=_str(d.get("name")),
        id=_str(d.get("id")),
        decision_client=_str(d.get("decision_client")),
    )


def canned_from_dict(d: dict) -> CannedResponse:
    name = _str(d.get("name")).strip()
    mid = _str(d.get("model_id")).strip() or canned_model_id(name)
    return CannedResponse(
        name=name,
        model_id=mid,
        message=str(d.get("message", "")),
        # Not sanitized here: validate_canned reports an unknown finish
        # reason to the user (only the sidecar parser sanitizes silently).
        finish_reason=_str(d.get("finish_reason")) or "stop",
    )


def canned_to_dict(c: CannedResponse, served: int) -> dict:
    d = canned_to_dict_core(c)
    d["served"] = served
    return d


def route_from_dict(d: dict) -> Route:
    rtype = d.get("type") or "passthrough"
    # Unknown type keys (e.g. "vgr" loaded from routes.toml) are kept as
    # submitted: the edit path re-attaches their raw_type/raw_mode and
    # extras, so the route stays an opaque pass-through. The form's type
    # select only offers modeled types, so new routes are always known.
    return Route(
        name=_str(d.get("name")),
        id=_str(d.get("id")),
        type=rtype,
        raw_type=_str(d.get("raw_type")),
        raw_mode=_str(d.get("raw_mode")),
        context_window=_str(d.get("context_window")),
        target=_str(d.get("target")),
        targets=_str_list(d.get("targets")),
        weights=_str(d.get("weights")),
        seed=_str(d.get("seed"), "42"),
        classifier_target=_str(d.get("classifier_target")),
        weak_target=_str(d.get("weak_target")),
        strong_target=_str(d.get("strong_target")),
        base_threshold=_str(d.get("base_threshold"), "0.5"),
        threshold_step=_str(d.get("threshold_step"), "0.0"),
        classify_trigger=_str(d.get("classify_trigger"), "every_request"),
        message_hash_fallback=_str(d.get("message_hash_fallback"), "false"),
        prompt=_str(d.get("prompt")),
        response_format_type=_str(d.get("response_format_type"), "json_schema"),
        max_output_tokens=_str(d.get("max_output_tokens"), "4096"),
        recent_turn_window=_str(d.get("recent_turn_window")),
        confirmations=_str(d.get("confirmations"), "2"),
        window_message_chars=_str(d.get("window_message_chars"), "500"),
        default_target=_str(d.get("default_target")),
        response_schema=_str(d.get("response_schema")),
        policy_type=_str(d.get("policy_type"), "target_selector"),
        policy_selector=_str(d.get("policy_selector")),
        capable_target=_str(d.get("capable_target")),
        efficient_target=_str(d.get("efficient_target")),
        picker=_str(d.get("picker"), "efficient_first"),
        confidence_threshold=_str(d.get("confidence_threshold"), "0.5"),
        capable_first_threshold=_str(d.get("capable_first_threshold")),
        hold_turns=_str(d.get("hold_turns")),
        capable_sticky=_str(d.get("capable_sticky"), "false"),
        efficient_sticky=_str(d.get("efficient_sticky"), "false"),
        pool_targets=_str_list(d.get("pool_targets")),
        pool_positions=_str(d.get("pool_positions")),
        cache_aware=_str(d.get("cache_aware"), "false"),
        max_cache_penalty=_str(d.get("max_cache_penalty")),
        unmatched_steps=_str(d.get("unmatched_steps")),
        vgr_judge_target=_str(d.get("vgr_judge_target")),
        vgr_capable_judge_target=_str(d.get("vgr_capable_judge_target")),
        vgr_mode=_str(d.get("vgr_mode"), "off"),
        vgr_active_approval=_str(d.get("vgr_active_approval")),
        vgr_deadline_seconds=_str(d.get("vgr_deadline_seconds")),
        vgr_bounded_efficient=_str(d.get("vgr_bounded_efficient"), "true"),
        vgr_task_typing=_str(d.get("vgr_task_typing"), "true"),
        vgr_breaker_threshold=_str(d.get("vgr_breaker_threshold")),
        vgr_breaker_cooldown_seconds=_str(d.get("vgr_breaker_cooldown_seconds")),
        vgr_confirmed_recovery_min_clean_tail=_str(
            d.get("vgr_confirmed_recovery_min_clean_tail")),
        vgr_agentic_handoff=_str(d.get("vgr_agentic_handoff"), "false"),
        vgr_compact_handoff=_str(d.get("vgr_compact_handoff"), "false"),
        vgr_efficient_turn_budget_seconds=_str(
            d.get("vgr_efficient_turn_budget_seconds")),
        vgr_latch_escalation=_str(d.get("vgr_latch_escalation"), "false"),
        vgr_efficient_supports_attachments=_str(
            d.get("vgr_efficient_supports_attachments"), "false"),
        vgr_verifier_reasoning_tokens=_str(d.get("vgr_verifier_reasoning_tokens")),
        vgr_turn_judge_single_message=_str(
            d.get("vgr_turn_judge_single_message"), "false"),
        decision_cutoff=_str(d.get("decision_cutoff")),
        decision_apply_cutoff_to=_str(d.get("decision_apply_cutoff_to")),
        decision_instructions=_str(d.get("decision_instructions")),
        capable_system_prompt=_str(d.get("capable_system_prompt")),
        efficient_system_prompt=_str(d.get("efficient_system_prompt")),
        handoff_escalation_note=_str(d.get("handoff_escalation_note")),
        handoff_deescalation_note=_str(d.get("handoff_deescalation_note")),
        handoff_only_on_wrong_signal_escalation=_str(
            d.get("handoff_only_on_wrong_signal_escalation"), "true"
        ),
        stage_classifier_enabled=_str(d.get("stage_classifier_enabled"), "false"),
        stage_classifier_target=_str(d.get("stage_classifier_target")),
        stage_classifier_base_threshold=_str(
            d.get("stage_classifier_base_threshold"), "0.5"
        ),
        stage_classifier_threshold_step=_str(
            d.get("stage_classifier_threshold_step"), "0.1"
        ),
        stage_classifier_recent_turn_window=_str(
            d.get("stage_classifier_recent_turn_window"), "3"
        ),
        stage_classifier_prompt=_str(d.get("stage_classifier_prompt")),
        stage_classifier_response_format_type=_str(
            d.get("stage_classifier_response_format_type"), "json_schema"
        ),
        executor_target=_str(d.get("executor_target")),
        advisor_target=_str(d.get("advisor_target")),
        max_reviews=_str(d.get("max_reviews"), "3"),
        gate_stall_turns=_str(d.get("gate_stall_turns"), "30"),
        gate_trigger=_str(d.get("gate_trigger"), "no_tool_call"),
        gate_trigger_pattern=_str(d.get("gate_trigger_pattern")),
        gate_min_tool_results=_str(d.get("gate_min_tool_results"), "0"),
        advisor_max_tokens=_str(d.get("advisor_max_tokens"), "2048"),
        advisor_temperature=_str(d.get("advisor_temperature")),
        transcript_max_chars=_str(d.get("transcript_max_chars"), "200000"),
        fail_open=_str(d.get("fail_open"), "true"),
        reviewer_system_prompt=_str(d.get("reviewer_system_prompt")),
        redo_feedback_prefix=_str(d.get("redo_feedback_prefix")),
    )


# ---------------------------------------------------------------------------
# Validation (mirrors the TUI's _validate_provider / _validate_route)
# ---------------------------------------------------------------------------

def _validate_stage_pool(r: Route) -> str | None:
    """Check the optional v0.5 target pool (stage_router / composite)."""
    if not r.pool_targets:
        if r.pool_positions.strip():
            return "Pool positions set without any pool targets"
        return None
    if len(r.pool_targets) == 1:
        return "A target pool needs two or more targets (or leave it empty)"
    positions = [p.strip() for p in r.pool_positions.split(",") if p.strip()]
    if positions and len(positions) != len(r.pool_targets):
        return (
            f"Pool positions has {len(positions)} value(s) for "
            f"{len(r.pool_targets)} pool target(s)"
        )
    for p in positions:
        try:
            float(p)
        except ValueError:
            return f"Pool position {p!r} is not a number"
    return None


def validate_provider(p: Provider, state: ConfigState, editing_idx: int = -1) -> str | None:
    if not p.name:
        return "Provider local name is required"
    if err := _run_validator(validate_toml_identifier, p.name, "Provider local name"):
        return err
    if not p.endpoint:
        return "Provider endpoint is required"
    if err := _run_validator(validate_toml_string_value, p.endpoint, "Provider endpoint"):
        return err
    if err := _run_validator(validate_env_var_name, p.api_key_env, "Provider env var"):
        return err
    if p.forward_auth and p.api_key_env:
        return (
            "forward_auth sends the caller's own credentials upstream, so the "
            "server rejects pairing it with an API key - clear the API key or "
            "untick forward_auth"
        )
    if p.format not in LLM_CLIENT_FORMATS:
        return (
            f"Provider protocol must be one of {', '.join(LLM_CLIENT_FORMATS)} "
            f"(got '{p.format}')"
        )
    if p.max_retries < 0:
        return f"Max retries must be >= 0 (got {p.max_retries})"
    for m in p.selected_models:
        if "|" in m:
            return f"Model '{m}' may not contain '|' (reserved as the provider separator)"
        if err := _run_validator(validate_toml_string_value, m, f"Model '{m}'"):
            return err
    for i, other in enumerate(state.providers):
        if i == editing_idx:
            continue
        if other.name == p.name:
            return f"Provider name '{p.name}' is already in use"
    return None


def validate_decision_client(
    dc: DecisionClient, state: ConfigState, editing_idx: int = -1
) -> str | None:
    if not dc.name:
        return "Decision client name is required"
    if err := _run_validator(validate_toml_identifier, dc.name, "Decision client name"):
        return err
    if dc.format not in DECISION_FORMATS:
        return (
            f"Decision format must be one of {', '.join(DECISION_FORMATS)} "
            f"(got '{dc.format}')"
        )
    if not dc.endpoint:
        return "Decision client endpoint is required"
    if err := _run_validator(validate_toml_string_value, dc.endpoint, "Decision client endpoint"):
        return err
    if not dc.api_key_env:
        # The server requires api_key_env on every decision client, and the
        # known protocols (System One, OpenAI Decisions) always authenticate.
        return "Decision client env var is required (e.g. OPENROUTER_API_KEY)"
    if err := _run_validator(validate_env_var_name, dc.api_key_env, "Decision client env var"):
        return err
    if dc.timeout_ms.strip():
        if err := _run_validator(
            validate_int_field, dc.timeout_ms, "Decision client timeout", minimum=1
        ):
            return err
    for i, other in enumerate(state.decision_clients):
        if i == editing_idx:
            continue
        if other.name == dc.name:
            return f"Decision client name '{dc.name}' is already in use"
    return None


def validate_decision_target(
    dt: DecisionTarget, state: ConfigState, editing_idx: int = -1
) -> str | None:
    if not dt.name:
        return "Decision target name is required"
    if err := _run_validator(validate_toml_identifier, dt.name, "Decision target name"):
        return err
    if not dt.id:
        return "Decision target id is required (e.g. typesafe/jev-1.13)"
    if err := _run_validator(validate_toml_string_value, dt.id, "Decision target id"):
        return err
    if not dt.decision_client:
        return "Decision target requires a decision client"
    if dt.decision_client not in {c.name for c in state.decision_clients}:
        return f"Decision target references unknown decision client '{dt.decision_client}'"
    for i, other in enumerate(state.decision_targets):
        if i == editing_idx:
            continue
        if other.name == dt.name:
            return f"Decision target name '{dt.name}' is already in use"
    return None


# Reply length cap: the message is a static decline shown as an assistant
# turn, so anything longer than a few paragraphs is a paste mistake.
_MAX_CANNED_MESSAGE = 4000


def validate_canned(
    c: CannedResponse, state: ConfigState, editing_idx: int = -1
) -> str | None:
    """Validate one canned response; the provider/model machinery does the
    rest (model ids are plain strings, uniqueness among real models too)."""
    if not c.name:
        return "Canned response name is required"
    if err := _run_validator(validate_toml_identifier, c.name, "Canned response name"):
        return err
    if not c.model_id:
        return "Model ID is required (e.g. switchyard/decline-pii)"
    if "|" in c.model_id:
        return "Model ID may not contain '|' (reserved as the provider separator)"
    if err := _run_validator(validate_toml_string_value, c.model_id, "Model ID"):
        return err
    if not c.message.strip():
        return "The decline message is required - it is the reply clients receive"
    if len(c.message) > _MAX_CANNED_MESSAGE:
        return f"Decline message is too long ({len(c.message)} > {_MAX_CANNED_MESSAGE} chars)"
    # Messages arrive from forms/JSON, so control chars (other than plain
    # line breaks) are paste artifacts; TOML strings would carry them oddly.
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", c.message):
        return "Decline message may not contain control characters"
    if c.finish_reason not in CANNED_FINISH_REASONS:
        return f"Finish reason must be one of {', '.join(CANNED_FINISH_REASONS)}"
    names = {x.name for i, x in enumerate(state.canned) if i != editing_idx}
    if c.name in names:
        return f"Canned response name '{c.name}' is already in use"
    # The canned models are served like provider models: a model id another
    # provider serves would make route references ambiguous (and suppress
    # the auto passthrough that exposes the decline directly).
    if c.model_id in {x.model_id for i, x in enumerate(state.canned) if i != editing_idx}:
        return f"Canned model ID '{c.model_id}' is already in use"
    for p in state.providers:
        if p.name == C.CANNED_PROVIDER_NAME:
            continue
        if c.model_id in p.selected_models:
            return (
                f"Model ID '{c.model_id}' is already served by provider "
                f"'{p.name}' - pick a distinct ID for the canned response"
            )
    return None


def _truthy(value: str) -> bool:
    """Read a form-string bool; empty/false/0 -> False."""
    if not value:
        return False
    return value.strip().lower() in ("true", "1", "yes", "on")


def _validate_enum(value: str, label: str, allowed: tuple[str, ...]) -> str | None:
    """Validate *value* is one of *allowed* (empty is OK = use default)."""
    v = value.strip()
    if not v:
        return None
    if v not in allowed:
        return f"{label} must be one of {', '.join(allowed)} (got '{v}')"
    return None


def _validate_stage_classifier_block(r: Route) -> str | None:
    """Validate the optional [routes.X.classifier] fallback block."""
    if not _truthy(r.stage_classifier_enabled):
        return None
    if not r.stage_classifier_target:
        return "Stage router classifier block requires a target (judge model)"
    if err := _run_validator(validate_float_field, 
        r.stage_classifier_base_threshold, "Classifier base threshold",
        minimum=0.0, maximum=1.0,
    ):
        return err
    if err := _run_validator(validate_float_field, 
        r.stage_classifier_threshold_step, "Classifier threshold step",
        minimum=0.0,
    ):
        return err
    if err := _run_validator(validate_int_field, 
        r.stage_classifier_recent_turn_window, "Classifier recent turn window",
        minimum=1,
    ):
        return err
    if err := _validate_enum(
        r.stage_classifier_response_format_type, "Classifier response format type",
        ("json_schema", "json_object"),
    ):
        return err
    return None


def resolve_model_ref(state: ConfigState, ref: str) -> tuple[str, str]:
    """Resolve a route reference to its ``(provider_name, model_id)`` pair.

    Qualified refs (``provider|model``) resolve directly; bare model ids
    resolve to the first provider that serves them — the same rule the TOML
    generator uses (``model_to_provider``, first wins).
    """
    parsed = parse_ref(ref)
    if parsed:
        return parsed[0], parsed[1]
    provider = state.model_to_provider().get(ref)
    if not provider and state.providers:
        provider = state.providers[0].name
    return (provider or "", ref)


def duplicate_target_refs(state: ConfigState) -> list[dict]:
    """(Provider, model) pairs referenced by more than one distinct ref form.

    The switchyard server keeps only one target per (llm_client, model id)
    pair and drops the rest (WARN at startup); a dropped copy's extra_body is
    silently lost. Two refs collide when they resolve to the same pair but
    are spelled differently — e.g. a stale bare ``models/x`` next to the
    qualified ``prov|models/x``.
    """
    groups: dict[tuple[str, str], list[str]] = {}
    for r in state.routes:
        if not r.name or not r.id:
            continue
        for ref in r.model_refs():
            if not ref:
                continue
            key = resolve_model_ref(state, ref)
            refs = groups.setdefault(key, [])
            if ref not in refs:
                refs.append(ref)
    return [
        {"provider": p, "model": m, "refs": refs}
        for (p, m), refs in groups.items()
        if len(refs) > 1
    ]


def duplicate_target_error(state: ConfigState) -> str | None:
    """Save-blocker message when refs collide on one (provider, model)."""
    dups = duplicate_target_refs(state)
    if not dups:
        return None
    parts = [
        f"provider '{d['provider']}' model '{d['model']}' referenced as "
        + " and ".join(f"'{r}'" for r in d["refs"])
        for d in dups
    ]
    return (
        "The switchyard server keeps only one target per (provider, model) "
        "pair and drops the rest - the dropped copy's extra_body is silently "
        "lost. Consolidate these references to one form: " + "; ".join(parts) + "."
    )


def route_target_collision(
    r: Route, state: ConfigState, editing_idx: int = -1
) -> str | None:
    """Error when a (provider, model) pair is referenced under two different
    spellings — inside *r* itself or against another route.

    That is exactly the shape that emits duplicate target tables in
    routes.toml; the server then keeps one target per pair and drops the
    rest, silently losing the dropped copy's extra_body.
    """
    refs = [ref for ref in r.model_refs() if ref]
    seen: dict[tuple[str, str], str] = {}
    for ref in refs:
        key = resolve_model_ref(state, ref)
        if key in seen:
            return (
                f"Route '{r.id or r.name}' targets the same (provider, model) twice: "
                f"'{seen[key]}' and '{ref}'. The switchyard server keeps only one "
                f"target per (provider, model) pair and drops the rest - use a single "
                f"reference spelling."
            )
        seen[key] = ref
    for ref in refs:
        key = resolve_model_ref(state, ref)
        for i, other in enumerate(state.routes):
            if i == editing_idx or other is r:
                continue
            for oref in other.model_refs():
                if not oref or oref == ref:
                    continue
                if resolve_model_ref(state, oref) == key:
                    return (
                        f"Route '{r.id or r.name}' targets '{ref}' on provider "
                        f"'{key[0]}', which route '{other.id or other.name}' already "
                        f"targets as '{oref}'. The switchyard server keeps only one "
                        f"target per (provider, model) pair and drops the rest - "
                        f"consolidate the two references to one form."
                    )
    return None


def normalize_route_refs(state: ConfigState) -> dict:
    """Rewrite the refs of colliding (provider, model) pairs to one spelling.

    Only pairs referenced under more than one spelling are touched — other
    refs are left exactly as the user wrote them. After this, each colliding
    pair has one canonical spelling, so the generated routes.toml carries
    one target table per pair (the server drops duplicates). Route target
    lists that collapse onto one entry are deduped, with matching weights
    trimmed.

    Returns ``{"changed": bool, "rewrites": int, "deduped": int}``.
    """
    rewrites = 0
    deduped = 0
    dup_pairs = {(d["provider"], d["model"]) for d in duplicate_target_refs(state)}

    def canon(ref: str) -> str:
        if not ref:
            return ref
        provider, model = resolve_model_ref(state, ref)
        if (provider, model) not in dup_pairs:
            return ref  # not part of a collision: leave the spelling alone
        return state.canonical_ref(provider, model)

    for r in state.routes:
        if not r.name or not r.id:
            continue
        for field in (
            "target",
            "classifier_target",
            "weak_target",
            "strong_target",
            "default_target",
            "capable_target",
            "efficient_target",
            "executor_target",
            "advisor_target",
            "stage_classifier_target",
        ):
            current = getattr(r, field)
            if not isinstance(current, str) or not current:
                continue
            new = canon(current)
            if new != current:
                setattr(r, field, new)
                rewrites += 1
        if r.targets:
            weights = [w for w in (r.weights or "").split(",") if w.strip()]
            seen: set[str] = set()
            kept: list[str] = []
            kept_weights: list[str] = []
            for i, ref in enumerate(r.targets):
                new = canon(ref)
                if new in seen:
                    deduped += 1
                    continue
                seen.add(new)
                if new != ref:
                    rewrites += 1
                kept.append(new)
                if i < len(weights):
                    kept_weights.append(weights[i])
            if kept != r.targets:
                r.targets = kept
                if kept_weights and len(kept_weights) == len(kept):
                    r.weights = ", ".join(kept_weights)
    changed = rewrites > 0 or deduped > 0
    return {"changed": changed, "rewrites": rewrites, "deduped": deduped}


def validate_route(r: Route, state: ConfigState, editing_idx: int = -1) -> str | None:
    if not r.name:
        return "Route local name is required"
    if err := _run_validator(validate_toml_identifier, r.name, "Route local name"):
        return err
    if not r.id:
        return "Route ID is required"
    if err := _run_validator(validate_toml_string_value, r.id, "Route ID"):
        return err
    # context_window is common to all route types (advertised via /v1/models).
    if err := _run_validator(validate_int_field, r.context_window, "Context window", minimum=1):
        return err
    # Decision judge knobs (v0.4.0): the server enforces 0..1 on the cutoff.
    if err := _run_validator(
        validate_float_field, r.decision_cutoff, "Decision cutoff",
        minimum=0.0, maximum=1.0,
    ):
        return err
    # Stage tuning: thresholds are probabilities; hold_turns (v0.5 unified)
    # accepts 0 (no hold) and up — pins are sticky flags, not negative holds.
    if err := _run_validator(
        validate_float_field, r.capable_first_threshold, "Capable-first threshold",
        minimum=0.0, maximum=1.0,
    ):
        return err
    if err := _run_validator(validate_int_field, r.hold_turns, "Hold turns", minimum=0):
        return err
    if err := _validate_stage_pool(r):
        return err
    if r.type == "stage_router":
        # Cache-aware switching (v0.5): the penalty is a cost ratio; the
        # server requires a finite value 1.0 or greater.
        if err := _run_validator(
            validate_float_field, r.max_cache_penalty, "Max cache penalty",
            minimum=1.0,
        ):
            return err
    # Capability mode: 0/1/2 steps for an unmatched verdict.
    if err := _run_validator(
        validate_int_field, r.unmatched_steps, "Unmatched steps",
        minimum=0, maximum=2,
    ):
        return err
    # VGR (verification-gated routing): the server refuses mode = active
    # without the exact approval token, compact_handoff without agentic
    # handoff, and identical serving tiers; deadlines must be positive.
    if r.type == "vgr":
        if not r.efficient_target or not r.capable_target:
            return "VGR routes require an efficient and a capable tier"
        if err := _validate_enum(
            r.vgr_mode, "VGR mode", ("off", "evaluate", "shadow", "active")
        ):
            return err
        if r.vgr_mode == "active" and r.vgr_active_approval != VGR_ACTIVE_APPROVAL:
            return (
                "mode = active requires active_approval = "
                f'"{VGR_ACTIVE_APPROVAL}" (server-enforced)'
            )
        if _truthy(r.vgr_compact_handoff) and not _truthy(r.vgr_agentic_handoff):
            return "compact_handoff requires agentic_handoff = true"
        for val, label in (
            (r.vgr_deadline_seconds, "VGR deadline seconds"),
            (r.vgr_breaker_cooldown_seconds, "VGR breaker cooldown seconds"),
            (r.vgr_efficient_turn_budget_seconds, "VGR turn budget seconds"),
        ):
            if err := _run_validator(validate_float_field, val, label, minimum=0.0):
                return err
            if val.strip() and float(val) <= 0:
                return f"{label} must be greater than 0"
        if err := _run_validator(
            validate_int_field, r.vgr_breaker_threshold,
            "VGR breaker threshold", minimum=1,
        ):
            return err
        if err := _run_validator(
            validate_int_field, r.vgr_confirmed_recovery_min_clean_tail,
            "VGR confirmed recovery clean tail", minimum=0,
        ):
            return err
        if err := _run_validator(
            validate_int_field, r.vgr_verifier_reasoning_tokens,
            "VGR verifier reasoning tokens", minimum=0,
        ):
            return err
        if r.efficient_target and r.capable_target and (
            resolve_model_ref(state, r.efficient_target)
            == resolve_model_ref(state, r.capable_target)
        ):
            return (
                "VGR capable and efficient tiers must be different models "
                "(the server rejects identical tier targets for vgr)"
            )
    if not state.selected_models:
        return "No models available - configure providers and select models first"
    if r.id and r.id in r.model_refs():
        return f"Route {r.id} cannot reference itself as a target"
    for m in r.model_refs():
        if "|" in m and parse_ref(m) is None:
            return f"Route target '{m}' may not contain '|' (reserved as the provider separator)"
        if err := _run_validator(validate_toml_string_value, m, f"Route target '{m}'"):
            return err
    # Any route type can create the collision: a target pair spelled two ways
    # emits duplicate target tables that the server drops (extra_body lost).
    err = route_target_collision(r, state, editing_idx)
    if err:
        return err
    if r.type == "passthrough" and not r.target:
        return "Passthrough route requires a target"
    if r.type == "random" and len(r.targets) < 2:
        return "Random route requires at least 2 targets"
    if r.type == "random":
        if err := _run_validator(validate_weights, r.weights, "Weights", len(r.targets)):
            return err

    # ---- llm_classifier (capability, escalation, custom share validators) ----
    if r.type in (
        "llm_classifier_capability",
        "llm_classifier_escalation",
        "llm_classifier_custom",
    ):
        if not r.classifier_target:
            return "Classifier route requires a classifier/judge target"
        if err := _validate_enum(
            r.classify_trigger, "Classify trigger",
            ("every_request", "user_turn", "new_session"),
        ):
            return err
        if err := _validate_enum(
            r.response_format_type, "Response format type",
            ("json_schema", "json_object"),
        ):
            return err
        if err := _run_validator(validate_int_field, 
            r.max_output_tokens, "Max output tokens", minimum=1
        ):
            return err
        if _truthy(r.message_hash_fallback) and r.classify_trigger != "new_session":
            return "message_hash_fallback requires classify_trigger = new_session"

    if r.type == "llm_classifier_capability" and (
        not r.weak_target or not r.strong_target
    ):
        return "Capability classifier requires weak and strong targets"
    if r.type == "llm_classifier_capability":
        if err := _run_validator(validate_float_field, 
            r.base_threshold, "Threshold", minimum=0.0, maximum=1.0
        ):
            return err
        if err := _run_validator(validate_float_field, 
            r.threshold_step, "Threshold step", minimum=0.0
        ):
            return err
        if err := _run_validator(validate_int_field, 
            r.recent_turn_window, "Recent turn window", minimum=0
        ):
            return err

    if r.type == "llm_classifier_escalation" and (
        not r.weak_target or not r.strong_target
    ):
        return "Escalation classifier requires weak and strong targets"
    if r.type == "llm_classifier_escalation":
        if err := _run_validator(validate_int_field, r.confirmations, "Confirmations", minimum=1):
            return err
        if err := _run_validator(validate_int_field, 
            r.recent_turn_window, "Turn window", minimum=1
        ):
            return err
        if err := _run_validator(validate_int_field, 
            r.window_message_chars, "Window message chars", minimum=50
        ):
            return err

    if r.type == "llm_classifier_custom":
        if err := _run_validator(validate_int_field,
            r.recent_turn_window, "Recent turn window", minimum=0
        ):
            return err
        if len(r.targets) < 2:
            return "Custom classifier requires at least 2 routing targets"
        if not r.response_schema.strip():
            return "Custom classifier requires a response_schema (JSON Schema)"
        if not r.policy_selector.strip():
            return "Custom classifier requires a policy selector (e.g. /decision/target)"
        if not r.default_target:
            return "Custom classifier requires a default_target"
        # Emitted form uses one model GROUP per target, named by the model
        # id (the policy selector's vocabulary). "judge"/"any" are TOML
        # keys of that table, and duplicate ids would collide as names.
        group_names: list[str] = []
        for m in r.targets:
            mid = parse_ref(m)[1] if parse_ref(m) else m
            if mid in ("judge", "any"):
                return (
                    f"Model ID '{mid}' cannot anchor a custom classifier "
                    "group: 'judge' and 'any' are reserved"
                )
            if mid in group_names:
                return (
                    f"Custom classifier targets must have distinct model "
                    f"IDs ('{mid}' is served by more than one target)"
                )
            group_names.append(mid)
        default_mid = (
            parse_ref(r.default_target)[1] if parse_ref(r.default_target)
            else r.default_target
        )
        if default_mid not in group_names:
            return (
                f"Default target '{r.default_target}' must be one of the "
                "routing targets (it selects the group to fall back to)"
            )

    # ---- stage_router ----
    if r.type == "stage_router" and (
        not r.capable_target or not r.efficient_target
    ):
        return "Stage router requires capable and efficient targets"
    if r.type == "stage_router":
        if err := _validate_enum(
            r.picker, "Picker", ("efficient_first", "capable_first")
        ):
            return err
        if err := _run_validator(validate_float_field, 
            r.confidence_threshold, "Confidence", minimum=0.0, maximum=1.0
        ):
            return err
        if err := _run_validator(validate_int_field, 
            r.recent_turn_window, "Recent turn window", minimum=1
        ):
            return err
        if err := _validate_stage_classifier_block(r):
            return err

    # ---- advisor ----
    if r.type == "advisor" and (
        not r.executor_target or not r.advisor_target
    ):
        return "Advisor gate requires executor and advisor targets"
    if r.type == "advisor":
        if err := _run_validator(validate_int_field, r.max_reviews, "Max reviews", minimum=1):
            return err
        if err := _run_validator(validate_int_field, 
            r.gate_stall_turns, "Stall turns", minimum=0
        ):
            return err
        if err := _validate_enum(
            r.gate_trigger, "Gate trigger", ("no_tool_call", "pattern")
        ):
            return err
        if r.gate_trigger == "pattern" and not r.gate_trigger_pattern.strip():
            return "Gate trigger 'pattern' requires gate_trigger_pattern"
        if err := _run_validator(validate_int_field, 
            r.gate_min_tool_results, "Gate min tool results", minimum=0
        ):
            return err
        if err := _run_validator(validate_int_field, 
            r.advisor_max_tokens, "Advisor max tokens", minimum=1
        ):
            return err
        if err := _run_validator(validate_float_field, 
            r.advisor_temperature, "Advisor temperature", minimum=0.0
        ):
            return err
        if err := _run_validator(validate_int_field, 
            r.transcript_max_chars, "Transcript max chars", minimum=1
        ):
            return err

    # ---- composite ----
    if r.type == "composite" and (
        not r.capable_target or not r.efficient_target
    ):
        return "Composite route requires capable and efficient stage targets"
    if r.type == "composite":
        if not r.stage_classifier_target:
            return "Composite route requires a classifier judge target"
        if err := _run_validator(validate_float_field, 
            r.confidence_threshold, "Confidence", minimum=0.0, maximum=1.0
        ):
            return err
        if err := _validate_enum(
            r.classify_trigger, "Classify trigger",
            ("every_request", "user_turn", "new_session"),
        ):
            return err
        if err := _run_validator(validate_float_field, 
            r.stage_classifier_base_threshold, "Classifier base threshold",
            minimum=0.0, maximum=1.0,
        ):
            return err

    for i, other in enumerate(state.routes):
        if i == editing_idx:
            continue
        if other.name == r.name:
            return f"Route name '{r.name}' is already in use"
    return None


def validate_for_save(state: ConfigState) -> str | None:
    """Shared pre-save checks: providers, models, routes, broken refs, cycles."""
    s = state
    if not s.providers:
        return "No providers configured"
    for p in s.providers:
        if not p.endpoint:
            return f"Provider '{p.name}' missing endpoint"
    if not s.selected_models:
        return "No models selected"
    if not s.routes:
        return "No routes configured"
    client_names = {c.name for c in s.decision_clients}
    for t in s.decision_targets:
        if t.decision_client not in client_names:
            return (
                f"Decision target '{t.name}' references unknown decision "
                f"client '{t.decision_client}'"
            )
    broken = broken_route_indices(s)
    if broken:
        names = [s.routes[i].name for i in broken]
        return (
            f"{len(broken)} route(s) reference missing models: "
            f"{', '.join(names)}. Edit them to pick available models."
        )
    err = duplicate_target_error(state)
    if err:
        return err
    cycles = find_route_cycles(s)
    if cycles:
        cycle_desc = "; ".join(" -> ".join(c) for c in cycles)
        return f"route cycle detected: {cycle_desc}"
    return None


def broken_route_indices(state: ConfigState) -> list[int]:
    """Indices of non-passthrough routes referencing an unavailable model.

    Classifier judges may also name a v0.4.0 decision target; those names
    are valid references and never counted as broken.
    """
    available = state.valid_target_refs() | state.decision_target_names
    return [
        i for i, r in enumerate(state.routes)
        if r.type != "passthrough" and any(m not in available for m in r.model_refs())
    ]


# ---------------------------------------------------------------------------
# Config manager
# ---------------------------------------------------------------------------

class ConfigManager:
    """Holds the in-memory config state and all mutation operations."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state = ConfigState()
        self.load_errors: list[str] = []
        self.load_notes: list[str] = []
        self.draft_recovered = False
        # Last *saved* canned list (deep copy): the canned endpoint serves
        # this, not the working state, so unsaved edits never answer live
        # traffic and the messages always match the live routes.toml.
        self.saved_canned: list[CannedResponse] = []
        self._load_initial()

    # --- Initial load (mirrors SwitchyardConfigApp.__init__) ---

    def _load_initial(self) -> None:
        routes_err: str | None = None
        meta: dict = {}
        canned: list[CannedResponse] = []
        model_extras: dict[str, dict] = {}
        target_extras: dict[str, dict] = {}
        top_extras: dict[str, object] = {}
        decision_clients: list[DecisionClient] = []
        decision_targets: list[DecisionTarget] = []

        if kube.in_cluster():
            # Kubernetes: the ConfigMap is the source of truth. First apply
            # the code-maintained seed ConfigMap if it changed (see kube.py).
            try:
                note = kube.sync_seed()
                if note:
                    print(f"[seed-sync] {note}")
            except RuntimeError as e:
                self.load_errors.append(str(e))
            data = kube.load_config_data()
            (
                existing_routes,
                providers,
                model_extras,
                target_extras,
                top_extras,
                decision_clients,
                decision_targets,
                routes_err,
            ) = parse_routes_text(data.get("routes.toml", ""), source="routes.toml")
            try:
                parsed_meta = json.loads(data.get("provider_meta.json") or "{}")
                meta = parsed_meta if isinstance(parsed_meta, dict) else {}
            except json.JSONDecodeError:
                meta = {}
            canned = canned_responses_from_text(data.get("canned_responses.json"))
        else:
            (
                existing_routes,
                providers,
                model_extras,
                target_extras,
                top_extras,
                decision_clients,
                decision_targets,
                routes_err,
            ) = load_existing_routes(C.ROUTES_TOML)
            canned = load_canned_responses(C.CANNED_META_FILE)

        if existing_routes:
            self.state.routes = existing_routes
        self.state.providers = providers

        # The canned endpoint serves the persisted list; snapshot it before
        # any draft recovery folds unsaved edits into the working state.
        from copy import deepcopy
        self.saved_canned = deepcopy(canned)

        draft_err: str | None = None
        if C.ROUTES_DRAFT.exists():
            (
                draft_routes,
                draft_providers,
                draft_extras,
                draft_target_extras,
                draft_top_extras,
                draft_decision_clients,
                draft_decision_targets,
                draft_err,
            ) = load_existing_routes(C.ROUTES_DRAFT)
            if draft_routes or draft_providers:
                self.state.routes = draft_routes
                self.state.providers = draft_providers
                model_extras = draft_extras
                target_extras = draft_target_extras
                top_extras = draft_top_extras
                decision_clients = draft_decision_clients
                decision_targets = draft_decision_targets
                self.draft_recovered = True
        if C.CANNED_META_DRAFT.exists():
            # Canned edits draft independently (the sidecar is its own file).
            canned = load_canned_responses(C.CANNED_META_DRAFT)
            self.draft_recovered = True

        self.state.model_extras = model_extras
        self.state.target_extras = target_extras
        self.state.top_extras = top_extras
        self.state.decision_clients = decision_clients
        self.state.decision_targets = decision_targets
        self.state.canned = canned

        self.load_errors = list(
            dict.fromkeys(msg for msg in (routes_err, draft_err) if msg)
        )
        # Load-time config migrations (e.g. renamed stage keys) happened in
        # the TOML parsers above; surface them once in the UI.
        self.load_notes = list(dict.fromkeys(drain_migration_notes()))

        # Apply provider display names from the sidecar metadata. Draft
        # metadata wins when a draft was recovered; otherwise the live
        # source (ConfigMap in Kubernetes, sidecar file locally).
        if C.PROVIDER_META_DRAFT.exists():
            apply_provider_meta(self.state.providers, C.PROVIDER_META_DRAFT)
        elif kube.in_cluster():
            apply_provider_meta_dict(self.state.providers, meta)
        elif C.PROVIDER_META_FILE.exists():
            apply_provider_meta(self.state.providers, C.PROVIDER_META_FILE)

        # Fill API keys: draft .env, then the shell env, then .env.
        # In Kubernetes the shell env holds the tokens injected via
        # secretKeyRef from the providers' Secrets.
        for p in self.state.providers:
            if not p.api_key and p.api_key_env:
                p.api_key = read_env_var_from(C.ENV_DRAFT, p.api_key_env)
                if not p.api_key:
                    p.api_key = os.environ.get(p.api_key_env, "")
                if not p.api_key:
                    p.api_key = read_env_var_from(C.ENV_FILE, p.api_key_env)
        # Decision clients share the same token plumbing (Secret / .env).
        for dc in self.state.decision_clients:
            if not dc.api_key and dc.api_key_env:
                dc.api_key = read_env_var_from(C.ENV_DRAFT, dc.api_key_env)
                if not dc.api_key:
                    dc.api_key = os.environ.get(dc.api_key_env, "")
                if not dc.api_key:
                    dc.api_key = read_env_var_from(C.ENV_FILE, dc.api_key_env)

        # No default provider is added automatically. Users must add providers via the UI or by supplying them in values.yaml.

        self._sync()

    # --- Passthrough / self-provider sync ---

    def _sync(self) -> None:
        # The canned provider first: its model list must be current before
        # the stale-passthrough filter and the target/passthrough passes
        # consult the provider set.
        sync_canned_provider(self.state)
        selected = self.state.valid_target_refs()
        self.state.routes = [
            r for r in self.state.routes
            if not (r.type == "passthrough" and r.target and r.target not in selected)
        ]
        self.state.routes.extend(
            ensure_passthrough_routes(self.state.routes, self.state.target_options())
        )
        sync_self_provider(self.state)

    # --- Snapshot / preview ---

    def snapshot(self) -> dict:
        s = self.state
        # Custom routes are everything that is not an auto-generated
        # passthrough — including passthroughs the user created by hand,
        # which the UI must show (only the per-model auto ones are hidden).
        custom_route_indices = [
            i for i, r in enumerate(s.routes) if not is_auto_passthrough(r)
        ]
        passthrough_count = len(s.routes) - len(custom_route_indices)
        return {
            "providers": [provider_to_dict(p) for p in s.providers],
            "decision_clients": [decision_client_to_dict(dc) for dc in s.decision_clients],
            "decision_targets": [decision_target_to_dict(dt) for dt in s.decision_targets],
            "canned": [
                canned_to_dict(c, canned_served_counts().get(c.model_id, 0))
                for c in s.canned
            ],
            "canned_auth": canned_auth_enabled(),
            "routes": [route_to_dict(r) for r in s.routes],
            "custom_route_indices": custom_route_indices,
            "passthrough_count": passthrough_count,
            "selected_models": list(s.selected_models),
            "available_models": list(s.available_models),
            "targets": self._target_options(),
            "models": self._models_summary(),
            "broken_route_indices": broken_route_indices(s),
            "cycles": find_route_cycles(s),
            "draft_recovered": self.draft_recovered,
            "load_errors": list(self.load_errors),
            "load_notes": list(self.load_notes),
            "has_unsaved_changes": self.has_unsaved_changes(),
            "files": self._file_refs(),
        }

    def _target_options(self) -> list[dict]:
        """Targets the route builders can reference, one per (provider, model).

        Reuses ``ConfigState.target_options()`` and adds the display label
        so the frontend can render ``model (provider)`` for shared models.
        """
        labels = {
            p.name: provider_display_name(p)
            for p in self.state.providers
            if p.name != C.SELF_PROVIDER_NAME
        }
        opts = self.state.target_options()
        for o in opts:
            o["provider_label"] = labels.get(o["provider"], o["provider"])
        return opts

    def _models_summary(self) -> list[dict]:
        """Per-model rows for the Models tab: one per (real provider, model)
        with its extra_body settings. The synthetic self provider (route
        chaining) is skipped — it has no upstream to tune. A model offered
        by several providers now gets one row per provider, each with its
        own ``ref`` (``provider|model``) so its extra_body can differ.

        Each row carries the matching hint (if any) from the definitions
        file. Matching happens here rather than in the browser because
        the patterns are Python-flavored regexes (e.g. ``(?i)`` inline
        flags) that JavaScript's RegExp rejects."""
        loaded = model_hints.load_model_hints()
        hint_list = loaded.get("hints", [])
        # Passthrough route advertising surface per model id: the route whose
        # id equals the model id carries the advertised context_window.
        passthrough_by_id = {
            r.id: r for r in self.state.routes
            if r.type == "passthrough" and r.id
        }
        rows: list[dict] = []
        counts = self.state.model_provider_counts()
        for p in self.state.providers:
            # self (route chaining) has no upstream to tune; canned models
            # are configured as responses, not models — they live on the
            # Providers tab's canned section instead.
            if p.name in (C.SELF_PROVIDER_NAME, C.CANNED_PROVIDER_NAME):
                continue
            for m in p.selected_models:
                ref = self.state.canonical_ref(p.name, m)
                route = passthrough_by_id.get(m)
                t_extras = self.state.target_extras.get(ref, {})
                rows.append({
                    "ref": ref,
                    "model": m,
                    "ambiguous": counts.get(m, 0) > 1,
                    "provider": p.name,
                    "provider_label": provider_display_name(p),
                    "provider_format": p.format or "openai_chat",
                    "extra_body": dict(self.state.model_extras.get(ref, {})),
                    # v0.5 per-target reasoning controls (carried through
                    # target_extras; the map is hand-authored, shown here).
                    "reasoning_effort": t_extras.get("reasoning_effort", ""),
                    "reasoning_effort_map": t_extras.get("reasoning_effort_map") or {},
                    "reasoning_media": t_extras.get("media") == "base64",
                    "hint": model_hints.match_hint(m, hint_list),
                    # Advertised context: the passthrough route's value
                    # ("" when unset), the provider-detected value, and
                    # whether a route exists to carry it at all.
                    "context_window": route.context_window if route else "",
                    "detected_context": p.model_context.get(m),
                    "has_passthrough_route": route is not None,
                    # Route-level capability keys the server enforces and
                    # advertises (None entry = unset/accept-default).
                    "route_caps": None if route is None else {
                        "vision": route.extra.get("vision"),
                        "tool_calling": route.extra.get("tool_calling"),
                        "reasoning_levels": route.extra.get("reasoning_levels"),
                    },
                })
        return rows

    @staticmethod
    def _file_refs() -> dict[str, str]:
        """Where the config lives: ConfigMap in Kubernetes, files locally."""
        if kube.in_cluster():
            name = kube.configmap_name()
            return {
                "routes": f"configmap/{name}: routes.toml",
                "env": "Kubernetes Secrets (providers[].secret)",
                "meta": f"configmap/{name}: provider_meta.json",
                "canned": f"configmap/{name}: canned_responses.json",
            }
        return {
            "routes": display_path(str(C.ROUTES_TOML)),
            "env": display_path(str(C.ENV_FILE)),
            "meta": display_path(str(C.PROVIDER_META_FILE)),
            "canned": display_path(str(C.CANNED_META_FILE)),
        }

    def _state_with_passthrough(self) -> ConfigState:
        """Return a copy of the current state with auto‑generated passthrough routes.
        The web UI mirrors the original TUI wizard which added a passthrough route for
        every selected model that did not already have an explicit route. This helper
        creates those temporary routes so they appear in the preview and are saved
        when the user clicks *Save*.
        """
        # Work on a shallow copy – routes list will be extended, providers stay the same.
        from copy import deepcopy
        state_copy = deepcopy(self.state)
        # Generate missing passthrough routes based on currently selected models.
        new_routes = ensure_passthrough_routes(state_copy.routes, state_copy.target_options())
        state_copy.routes.extend(new_routes)
        return state_copy

    def preview(self) -> dict:
        preview_state = self._state_with_passthrough()
        refs = self._file_refs()
        return {
            "ok": True,
            "toml": generate_toml(preview_state),
            "env": update_env_file(preview_state.providers, preview_state.decision_clients),
            "routes_path": refs["routes"],
            "env_path": refs["env"],
            "meta_path": refs["meta"],
        }

    def has_unsaved_changes(self) -> bool:
        return (
            C.ROUTES_DRAFT.exists()
            or C.ENV_DRAFT.exists()
            or C.PROVIDER_META_DRAFT.exists()
            or C.CANNED_META_DRAFT.exists()
        )

    def discard_draft(self) -> dict:
        """Drop any unsaved edits and reload the last saved configuration.

        Unsaved changes live as draft files written next to the live config;
        discarding removes those files (the equivalent of the TUI's "discard")
        and re-loads the persisted routes/provider state as if the page were
        reopened.
        """
        with self._lock:
            had_changes = self.has_unsaved_changes()
            clear_draft()
            self.draft_recovered = False
            self._load_initial()
            return {
                "ok": True,
                "message": "Unsaved changes discarded - configuration reloaded",
                "had_changes": had_changes,
                "state": self.snapshot(),
            }

    # --- Provider operations ---

    def probe(self, endpoint: str, api_key: str) -> dict:
        """Probe a provider endpoint. Returns {ok, url?, models?, error?}."""
        if not endpoint.strip():
            return {"ok": False, "error": "Endpoint is required"}
        try:
            url, models = probe_endpoint(endpoint.strip(), api_key.strip())
            return {"ok": True, "url": url, "models": models}
        except Exception as e:  # probe_endpoint raises ConnectionError on failure
            return {"ok": False, "error": str(e)}

    def refresh_models(self) -> dict:
        """Fetch fresh model lists from all configured providers.

        Also detects per-model context lengths (see
        :func:`switchyard_config.endpoints.fetch_model_contexts`). A detected
        value is copied onto the model's passthrough route when that route
        does not advertise a context yet — user-set values are never
        overwritten.
        """
        with self._lock:
            results: list[tuple[int, str, list[str] | None, dict[str, int], str]] = []
            targets = [
                (i, p) for i, p in enumerate(self.state.providers)
                if p.name not in (C.SELF_PROVIDER_NAME, C.CANNED_PROVIDER_NAME)
            ]
            with ThreadPoolExecutor(max_workers=max(1, len(targets))) as ex:
                futs = {
                    ex.submit(self._fetch_one, i, p): (i, p)
                    for i, p in targets
                }
                for fut in as_completed(futs):
                    results.append(fut.result())

            total = 0
            errors: list[str] = []
            successes: list[str] = []
            for idx, name, models, contexts, error in results:
                p = self.state.providers[idx]
                if models is not None:
                    p.available_models = models
                    p.selected_models = list(models)
                    p.model_context = contexts
                    total += len(models)
                    ctx_note = f", {len(contexts)} ctx detected" if contexts else ""
                    successes.append(f"{name}: {len(models)}{ctx_note}")
                else:
                    errors.append(f"{name}: {error}")

            self._sync()
            applied = self._apply_detected_contexts()
            write_draft(self.state)
            return {
                "ok": True,
                "total": total,
                "providers": successes,
                "errors": errors,
                "context_applied": applied,
                "state": self.snapshot(),
            }

    @staticmethod
    def _fetch_one(
        i: int, p: Provider
    ) -> tuple[int, str, list[str] | None, dict[str, int], str]:
        if not p.endpoint:
            return i, p.name, None, {}, "no endpoint configured"
        if p.api_key_env and not p.api_key:
            return i, p.name, None, {}, f"{p.api_key_env} not set"
        try:
            models = fetch_models_from_endpoint(p.endpoint, p.api_key)
        except Exception as e:
            return i, p.name, None, {}, str(e)
        # Context detection is best-effort: a provider without any known
        # context source simply contributes nothing.
        try:
            contexts = fetch_model_contexts(p.endpoint, p.api_key)
        except Exception:
            contexts = {}
        return i, p.name, models, contexts, ""

    def _apply_detected_contexts(self) -> int:
        """Write detected context lengths onto passthrough routes missing one.

        Only auto/advertised surfaces are touched: a passthrough route whose
        id is the model id (that route's id is what clients call and what
        /v1/models reports). Routes that already advertise a context keep it
        — a detection never overrides a user's number. Returns the count of
        routes updated.
        """
        routes_by_id: dict[str, Route] = {}
        for r in self.state.routes:
            if r.type == "passthrough" and r.id:
                routes_by_id.setdefault(r.id, r)
        applied = 0
        for p in self.state.providers:
            for model, ctx in p.model_context.items():
                route = routes_by_id.get(model)
                if route is not None and not route.context_window.strip():
                    route.context_window = str(ctx)
                    applied += 1
        return applied

    def upsert_provider(self, index: int, payload: dict) -> dict:
        """Add (index -1) or update (index >= 0) a provider."""
        with self._lock:
            p = provider_from_dict(payload)
            err = validate_provider(p, self.state, index)
            if err:
                return {"ok": False, "error": err}
            if index >= 0 and index < len(self.state.providers):
                old = self.state.providers[index]
                if old.name == p.name:
                    # Keep the detected-context cache while editing a provider
                    # in place (a model refresh replaces it anyway).
                    p.model_context = old.model_context
                    # ...and the unmodeled client keys preserved from TOML.
                    p.extra = dict(old.extra)
                self.state.providers[index] = p
            else:
                self.state.providers.append(p)
            self._sync()
            write_draft(self.state)
            return {"ok": True, "notification": "Provider updated" if index >= 0 else "Provider added",
                    "state": self.snapshot()}

    def delete_provider(self, index: int) -> dict:
        with self._lock:
            if index < 0 or index >= len(self.state.providers):
                return {"ok": False, "error": "Provider not found"}
            del self.state.providers[index]
            self._sync()
            write_draft(self.state)
            return {"ok": True, "notification": "Provider deleted", "state": self.snapshot()}

    # --- Decision clients / targets (v0.4.0 decision-model judges) ---

    def upsert_decision_client(self, index: int, payload: dict) -> dict:
        """Add (index -1) or update (index >= 0) a decision client."""
        with self._lock:
            dc = decision_client_from_dict(payload)
            err = validate_decision_client(dc, self.state, index)
            if err:
                return {"ok": False, "error": err}
            if index >= 0 and index < len(self.state.decision_clients):
                old = self.state.decision_clients[index]
                if old.name == dc.name:
                    # Keep preserved unknown keys and an already-stored token
                    # the form does not resubmit (password field semantics).
                    dc.extra = dict(old.extra)
                    if not dc.api_key:
                        dc.api_key = old.api_key
                self.state.decision_clients[index] = dc
            else:
                self.state.decision_clients.append(dc)
            write_draft(self.state)
            return {"ok": True,
                    "notification": "Decision client updated" if index >= 0 else "Decision client added",
                    "state": self.snapshot()}

    def delete_decision_client(self, index: int) -> dict:
        with self._lock:
            if index < 0 or index >= len(self.state.decision_clients):
                return {"ok": False, "error": "Decision client not found"}
            dc = self.state.decision_clients[index]
            used_by = [t.name for t in self.state.decision_targets
                       if t.decision_client == dc.name]
            if used_by:
                return {"ok": False,
                        "error": f"Decision client '{dc.name}' is used by decision "
                                 f"target(s): {', '.join(used_by)}"}
            del self.state.decision_clients[index]
            write_draft(self.state)
            return {"ok": True, "notification": "Decision client deleted",
                    "state": self.snapshot()}

    def upsert_decision_target(self, index: int, payload: dict) -> dict:
        """Add (index -1) or update (index >= 0) a decision target."""
        with self._lock:
            dt = decision_target_from_dict(payload)
            err = validate_decision_target(dt, self.state, index)
            if err:
                return {"ok": False, "error": err}
            if index >= 0 and index < len(self.state.decision_targets):
                old = self.state.decision_targets[index]
                dt.extra = dict(old.extra)
                if old.name != dt.name:
                    # Routes reference targets by this table key; a rename
                    # would silently dangle every judge pointing at it.
                    referrers = [r.name for r in self.state.routes
                                 if old.name and old.name in
                                 (r.classifier_target, r.stage_classifier_target)]
                    if referrers:
                        return {"ok": False,
                                "error": f"Decision target '{old.name}' is the judge of "
                                         f"route(s): {', '.join(referrers)}. Delete and "
                                         "recreate it instead of renaming."}
                self.state.decision_targets[index] = dt
            else:
                self.state.decision_targets.append(dt)
            write_draft(self.state)
            return {"ok": True,
                    "notification": "Decision target updated" if index >= 0 else "Decision target added",
                    "state": self.snapshot()}

    def delete_decision_target(self, index: int) -> dict:
        with self._lock:
            if index < 0 or index >= len(self.state.decision_targets):
                return {"ok": False, "error": "Decision target not found"}
            dt = self.state.decision_targets[index]
            referrers = [r.name for r in self.state.routes
                         if dt.name and dt.name in
                         (r.classifier_target, r.stage_classifier_target)]
            if referrers:
                return {"ok": False,
                        "error": f"Decision target '{dt.name}' is the judge of "
                                 f"route(s): {', '.join(referrers)}"}
            del self.state.decision_targets[index]
            write_draft(self.state)
            return {"ok": True, "notification": "Decision target deleted",
                    "state": self.snapshot()}

    # --- Canned responses (static policy declines) ---

    def _canned_referrers(self, model_id: str) -> list[str]:
        """Custom (non-auto-passthrough) routes referencing *model_id*."""
        return [
            r.name for r in self.state.routes
            if not is_auto_passthrough(r) and model_id in r.model_refs()
        ]

    def upsert_canned(self, index: int, payload: dict) -> dict:
        """Add (index -1) or update (index >= 0) a canned response."""
        with self._lock:
            c = canned_from_dict(payload)
            err = validate_canned(c, self.state, index)
            if err:
                return {"ok": False, "error": err}
            if index >= 0 and index < len(self.state.canned):
                old = self.state.canned[index]
                if old.model_id != c.model_id:
                    # Routes target canned models by id; a rename would
                    # dangle every custom route pointing at the old one.
                    referrers = self._canned_referrers(old.model_id)
                    if referrers:
                        return {
                            "ok": False,
                            "error": (
                                f"Model ID '{old.model_id}' is a target of route(s): "
                                f"{', '.join(referrers)}. Edit those routes first "
                                "instead of renaming."
                            ),
                        }
                self.state.canned[index] = c
            else:
                self.state.canned.append(c)
            self._sync()
            write_draft(self.state)
            return {"ok": True,
                    "notification": "Canned response updated" if index >= 0
                                    else "Canned response added",
                    "state": self.snapshot()}

    def delete_canned(self, index: int) -> dict:
        with self._lock:
            if index < 0 or index >= len(self.state.canned):
                return {"ok": False, "error": "Canned response not found"}
            c = self.state.canned[index]
            referrers = self._canned_referrers(c.model_id)
            if referrers:
                return {
                    "ok": False,
                    "error": (
                        f"Canned response '{c.name}' is a target of route(s): "
                        f"{', '.join(referrers)}. Edit those routes first."
                    ),
                }
            del self.state.canned[index]
            self._sync()
            write_draft(self.state)
            return {"ok": True, "notification": "Canned response deleted",
                    "state": self.snapshot()}

    # --- Route operations ---

    def upsert_route(self, index: int, payload: dict) -> dict:
        """Add (index -1) or update (index >= 0) a route."""
        with self._lock:
            r = route_from_dict(payload)
            old: Route | None = (
                self.state.routes[index]
                if 0 <= index < len(self.state.routes)
                else None
            )
            if old is not None and old.raw_type and r.type != old.type:
                # The form's type select only offers modeled types, so a
                # resubmitted unmodeled route (e.g. "vgr") comes back with a
                # coerced type; keep the stored opaque one. Converting such a
                # route is a delete + recreate.
                r.type = old.type
            if old is not None and old.type == r.type:
                # Carry round-trip extras across the edit; the form only
                # knows modeled fields. A type change is a different
                # schema, so old extras are dropped.
                for f in ROUTE_EXTRA_FIELDS:
                    setattr(r, f, getattr(old, f))
            err = validate_route(r, self.state, index)
            if err:
                result: dict = {"ok": False, "error": err}
                if "keeps only one target per (provider, model)" in err:
                    result["fix"] = {"action": "normalize-refs"}
                return result
            if old is not None:
                self.state.routes[index] = r
            else:
                self.state.routes.append(r)
            write_draft(self.state)
            return {"ok": True, "notification": "Route updated" if index >= 0 else "Route added",
                    "state": self.snapshot()}

    def delete_route(self, index: int) -> dict:
        with self._lock:
            if index < 0 or index >= len(self.state.routes):
                return {"ok": False, "error": "Route not found"}
            del self.state.routes[index]
            write_draft(self.state)
            return {"ok": True, "notification": "Route deleted", "state": self.snapshot()}

    def resync(self) -> dict:
        with self._lock:
            self._sync()
            write_draft(self.state)
            return {"ok": True, "state": self.snapshot()}

    # --- Model extras (Models tab) ---

    # extra_body key: a TOML bare key segment (no dots/braces/quotes), so
    # the generated [targets.X.extra_body] table stays readable.
    _EXTRA_KEY_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
    _MAX_EXTRA_KEYS = 24
    _MAX_EXTRA_JSON = 2048  # serialized size cap per model

    def set_model_extras(self, model: str, extra_body: object) -> dict:
        """Set (or clear, when empty) a model's extra_body.

        Values may be bool/int/float/str scalars or JSON-style nested
        structures (the free-form rows' "json" type) — everything the
        server's ``extra_body: BTreeMap<String, Value>`` accepts. Stored
        on the state and round-tripped through routes.toml on save.
        """
        with self._lock:
            model = (model or "").strip()
            if not model:
                return {"ok": False, "error": "Model is required"}
            canonical = {t["ref"] for t in self.state.target_options()}
            if model not in canonical:
                return {"ok": False, "error": f"Unknown or unselected model '{model}'"}
            if not isinstance(extra_body, dict):
                return {"ok": False, "error": "extra_body must be an object"}

            cleaned: dict = {}
            for key, value in extra_body.items():
                if not isinstance(key, str) or not self._EXTRA_KEY_RE.fullmatch(key):
                    return {"ok": False, "error":
                            f"Invalid extra key '{key}' - use letters, digits, '_' or '-'"}
                if len(key) > 64:
                    return {"ok": False, "error": f"Extra key '{key}' is longer than 64 chars"}
                if key in cleaned:
                    return {"ok": False, "error": f"Duplicate extra key '{key}'"}
                err = self._validate_extra_value(value, f"Value for '{key}'")
                if err:
                    return {"ok": False, "error": err}
                cleaned[key] = value
            if len(cleaned) > self._MAX_EXTRA_KEYS:
                return {"ok": False, "error":
                        f"At most {self._MAX_EXTRA_KEYS} extra keys per model"}
            try:
                if len(json.dumps(cleaned)) > self._MAX_EXTRA_JSON:
                    return {"ok": False, "error": "Extras are too large "
                            f"(>{self._MAX_EXTRA_JSON} bytes serialized)"}
            except (TypeError, ValueError):
                return {"ok": False, "error": "Extras are not valid JSON values"}

            if cleaned:
                self.state.model_extras[model] = cleaned
            else:
                self.state.model_extras.pop(model, None)
            mirrored = self._mirror_route_caps(model, cleaned)
            write_draft(self.state)
            note = f"Model settings saved for {model}"
            if mirrored:
                note += (
                    f" - gateway capability keys updated on {mirrored} "
                    f"route{'' if mirrored == 1 else 's'}"
                )
            return {
                "ok": True,
                "notification": note,
                "state": self.snapshot(),
            }

    # Capability selects that the switchyard server *enforces* per route
    # (route-level TOML keys, not the target extra_body): ``vision`` and
    # ``tool_calling`` are tri-state booleans where only an explicit false
    # rejects inputs, and ``reasoning_levels`` lists the accepted efforts
    # ([] rejects every reasoning control; the old v0.4 ``reasoning`` bool
    # was removed upstream and now fails to parse).
    _CAP_ROUTE_BOOL_KEYS = {"supports_images": "vision", "supports_tools": "tool_calling"}

    def _mirror_route_caps(self, ref: str, cleaned: dict) -> int:
        """Mirror the Models-tab capability selects onto route-level keys.

        Applied to every passthrough route whose target resolves to this
        (provider, model) pair; models shared by several providers have no
        passthrough route, so their capabilities stay extra_body-only until
        the routed routes are tuned directly. Returns the number of routes
        changed.

        ``supports_images``/``supports_tools``: allow -> true, block ->
        false, unset -> remove the key (server default).
        ``supports_reasoning_effort``: block -> ``reasoning_levels = []``;
        allow/unset -> leave an advertised effort list untouched, clearing
        only a blocking empty list (allow restores accept-any).
        """
        parsed = parse_ref(ref)
        provider, model = parsed if parsed else ("", ref)
        changed = 0
        for r in self.state.routes:
            if r.type != "passthrough":
                continue
            t_parsed = parse_ref(r.target)
            t_provider, t_model = t_parsed if t_parsed else ("", r.target)
            if t_model != model or (t_provider and provider and t_provider != provider):
                continue
            touched = False
            for cap, key in self._CAP_ROUTE_BOOL_KEYS.items():
                if cap not in cleaned:
                    if key in r.extra:
                        del r.extra[key]
                        touched = True
                elif isinstance(cleaned[cap], bool):
                    if r.extra.get(key) is not cleaned[cap]:
                        r.extra[key] = cleaned[cap]
                        touched = True
            effort = cleaned.get("supports_reasoning_effort")
            levels = r.extra.get("reasoning_levels")
            if effort is False:
                if levels != []:
                    r.extra["reasoning_levels"] = []
                    touched = True
            elif effort is True and isinstance(levels, list) and not levels:
                # Un-block: accept any effort again (keeps a curated list intact).
                del r.extra["reasoning_levels"]
                touched = True
            if touched:
                changed += 1
        return changed

    @classmethod
    def _validate_extra_value(cls, value: object, label: str) -> str | None:
        """Recursively validate an extra_body value; return an error or None."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int) or isinstance(value, float):
            return None
        if isinstance(value, str):
            if _run_validator(validate_toml_string_value, value, label):
                return f"{label} may not contain double quotes, backslashes, or control characters"
            return None
        if isinstance(value, list):
            if len(value) > 32:
                return f"{label}: lists are limited to 32 items"
            for item in value:
                err = cls._validate_extra_value(item, label)
                if err:
                    return err
            return None
        if isinstance(value, dict):
            if len(value) > 32:
                return f"{label}: objects are limited to 32 keys"
            for k, v in value.items():
                if not isinstance(k, str) or not k:
                    return f"{label}: object keys must be non-empty strings"
                err = cls._validate_extra_value(v, f"{label}.{k}")
                if err:
                    return err
            return None
        return f"{label}: unsupported type (use true/false, number, string, or JSON)"

    # --- Per-model context window (Models tab) ---

    def set_model_context(self, model: str, context_window: object) -> dict:
        """Set (or clear) the context length advertised by the model's
        passthrough route.

        The switchyard server advertises context per *route* (GET /v1/models
        data[].context_length), and each selected model's public surface is
        its auto passthrough route (id == model id). A model shared by
        several providers gets no auto passthrough, so there is nothing to
        advertise on — its context belongs on the routed routes that use it.
        """
        with self._lock:
            model = (model or "").strip()
            if not model:
                return {"ok": False, "error": "Model is required"}
            canonical = {t["ref"]: t for t in self.state.target_options()}
            opt = canonical.get(model)
            if opt is None:
                return {"ok": False, "error": f"Unknown or unselected model '{model}'"}
            route = next(
                (
                    r for r in self.state.routes
                    if r.type == "passthrough" and r.id == opt["model"]
                ),
                None,
            )
            if route is None:
                return {
                    "ok": False,
                    "error": (
                        f"'{opt['model']}' has no passthrough route to advertise on - "
                        "shared models are only reachable through routed routes; set "
                        "the context window on those routes instead."
                    ),
                }
            raw = "" if context_window is None else str(context_window).strip()
            if raw:
                err = _run_validator(validate_int_field, raw, "Context window", minimum=1)
                if err:
                    return {"ok": False, "error": err}
            route.context_window = raw
            write_draft(self.state)
            advertised = raw or "cleared"
            return {
                "ok": True,
                "notification": f"Context window {advertised} for {opt['model']} - save to apply",
                "state": self.snapshot(),
            }

    def set_model_reasoning(self, model: str, reasoning_effort: object,
                            media: object) -> dict:
        """Set (or clear) v0.5 per-target reasoning effort and media mode.

        These live on the [targets.X] table, so they ride the per-target
        extras and follow the target when it is re-referenced by routes.
        """
        with self._lock:
            model = (model or "").strip()
            if not model:
                return {"ok": False, "error": "Model is required"}
            canonical = {t["ref"]: t for t in self.state.target_options()}
            if model not in canonical:
                return {"ok": False, "error": f"Unknown or unselected model '{model}'"}
            effort = str(reasoning_effort or "").strip().lower()
            if effort:
                prov = next(
                    (p for p in self.state.providers if p.name == canonical[model]["provider"]),
                    None,
                )
                fmt = (prov.format if prov else "openai_chat") or "openai_chat"
                if (fmt in FORMATS_WITH_LOCKED_EFFORTS
                        and effort not in LOCKED_EFFORTS):
                    return {
                        "ok": False,
                        "error": f"{fmt} targets accept reasoning effort of "
                        + ", ".join(LOCKED_EFFORTS),
                    }
            extras = self.state.target_extras.setdefault(model, {})
            if effort and extras.get("reasoning_effort_map"):
                return {
                    "ok": False,
                    "error": "This target has a reasoning_effort_map set; the "
                    "server rejects a target with both - clear the map first.",
                }
            if effort:
                extras["reasoning_effort"] = effort
            else:
                extras.pop("reasoning_effort", None)
            if media:
                extras["media"] = "base64"
            else:
                extras.pop("media", None)
            if not extras:
                self.state.target_extras.pop(model, None)
            write_draft(self.state)
            bits = []
            if effort:
                bits.append(f"reasoning effort {effort}")
            if media:
                bits.append("base64 media")
            what = "set " + ", ".join(bits) if bits else "reasoning settings cleared"
            return {
                "ok": True,
                "notification": f"{canonical[model]['model']} {what} - save to apply",
                "state": self.snapshot(),
            }

    # --- Duplicate-reference consolidation ---

    def normalize_refs(self) -> dict:
        """Rewrite every route ref to the canonical spelling of its
        (provider, model) pair, so each pair appears once and the generated
        routes.toml carries one target table per pair (the server drops
        duplicates). Dedupes random targets that collapse onto one entry."""
        with self._lock:
            summary = normalize_route_refs(self.state)
            if not summary["changed"]:
                return {"ok": False, "error": "No duplicate references to consolidate"}
            write_draft(self.state)
            return {
                "ok": True,
                "notification": (
                    f"Consolidated {summary['rewrites'] + summary['deduped']} "
                    f"reference(s) - save to apply"
                ),
                "state": self.snapshot(),
            }

    # --- Save / restart ---

    def save(self) -> dict:
        """Validate and persist the configuration.

        In Kubernetes, ``routes.toml`` / ``provider_meta.json`` are PATCHed
        into the config ConfigMap; provider tokens entered in the UI are
        upserted into the UI-managed token Secret, which both deployments
        load via ``envFrom`` (locally the original ``.env`` file is kept).

        The TUI automatically added missing passthrough routes before saving; the
        web UI now mirrors that behaviour by generating them on‑the‑fly.
        """
        with self._lock:
            # Build a temporary state that includes autogenerated passthrough routes.
            temp_state = self._state_with_passthrough()
            err = validate_for_save(temp_state)
            if err:
                title = (
                    "Broken Routes" if "missing models" in err
                    else "Duplicate Targets"
                    if "keeps only one target per (provider, model)" in err
                    else "Cycle Detected" if "cycle" in err
                    else "Validation"
                )
                result: dict = {"ok": False, "error": err, "title": title}
                if title == "Duplicate Targets":
                    result["fix"] = {"action": "normalize-refs"}
                return result
            try:
                if kube.in_cluster():
                    lines = self._save_to_configmap(temp_state)
                else:
                    lines = self._save_to_files(temp_state)
                clear_draft()
                self.draft_recovered = False
                # The canned endpoint starts serving the new messages only
                # now — before this point the live config still matches the
                # previously saved list.
                from copy import deepcopy
                self.saved_canned = deepcopy(temp_state.canned)
            except (OSError, RuntimeError) as e:
                return {"ok": False, "error": f"Save failed: {e}", "title": "Save Failed"}

            return {
                "ok": True,
                "message": "Configuration saved!",
                "files": lines,
                "restart_available": is_switchyard_running(),
                "state": self.snapshot(),
            }

    def _save_to_configmap(self, temp_state: ConfigState) -> list[str]:
        """Persist routes.toml + provider_meta.json into the config ConfigMap.

        Provider tokens entered in the UI go into the UI-managed token
        Secret (``kube.upsert_token_secret``), from where both deployments
        load them via ``envFrom`` — without this the values would only
        exist in memory and the ephemeral draft.
        """
        toml_text = generate_toml(temp_state)
        meta_text = provider_meta_json(temp_state.providers)
        canned_text = canned_responses_json(temp_state.canned)
        data = {"routes.toml": toml_text}
        if meta_text:
            data["provider_meta.json"] = meta_text
        # Always carry the canned key: the JSON removes it (None) when the
        # last canned response was deleted, keeping the sidecar truthful.
        data["canned_responses.json"] = canned_text or None
        kube.patch_config_data(data)
        name = kube.configmap_name()
        lines = [f"configmap/{name}: routes.toml"]
        if meta_text:
            lines.append(f"configmap/{name}: provider_meta.json")
        if canned_text:
            lines.append(f"configmap/{name}: canned_responses.json")
        tokens = {
            p.api_key_env: p.api_key
            for p in temp_state.providers
            if p.api_key_env and p.api_key
        }
        # Decision-model keys ride in the same Secret; both deployments
        # load it via envFrom.
        for dc in temp_state.decision_clients:
            if dc.api_key_env and dc.api_key:
                tokens[dc.api_key_env] = dc.api_key
        if tokens:
            kube.upsert_token_secret(tokens)
            lines.append(
                f"secret/{kube.token_secret_name()}: "
                + ", ".join(sorted(tokens))
            )
        return lines

    def _save_to_files(self, temp_state: ConfigState) -> list[str]:
        """Original local save: write files with timestamped backups."""
        routes_bak = rotate_backups(C.ROUTES_TOML)
        env_bak = rotate_backups(C.ENV_FILE)
        meta_bak = (
            rotate_backups(C.PROVIDER_META_FILE)
            if load_provider_meta(C.PROVIDER_META_FILE)
            else None
        )
        canned_bak = (
            rotate_backups(C.CANNED_META_FILE)
            if load_canned_responses(C.CANNED_META_FILE)
            else None
        )
        C.ROUTES_TOML.parent.mkdir(parents=True, exist_ok=True)
        C.ROUTES_TOML.write_text(generate_toml(temp_state))
        C.ENV_FILE.write_text(
            update_env_file(temp_state.providers, temp_state.decision_clients)
        )
        save_provider_meta(temp_state.providers, C.PROVIDER_META_FILE)
        save_canned_responses(temp_state.canned, C.CANNED_META_FILE)
        lines = [
            display_path(str(C.ROUTES_TOML)),
            display_path(str(C.ENV_FILE)),
            display_path(str(C.PROVIDER_META_FILE)),
        ]
        if canned_responses_json(temp_state.canned):
            lines.append(display_path(str(C.CANNED_META_FILE)))
        for name, bak in (
            ("routes", routes_bak),
            ("env", env_bak),
            ("meta", meta_bak),
            ("canned", canned_bak),
        ):
            if bak:
                lines.append(f"Backup {name}: {display_path(str(bak))}")
        return lines

    def restart(self) -> dict:
        ok, msg = restart_switchyard()
        return {"ok": ok, "message": msg}

    def status(self) -> dict:
        return {
            "switchyard_running": is_switchyard_running(),
            "has_unsaved_changes": self.has_unsaved_changes(),
            # "kubernetes" when deployed by this chart (it sets
            # DEPLOYMENT_PLATFORM); empty for local/compose runs.
            "platform": os.environ.get("DEPLOYMENT_PLATFORM", ""),
        }

    def cycles(self) -> list[list[str]]:
        """Return any route dependency cycles detected in the current state."""
        from .routes import find_route_cycles
        return find_route_cycles(self.state)

# Module-level singleton shared by all requests.
manager = ConfigManager()
