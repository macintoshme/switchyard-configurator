"""Two providers serving the same model id.

Each provider's copy of a shared model must be its own, individually
selectable route target, and the config must round-trip without collapsing
them back into one target.

The switchyard server keeps exactly one target per (llm client, model id)
pair (crates/switchyard-server/src/config.rs) and drops the rest. Offering
the same model via *several* providers is therefore legal and expected;
the defect is referencing the *same* (provider, model) pair under two
spellings (bare vs qualified), which emits duplicate target tables and
silently loses the dropped copy's extra_body. The configurator blocks that
shape and offers one-click consolidation (see the duplicate-ref tests
below).
"""

import pytest
from switchyard_config.models import (
    ConfigState,
    Provider,
    Route,
    parse_ref,
    qualify_ref,
)
from switchyard_config.routes import generate_toml, parse_routes_text, ensure_passthrough_routes

from configurator import state as state_mod


def _shared_state():
    pa = Provider(name="prod", display_name="Prod", endpoint="http://a/v1")
    pa.selected_models = ["GLM-5.2", "OnlyA"]
    pb = Provider(name="staging", display_name="Staging", endpoint="http://b/v1")
    pb.selected_models = ["GLM-5.2", "OnlyB"]
    return pa, pb


def test_generate_toml_emits_one_target_per_provider():
    pa, pb = _shared_state()
    s = ConfigState(
        providers=[pa, pb],
        routes=[
            Route(name="lb", id="switchyard/lb", type="random",
                  targets=[qualify_ref("prod", "GLM-5.2"),
                           qualify_ref("staging", "GLM-5.2")]),
        ],
    )
    text = generate_toml(s)
    # Two targets for the shared model, each pinned to a different provider.
    assert text.count("GLM-5.2") >= 2
    assert 'id = "GLM-5.2"' in text
    # Each target table carries its own llm_client.
    lines = [l.strip() for l in text.splitlines()]
    ids = [i for i, l in enumerate(lines) if l == 'id = "GLM-5.2"']
    clients = []
    for pos in ids:
        for l in lines[pos + 1:]:
            if l.startswith("llm_client"):
                clients.append(l)
                break
    assert clients == ['llm_client = "prod"', 'llm_client = "staging"']
    # The random route references both targets.
    assert "switchyard/lb" in text


def test_roundtrip_keeps_both_providers():
    pa, pb = _shared_state()
    route = Route(name="lb", id="switchyard/lb", type="random",
                  targets=[qualify_ref("prod", "GLM-5.2"),
                           qualify_ref("staging", "GLM-5.2")])
    s = ConfigState(providers=[pa, pb], routes=[route])
    text = generate_toml(s)
    routes, providers, extras, _, _, _, _, err = parse_routes_text(text)
    assert err is None
    out = {r.name: r for r in routes}["lb"]
    assert out.targets == [qualify_ref("prod", "GLM-5.2"),
                           qualify_ref("staging", "GLM-5.2")]
    # model_extras keys are provider-qualified for shared models.
    assert extras.get(qualify_ref("prod", "GLM-5.2")) is None


def test_target_options_exposes_both_copies():
    pa, pb = _shared_state()
    s = ConfigState(providers=[pa, pb], routes=[])
    opts = {o["ref"]: o for o in s.target_options()}
    assert opts[qualify_ref("prod", "GLM-5.2")]["ambiguous"] is True
    assert opts[qualify_ref("staging", "GLM-5.2")]["ambiguous"] is True
    assert opts[qualify_ref("prod", "GLM-5.2")]["model"] == "GLM-5.2"
    # Unique models keep bare refs.
    assert opts["OnlyA"]["ambiguous"] is False
    assert opts["OnlyB"]["ambiguous"] is False


def test_ambiguous_models_get_no_auto_passthrough():
    pa, pb = _shared_state()
    s = ConfigState(providers=[pa, pb], routes=[])
    new = ensure_passthrough_routes([], s.target_options())
    ids = {r.id for r in new}
    # Shared GLM-5.2 needs an explicit (qualified) route, not a bare passthrough.
    assert "GLM-5.2" not in ids
    assert "OnlyA" in ids and "OnlyB" in ids


def test_parse_ref():
    assert parse_ref(qualify_ref("prod", "GLM-5.2")) == ("prod", "GLM-5.2")
    assert parse_ref("GLM-5.2") is None
    assert parse_ref("prod|") is None
    assert parse_ref("|GLM") is None


