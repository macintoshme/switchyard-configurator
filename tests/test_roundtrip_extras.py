"""Round-trip fidelity: content the configurator does not model (decision
clients/targets, composite profile tables, unmodeled route types, unknown
keys inside modeled tables) must survive a load → save unchanged."""

import tomllib

import pytest

from switchyard_config.models import ConfigState
from switchyard_config.routes import generate_toml, parse_routes_text

from configurator import state as state_mod
from configurator.state import route_from_dict, route_to_dict

# A config exercising every unmodeled shape the loader must carry through:
# top-level tables/scalars, client + target extra keys, a composite with
# profile sub-tables and a classifier decision block, and a route of an
# unmodeled type (kept opaque via raw_type/raw_mode + route.extra).
CONFIG = """
schema_version = 1
fallback_client = "vllm"

[decision_clients.jev]
format = "system_one"
endpoint = "https://openrouter.ai/api/alpha/decisions"
api_key_env = "OPENROUTER_API_KEY"
timeout_ms = 10000

[decision_targets.judge]
id = "typesafe/jev-1.13"
decision_client = "jev"

[llm_clients.vllm]
format = "anthropic"
base_url = "http://vllm:8000/v1"
max_retries = 2
timeout_ms = 90000

[llm_clients.other]
format = "openai_chat"
base_url = "http://other:8000/v1"
max_retries = 1

[targets.t0]
id = "glm-4.7"
llm_client = "vllm"
enabled = true
pool = "big"

[targets.t1]
id = "glm-4.7-air"
llm_client = "other"

[targets.t2]
id = "judge-model"
llm_client = "other"

[routes.quick]
id = "quick"
type = "composite"
classifier = { target = "t2", decision = { cutoff = 0.4 } }

[routes.quick.stage]
capable_target = "t0"
efficient_target = "t1"
picker = "efficient_first"
confidence_threshold = 0.5
capable_first_threshold = 0.8

[routes.quick.efficient]
picker = "efficient_first"
recent_window = 5

[routes.quick.capable]
capable_system_prompt = "stay focused"

[routes.vg]
id = "vg"
type = "mystery_router"
mode = "verify"
bounded_efficient = true

[routes.vg.targets]
efficient = "t1"
capable = "t0"
judge = "t2"

[routes.vg.breaker]
failure_threshold = 3
"""


def _roundtrip(text, mutate=None):
    """parse → (mutate state) → generate → parse again; return new text."""
    routes, providers, model_extras, target_extras, top_extras, dcs, dts, err = (
        parse_routes_text(text)
    )
    assert err is None
    s = ConfigState(
        providers=providers,
        routes=routes,
        model_extras=model_extras,
        target_extras=target_extras,
        top_extras=top_extras,
        decision_clients=dcs,
        decision_targets=dts,
    )
    if mutate:
        mutate(s)
    out = generate_toml(s)
    doc = tomllib.loads(out)
    reparse_err = parse_routes_text(out)[7]
    assert reparse_err is None
    return out, doc


def _model_of(doc, target_name):
    """Resolve a target table name in a generated doc to (id, client)."""
    for _tname, tcfg in doc["targets"].items():
        if _tname == target_name:
            return tcfg["id"], tcfg["llm_client"]
    raise AssertionError(f"target {target_name!r} not emitted")


@pytest.fixture
def manager(monkeypatch, tmp_path):
    """ConfigManager over the CONFIG fixture (draft paths in tmp_path)."""
    monkeypatch.setattr(state_mod, "is_switchyard_running", lambda: False)
    monkeypatch.setattr(state_mod.C, "ROUTES_TOML", tmp_path / "routes.toml")
    monkeypatch.setattr(state_mod.C, "ROUTES_DRAFT", tmp_path / "routes.toml.draft")
    monkeypatch.setattr(state_mod.C, "ENV_DRAFT", tmp_path / ".env.draft")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_FILE", tmp_path / "provider_meta.json")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_DRAFT", tmp_path / "provider_meta.json.draft")
    m = state_mod.ConfigManager()
    routes, providers, me, te, top, dcs, dts, err = parse_routes_text(CONFIG)
    assert err is None
    m.state = ConfigState(providers=providers, routes=routes, model_extras=me,
                          target_extras=te, top_extras=top,
                          decision_clients=dcs, decision_targets=dts)
    m.load_errors = []
    return m


