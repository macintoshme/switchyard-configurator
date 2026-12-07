"""vgr route type (Verification-Gated Routing): flat wire schema, omit-
defaults emit, target renumbering for the judge fields, and validation
mirroring the server's hard constraints."""

import tomllib

import pytest

from switchyard_config.models import ConfigState, Route, VGR_ACTIVE_APPROVAL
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

FULL = BASE + """
[routes.assistant]
id = "assistant"
type = "vgr"
efficient_target = "t1"
capable_target = "t0"
judge_target = "t2"
capable_judge_target = "t0"
mode = "shadow"
deadline_seconds = 30
bounded_efficient = false
task_typing = false
breaker_threshold = 4
breaker_cooldown_seconds = 45
confirmed_recovery_min_clean_tail = 2
agentic_handoff = true
compact_handoff = true
efficient_turn_budget_seconds = 600
latch_escalation = true
efficient_supports_attachments = true
"""


def _state(text):
    routes, providers, me, te, top, dcs, dts, err = parse_routes_text(text)
    assert err is None
    return ConfigState(providers=providers, routes=routes, model_extras=me,
                       target_extras=te, top_extras=top,
                       decision_clients=dcs, decision_targets=dts)


# ---------------------------------------------------------------------------
# Parse + emit
# ---------------------------------------------------------------------------

def test_vgr_is_modeled():
    s = _state(FULL)
    r = s.routes[0]
    assert r.type == "vgr" and r.raw_type == "" and r.extra == {}
    assert r.efficient_target == "m-efficient" and r.capable_target == "m-capable"
    assert r.vgr_judge_target == "m-judge"
    assert r.vgr_capable_judge_target == "m-capable"
    assert r.vgr_mode == "shadow"
    assert r.vgr_deadline_seconds == "30"
    assert r.vgr_bounded_efficient == "false"
    assert r.vgr_task_typing == "false"
    assert r.vgr_breaker_threshold == "4"
    assert r.vgr_breaker_cooldown_seconds == "45"
    assert r.vgr_confirmed_recovery_min_clean_tail == "2"
    assert r.vgr_agentic_handoff == "true" and r.vgr_compact_handoff == "true"
    assert r.vgr_efficient_turn_budget_seconds == "600"
    assert r.vgr_latch_escalation == "true"
    assert r.vgr_efficient_supports_attachments == "true"


def test_vgr_full_roundtrip():
    doc = tomllib.loads(generate_toml(_state(FULL)))
    out = doc["routes"]["assistant"]
    tm = doc["targets"]
    assert out["type"] == "vgr"
    assert tm[out["efficient_target"]]["id"] == "m-efficient"
    assert tm[out["capable_target"]]["id"] == "m-capable"
    assert tm[out["judge_target"]]["id"] == "m-judge"
    assert tm[out["capable_judge_target"]]["id"] == "m-capable"
    assert out["mode"] == "shadow"
    assert out["deadline_seconds"] == 30.0
    assert out["bounded_efficient"] is False
    assert out["task_typing"] is False
    assert out["breaker_threshold"] == 4
    assert out["breaker_cooldown_seconds"] == 45.0
    assert out["confirmed_recovery_min_clean_tail"] == 2
    assert out["agentic_handoff"] is True
    assert out["compact_handoff"] is True
    assert out["efficient_turn_budget_seconds"] == 600.0
    assert out["latch_escalation"] is True
    assert out["efficient_supports_attachments"] is True


def test_vgr_minimal_emit_omits_defaults():
    text = BASE + """
[routes.min]
id = "min"
type = "vgr"
efficient_target = "t1"
capable_target = "t0"
"""
    doc = tomllib.loads(generate_toml(_state(text)))
    out = doc["routes"]["min"]
    assert out["efficient_target"] and out["capable_target"]
    for key in (
        "mode", "judge_target", "capable_judge_target", "active_approval",
        "deadline_seconds", "bounded_efficient", "task_typing",
        "breaker_threshold", "breaker_cooldown_seconds",
        "confirmed_recovery_min_clean_tail", "agentic_handoff",
        "compact_handoff", "efficient_turn_budget_seconds",
        "latch_escalation", "efficient_supports_attachments",
        "picker", "classifier", "stage", "decision",
    ):
        assert key not in out, key


