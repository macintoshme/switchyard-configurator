"""Dataclasses and route type tables for the switchyard configurator."""

from __future__ import annotations

from dataclasses import dataclass, field

from .constants import CANNED_DEFAULT_MODEL_PREFIX, CANNED_PROVIDER_NAME, SELF_PROVIDER_NAME


# ---------------------------------------------------------------------------
# Target references
# ---------------------------------------------------------------------------

# A route target is the (llm_client, model id) pair. Two providers can serve
# the same model id, so a route reference that only names the model is
# ambiguous. When a model id is offered by more than one provider the route
# fields carry a *qualified* reference ``<provider>|<model id>``; model ids
# that are unique across providers keep the bare model id (as before). The
# separator is reserved, so model ids and route ids may not contain ``|``.
REF_SEP = "|"


def qualify_ref(provider_name: str, model_id: str) -> str:
    """Encode an unambiguous (provider, model) target reference."""
    return f"{provider_name}{REF_SEP}{model_id}"


def parse_ref(ref: str) -> tuple[str, str] | None:
    """Split a target reference into ``(provider_name, model_id)``.

    Returns ``None`` for a bare model id (no separator).
    """
    if not isinstance(ref, str):
        return None
    provider, sep, model = ref.partition(REF_SEP)
    if sep and provider and model:
        return provider, model
    return None


def canned_model_id(name: str) -> str:
    """Default served model id for the canned response *name*."""
    return f"{CANNED_DEFAULT_MODEL_PREFIX}{name}"


# Route type -> (label, toml type, optional toml mode)
ROUTE_TYPES: list[tuple[str, str, str]] = [
    ("Passthrough", "passthrough", ""),
    ("Random (A/B Split)", "random", ""),
    ("LLM Classifier - Capability", "llm_classifier", "capability"),
    ("LLM Classifier - Escalation", "llm_classifier", "escalation"),
    ("LLM Classifier - Custom", "llm_classifier", "custom"),
    ("Stage Router", "stage_router", ""),
    ("Advisor Gate", "advisor", ""),
    ("Composite (Classifier -> Stage)", "composite", ""),
    ("Verification-Gated Routing", "vgr", ""),
]

# Internal type keys used in Route.type (one per ROUTE_TYPES entry)
ROUTE_TYPE_KEYS: list[str] = [
    "passthrough",
    "random",
    "llm_classifier_capability",
    "llm_classifier_escalation",
    "llm_classifier_custom",
    "stage_router",
    "advisor",
    "composite",
    "vgr",
]

