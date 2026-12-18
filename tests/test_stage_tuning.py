"""Stage tuning: unmatched_steps, hold turns + sticky pins (v0.5 unified),
capable-first threshold, stage-settings alias normalization, and the
composite stage-table shape."""

import tomllib

import pytest

from switchyard_config.models import ConfigState
from switchyard_config.routes import generate_toml, parse_routes_text

from configurator import state as state_mod
from configurator.state import route_from_dict, route_to_dict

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
id = "m-judge"
llm_client = "vllm"
"""


def _state(text):
    routes, providers, me, te, top, dcs, dts, err = parse_routes_text(text)
    assert err is None
    return ConfigState(providers=providers, routes=routes, model_extras=me,
                       target_extras=te, top_extras=top,
                       decision_clients=dcs, decision_targets=dts)


# ---------------------------------------------------------------------------
# stage_router route-level fields
# ---------------------------------------------------------------------------

def test_stage_router_tuning_roundtrip():
    text = BASE + """
[routes.stage1]
id = "stage1"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "capable_first"
confidence_threshold = 0.0
capable_first_threshold = 0.35
hold_turns = 0
efficient_sticky = true
"""
    s = _state(text)
    r = s.routes[0]
    assert r.capable_first_threshold == "0.35"
    assert r.hold_turns == "0"
    assert r.capable_sticky == "false"
    assert r.efficient_sticky == "true"
    doc = tomllib.loads(generate_toml(s))
    rt = doc["routes"]["stage1"]
    assert rt["capable_first_threshold"] == 0.35
    assert rt["hold_turns"] == 0
    assert rt["efficient_sticky"] is True
    assert "capable_sticky" not in rt  # default-false flags stay off the file
    assert rt["picker"] == "capable_first"
    assert rt["confidence_threshold"] == 0.0


def test_plan_execute_shape_is_expressible():
    """The documented Plan/Execute recipe must emit exactly its TOML keys."""
    r = route_from_dict({
        "name": "plan", "id": "switchyard/plan-execute", "type": "stage_router",
        "capable_target": "m-capable", "efficient_target": "m-efficient",
        "picker": "capable_first", "confidence_threshold": "0",
        "hold_turns": "0", "efficient_sticky": "true",
        "capable_system_prompt": "Inspect the task and plan before modifying files.",
    })
    s = _state(BASE)
    s.routes = [r]
    doc = tomllib.loads(generate_toml(s))
    rt = doc["routes"]["plan"]
    assert rt["picker"] == "capable_first"
    assert rt["confidence_threshold"] == 0.0
    assert rt["hold_turns"] == 0
    assert rt["efficient_sticky"] is True
    assert rt["capable_system_prompt"].startswith("Inspect the task")


def test_stage_tuning_absent_when_blank():
    text = BASE + """
[routes.plain]
id = "plain"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "efficient_first"
confidence_threshold = 0.5
"""
    doc = tomllib.loads(generate_toml(_state(text)))
    rt = doc["routes"]["plain"]
    for key in ("capable_first_threshold", "hold_turns", "capable_sticky",
                "efficient_sticky"):
        assert key not in rt, key


# ---------------------------------------------------------------------------
# Alias normalization (serde would see duplicate fields otherwise)
# ---------------------------------------------------------------------------

def test_efficient_first_threshold_alias_normalized():
    text = BASE + """
[routes.aliased]
id = "aliased"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "efficient_first"
efficient_first_threshold = 0.42
recent_window = 5
"""
    s = _state(text)
    r = s.routes[0]
    assert r.confidence_threshold == "0.42"
    assert r.recent_turn_window == "5"
    doc = tomllib.loads(generate_toml(s))
    rt = doc["routes"]["aliased"]
    assert rt["confidence_threshold"] == 0.42
    assert rt["recent_turn_window"] == 5
    # the alias spellings must not survive alongside the canonical keys
    assert "efficient_first_threshold" not in rt
    assert "recent_window" not in rt
    # and no extras shadow the modeled values either
    assert r.stage_extra == {}


# ---------------------------------------------------------------------------
# composite stage table
# ---------------------------------------------------------------------------

def test_composite_stage_table_tuning():
    text = BASE + """
[routes.comp]
id = "comp"
type = "composite"
classifier = { target = "t0" }