def test_active_approval_emitted_only_in_active_mode():
    text = BASE + """
[routes.act]
id = "act"
type = "vgr"
efficient_target = "t1"
capable_target = "t0"
mode = "active"
active_approval = "%s"
""" % VGR_ACTIVE_APPROVAL
    doc = tomllib.loads(generate_toml(_state(text)))
    out = doc["routes"]["act"]
    assert out["mode"] == "active"
    assert out["active_approval"] == VGR_ACTIVE_APPROVAL
    # switching back to shadow drops the approval token
    r = _state(text).routes[0]
    r.vgr_mode = "shadow"
    s2 = _state(BASE)
    s2.routes = [r]
    out2 = tomllib.loads(generate_toml(s2))["routes"]["act"]
    assert "active_approval" not in out2


def test_unknown_vgr_keys_stay_opaque():
    """Route-common keys the configurator does not model (infra,
    eligibility) must ride in route.extra and re-emit verbatim."""
    text = BASE + """
[routes.op]
id = "op"
type = "vgr"
efficient_target = "t1"
capable_target = "t0"

[routes.op.eligibility]
clients = ["codex"]
"""
    s = _state(text)
    r = s.routes[0]
    assert r.type == "vgr" and r.extra.get("eligibility") == {"clients": ["codex"]}
    doc = tomllib.loads(generate_toml(s))
    assert doc["routes"]["op"]["eligibility"] == {"clients": ["codex"]}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _vgr_route(**kw):
    base = {
        "name": "v", "id": "v", "type": "vgr",
        "efficient_target": "m-efficient", "capable_target": "m-capable",
    }
    base.update(kw)
    return route_from_dict(base)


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


def test_vgr_requires_both_tiers(manager):
    st = manager.state
    assert state_mod.validate_route(_vgr_route(), st) is None
    assert "efficient" in state_mod.validate_route(
        _vgr_route(efficient_target=""), st)


def test_vgr_mode_enum_and_active_approval(manager):
    st = manager.state
    assert "VGR mode" in state_mod.validate_route(_vgr_route(vgr_mode="verify"), st)
    assert "active_approval" in state_mod.validate_route(
        _vgr_route(vgr_mode="active"), st)
    assert state_mod.validate_route(
        _vgr_route(vgr_mode="active",
                   vgr_active_approval=VGR_ACTIVE_APPROVAL), st) is None


def test_vgr_compact_requires_agentic(manager):
    st = manager.state
    assert "agentic_handoff" in state_mod.validate_route(
        _vgr_route(vgr_compact_handoff="true"), st)
    assert state_mod.validate_route(
        _vgr_route(vgr_compact_handoff="true", vgr_agentic_handoff="true"),
        st) is None


def test_vgr_positive_bounds(manager):
    st = manager.state
    assert "greater than 0" in state_mod.validate_route(
        _vgr_route(vgr_deadline_seconds="0"), st)
    assert "breaker threshold" in state_mod.validate_route(
        _vgr_route(vgr_breaker_threshold="0"), st)
    assert state_mod.validate_route(
        _vgr_route(vgr_confirmed_recovery_min_clean_tail="0"), st) is None


def test_vgr_identical_tiers_rejected(manager):
    st = manager.state
    assert "different models" in state_mod.validate_route(
        _vgr_route(capable_target="m-efficient"), st)


def test_vgr_judge_may_repeat_a_tier(manager):
    """judge_target defaults to the efficient tier upstream; referencing
    the same model as a judge must not trip the duplicate-target guard."""
    st = manager.state
    r = _vgr_route(vgr_judge_target="m-efficient")
    assert state_mod.validate_route(r, st) is None
    assert state_mod.route_target_collision(r, st) is None


# ---------------------------------------------------------------------------
# UI dict round-trip
# ---------------------------------------------------------------------------

def test_vgr_dict_roundtrip():
    r = _vgr_route(
        vgr_judge_target="m-judge", vgr_mode="shadow",
        vgr_deadline_seconds="22.5", vgr_bounded_efficient="false",
        vgr_latch_escalation="true", vgr_breaker_threshold="7",
        vgr_confirmed_recovery_min_clean_tail="0",
        vgr_efficient_turn_budget_seconds="120",
    )
    back = route_from_dict(route_to_dict(r))
    assert back.vgr_judge_target == "m-judge"
    assert back.vgr_mode == "shadow"
    assert back.vgr_deadline_seconds == "22.5"
    assert back.vgr_bounded_efficient == "false"
    assert back.vgr_latch_escalation == "true"
    assert back.vgr_breaker_threshold == "7"
    assert back.vgr_confirmed_recovery_min_clean_tail == "0"
    assert back.vgr_efficient_turn_budget_seconds == "120"


def test_vgr_model_refs_deduped():
    r = Route(type="vgr", efficient_target="m-efficient",
              capable_target="m-capable", vgr_judge_target="m-efficient",
              vgr_capable_judge_target="m-judge")
    assert r.model_refs() == ["m-efficient", "m-capable", "m-judge"]
