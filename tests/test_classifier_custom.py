"""Custom classifier routes (llm_classifier mode = custom) against the v0.4+
server schema: judge and routing groups live in [routes.<name>.models] with
group names == model ids (the target_selector vocabulary). The deployed
server rejects the legacy flat `targets` field outright."""

from switchyard_config.models import ConfigState, Provider, Route
from switchyard_config.routes import generate_toml, parse_routes_text

BASE_PROVIDERS = [
    Provider(name="vllm", endpoint="http://v/v1",
             available_models=["qwen-flash"], selected_models=["qwen-flash"]),
    Provider(name="canned", endpoint="http://c/canned/v1",
             available_models=["switchyard/decline-secrets"],
             selected_models=["switchyard/decline-secrets"]),
]

SCHEMA = (
    '{"type":"object","properties":{"decision":{"type":"object",'
    '"properties":{"target":{"type":"string","enum:'
    '["qwen-flash","switchyard/decline-secrets"]}},"required":["target"]}}}'
)


def _custom_route() -> Route:
    return Route(
        name="secretguard", id="switchyard/secret-guard",
        type="llm_classifier_custom",
        classifier_target="qwen-flash",
        targets=["qwen-flash", "switchyard/decline-secrets"],
        default_target="qwen-flash",
        prompt="Detect secrets in the request.",
        response_schema=SCHEMA,
        policy_selector="/decision/target",
        policy_type="target_selector",
    )


def _state() -> ConfigState:
    return ConfigState(providers=[Provider(**{k: v for k, v in p.__dict__.items()})
                                  for p in BASE_PROVIDERS],
                       routes=[_custom_route()])


def _parse(toml: str):
    routes, providers, *_rest, err = parse_routes_text(toml)
    assert err is None, err
    return routes, providers


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

def test_custom_emits_models_groups_not_flat_targets():
    import tomllib
    toml = generate_toml(_state())
    assert 'mode = "custom"' in toml
    doc = tomllib.loads(toml)
    route = doc["routes"]["secretguard"]
    # Legacy fields the deployed server rejects / ignores must be gone.
    assert "targets" not in route
    assert "classifier_target" not in route
    # Group names are the model ids; judge and any are the fixed keys.
    assert route["models"] == {
        "judge": ["target_0"],
        "qwen-flash": ["target_0"],
        "switchyard/decline-secrets": ["target_1"],
        "any": ["target_0", "target_1"],
    }
    # default_target names a GROUP, not a target table.
    assert route["default_target"] == "qwen-flash"
    assert route["policy"] == {"type": "target_selector",
                               "selector": "/decision/target"}


def test_custom_recent_turn_window_survives_save():
    # The judge's windowed path is what lets a custom classifier see
    # assistant/tool traffic (where injected instructions hide). The field
    # must survive a configurator save, or every UI edit silently strips it.
    import tomllib
    state = _state()
    state.routes[0].recent_turn_window = "30"
    toml = generate_toml(state)
    doc = tomllib.loads(toml)
    assert doc["routes"]["secretguard"]["recent_turn_window"] == 30
    routes, providers = _parse(toml)
    assert routes[0].recent_turn_window == "30"
    toml2 = generate_toml(ConfigState(providers=providers, routes=routes))
    assert toml2 == toml


def test_custom_round_trip_stable():
    state = _state()
    toml1 = generate_toml(state)
    routes, providers = _parse(toml1)
    r = routes[0]
    assert r.type == "llm_classifier_custom"
    assert r.classifier_target == "qwen-flash"
    assert r.targets == ["qwen-flash", "switchyard/decline-secrets"]
    assert r.default_target == "qwen-flash"
    assert r.response_schema == SCHEMA
    assert r.policy_selector == "/decision/target"
    toml2 = generate_toml(ConfigState(providers=providers, routes=routes))
    assert toml1 == toml2