# One-paragraph summary of each route type, shown in the form when the user
# picks a type. Summarized from the upstream Switchyard documentation at
# https://github.com/NVIDIA-NeMo/Switchyard/blob/main/crates/switchyard-server/README.md
ROUTE_TYPE_DESCRIPTIONS: dict[str, str] = {
    "passthrough": (
        "Direct to a single target. The route id is the upstream model name "
        "clients send (e.g. GLM-5.2). No routing logic — just forwards the "
        "request. Useful for exposing a model through switchyard's metrics "
        "and translation layer without any selection logic."
    ),
    "random": (
        "Weighted random selection across multiple targets. Weights are "
        "relative and do not need to sum to one. Useful for A/B testing, "
        "load balancing, or canary deployments. Omit weights for equal "
        "weighting; set a seed to reproduce a selection sequence."
    ),
    "llm_classifier_capability": (
        "A judge model scores each task's difficulty and routes to a weak "
        "or strong target based on a threshold. Anything the judge cannot "
        "decide routes to the strong target. Good for cost optimization "
        "when simple tasks don't need the strong model. The judge runs "
        "every request, each user turn, or once per session (configurable)."
    ),
    "llm_classifier_escalation": (
        "Like capability, but escalates to the strong target after N judge "
        "confirmations within a turn window. Keeps sessions on the weak "
        "model until it's clearly struggling, then upgrades for the rest "
        "of the session. Good for agent workflows where difficulty only "
        "becomes apparent mid-conversation."
    ),
    "llm_classifier_custom": (
        "A custom-mode classifier: the judge returns a JSON object matching "
        "a schema you supply, and a policy reads a selector from that "
        "verdict to pick one of several named targets. Good for routing "
        "across more than two tiers or for domain-specific selection rules."
    ),
    "stage_router": (
        "Scores tool-result and agent-progress signals from recent turns "
        "to pick a capable or efficient tier per turn, without an extra "
        "classifier call on every turn. Good for agentic workloads where "
        "the tool-call pattern indicates difficulty. An optional "
        "capability judge can be consulted when signals are undecided."
    ),
    "advisor": (
        "An executor target runs, then an advisor reviews its output; "
        "gates further execution after max reviews or stall turns. The "
        "advisor is judge-only and never a routing destination. Good for "
        "quality control on agent outputs where a second opinion should "
        "catch mistakes before the user sees them."
    ),
    "composite": (
        "Composes an LLM classifier with a stage router: the classifier "
        "picks the tier per user turn (or once per session), and the stage "
        "router runs the tool-execution loop on its own signals until the "
        "next user turn. Good for interactive coding agents in auto-mode "
        "where the opening prompt and the tool loop each warrant their own "
        "routing decision."
    ),
    "vgr": (
        "Verification-Gated Routing: the efficient tier answers, a judge "
        "verifies the candidate answer, and failures fall back to the "
        "capable tier. Tool errors escalate earlier and a circuit breaker "
        "pauses verification while the efficient tier is unhealthy. Roll "
        "out with mode = shadow, then evaluate, then active."
    ),
}

# mode = "active" is refused by the server unless active_approval matches
# this token verbatim (crates/libsy/src/algorithms/vgr/config.rs).
VGR_ACTIVE_APPROVAL = "prospective-validation-and-canary-approved"


