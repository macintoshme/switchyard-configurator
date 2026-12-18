"""v0.5.0 server config surface: provider wire formats, keys the configurator
carries without modeling (pool, cache-aware, holds, target tuning), and the
legacy max_switch_cost_overhead -> max_cache_penalty migration."""

import tomllib

from switchyard_config.models import ConfigState, Provider
from switchyard_config.routes import (
    drain_migration_notes,
    generate_toml,
    parse_routes_text,
)

BASE = """
schema_version = 1

[llm_clients.vllm]
base_url = "http://vllm:8000/v1"
max_retries = 2

[targets.t0]
id = "m-capable"
llm_client = "vllm"

[targets.t1]
id = "m-efficient"
llm_client = "vllm"

[targets.t2]
id = "m-mid"
llm_client = "vllm"

[targets.t3]
id = "m-judge"
llm_client = "vllm"
"""


def _state(text):
    routes, providers, me, te, top, dcs, dts, err = parse_routes_text(text)
    assert err is None
    return ConfigState(providers=providers, routes=routes, model_extras=me,
                       target_extras=te, top_extras=top,
                       decision_clients=dcs, decision_targets=dts)


def _roundtrip(text):
    """parse -> generate -> parse again; return the generated doc."""
    out = generate_toml(_state(text))
    assert parse_routes_text(out)[7] is None
    return tomllib.loads(out)


def _target_name_for(doc, model_id):
    """Find the emitted target table name carrying *model_id*."""
    names = [n for n, cfg in doc["targets"].items() if cfg["id"] == model_id]
    assert len(names) == 1, f"expected one target for {model_id!r}"
    return names[0]


# ---------------------------------------------------------------------------
# provider wire format ([llm_clients.*] "format")
# ---------------------------------------------------------------------------

def test_provider_format_roundtrip():
    text = BASE.replace(
        "[llm_clients.vllm]\nbase_url",
        '[llm_clients.vllm]\nformat = "anthropic_messages"\nbase_url',
    )
    doc = _roundtrip(text)
    assert doc["llm_clients"]["vllm"]["format"] == "anthropic_messages"


def test_provider_format_defaults_to_openai_chat():
    doc = _roundtrip(BASE)
    assert doc["llm_clients"]["vllm"]["format"] == "openai_chat"


def test_unknown_provider_format_survives():
    """A format newer than the configurator must not be dropped or replaced."""
    text = BASE.replace(
        "[llm_clients.vllm]\nbase_url",
        '[llm_clients.vllm]\nformat = "openai_grpc"\nbase_url',
    )
    doc = _roundtrip(text)
    assert doc["llm_clients"]["vllm"]["format"] == "openai_grpc"


def test_provider_format_editable_in_state():
    s = _state(BASE)
    assert s.providers[0].format == "openai_chat"
    s.providers[0].format = "openai_responses"
    doc = tomllib.loads(generate_toml(s))
    assert doc["llm_clients"]["vllm"]["format"] == "openai_responses"


# ---------------------------------------------------------------------------
# v0.5 route/target keys the configurator carries without modeling
# ---------------------------------------------------------------------------

def test_stage_router_cache_and_pool_roundtrip():
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
confidence_threshold = 0.5
cache_aware = true
max_cache_penalty = 3.0

[routes.stage1.pool]
targets = ["t1", "t2", "t0"]
positions = [0.25, 0.5, 0.75]
"""
    doc = _roundtrip(text)
    r = doc["routes"]["stage1"]
    assert r["cache_aware"] is True
    assert r["max_cache_penalty"] == 3.0
    # Pool entries survive as target names resolving to the same models.
    resolved = [doc["targets"][t]["id"] for t in r["pool"]["targets"]]
    assert resolved == ["m-efficient", "m-mid", "m-capable"]
    assert r["pool"]["positions"] == [0.25, 0.5, 0.75]


def test_composite_stage_table_holds_and_pool_roundtrip():
    text = BASE + """
[routes.quick]
id = "quick"
type = "composite"
classifier = { target = "t3" }

[routes.quick.stage]
capable_target = "t0"
efficient_target = "t1"
hold_turns = 4
capable_sticky = true

[routes.quick.stage.pool]
targets = ["t1", "t2", "t0"]
"""
    doc = _roundtrip(text)
    stage = doc["routes"]["quick"]["stage"]
    assert stage["hold_turns"] == 4
    assert stage["capable_sticky"] is True
    resolved = [doc["targets"][t]["id"] for t in stage["pool"]["targets"]]
    assert resolved == ["m-efficient", "m-mid", "m-capable"]


def test_vgr_verifier_keys_roundtrip():
    text = BASE + """