# ---------------------------------------------------------------------------
# Top-level unmodeled content
# ---------------------------------------------------------------------------

def test_top_level_tables_and_scalars_survive():
    out, doc = _roundtrip(CONFIG)
    assert doc["fallback_client"] == "vllm"
    # decision clients/targets are now modeled, not carried in top_extras
    assert doc["decision_clients"]["jev"] == {
        "format": "system_one",
        "endpoint": "https://openrouter.ai/api/alpha/decisions",
        "api_key_env": "OPENROUTER_API_KEY",
        "timeout_ms": 10000,
    }
    assert doc["decision_targets"]["judge"] == {
        "id": "typesafe/jev-1.13",
        "decision_client": "jev",
    }


def test_top_extras_cleared_means_dropped():
    def clear(s):
        s.top_extras.clear()
        s.decision_clients.clear()
        s.decision_targets.clear()

    _out, doc = _roundtrip(CONFIG, mutate=clear)
    assert "decision_clients" not in doc
    assert "fallback_client" not in doc


# ---------------------------------------------------------------------------
# Unknown keys inside modeled tables (clients, targets, sub-tables)
# ---------------------------------------------------------------------------

def test_client_unknown_keys_survive():
    _out, doc = _roundtrip(CONFIG)
    vllm = doc["llm_clients"]["vllm"]
    assert vllm["format"] == "anthropic"  # hand-set format, not the default
    assert vllm["timeout_ms"] == 90000
    assert vllm["base_url"] == "http://vllm:8000/v1"
    assert vllm["max_retries"] == 2


def test_target_unknown_keys_survive():
    _out, doc = _roundtrip(CONFIG)
    glm = [t for t in doc["targets"].values() if t["id"] == "glm-4.7"][0]
    assert glm["enabled"] is True
    assert glm["pool"] == "big"


def test_composite_profile_tables_survive():
    _out, doc = _roundtrip(CONFIG)
    quick = doc["routes"]["quick"]
    assert quick["efficient"] == {"picker": "efficient_first", "recent_window": 5}
    assert quick["capable"] == {"capable_system_prompt": "stay focused"}
    # modeled stage keys and the modeled capable_first_threshold coexist
    assert quick["stage"]["confidence_threshold"] == 0.5
    assert quick["stage"]["capable_first_threshold"] == 0.8
    # the composite stage table accepts no picker upstream (the classifier
    # supplies the default tier), so a hand-authored one is normalized away
    assert "picker" not in quick["stage"]


def test_classifier_decision_block_survives_and_renames_targets():
    _out, doc = _roundtrip(CONFIG)
    clf = doc["routes"]["quick"]["classifier"]
    assert clf["decision"] == {"cutoff": 0.4}
    # target names are regenerated; the judge reference must follow its model
    assert _model_of(doc, clf["target"]) == ("judge-model", "other")


def test_modeled_edit_overrides_preserved_value():
    def edit(s):
        quick = next(r for r in s.routes if r.name == "quick")
        quick.confidence_threshold = "0.7"

    _out, doc = _roundtrip(CONFIG, mutate=edit)
    stage = doc["routes"]["quick"]["stage"]
    assert stage["confidence_threshold"] == 0.7
    assert stage["capable_first_threshold"] == 0.8  # extras still there


def test_stage_router_judge_off_drops_block_extras():
    text = """
schema_version = 1

[llm_clients.vllm]
base_url = "http://vllm:8000/v1"
max_retries = 2

[targets.t0]
id = "m-a"
llm_client = "vllm"

[targets.t1]
id = "m-b"
llm_client = "vllm"

[routes.st]
id = "st"
type = "stage_router"
capable_target = "t0"
efficient_target = "t1"
picker = "efficient_first"

[routes.st.classifier]
target = "t1"
decision = { cutoff = 0.3 }
"""
    routes, providers, extras, t_extras, top_extras, _dc, _dt, err = parse_routes_text(text)
    assert err is None
    st = routes[0]
    assert st.decision_cutoff == "0.3"
    st.stage_classifier_enabled = "false"  # judge turned off in the UI
    s = ConfigState(providers=providers, routes=routes, model_extras=extras,
                    target_extras=t_extras, top_extras=top_extras)
    doc = tomllib.loads(generate_toml(s))
    assert "classifier" not in doc["routes"]["st"]
    assert "decision" not in doc["routes"]["st"]