@dataclass
class Route:
    """A single configured route. Fields are strings for form compatibility."""

    name: str = ""  # local TOML table name (e.g., "smart", "fast")
    id: str = ""  # model ID clients send (e.g., "switchyard/smart")
    type: str = "passthrough"  # one of ROUTE_TYPE_KEYS
    # Route types the configurator does not model (e.g. "vgr") keep their
    # raw TOML type/mode here so a save re-emits them unchanged; the
    # modeled fields simply stay empty for them.
    raw_type: str = ""
    raw_mode: str = ""

    # Common (all route types): token count advertised by the switchyard
    # server's GET /v1/models for this route as data[].context_length.
    # Advertise-only — the server does not enforce a request limit. Empty
    # means "not advertised" (the field stays null for clients).
    context_window: str = ""

    # passthrough
    target: str = ""

    # random
    targets: list[str] = field(default_factory=list)
    weights: str = ""
    seed: str = "42"  # reproducible selection; override via TOML edit

    # llm_classifier (shared by capability, escalation, and custom modes)
    classifier_target: str = ""
    weak_target: str = ""
    strong_target: str = ""
    base_threshold: str = "0.5"
    threshold_step: str = "0.0"  # capability: added per boundary step
    # capability: threshold steps applied for an unmatched verdict (no
    # capability rule applies). Blank emits nothing (server default 1,
    # same as uncertain); 2 treats it like unsupported.
    unmatched_steps: str = ""
    classify_trigger: str = "every_request"  # every_request|user_turn|new_session
    message_hash_fallback: str = "false"  # bool; requires new_session
    prompt: str = ""  # route-level override of the packaged judge prompt
    response_format_type: str = "json_schema"  # json_schema|json_object
    max_output_tokens: str = "4096"  # judge reply budget
    recent_turn_window: str = ""  # capability: trailing msgs judge sees

    # escalation-specific (emitted under [routes.X.escalation])
    confirmations: str = "2"
    # recent_turn_window is shared; escalation default applied at emit time
    window_message_chars: str = "500"

    # llm_classifier custom mode
    default_target: str = ""  # fallback when verdict misses/unknown
    response_schema: str = ""  # inner JSON Schema (multiline string)
    policy_type: str = "target_selector"  # only supported policy today
    policy_selector: str = ""  # jsonptr into the verdict, e.g. /decision/target

    # stage_router
    capable_target: str = ""
    efficient_target: str = ""
    picker: str = "efficient_first"
    confidence_threshold: str = "0.5"
    # Threshold used when the picker (or, for composite, the judge's
    # capable-first verdict) runs the capable tier. Server defaults: 0.0
    # standalone stage_router, 0.0 in the composite stage table.
    capable_first_threshold: str = ""
    # Requests kept on a tier after switching into it, even against contrary
    # signals. Switchyard v0.5 unified this: hold_turns holds whatever tier
    # was just switched into, and the sticky flags express the old
    # "-1 = pin for the session" (negative hold_turns is rejected).
    hold_turns: str = ""             # server default 2; 0 disables the hold
    capable_sticky: str = "false"    # bool; pins capable after switching in
    efficient_sticky: str = "false"  # bool; pins efficient after switching in
    # recent_turn_window is shared; stage default (3) applied at emit time
    capable_system_prompt: str = ""
    efficient_system_prompt: str = ""
    # Ordered intermediate target pool ([routes.X.pool], v0.5): adds tiers
    # between the required capable/efficient pair. pool_positions is a
    # comma-separated list parallel to pool_targets; blank = server default.
    pool_targets: list[str] = field(default_factory=list)
    pool_positions: str = ""
    # Cache-aware switching (v0.5, standalone stage_router only): checks the
    # destination's predicted prompt-cache penalty before a discretionary
    # switch. max_cache_penalty defaults to 2.5 and must be >= 1.0.
    cache_aware: str = "false"  # bool
    max_cache_penalty: str = ""

    # stage_router [routes.X.handoff_notes] block
    handoff_escalation_note: str = ""
    handoff_deescalation_note: str = ""
    handoff_only_on_wrong_signal_escalation: str = "true"  # bool

    # stage_router [routes.X.classifier] fallback block (also used by composite)
    stage_classifier_enabled: str = "false"  # bool; emit the block when true
    stage_classifier_target: str = ""  # judge model (not a routing destination)
    stage_classifier_base_threshold: str = "0.5"
    stage_classifier_threshold_step: str = "0.1"
    stage_classifier_recent_turn_window: str = "3"
    stage_classifier_prompt: str = ""
    stage_classifier_response_format_type: str = "json_schema"

    # advisor
    executor_target: str = ""
    advisor_target: str = ""
    max_reviews: str = "3"
    gate_stall_turns: str = "30"
    gate_trigger: str = "no_tool_call"  # no_tool_call|pattern
    gate_trigger_pattern: str = ""  # required when gate_trigger = "pattern"
    gate_min_tool_results: str = "0"  # min tool results before a no_tool_call review
    advisor_max_tokens: str = "2048"
    advisor_temperature: str = ""  # unset when empty
    transcript_max_chars: str = "200000"
    fail_open: str = "true"  # bool; advisor failure passes the turn through
    reviewer_system_prompt: str = ""  # overrides APPROVE/REDO contract
    redo_feedback_prefix: str = ""  # overrides prefix before a REDO plan

    # --- vgr (Verification-Gated Routing) ---
    # efficient_target / capable_target double as the serving tiers here
    # (the server hard-errors when they resolve to the same model).
    vgr_judge_target: str = ""  # efficient-tier verifier; default: that tier
    vgr_capable_judge_target: str = ""  # unset removes capable confirmation
    vgr_mode: str = "off"  # off|evaluate|shadow|active
    vgr_active_approval: str = ""  # must equal VGR_ACTIVE_APPROVAL in active
    vgr_deadline_seconds: str = ""  # per-request verification deadline; 30
    vgr_bounded_efficient: str = "true"  # false disables deadline + budget
    vgr_task_typing: str = "true"  # type the task to steer verification
    vgr_breaker_threshold: str = ""  # consecutive failures to trip; 5
    vgr_breaker_cooldown_seconds: str = ""  # breaker open time; 30
    vgr_confirmed_recovery_min_clean_tail: str = ""  # clean turns to close
    vgr_agentic_handoff: str = "false"  # hand agent loops to capable tier
    vgr_compact_handoff: str = "false"  # requires agentic_handoff
    vgr_efficient_turn_budget_seconds: str = ""  # per-session efficient cap
    vgr_latch_escalation: str = "false"  # keep escalated after a failure
    vgr_efficient_supports_attachments: str = "false"  # else attachments escalate
    # v0.5 verifier settings (#1482): thinking budget for verifier calls, and
    # a single-message judge view of the turn.
    vgr_verifier_reasoning_tokens: str = ""  # server default 0
    vgr_turn_judge_single_message: str = "false"  # bool

    # --- Decision judge (v0.4.0) ---
    # When the classifier's judge is a decision target ([decision_targets],
    # not an LLM), this table tunes the choice question. It is emitted for
    # llm_classifier capability routes at the route level, and inside the
    # classifier block for stage_router / composite. Presence of any field
    # emits the table; the server defaults cutoff to 0.6 and
    # apply_cutoff_to to "capable_first".
    decision_cutoff: str = ""
    decision_apply_cutoff_to: str = ""
    decision_instructions: str = ""

    # --- Round-trip extras (preserve unknown config on save) ---
    # Keys of the route table the configurator does not model, captured at
    # load time and re-emitted verbatim at save time. ``extra`` holds
    # unknown keys of the route table itself (including dotted sub-tables
    # like composite profiles ``[routes.X.efficient]``); the ``*_extra``
    # maps hold unknown keys *inside* the modeled sub-tables and are merged
    # under the modeled values (modeled wins). Target-name references found
    # inside these payloads are resolved to model refs at load time and
    # re-numbered to fresh target names at emit time.
    extra: dict = field(default_factory=dict)
    classifier_extra: dict = field(default_factory=dict)
    escalation_extra: dict = field(default_factory=dict)
    handoff_extra: dict = field(default_factory=dict)
    policy_extra: dict = field(default_factory=dict)
    stage_extra: dict = field(default_factory=dict)
    decision_extra: dict = field(default_factory=dict)

    def toml_type(self) -> str:
        """Return the TOML route type for this route."""
        if self.raw_type:
            return self.raw_type
        for key, (_, toml_type, _) in zip(ROUTE_TYPE_KEYS, ROUTE_TYPES):
            if key == self.type:
                return toml_type
        return "passthrough"

    def toml_mode(self) -> str:
        """Return the TOML mode for this route, or empty string if none."""
        if self.raw_type:
            return self.raw_mode
        for key, (_, _, mode) in zip(ROUTE_TYPE_KEYS, ROUTE_TYPES):
            if key == self.type:
                return mode
        return ""

    def model_refs(self) -> list[str]:
        """Return all model IDs referenced by this route (in order, deduped)."""
        if self.type == "passthrough":
            return [self.target] if self.target else []
        if self.type == "random":
            return list(self.targets)
        if self.type in ("llm_classifier_capability", "llm_classifier_escalation"):
            return [
                m for m in (
                    self.classifier_target,
                    self.weak_target,
                    self.strong_target,
                ) if m
            ]
        if self.type == "llm_classifier_custom":
            refs = [self.classifier_target]
            refs.extend(self.targets)
            if self.default_target:
                refs.append(self.default_target)
            return list(dict.fromkeys(r for r in refs if r))
        if self.type == "stage_router":
            refs = [self.capable_target, self.efficient_target, *self.pool_targets]
            return list(dict.fromkeys(m for m in refs if m))
        if self.type == "advisor":
            return [
                m for m in (self.executor_target, self.advisor_target) if m
            ]
        if self.type == "composite":
            # classifier judge + stage capable/efficient tiers + stage pool
            refs = [self.stage_classifier_target,
                    self.capable_target, self.efficient_target,
                    *self.pool_targets]
            return list(dict.fromkeys(r for r in refs if r))
        if self.type == "vgr":
            # serving tiers + verifiers; a verifier may name a tier again
            # (judge defaults to the efficient tier), so dedupe refs.
            refs = [self.efficient_target, self.capable_target,
                    self.vgr_judge_target, self.vgr_capable_judge_target]
            return list(dict.fromkeys(r for r in refs if r))
        return []