[routes.comp.stage]
capable_target = "t0"
efficient_target = "t1"
capable_first_threshold = 0.3
hold_turns = 4
capable_sticky = true
"""
    doc = tomllib.loads(generate_toml(_state(text)))
    stage = doc["routes"]["comp"]["stage"]
    assert stage["capable_first_threshold"] == 0.3
    assert stage["hold_turns"] == 4
    assert stage["capable_sticky"] is True
    # upstream composite stage accepts neither picker nor classifier
    assert "picker" not in stage
    assert "classifier" not in stage


# ---------------------------------------------------------------------------
# capability unmatched_steps
# ---------------------------------------------------------------------------

def test_unmatched_steps_roundtrip():
    text = BASE + """
[routes.cap]
id = "cap"
type = "llm_classifier"
mode = "capability"
classifier_target = "t0"
weak_target = "t1"
strong_target = "t0"
unmatched_steps = 2
"""
    s = _state(text)
    assert s.routes[0].unmatched_steps == "2"
    doc = tomllib.loads(generate_toml(s))
    assert doc["routes"]["cap"]["unmatched_steps"] == 2


def test_unmatched_steps_absent_when_blank():
    text = BASE + """
[routes.cap]
id = "cap"
type = "llm_classifier"
mode = "capability"
classifier_target = "t0"
weak_target = "t1"
strong_target = "t0"
"""
    doc = tomllib.loads(generate_toml(_state(text)))
    assert "unmatched_steps" not in doc["routes"]["cap"]


# ---------------------------------------------------------------------------
# Validation + UI dict round-trip
# ---------------------------------------------------------------------------

@pytest.fixture
def manager(monkeypatch, tmp_path):
    monkeypatch.setattr(state_mod, "is_switchyard_running", lambda: False)
    monkeypatch.setattr(state_mod.C, "ROUTES_TOML", tmp_path / "routes.toml")
    monkeypatch.setattr(state_mod.C, "ROUTES_DRAFT", tmp_path / "routes.toml.draft")
    monkeypatch.setattr(state_mod.C, "ENV_DRAFT", tmp_path / ".env.draft")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_FILE", tmp_path / "provider_meta.json")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_DRAFT", tmp_path / "provider_meta.json.draft")
    m = state_mod.ConfigManager()
    m.state = _state(BASE)
    m.load_errors = []
    return m


def _stage_route(**kw):
    base = {
        "name": "st", "id": "st", "type": "stage_router",
        "capable_target": "m-capable", "efficient_target": "m-efficient",
    }
    base.update(kw)
    return route_from_dict(base)


def test_stage_tuning_validation(manager):
    st = manager.state
    assert state_mod.validate_route(_stage_route(capable_first_threshold="0.5"), st) is None
    assert "Capable-first threshold" in state_mod.validate_route(
        _stage_route(capable_first_threshold="1.5"), st)
    # v0.5: hold_turns is a single count, 0 disables the hold, negatives pin
    # via the sticky flags instead (the server rejects negative hold_turns).
    assert state_mod.validate_route(_stage_route(hold_turns="0"), st) is None
    assert "Hold turns" in state_mod.validate_route(_stage_route(hold_turns="-1"), st)
    assert "Hold turns" in state_mod.validate_route(_stage_route(hold_turns="x"), st)


def test_unmatched_steps_validation(manager):
    st = manager.state
    r = route_from_dict({
        "name": "c", "id": "c", "type": "llm_classifier_capability",
        "classifier_target": "m-judge", "weak_target": "m-efficient",
        "strong_target": "m-capable", "unmatched_steps": "3",
    })
    assert "Unmatched steps" in state_mod.validate_route(r, st)
    r.unmatched_steps = "0"
    assert state_mod.validate_route(r, st) is None


def test_route_dict_roundtrip_stage_tuning():
    r = _stage_route(capable_first_threshold="0.35", hold_turns="0",
                     efficient_sticky="true", unmatched_steps="1")
    back = route_from_dict(route_to_dict(r))
    assert back.capable_first_threshold == "0.35"
    assert back.hold_turns == "0"
    assert back.capable_sticky == "false"
    assert back.efficient_sticky == "true"
    assert back.unmatched_steps == "1"
