"""v0.4.0 decision models: [decision_clients] / [decision_targets] management
and the `decision` judge block on classifier / stage / composite routes."""

import tomllib

import pytest

from switchyard_config.models import ConfigState, DecisionClient, DecisionTarget
from switchyard_config.routes import generate_toml, parse_routes_text

from configurator import state as state_mod
from configurator.state import (
    decision_client_from_dict,
    decision_client_to_dict,
    decision_target_from_dict,
    decision_target_to_dict,
    route_from_dict,
    route_to_dict,
)

BASE = """
schema_version = 1

[llm_clients.vllm]
base_url = "http://vllm:8000/v1"
max_retries = 2

[targets.t0]
id = "m-strong"
llm_client = "vllm"

[targets.t1]
id = "m-weak"
llm_client = "vllm"

[decision_clients.jev]
format = "system_one"
endpoint = "https://openrouter.ai/api/alpha/decisions"
api_key_env = "OPENROUTER_API_KEY"
timeout_ms = 10000
"""


def _state(text):
    routes, providers, me, te, top, dcs, dts, err = parse_routes_text(text)
    assert err is None
    return ConfigState(providers=providers, routes=routes, model_extras=me,
                       target_extras=te, top_extras=top,
                       decision_clients=dcs, decision_targets=dts)


# ---------------------------------------------------------------------------
# Parse / emit round-trips
# ---------------------------------------------------------------------------

def test_decision_clients_parsed():
    s = _state(BASE)
    assert len(s.decision_clients) == 1
    dc = s.decision_clients[0]
    assert dc.name == "jev" and dc.format == "system_one"
    assert dc.api_key_env == "OPENROUTER_API_KEY" and dc.timeout_ms == "10000"
    assert dc.extra == {}


def test_decision_client_defaults_on_emit():
    """Blank timeout emits the server-required default; unknown keys ride."""
    s = _state(BASE)
    dc = s.decision_clients[0]
    dc.timeout_ms = ""
    dc.extra = {"retry_limit": 3}
    doc = tomllib.loads(generate_toml(s))
    assert doc["decision_clients"]["jev"]["timeout_ms"] == 10000
    assert doc["decision_clients"]["jev"]["retry_limit"] == 3


def test_decision_targets_roundtrip():
    text = BASE + """
[decision_targets.judge]
id = "typesafe/jev-1.13"
decision_client = "jev"
labels = ["routing"]
"""
    s = _state(text)
    assert s.decision_target_names == {"judge"}
    dt = s.decision_targets[0]
    assert dt.id == "typesafe/jev-1.13" and dt.decision_client == "jev"
    assert dt.extra == {"labels": ["routing"]}  # unmodeled key preserved
    doc = tomllib.loads(generate_toml(s))
    assert doc["decision_targets"]["judge"]["labels"] == ["routing"]


def test_classifier_route_with_decision_judge():
    text = BASE + """
[decision_targets.judge]
id = "typesafe/jev-1.13"
decision_client = "jev"

[routes.smart]
id = "smart"
type = "llm_classifier"
mode = "capability"
classifier_target = "judge"
weak_target = "t1"
strong_target = "t0"

[routes.smart.decision]
cutoff = 0.4
apply_cutoff_to = "capable_first"
choices = [{ id = "capable_first", description = "use the strong model" }]
"""
    s = _state(text)
    r = s.routes[0]
    assert r.classifier_target == "judge"
    assert r.decision_cutoff == "0.4"
    assert r.decision_apply_cutoff_to == "capable_first"
    assert r.decision_extra == {
        "choices": [{"id": "capable_first", "description": "use the strong model"}]
    }
    out = generate_toml(s)
    doc = tomllib.loads(out)
    rt = doc["routes"]["smart"]
    # the judge keeps its stable decision-target name, never a target_N
    assert rt["classifier_target"] == "judge"
    assert rt["decision"]["cutoff"] == 0.4
    assert rt["decision"]["apply_cutoff_to"] == "capable_first"
    assert rt["decision"]["choices"][0]["id"] == "capable_first"
    # no phantom target table for the decision name
    ids = [t["id"] for t in doc["targets"].values()]
    assert "judge" not in ids
    # and it survives a re-parse untouched
    s2 = _state(out)
    assert s2.routes[0].decision_cutoff == "0.4"
    assert s2.routes[0].decision_extra == s.routes[0].decision_extra