@dataclass
class Provider:
    """An LLM provider endpoint (e.g., OpenAI, Ollama, LM Studio, vLLM)."""

    name: str = ""  # TOML table key, e.g., "openai", "ollama"
    display_name: str = ""  # human-readable label, e.g., "OpenAI", "vLLM"
    endpoint: str = ""  # full URL, e.g., "https://api.openai.com/v1"
    api_key_env: str = ""  # env var name, e.g., "OPENAI_API_KEY"
    api_key: str = ""  # actual key value (.env locally, token Secret in k8s; never routes.toml)
    available_models: list[str] = field(default_factory=list)
    selected_models: list[str] = field(default_factory=list)
    max_retries: int = 2  # upstream transport retry count
    # Wire protocol of this endpoint (one of LLM_CLIENT_FORMATS), emitted as
    # the [llm_clients.*] "format" key. Values outside the known list ride
    # through unchanged so hand-set formats survive round-trips.
    format: str = "openai_chat"
    # Emit ``forward_auth = true`` on this [llm_clients.*] table: the server
    # forwards the caller's own headers (Authorization, user-agent, ...) to
    # this endpoint instead of only x-request-id. Mutually exclusive with
    # api_key_env (the caller supplies credentials, not the deployment).
    forward_auth: bool = False
    # Per-model context lengths detected from the provider endpoint
    # (model id -> tokens). In-memory cache only: refreshed by
    # fetch_model_contexts, never persisted to routes.toml. Detected values
    # are copied onto the auto passthrough route's context_window, which is
    # what gets advertised and saved.
    model_context: dict[str, int] = field(default_factory=dict)
    # Unmodeled [llm_clients.*] keys (e.g. a hand-set ``format``) captured
    # at load time and re-emitted verbatim; modeled keys win on merge.
    extra: dict = field(default_factory=dict)