# ---------------------------------------------------------------------------
# Manager-level integration (snapshot targets + models list)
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
    m.load_errors = []
    return m


def test_snapshot_targets(manager):
    pa, pb = _shared_state()
    manager.state = ConfigState(providers=[pa, pb], routes=[])
    snap = manager.snapshot()
    refs = [t["ref"] for t in snap["targets"]]
    assert qualify_ref("prod", "GLM-5.2") in refs
    assert qualify_ref("staging", "GLM-5.2") in refs
    assert "OnlyA" in refs and "OnlyB" in refs
    # Models tab lists one row per provider for the shared model.
    rows = [(m["provider"], m["model"]) for m in snap["models"]]
    assert ("prod", "GLM-5.2") in rows
    assert ("staging", "GLM-5.2") in rows


def test_set_model_extras_per_provider(manager):
    pa, pb = _shared_state()
    manager.state = ConfigState(providers=[pa, pb], routes=[])
    r = manager.set_model_extras(
        qualify_ref("prod", "GLM-5.2"), {"supports_images": True}
    )
    assert r["ok"], r.get("error")
    r = manager.set_model_extras(
        qualify_ref("staging", "GLM-5.2"), {"supports_images": False}
    )
    assert r["ok"], r.get("error")
    assert manager.state.model_extras[qualify_ref("prod", "GLM-5.2")] == {
        "supports_images": True
    }
    assert manager.state.model_extras[qualify_ref("staging", "GLM-5.2")] == {
        "supports_images": False
    }


# ---------------------------------------------------------------------------
# Duplicate target refs: the server keeps one target per (provider, model)
# pair and drops the rest (losing their extra_body). The configurator must
# block configs where the same pair is spelled two ways, and offer
# one-click consolidation.
# ---------------------------------------------------------------------------

def _colliding_state():
    """A passthrough with a stale bare ref plus a random route using the
    qualified spelling — the same (prod, GLM-5.2) pair two ways."""
    pa, pb = _shared_state()
    return ConfigState(
        providers=[pa, pb],
        routes=[
            Route(name="passthrough", id="switchyard/glm", type="passthrough",
                  target="GLM-5.2"),  # bare -> resolves to prod (first provider)
            Route(name="lb", id="switchyard/lb", type="random",
                  targets=[qualify_ref("prod", "GLM-5.2"),
                           qualify_ref("staging", "GLM-5.2")],
                  weights="1.0, 1.0"),
        ],
    )


def test_upsert_flags_cross_route_collision(manager):
    pa, pb = _shared_state()
    manager.state = ConfigState(
        providers=[pa, pb],
        routes=[Route(name="passthrough", id="switchyard/glm",
                      type="passthrough", target=qualify_ref("prod", "GLM-5.2"))],
    )
    r = manager.upsert_route(
        -1,
        {
            "name": "lb", "id": "switchyard/lb", "type": "passthrough",
            "target": "GLM-5.2",  # bare spelling of the same (provider, model)
        },
    )
    assert not r["ok"]
    assert "keeps only one target per (provider, model)" in r["error"]
    assert r["fix"] == {"action": "normalize-refs"}
    # The offending route must not have been added.
    assert len(manager.state.routes) == 1


def test_upsert_flags_intra_route_collision(manager):
    pa, pb = _shared_state()
    manager.state = ConfigState(providers=[pa, pb], routes=[])
    r = manager.upsert_route(
        -1,
        {
            "name": "lb", "id": "switchyard/lb", "type": "random",
            "targets": ["GLM-5.2", qualify_ref("prod", "GLM-5.2")],
            "weights": "1.0, 1.0",
        },
    )
    assert not r["ok"]
    assert "same (provider, model) twice" in r["error"]
    assert manager.state.routes == []


def test_same_model_across_providers_still_legal(manager):
    pa, pb = _shared_state()
    manager.state = ConfigState(providers=[pa, pb], routes=[])
    # One model via two providers: legal, each pair referenced once.
    r = manager.upsert_route(
        -1,
        {
            "name": "lb", "id": "switchyard/lb", "type": "random",
            "targets": [qualify_ref("prod", "GLM-5.2"),
                        qualify_ref("staging", "GLM-5.2")],
            "weights": "1.0, 1.0",
        },
    )
    assert r["ok"], r.get("error")
    # Routes may share the same target as long as they spell it the same way.
    r2 = manager.upsert_route(
        -1,
        {
            "name": "lb2", "id": "switchyard/lb2", "type": "random",
            "targets": [qualify_ref("staging", "GLM-5.2"), "OnlyA"],
            "weights": "1.0, 1.0",
        },
    )
    assert r2["ok"], r2.get("error")