# ---------------------------------------------------------------------------
# Unmodeled route types (kept opaque)
# ---------------------------------------------------------------------------

def test_unmodeled_route_type_roundtrips():
    routes, _p, _e, _t, _top, _dc, _dt, err = parse_routes_text(CONFIG)
    vg = next(r for r in routes if r.name == "vg")
    assert vg.type == "mystery_router" and vg.raw_type == "mystery_router" and vg.raw_mode == "verify"

    _out, doc = _roundtrip(CONFIG)
    vg2 = doc["routes"]["vg"]
    assert vg2["type"] == "mystery_router"
    assert vg2["mode"] == "verify"
    assert vg2["bounded_efficient"] is True
    assert vg2["breaker"] == {"failure_threshold": 3}
    # every target inside the targets table re-numbered to its model
    assert _model_of(doc, vg2["targets"]["efficient"]) == ("glm-4.7-air", "other")
    assert _model_of(doc, vg2["targets"]["capable"]) == ("glm-4.7", "vllm")
    assert _model_of(doc, vg2["targets"]["judge"]) == ("judge-model", "other")


def test_unmodeled_route_survives_ui_edit_round_trip(manager):
    """Editing an unmodeled-type route through the manager (form payload → upsert →
    generate) keeps the raw type/mode and the whole unmodeled body."""
    idx = next(i for i, r in enumerate(manager.state.routes) if r.name == "vg")
    d = route_to_dict(manager.state.routes[idx])
    d["context_window"] = "131072"  # what the form can actually edit
    res = manager.upsert_route(idx, d)
    assert res["ok"], res.get("error")

    vg = manager.state.routes[idx]
    assert vg.type == "mystery_router" and vg.raw_type == "mystery_router" and vg.raw_mode == "verify"
    doc = tomllib.loads(generate_toml(manager.state))
    out = doc["routes"]["vg"]
    assert out["type"] == "mystery_router" and out["mode"] == "verify"
    assert out["context_window"] == 131072
    assert out["breaker"] == {"failure_threshold": 3}
    assert _model_of(doc, out["targets"]["capable"]) == ("glm-4.7", "vllm")


def test_route_dict_roundtrip_keeps_raw_fields():
    routes, _p, _e, _t, _top, _dc, _dt, err = parse_routes_text(CONFIG)
    vg = next(r for r in routes if r.name == "vg")
    back = route_from_dict(route_to_dict(vg))
    assert back.type == "mystery_router" and back.raw_type == "mystery_router" and back.raw_mode == "verify"
    quick = next(r for r in routes if r.name == "quick")
    assert route_from_dict(route_to_dict(quick)).raw_type == ""


def test_form_coerced_type_cannot_rewrite_unmodeled_route(manager):
    """The form's type select has no option for the type and resubmits a coerced
    type; the stored opaque type and its body must survive anyway."""
    idx = next(i for i, r in enumerate(manager.state.routes) if r.name == "vg")
    d = route_to_dict(manager.state.routes[idx])
    d["type"] = "passthrough"  # what a select without the option sends
    d["raw_type"] = ""         # and a stale payload without the raw fields
    res = manager.upsert_route(idx, d)
    assert res["ok"], res.get("error")
    vg = manager.state.routes[idx]
    assert vg.type == "mystery_router" and vg.raw_type == "mystery_router" and vg.raw_mode == "verify"
    assert vg.extra.get("breaker") == {"failure_threshold": 3}


def test_modeled_routes_have_no_raw_fields():
    routes, _p, _e, _t, _top, _dc, _dt, err = parse_routes_text(CONFIG)
    quick = next(r for r in routes if r.name == "quick")
    assert quick.raw_type == "" and quick.raw_mode == ""