# Wire protocols accepted by the server's [llm_clients.*] "format" key
# (crates/switchyard-runner/src/config.rs, ClientFormat). amazon_converse
# (Amazon Bedrock Converse) was added after v0.4.0: a v0.4 server rejects
# it, so the UI flags it as requiring Switchyard >= v0.5.
LLM_CLIENT_FORMATS: list[str] = [
    "openai_chat",
    "openai_responses",
    "anthropic_messages",
    "amazon_converse",
]
FORMATS_REQUIRING_V05: list[str] = ["amazon_converse"]

# Reasoning-effort levels the server enforces on reasoning_effort /
# reasoning_effort_map values for these provider formats (Switchyard v0.5);
# the OpenAI formats pass any non-empty string through to the endpoint.
FORMATS_WITH_LOCKED_EFFORTS: list[str] = ["anthropic_messages", "amazon_converse"]
LOCKED_EFFORTS: list[str] = ["low", "medium", "high", "xhigh", "max"]

# Decision model protocols accepted by the v0.4.0 server ([decision_clients]
# "format" key). See upstream docs/protocols/decisions.md.
DECISION_FORMATS: list[str] = ["system_one", "openai_decisions"]

# Server defaults for the fields the UI may leave blank; the server requires
# both keys on every decision client (no serde default), so emit them.
DECISION_DEFAULT_TIMEOUT_MS = 10000