def test_composite_classifier_decision_block():
    text = BASE + """
[decision_targets.judge]
id = "jev-1.13"
decision_client = "jev"

[routes.comp]
id = "comp"
type = "composite"
classifier = { target = "judge", decision = { cutoff = 0.55 } }

[routes.comp.stage]
capable_target = "t0"
efficient_target = "t1"
"""
    doc = tomllib.loads(generate_toml(_state(text)))
    clf = doc["routes"]["comp"]["classifier"]
    assert clf["target"] == "judge"
    assert clf["decision"] == {"cutoff": 0.55}


def test_decision_block_absent_when_unset():
    text = BASE + """
[routes.plain]
id = "plain"
type = "llm_classifier"
mode = "capability"
classifier_target = "t0"
weak_target = "t1"
strong_target = "t0"
"""
    doc = tomllib.loads(generate_toml(_state(text)))
    assert "decision" not in doc["routes"]["plain"]


# ---------------------------------------------------------------------------
# Manager: CRUD, validation, snapshot, broken-route awareness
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


def test_decision_client_crud(manager):
    res = manager.upsert_decision_client(-1, {
        "name": "openai_dec", "format": "openai_decisions",
        "endpoint": "https://api.openai.com/v1/decisions",
        "api_key_env": "OPENAI_API_KEY", "api_key": "sk-x", "timeout_ms": "8000",
    })
    assert res["ok"], res.get("error")
    assert manager.state.decision_clients[1].name == "openai_dec"
    snap = manager.snapshot()
    row = next(c for c in snap["decision_clients"] if c["name"] == "openai_dec")
    assert row["format"] == "openai_decisions" and row["timeout_ms"] == "8000"

    # blank api key on edit keeps the stored one (password field semantics)
    res = manager.upsert_decision_client(1, {
        "name": "openai_dec", "format": "openai_decisions",
        "endpoint": "https://api.openai.com/v1/decisions",
        "api_key_env": "OPENAI_API_KEY", "api_key": "", "timeout_ms": "",
    })
    assert res["ok"]
    assert manager.state.decision_clients[1].api_key == "sk-x"

    assert manager.delete_decision_client(1)["ok"]
    assert len(manager.state.decision_clients) == 1


def test_decision_client_validation(manager):
    good = {"name": "jev2", "format": "system_one",
            "endpoint": "https://x.invalid/decisions",
            "api_key_env": "JEV_KEY", "timeout_ms": ""}
    assert not manager.upsert_decision_client(-1, {**good, "name": ""})["ok"]
    assert not manager.upsert_decision_client(-1, {**good, "name": "jev"})["ok"]  # dup
    assert not manager.upsert_decision_client(-1, {**good, "format": "json"})["ok"]
    assert not manager.upsert_decision_client(-1, {**good, "endpoint": ""})["ok"]
    assert not manager.upsert_decision_client(-1, {**good, "api_key_env": ""})["ok"]
    assert not manager.upsert_decision_client(-1, {**good, "api_key_env": "9BAD"})["ok"]
    assert not manager.upsert_decision_client(-1, {**good, "timeout_ms": "0"})["ok"]
    assert manager.upsert_decision_client(-1, good)["ok"]


