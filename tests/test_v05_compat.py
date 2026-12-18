"""v0.5.0 server config surface: provider wire formats, keys the configurator
carries without modeling (pool, cache-aware, holds, target tuning), and the
legacy max_switch_cost_overhead -> max_cache_penalty migration."""

import tomllib

from switchyard_config.models import ConfigState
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
