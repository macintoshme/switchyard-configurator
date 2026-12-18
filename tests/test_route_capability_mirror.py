"""Capability mirroring: the Models-tab capability selects also write the
route-level keys the switchyard server enforces and publishes
(vision / tool_calling / reasoning_levels on the model's passthrough
route). The old v0.4 boolean ``reasoning`` key was removed upstream and
must never be emitted - a route carrying it fails to parse and the server
refuses to start."""

import pytest
from switchyard_config.models import ConfigState, Provider, Route
from switchyard_config.routes import generate_toml, parse_routes_text

from configurator import state as state_mod

MODEL = "GLM-5.3"


def _state_with_model(target=None, extra_route=None):
    prov = Provider(name="arc", endpoint="http://example")
    prov.selected_models = [MODEL]
    route = Route(
        name="m", id=MODEL, type="passthrough",
        target=target if target is not None else MODEL,
    )
    if extra_route:
        route.extra = dict(extra_route)
    return ConfigState(providers=[prov], routes=[route])


@pytest.fixture
def manager(monkeypatch, tmp_path):
    monkeypatch.setattr(state_mod, "is_switchyard_running", lambda: False)
    monkeypatch.setattr(state_mod.C, "ROUTES_TOML", tmp_path / "routes.toml")
    monkeypatch.setattr(state_mod.C, "ROUTES_DRAFT", tmp_path / "routes.toml.draft")
    monkeypatch.setattr(state_mod.C, "ENV_DRAFT", tmp_path / ".env.draft")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_FILE", tmp_path / "provider_meta.json")
    monkeypatch.setattr(state_mod.C, "PROVIDER_META_DRAFT", tmp_path / "provider_meta.json.draft")
    m = state_mod.ConfigManager()
    m.state = _state_with_model()
    m.load_errors = []
    return m


def _route(m):
    return m.state.routes[0]


# ---------------------------------------------------------------------------
# Mirroring of the tri-state selects
# ---------------------------------------------------------------------------

def test_allow_writes_true_keys(manager):
    r = manager.set_model_extras(MODEL, {
        "supports_images": False, "supports_tools": True,
        "supports_reasoning_effort": True,
    })
    assert r["ok"], r.get("error")
    assert "route" in r["notification"]
    assert _route(manager).extra == {"vision": False, "tool_calling": True}


def test_unset_removes_route_keys(manager):
    manager.set_model_extras(MODEL, {"supports_images": True, "supports_tools": True})
    assert _route(manager).extra == {"vision": True, "tool_calling": True}
    manager.set_model_extras(MODEL, {})
    assert _route(manager).extra == {}


def test_non_bool_capability_value_leaves_route_untouched(manager):
    manager.set_model_extras(MODEL, {"supports_images": "yes"})
    assert "vision" not in _route(manager).extra


def test_reasoning_block_writes_empty_levels(manager):
    manager.set_model_extras(MODEL, {"supports_reasoning_effort": False})
    assert _route(manager).extra["reasoning_levels"] == []


def test_reasoning_allow_clears_only_a_blocking_list(manager):
    # A curated effort list survives repeated saves; it is not flattened
    # into a boolean, and never re-written as the removed `reasoning` key.
    manager.state.routes[0].extra["reasoning_levels"] = ["low", "high", "max", "none"]
    manager.set_model_extras(MODEL, {"supports_reasoning_effort": True})
    assert _route(manager).extra["reasoning_levels"] == ["low", "high", "max", "none"]
    manager.set_model_extras(MODEL, {})
    assert _route(manager).extra["reasoning_levels"] == ["low", "high", "max", "none"]
    # Block, then allow again: the empty list is cleared back to accept-any.
    manager.set_model_extras(MODEL, {"supports_reasoning_effort": False})
    assert _route(manager).extra["reasoning_levels"] == []
    manager.set_model_extras(MODEL, {"supports_reasoning_effort": True})
    assert "reasoning_levels" not in _route(manager).extra


def test_qualified_ref_matches_qualified_target():
    manager_state = _state_with_model(target=f"arc|{MODEL}")
    prov2 = Provider(name="zeus", endpoint="http://other:1234/v1")
    prov2.selected_models = [MODEL]
    manager_state.providers.append(prov2)
    m = state_mod.ConfigManager()
    m.state = manager_state
    m.load_errors = []
    ref = manager_state.canonical_ref("arc", MODEL)
    assert "|" in ref  # shared model: only the qualified ref is canonical
    assert m._mirror_route_caps(ref, {"supports_images": False}) == 1
    assert manager_state.routes[0].extra["vision"] is False
    # The other provider's qualified ref does not match arc's target.
    ref2 = manager_state.canonical_ref("zeus", MODEL)
    assert m._mirror_route_caps(ref2, {"supports_images": False}) == 0
    # A bare ref matches a qualified target (lenient: bare means unique).
    assert m._mirror_route_caps(MODEL, {"supports_tools": True}) == 1
    assert manager_state.routes[0].extra["tool_calling"] is True


def test_non_passthrough_routes_are_not_mirrored(manager):
    router = Route(name="rnd", id="switchyard/rnd", type="random",
                   targets=[MODEL], weights="")
    manager.state.routes.append(router)
    manager.set_model_extras(MODEL, {"supports_tools": True})
    assert router.extra == {}
    assert _route(manager).extra == {"tool_calling": True}


def test_snapshot_exposes_route_caps(manager):
    manager.set_model_extras(MODEL, {"supports_images": False, "supports_tools": True})
    row = next(m for m in manager.snapshot()["models"] if m["model"] == MODEL)
    assert row["route_caps"] == {
        "vision": False, "tool_calling": True, "reasoning_levels": None,
    }
    # No passthrough route -> None (nothing advertised on).
    manager.state.routes.clear()
    row = next(m for m in manager.snapshot()["models"] if m["model"] == MODEL)
    assert row["route_caps"] is None


# ---------------------------------------------------------------------------
# TOML round-trip of the route-level capability keys
# ---------------------------------------------------------------------------

def test_capability_keys_roundtrip_through_toml():
    s = _state_with_model(extra_route={
        "vision": False, "tool_calling": True,
        "reasoning_levels": ["low", "high", "max", "none"],
    })
    text = generate_toml(s)
    assert "reasoning_levels" in text
    assert "reasoning = " not in text  # the removed upstream key
    routes, _, _, _, _, _, _, err = parse_routes_text(text)
    assert err is None
    assert routes[0].extra == {
        "vision": False, "tool_calling": True,
        "reasoning_levels": ["low", "high", "max", "none"],
    }