def test_decision_target_crud_and_guards(manager):
    # unknown client rejected
    res = manager.upsert_decision_target(-1, {
        "name": "judge", "id": "typesafe/jev-1.13", "decision_client": "nope"})
    assert not res["ok"] and "unknown decision client" in res["error"]

    res = manager.upsert_decision_target(-1, {
        "name": "judge", "id": "typesafe/jev-1.13", "decision_client": "jev"})
    assert res["ok"], res.get("error")
    assert manager.snapshot()["decision_targets"] == [
        {"name": "judge", "id": "typesafe/jev-1.13", "decision_client": "jev"}]

    # client in use cannot be deleted
    res = manager.delete_decision_client(0)
    assert not res["ok"] and "used by decision target" in res["error"]

    # a route using the target as its judge protects it from deletion
    rr = route_from_dict({
        "name": "smart", "id": "smart", "type": "llm_classifier_capability",
        "classifier_target": "judge", "weak_target": "m-weak",
        "strong_target": "m-strong",
    })
    assert manager.upsert_route(-1, route_to_dict(rr))["ok"]
    assert "judge of route" in manager.delete_decision_target(0)["error"]
    # ...and the route is NOT broken: decision names are valid targets
    assert manager.snapshot()["broken_route_indices"] == []


def test_rename_decision_target_with_referrers_blocked(manager):
    manager.upsert_decision_target(-1, {
        "name": "judge", "id": "jev-1.13", "decision_client": "jev"})
    rr = route_from_dict({
        "name": "smart", "id": "smart", "type": "llm_classifier_capability",
        "classifier_target": "judge", "weak_target": "m-weak",
        "strong_target": "m-strong",
    })
    assert manager.upsert_route(-1, route_to_dict(rr))["ok"]
    res = manager.upsert_decision_target(0, {
        "name": "judge2", "id": "jev-1.13", "decision_client": "jev"})
    assert not res["ok"] and "instead of renaming" in res["error"]


def test_validate_for_save_blocks_dangling_client(manager):
    rr = route_from_dict({
        "name": "smart", "id": "smart", "type": "llm_classifier_capability",
        "classifier_target": "judge", "weak_target": "m-weak",
        "strong_target": "m-strong",
    })
    assert manager.upsert_route(-1, route_to_dict(rr))["ok"]
    manager.upsert_decision_target(-1, {
        "name": "judge", "id": "jev-1.13", "decision_client": "jev"})
    manager.state.decision_clients.clear()
    err = state_mod.validate_for_save(manager.state)
    assert err and "unknown decision client" in err


def test_decision_cutoff_validated(manager):
    r = route_from_dict({
        "name": "c", "id": "c", "type": "passthrough", "target": "m-strong",
        "decision_cutoff": "1.5",
    })
    assert "Decision cutoff" in state_mod.validate_route(r, manager.state)


def test_route_dict_roundtrip_decision_fields():
    s = _state(BASE)
    r = route_from_dict({
        "name": "smart", "id": "smart", "type": "llm_classifier_capability",
        "classifier_target": "judge", "weak_target": "m-weak",
        "strong_target": "m-strong",
        "decision_cutoff": "0.4", "decision_apply_cutoff_to": "capable_first",
        "decision_instructions": "be strict",
    })
    back = route_from_dict(route_to_dict(r))
    assert back.decision_cutoff == "0.4"
    assert back.decision_apply_cutoff_to == "capable_first"
    assert back.decision_instructions == "be strict"
    # and the emit honors them
    s.routes = [back]
    doc = tomllib.loads(generate_toml(s))
    assert doc["routes"]["smart"]["decision"] == {
        "cutoff": 0.4,
        "apply_cutoff_to": "capable_first",
        "instructions": "be strict",
    }


def test_decision_client_dict_roundtrip():
    dc = DecisionClient(name="jev", format="openai_decisions",
                        endpoint="https://x/decisions", api_key_env="K",
                        timeout_ms="9000")
    assert decision_client_from_dict(decision_client_to_dict(dc)) == dc
    dt = DecisionTarget(name="judge", id="jev-1.13", decision_client="jev")
    assert decision_target_from_dict(decision_target_to_dict(dt)) == dt