[routes.assistant]
id = "assistant"
type = "vgr"
efficient_target = "t1"
capable_target = "t0"
verifier_reasoning_tokens = 1024
turn_judge_single_message = true
judge_max_images = 2
"""
    doc = _roundtrip(text)
    r = doc["routes"]["assistant"]
    assert r["verifier_reasoning_tokens"] == 1024
    assert r["turn_judge_single_message"] is True
    assert r["judge_max_images"] == 2


def test_target_tuning_keys_roundtrip():
    text = """
schema_version = 1

[llm_clients.vllm]
base_url = "http://vllm:8000/v1"
max_retries = 2

[targets.t0]
id = "m-strong"
llm_client = "vllm"
reasoning_effort = "high"
omit_body_fields = ["stream_options"]

[targets.t0.reasoning_effort_map]
low = "medium"
high = "max"

[routes.only]
id = "only"
type = "passthrough"
target = "t0"
"""
    doc = _roundtrip(text)
    tname = _target_name_for(doc, "m-strong")
    t = doc["targets"][tname]
    assert t["reasoning_effort"] == "high"
    assert t["omit_body_fields"] == ["stream_options"]
    assert t["reasoning_effort_map"] == {"low": "medium", "high": "max"}


# ---------------------------------------------------------------------------
# legacy key migration (main-only window, Dec 2026)
# ---------------------------------------------------------------------------

def test_legacy_cache_key_renamed_on_load():
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
max_switch_cost_overhead = 2.0
"""
    drain_migration_notes()
    s = _state(text)
    notes = drain_migration_notes()
    assert any("max_switch_cost_overhead" in n for n in notes)
    out = generate_toml(s)
    r = tomllib.loads(out)["routes"]["stage1"]
    assert "max_switch_cost_overhead" not in r
    assert r["max_cache_penalty"] == 2.0
    # The renamed key is stable: parsing the output adds no new notes.
    parse_routes_text(out)
    assert drain_migration_notes() == []


def test_legacy_cache_key_renamed_in_composite_stage_table():
    text = BASE + """
[routes.quick]
id = "quick"
type = "composite"
classifier = { target = "t3" }

[routes.quick.stage]
capable_target = "t0"
efficient_target = "t1"
max_switch_cost_overhead = 1.5
"""
    drain_migration_notes()
    doc = _roundtrip(text)
    notes = drain_migration_notes()
    assert any("stage table" in n for n in notes)
    stage = doc["routes"]["quick"]["stage"]
    assert "max_switch_cost_overhead" not in stage
    assert stage["max_cache_penalty"] == 1.5


def test_legacy_cache_key_dropped_when_new_key_also_set():
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
max_switch_cost_overhead = 2.0
max_cache_penalty = 4.0
"""
    drain_migration_notes()
    doc = _roundtrip(text)
    notes = drain_migration_notes()
    assert any("dropped" in n for n in notes)
    r = doc["routes"]["stage1"]
    assert "max_switch_cost_overhead" not in r
    assert r["max_cache_penalty"] == 4.0


# ---------------------------------------------------------------------------
# legacy per-tier hold turns -> v0.5 hold_turns + sticky flags
# ---------------------------------------------------------------------------

def test_legacy_hold_pin_becomes_sticky():
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
capable_hold_turns = -1
"""
    drain_migration_notes()
    doc = _roundtrip(text)
    notes = drain_migration_notes()
    assert any("capable_sticky = true" in n for n in notes)
    r = doc["routes"]["stage1"]
    assert "capable_hold_turns" not in r
    assert r["capable_sticky"] is True
    assert "hold_turns" not in r


def test_legacy_holds_merge_onto_single_key():
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
capable_hold_turns = 0
efficient_hold_turns = 3
"""
    drain_migration_notes()
    doc = _roundtrip(text)
    notes = drain_migration_notes()
    assert any("hold_turns = 3" in n for n in notes)
    r = doc["routes"]["stage1"]
    assert "capable_hold_turns" not in r and "efficient_hold_turns" not in r
    assert r["hold_turns"] == 3
    # finite values never imply a pin
    assert "capable_sticky" not in r and "efficient_sticky" not in r


def test_legacy_hold_pin_and_count_coexist():
    # -1 pins (sticky), the finite value sets the shared hold count.
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
capable_hold_turns = -1
efficient_hold_turns = 2
"""
    drain_migration_notes()
    doc = _roundtrip(text)
    r = doc["routes"]["stage1"]
    assert r["capable_sticky"] is True
    assert r["hold_turns"] == 2
    assert "efficient_sticky" not in r