def test_custom_parses_handwritten_groups():
    # Group names are arbitrary labels; the first entry of each group is
    # the serving model. default_target references a group name.
    toml = """
schema_version = 1

[llm_clients.vllm]
base_url = "http://v/v1"

[targets.j]
id = "qwen-flash"
llm_client = "vllm"

[targets.a]
id = "qwen-flash"
llm_client = "vllm"

[targets.d]
id = "switchyard/decline-secrets"
llm_client = "vllm"

[routes.guard]
id = "guard"
type = "llm_classifier"
mode = "custom"
default_target = "answer"
prompt = "judge"
response_schema = '{"type":"object"}'

[routes.guard.models]
judge = ["j"]
answer = ["a"]
decline = ["d"]
any = ["a", "d"]

[routes.guard.policy]
type = "target_selector"
selector = "/decision/target"
"""
    routes, _ = _parse(toml)
    r = routes[0]
    assert r.classifier_target == "qwen-flash"
    assert r.targets == ["qwen-flash", "switchyard/decline-secrets"]
    # default_target = group "answer" resolves to that group's first model,
    # which is indistinguishable from the other qwen-flash reference.
    assert r.default_target in ("qwen-flash", "vllm|qwen-flash")
    assert r.policy_selector == "/decision/target"


def test_legacy_flat_custom_still_parses():
    # Old configurator output (flat targets + classifier_target) loads so
    # stale configs survive; the next save rewrites it to the models form.
    toml = """
schema_version = 1

[llm_clients.vllm]
base_url = "http://v/v1"

[targets.t0]
id = "qwen-flash"
llm_client = "vllm"

[targets.t1]
id = "switchyard/decline-secrets"
llm_client = "vllm"

[routes.guard]
id = "guard"
type = "llm_classifier"
mode = "custom"
classifier_target = "t0"
targets = ["t0", "t1"]
default_target = "t0"

[routes.guard.policy]
type = "target_selector"
selector = "/decision/target"
"""
    routes, providers = _parse(toml)
    r = routes[0]
    assert r.targets == ["qwen-flash", "switchyard/decline-secrets"]
    assert r.classifier_target == "qwen-flash"
    out = generate_toml(ConfigState(providers=providers, routes=routes))
    assert "[routes.guard.models]" in out
    assert "\ntargets = " not in out


# ---------------------------------------------------------------------------
# Validation (manager path)
# ---------------------------------------------------------------------------

def _manager_for_custom(monkeypatch, tmp_path):
    from configurator import state as state_mod
    from switchyard_config import files
    monkeypatch.setattr(state_mod, "is_switchyard_running", lambda: False)
    for name in ("ROUTES_TOML", "ROUTES_DRAFT", "ENV_DRAFT", "PROVIDER_META_FILE",
                 "PROVIDER_META_DRAFT", "CANNED_META_FILE", "CANNED_META_DRAFT"):
        monkeypatch.setattr(state_mod.C, name, tmp_path / name)
    for name in ("ROUTES_DRAFT", "ENV_DRAFT", "PROVIDER_META_DRAFT",
                 "CANNED_META_DRAFT"):
        monkeypatch.setattr(files, name, tmp_path / name)
    return state_mod.ConfigManager()


def _custom_payload(**over):
    payload = {
        "name": "secretguard", "id": "switchyard/secret-guard",
        "type": "llm_classifier_custom",
        "classifier_target": "qwen-flash",
        "targets": ["qwen-flash", "switchyard/decline-secrets"],
        "default_target": "qwen-flash",
        "prompt": "Detect secrets.", "response_schema": SCHEMA,
        "policy_selector": "/decision/target",
    }
    payload.update(over)
    return payload


def test_custom_validation_rules(monkeypatch, tmp_path):
    from configurator.state import route_from_dict, route_to_dict
    m = _manager_for_custom(monkeypatch, tmp_path)
    for p in BASE_PROVIDERS:
        assert m.upsert_provider(-1, {
            "name": p.name, "endpoint": p.endpoint,
            "available_models": p.available_models,
            "selected_models": p.selected_models,
        })["ok"]

    good = route_from_dict(_custom_payload())
    assert m.upsert_route(-1, route_to_dict(good))["ok"]

    r = route_from_dict(_custom_payload(default_target="nobody"))
    res = m.upsert_route(0, route_to_dict(r))
    assert not res["ok"] and "one of the" in res["error"]

    r = route_from_dict(_custom_payload(targets=["judge", "switchyard/decline-secrets"]))
    res = m.upsert_route(0, route_to_dict(r))
    assert not res["ok"] and "reserved" in res["error"]

    # Two providers serving the same id: group names would collide.
    assert m.upsert_provider(-1, {
        "name": "vllm2", "endpoint": "http://v2/v1",
        "available_models": ["qwen-flash"], "selected_models": ["qwen-flash"],
    })["ok"]
    r = route_from_dict(_custom_payload(targets=["qwen-flash", "vllm2|qwen-flash"]))
    res = m.upsert_route(0, route_to_dict(r))
    assert not res["ok"] and "distinct model" in res["error"]