@dataclass
class DecisionClient:
    """A decision-model endpoint ([decision_clients.*], v0.4.0).

    Decision models answer structured choice questions instead of acting as
    LLM judges; see :class:`DecisionTarget`.
    """

    name: str = ""  # TOML table key, e.g., "jev"
    format: str = "system_one"  # one of DECISION_FORMATS
    endpoint: str = ""  # full URL, e.g., "https://openrouter.ai/api/alpha/decisions"
    api_key_env: str = ""  # env var name, e.g., "OPENROUTER_API_KEY"
    api_key: str = ""  # actual key value (.env / token Secret; never routes.toml)
    timeout_ms: str = ""  # request deadline; blank emits DECISION_DEFAULT_TIMEOUT_MS
    # Unmodeled [decision_clients.*] keys captured at load, re-emitted under
    # the modeled ones (the server rejects unknown keys today; harmless).
    extra: dict = field(default_factory=dict)


@dataclass
class DecisionTarget:
    """A named decision model ([decision_targets.*, v0.4.0).

    Routes point their classifier judge at these by name (the table key)
    instead of at an LLM target; the name is stable across saves, unlike
    the regenerated target_N numbering.
    """

    name: str = ""  # TOML table key, e.g., "judge"
    id: str = ""  # decision id at the client, e.g., "typesafe/jev-1.13"
    decision_client: str = ""  # DecisionClient name
    extra: dict = field(default_factory=dict)


# finish_reason values the canned endpoint may report. ``stop`` guarantees
# every client displays the declined-with-reason message; some clients
# special-case ``content_filter`` and may genericize the text.
CANNED_FINISH_REASONS: list[str] = ["stop", "content_filter"]


@dataclass
class CannedResponse:
    """A static conversation-ending reply served by the configurator.

    A security / PII / policy decision routes to a canned response the
    same way it routes to any model: the synthetic
    :data:`CANNED_PROVIDER_NAME` provider serves one model per canned
    response, and the canned endpoint answers any request for that model
    with :attr:`message` instead of calling an upstream. The message text
    never enters routes.toml (the server rejects unknown client fields);
    it lives in the ``canned_responses.json`` sidecar.
    """

    name: str = ""  # sidecar key, e.g., "pii" (TOML-safe identifier)
    model_id: str = ""  # model id served, e.g., "switchyard/decline-pii"
    message: str = ""  # static reply (one language; never echoes input)
    finish_reason: str = "stop"  # one of CANNED_FINISH_REASONS


# Route fields that carry round-trip extras (see Route). Used by the UI
# layer to carry them across route edits without a front-end round-trip.
ROUTE_EXTRA_FIELDS: tuple[str, ...] = (
    "extra",
    "classifier_extra",
    "escalation_extra",
    "handoff_extra",
    "policy_extra",
    "stage_extra",
    "decision_extra",
    "raw_type",
    "raw_mode",
)