def test_legacy_hold_renamed_in_composite_stage_table():
    text = BASE + """
[routes.comp]
id = "comp"
type = "composite"
classifier = { target = "t3" }

[routes.comp.stage]
capable_target = "t0"
efficient_target = "t1"
efficient_hold_turns = -1
"""
    drain_migration_notes()
    doc = _roundtrip(text)
    notes = drain_migration_notes()
    assert any("stage table" in n and "efficient_sticky" in n for n in notes)
    stage = doc["routes"]["comp"]["stage"]
    assert "efficient_hold_turns" not in stage
    assert stage["efficient_sticky"] is True


def test_hold_migration_is_stable():
    # Re-parsing the migrated output adds no new notes.
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
capable_hold_turns = 4
"""
    drain_migration_notes()
    s = _state(text)
    drain_migration_notes()
    out = generate_toml(s)
    parse_routes_text(out)
    assert drain_migration_notes() == []


def test_unmodeled_route_keeps_legacy_keys_untouched():
    # A route type the configurator does not model is carried verbatim: the
    # migration must not rewrite keys it cannot interpret.
    text = BASE + """
[routes.future]
id = "future"
type = "some_future_router"
capable_hold_turns = -1
"""
    drain_migration_notes()
    doc = _roundtrip(text)
    assert drain_migration_notes() == []
    assert doc["routes"]["future"]["capable_hold_turns"] == -1


# ---------------------------------------------------------------------------
# Models tab: per-target reasoning effort / media (set_model_reasoning)
# ---------------------------------------------------------------------------

def _manager(monkeypatch, tmp_path, fmt="openai_chat"):
    from configurator import state as state_mod
    monkeypatch.setattr(state_mod, "is_switchyard_running", lambda: False)
    monkeypatch.setattr(state_mod.C, "ROUTES_TOML", tmp_path / "routes.toml")
    monkeypatch.setattr(state_mod.C, "ROUTES_DRAFT", tmp_path / "routes.toml.draft")
    monkeypatch.setattr(state_mod.C, "ENV_DRAFT", tmp_path / ".env.draft")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_FILE", tmp_path / "provider_meta.json")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_DRAFT", tmp_path / "provider_meta.json.draft")
    m = state_mod.ConfigManager()
    prov = Provider(name="v", endpoint="http://e/v1", format=fmt)
    prov.selected_models = ["m1"]
    m.state = ConfigState(providers=[prov], routes=[])
    m.load_errors = []
    return m, m.state.canonical_ref("v", "m1")


def test_set_model_reasoning_openai_free_form(monkeypatch, tmp_path):
    m, ref = _manager(monkeypatch, tmp_path)
    assert m.set_model_reasoning(ref, "high", False)["ok"]
    assert m.state.target_extras[ref]["reasoning_effort"] == "high"
    # OpenAI formats pass any non-empty effort through
    assert m.set_model_reasoning(ref, "minimal", True)["ok"]
    assert m.state.target_extras[ref]["media"] == "base64"
    # clearing both drops the target's extras entry entirely
    assert m.set_model_reasoning(ref, "", False)["ok"]
    assert ref not in m.state.target_extras


def test_set_model_reasoning_locked_for_anthropic(monkeypatch, tmp_path):
    m, ref = _manager(monkeypatch, tmp_path, fmt="anthropic_messages")
    bad = m.set_model_reasoning(ref, "minimal", False)
    assert not bad["ok"] and "anthropic_messages" in bad["error"]
    assert m.set_model_reasoning(ref, "xhigh", False)["ok"]


def test_set_model_reasoning_map_is_exclusive(monkeypatch, tmp_path):
    m, ref = _manager(monkeypatch, tmp_path)
    m.state.target_extras[ref] = {"reasoning_effort_map": {"low": "high"}}
    bad = m.set_model_reasoning(ref, "low", False)
    assert not bad["ok"] and "reasoning_effort_map" in bad["error"]
    assert m.state.target_extras[ref]["reasoning_effort_map"] == {"low": "high"}


def test_models_summary_exposes_reasoning(monkeypatch, tmp_path):
    m, ref = _manager(monkeypatch, tmp_path)
    m.set_model_reasoning(ref, "low", True)
    row = next(r for r in m._models_summary() if r["ref"] == ref)
    assert row["reasoning_effort"] == "low"
    assert row["reasoning_media"] is True
    assert row["provider_format"] == "openai_chat"