def test_upsert_flags_cross_route_collision_random(manager):
    """A random route reusing a pair another route spells differently is the
    shape that emitted duplicate target tables (the live gemma incident)."""
    pa, pb = _shared_state()
    manager.state = ConfigState(
        providers=[pa, pb],
        routes=[Route(name="passthrough", id="switchyard/glm",
                      type="passthrough", target=qualify_ref("prod", "GLM-5.2"))],
    )
    r = manager.upsert_route(
        -1,
        {
            "name": "lb", "id": "switchyard/lb", "type": "random",
            "targets": ["GLM-5.2", qualify_ref("staging", "GLM-5.2")],
            "weights": "1.0, 1.0",
        },
    )
    assert not r["ok"]
    assert "keeps only one target per (provider, model)" in r["error"]
    assert r["fix"] == {"action": "normalize-refs"}


def test_save_blocks_duplicate_target_refs(manager):
    manager.state = _colliding_state()
    r = manager.save()
    assert not r["ok"]
    assert r.get("title") == "Duplicate Targets"
    assert "keeps only one target per (provider, model)" in r["error"]
    assert r["fix"] == {"action": "normalize-refs"}


def test_normalize_refs_then_save(manager):
    manager.state = _colliding_state()
    r = manager.normalize_refs()
    assert r["ok"], r.get("error")
    # Both routes now spell the pair the same way (canonical = qualified,
    # since the model is ambiguous).
    assert manager.state.routes[0].target == qualify_ref("prod", "GLM-5.2")
    assert manager.state.routes[1].targets == [
        qualify_ref("prod", "GLM-5.2"),
        qualify_ref("staging", "GLM-5.2"),
    ]
    s = manager.save()
    assert s["ok"], s.get("error")
    text = generate_toml(manager.state)
    # Exactly one target table per (provider, model) pair.
    assert text.count('id = "GLM-5.2"') == 2


def test_normalize_refs_dedupes_random_targets(manager):
    pa, pb = _shared_state()
    manager.state = ConfigState(
        providers=[pa, pb],
        routes=[
            Route(name="lb", id="switchyard/lb", type="random",
                  targets=["GLM-5.2",
                           qualify_ref("prod", "GLM-5.2"),
                           qualify_ref("staging", "GLM-5.2")],
                  weights="1.0, 1.0, 1.0"),
        ],
    )
    r = manager.normalize_refs()
    assert r["ok"], r.get("error")
    rt = manager.state.routes[0]
    assert rt.targets == [
        qualify_ref("prod", "GLM-5.2"),
        qualify_ref("staging", "GLM-5.2"),
    ]
    # The weight of the dropped (duplicate) entry is trimmed with it.
    assert [w.strip() for w in rt.weights.split(",")] == ["1.0", "1.0"]


def test_normalize_refs_refuses_clean_state(manager):
    pa, pb = _shared_state()
    manager.state = ConfigState(
        providers=[pa, pb],
        routes=[
            Route(name="ok", id="switchyard/ok", type="random",
                  targets=["OnlyA", qualify_ref("staging", "OnlyB")],
                  weights="1.0, 1.0"),
        ],
    )
    r = manager.normalize_refs()
    assert not r["ok"]
    assert manager.state.routes[0].targets == [
        "OnlyA", qualify_ref("staging", "OnlyB")
    ]


def test_serializer_dedupes_bare_and_qualified():
    """Even if a colliding state slips past validation, the generated
    routes.toml must carry one target table per (provider, model) pair."""
    pa, pb = _shared_state()
    s = ConfigState(
        providers=[pa, pb],
        routes=[
            Route(name="a", id="switchyard/a", type="passthrough",
                  target="GLM-5.2"),
            Route(name="b", id="switchyard/b", type="passthrough",
                  target=qualify_ref("prod", "GLM-5.2")),
        ],
    )
    text = generate_toml(s)
    assert text.count('id = "GLM-5.2"') == 1
    # Both routes point at the same target name.
    import re
    ta = re.search(r'\[routes\.a\].*?target = "(\w+)"', text, re.S)
    tb = re.search(r'\[routes\.b\].*?target = "(\w+)"', text, re.S)
    assert ta and tb and ta.group(1) == tb.group(1)