@dataclass
class ConfigState:
    providers: list[Provider] = field(default_factory=list)
    routes: list[Route] = field(default_factory=list)
    # Per-model extra_body, keyed by model id. Emitted onto the matching
    # [targets.*] table in routes.toml and merged by the switchyard server
    # into every request body sent to that model's provider. Capability
    # flags (supports_images, ...) ride here too — see the Models tab.
    model_extras: dict[str, dict] = field(default_factory=dict)
    # Unknown per-target keys (everything in [targets.*] except id,
    # llm_client and extra_body), keyed like model_extras by model ref and
    # re-emitted verbatim on save.
    target_extras: dict[str, dict] = field(default_factory=dict)
    # Unknown top-level content (e.g. fallback_client and future tables)
    # captured at load time and re-emitted verbatim. decision_clients /
    # decision_targets are modeled below and never land here.
    top_extras: dict[str, object] = field(default_factory=dict)
    # v0.4.0 decision models: endpoints ([decision_clients]) and named
    # decision ids ([decision_targets]) usable as classifier judges.
    decision_clients: list[DecisionClient] = field(default_factory=list)
    decision_targets: list[DecisionTarget] = field(default_factory=list)
    # Static conversation-ending replies served by the configurator's
    # canned endpoint through the synthetic switchyard_canned provider.
    canned: list[CannedResponse] = field(default_factory=list)

    @property
    def canned_model_ids(self) -> list[str]:
        """Model ids served by the canned provider (defaulted, deduped)."""
        return list(dict.fromkeys(
            c.model_id or canned_model_id(c.name) for c in self.canned
        ))

    @property
    def decision_target_names(self) -> set[str]:
        """Table keys of the configured decision targets."""
        return {t.name for t in self.decision_targets if t.name}

    @property
    def selected_models(self) -> list[str]:
        """All selected models across all providers (deduped, order-preserving)."""
        return list(dict.fromkeys(
            m for p in self.providers for m in p.selected_models
        ))

    @property
    def available_models(self) -> list[str]:
        """All available models across all providers (deduped)."""
        return list(dict.fromkeys(
            m for p in self.providers for m in p.available_models
        ))

    def model_to_provider(self) -> dict[str, str]:
        """Map each selected model ID to its provider name (first wins)."""
        mapping: dict[str, str] = {}
        for p in self.providers:
            for m in p.selected_models:
                if m not in mapping:
                    mapping[m] = p.name
        return mapping

    def real_providers(self) -> list[Provider]:
        """Providers other than the synthetic self (route chaining) provider."""
        return [p for p in self.providers if p.name != SELF_PROVIDER_NAME]

    def model_provider_counts(self) -> dict[str, int]:
        """Number of real providers offering each selected model id."""
        counts: dict[str, int] = {}
        for p in self.real_providers():
            for m in p.selected_models:
                counts[m] = counts.get(m, 0) + 1
        return counts

    def ambiguous_models(self) -> set[str]:
        """Model ids selected on more than one real provider."""
        return {m for m, count in self.model_provider_counts().items() if count > 1}

    def canonical_ref(self, provider_name: str, model_id: str) -> str:
        """The route/extras reference for (provider, model).

        The bare model id when only one provider offers it (backward
        compatible); a ``provider|model`` qualified reference when the
        model is offered by several providers.
        """
        if model_id in self.ambiguous_models():
            return qualify_ref(provider_name, model_id)
        return model_id

    def target_options(self) -> list[dict]:
        """One selectable target per (real provider, selected model).

        These are the values route builders and the Models tab offer: each
        carries ``ref`` (what routes and ``model_extras`` use), the bare
        ``model`` id, the ``provider`` name, and an ``ambiguous`` flag.
        """
        counts = self.model_provider_counts()
        options: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for p in self.real_providers():
            for m in p.selected_models:
                if (p.name, m) in seen:
                    continue
                seen.add((p.name, m))
                options.append({
                    "ref": self.canonical_ref(p.name, m),
                    "model": m,
                    "provider": p.name,
                    "ambiguous": counts.get(m, 0) > 1,
                    # Canned models are provider-served like any other, but
                    # their auto passthrough carries permissive capability
                    # flags (see ensure_passthrough_routes).
                    "canned": p.name == CANNED_PROVIDER_NAME,
                })
        return options

    def valid_target_refs(self) -> set[str]:
        """Every route reference that resolves to a provider-served model.

        Includes both the bare model id and every qualified ``provider|model``
        reference, so stale bare references in hand-written routes are still
        treated as valid (they resolve to the first provider, as before).
        """
        refs: set[str] = set()
        for p in self.real_providers():
            for m in p.selected_models:
                refs.add(self.canonical_ref(p.name, m))
                refs.add(m)
        return refs