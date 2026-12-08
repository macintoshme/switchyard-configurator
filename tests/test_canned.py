"""Canned responses: sidecar I/O, the synthetic provider and its TOML
surface, manager CRUD, the served-from-saved endpoint semantics, auth,
and the metrics text."""

import pytest

from switchyard_config import files
from switchyard_config.canned import (
    canned_responses_from_text,
    canned_responses_json,
)
from switchyard_config.constants import CANNED_API_KEY_ENV, CANNED_PROVIDER_NAME
from switchyard_config.kube import plan_seed_sync
from switchyard_config.models import CannedResponse, ConfigState, Provider
from switchyard_config.routes import (
    generate_toml,
    parse_routes_text,
    sync_canned_provider,
)

from configurator import canned as canned_mod
from configurator import state as state_mod
from configurator.state import ConfigManager


@pytest.fixture
def manager(monkeypatch, tmp_path):
    monkeypatch.setattr(state_mod, "is_switchyard_running", lambda: False)
    for name in ("ROUTES_TOML", "ROUTES_DRAFT", "ENV_DRAFT", "PROVIDER_META_FILE",
                 "PROVIDER_META_DRAFT", "CANNED_META_FILE", "CANNED_META_DRAFT"):
        monkeypatch.setattr(state_mod.C, name, tmp_path / name)
    # switchyard_config.files imports these names into its own namespace.
    for name in ("ROUTES_DRAFT", "ENV_DRAFT", "PROVIDER_META_DRAFT",
                 "CANNED_META_DRAFT"):
        monkeypatch.setattr(files, name, tmp_path / name)
    m = ConfigManager()
    m.load_errors = []
    return m


def _add_provider(m):
    r = m.upsert_provider(-1, {
        "name": "vllm", "endpoint": "http://vllm:8000/v1",
        "api_key_env": "", "api_key": "",
        "available_models": ["m-strong", "m-weak"],
        "selected_models": ["m-strong", "m-weak"],
        "max_retries": 2,
    })
    assert r["ok"], r.get("error")
    assert m.save()["ok"]  # persist so drafts start clean


# ---------------------------------------------------------------------------
# Sidecar serialization
# ---------------------------------------------------------------------------

def test_sidecar_round_trip():
    items = [
        CannedResponse(name="pii", model_id="switchyard/decline-pii",
                       message="No personal data, please."),
        CannedResponse(name="jailbreak", model_id="switchyard/decline-jailbreak",
                       message="I won't do that.", finish_reason="content_filter"),
    ]
    text = canned_responses_json(items)
    assert canned_responses_from_text(text) == items
    assert canned_responses_json([]) == ""
    assert canned_responses_from_text("") == []
    assert canned_responses_from_text("{not json") == []
    # Junk entries dropped; unknown finish reason sanitized to stop.
    junk = canned_responses_from_text(
        '{"responses": [{"name": "a", "message": "hi", "finish_reason": "weird"}, '
        '"nope", {"message": "nameless"}]}'
    )
    assert [c.name for c in junk] == ["a"]
    assert junk[0].finish_reason == "stop"


# ---------------------------------------------------------------------------
# Synthetic provider & generated TOML
# ---------------------------------------------------------------------------

def test_sync_canned_provider_lifecycle():
    st = ConfigState(
        providers=[Provider(name="vllm", endpoint="http://x/v1",
                            selected_models=["m"])],
        canned=[CannedResponse(name="pii", model_id="switchyard/decline-pii",
                               message="nope")],
    )
    sync_canned_provider(st)
    canned_p = next(p for p in st.providers if p.name == CANNED_PROVIDER_NAME)
    assert canned_p.selected_models == ["switchyard/decline-pii"]
    assert canned_p.max_retries == 0
    assert canned_p.api_key_env == ""  # no token env set in this test
    st.canned = []
    sync_canned_provider(st)
    assert CANNED_PROVIDER_NAME not in {p.name for p in st.providers}


def test_sync_sets_api_key_env_when_token_present(monkeypatch):
    monkeypatch.setenv(CANNED_API_KEY_ENV, "tok")
    st = ConfigState(canned=[CannedResponse(name="pii",
                                            model_id="m", message="x")])
    sync_canned_provider(st)
    canned_p = next(p for p in st.providers if p.name == CANNED_PROVIDER_NAME)
    assert canned_p.api_key_env == CANNED_API_KEY_ENV


def test_auto_passthrough_exposes_decline_with_permissive_caps():
    st = ConfigState(
        providers=[Provider(name="vllm", endpoint="http://x/v1",
                            selected_models=["m"])],
        canned=[CannedResponse(name="pii", model_id="switchyard/decline-pii",
                               message="nope")],
    )
    sync_canned_provider(st)
    from switchyard_config.routes import ensure_passthrough_routes
    st.routes.extend(ensure_passthrough_routes(st.routes, st.target_options()))
    toml = generate_toml(st)
    assert 'id = "switchyard/decline-pii"' in toml
    # The server treats omitted vision as false and 400s image requests
    # before dispatch; the canned passthrough must declare both caps.
    assert "tool_calling = true" in toml
    assert "vision = true" in toml

    routes, *_ , err = parse_routes_text(toml)
    assert err is None
    route = next(r for r in routes if r.id == "switchyard/decline-pii")
    assert route.extra.get("vision") is True
    assert route.extra.get("tool_calling") is True


# ---------------------------------------------------------------------------
# Manager CRUD
# ---------------------------------------------------------------------------

def test_crud_add_sync_and_remove(manager):
    _add_provider(manager)
    r = manager.upsert_canned(-1, {
        "name": "pii", "message": "No PII here.", "finish_reason": "stop",
    })
    assert r["ok"], r.get("error")
    row = r["state"]["canned"][0]
    assert row["model_id"] == "switchyard/decline-pii"  # defaulted from name
    # Direct exposure: the auto passthrough exists (hidden like other
    # auto routes, so it is not in custom_route_indices).
    assert any(r2["id"] == "switchyard/decline-pii" for r2 in r["state"]["routes"])
    assert "switchyard/decline-pii" not in [
        r["state"]["routes"][i]["id"] for i in r["state"]["custom_route_indices"]
    ]
    # Selectable as a route target.
    assert any(t["model"] == "switchyard/decline-pii" and t["canned"]
               for t in r["state"]["targets"])

    r2 = manager.delete_canned(0)
    assert r2["ok"], r2.get("error")
    assert r2["state"]["canned"] == []
    # The provider and its auto passthrough are gone after the sync.
    assert not [p for p in r2["state"]["providers"] if p["is_canned"]]
    assert not [rt for rt in r2["state"]["routes"]
                if rt["id"] == "switchyard/decline-pii"]


def test_crud_validation(manager):
    _add_provider(manager)
    bad = [
        ({"name": "", "message": "x"}, "required"),
        ({"name": "pii", "message": "  "}, "decline message is required"),
        ({"name": "pii", "model_id": "a|b", "message": "x"}, "'|'"),
        ({"name": "bad name", "message": "x"}, "may only contain"),
        ({"name": "pii", "message": "x" * 4001}, "too long"),
        ({"name": "pii", "message": "control \x07 char"}, "control characters"),
        ({"name": "pii", "message": "x", "finish_reason": "nope"}, "Finish reason"),
    ]
    for payload, frag in bad:
        r = manager.upsert_canned(-1, payload)
        assert not r["ok"] and frag.lower() in r["error"].lower(), (payload, r)
    # Collision with a model another provider serves.
    r = manager.upsert_canned(-1, {"name": "dup", "model_id": "m-strong",
                                   "message": "x"})
    assert not r["ok"] and "already served" in r["error"]
    # Duplicate names / ids among canned responses.
    assert manager.upsert_canned(-1, {"name": "dup", "message": "a"})["ok"]
    r = manager.upsert_canned(-1, {"name": "dup", "message": "b"})
    assert not r["ok"] and "already in use" in r["error"]


def test_rename_and_delete_guard_referencing_routes(manager):
    _add_provider(manager)
    assert manager.upsert_canned(-1, {
        "name": "pii", "model_id": "switchyard/decline-pii", "message": "x",
    })["ok"]
    # A custom route targeting the canned model protects the id.
    rr = state_mod.route_from_dict({
        "name": "guarded", "id": "switchyard/guarded",
        "type": "llm_classifier_capability",
        "classifier_target": "m-strong",
        "weak_target": "switchyard/decline-pii",
        "strong_target": "m-weak",
    })
    assert manager.upsert_route(-1, state_mod.route_to_dict(rr))["ok"]
    r = manager.upsert_canned(0, {"name": "pii", "model_id": "other-id",
                                  "message": "x"})
    assert not r["ok"] and "guarded" in r["error"]
    r = manager.delete_canned(0)
    assert not r["ok"] and "guarded" in r["error"]


# ---------------------------------------------------------------------------
# Endpoint semantics (pure core; no HTTP client needed)
# ---------------------------------------------------------------------------

def test_endpoint_serves_saved_config_only(manager, monkeypatch):
    monkeypatch.delenv(CANNED_API_KEY_ENV, raising=False)
    monkeypatch.setattr(canned_mod, "manager", manager)
    _add_provider(manager)
    assert manager.upsert_canned(-1, {
        "name": "drafty", "model_id": "switchyard/decline-drafty",
        "message": "draft text",
    })["ok"]
    # Edited but not saved: the live endpoint must not know it yet.
    canned_mod.manager.saved_canned = manager.saved_canned
    status, payload = canned_mod.handle_completion(
        {"model": "switchyard/decline-drafty"})
    assert status == 404 and payload["error"]["code"] == "model_not_found"
    assert manager.save()["ok"]
    canned_mod.manager.saved_canned = manager.saved_canned
    status, payload = canned_mod.handle_completion(
        {"model": "switchyard/decline-drafty"})
    assert status == 200
    assert payload["choices"][0]["message"]["content"] == "draft text"
    assert payload["choices"][0]["finish_reason"] == "stop"
    assert payload["usage"]["total_tokens"] == 0


def test_endpoint_never_echoes_prompt(manager, monkeypatch):
    monkeypatch.delenv(CANNED_API_KEY_ENV, raising=False)
    manager.saved_canned = [CannedResponse(
        name="pii", model_id="switchyard/decline-echo", message="declined.")]
    canned_mod.manager.saved_canned = manager.saved_canned
    status, payload = canned_mod.handle_completion({
        "model": "switchyard/decline-echo",
        "messages": [{"role": "user", "content": "ssn 123-45-6789 secret"}],
    })
    assert status == 200
    assert "123-45-6789" not in str(payload) and "secret" not in str(payload)


def test_endpoint_stream_shape():
    c = CannedResponse(name="s", model_id="m-s", message="declined.",
                       finish_reason="content_filter")
    events = list(canned_mod.sse_events(c))
    assert len(events) == 4 and events[-1] == "data: [DONE]\n\n"
    import json as _json
    frames = [_json.loads(e[len("data: "):]) for e in events[:-1]]
    assert frames[0]["choices"][0]["delta"]["role"] == "assistant"
    assert frames[1]["choices"][0]["delta"]["content"] == "declined."
    assert frames[2]["choices"][0]["finish_reason"] == "content_filter"
    assert all(f["object"] == "chat.completion.chunk" for f in frames)


def test_auth_compares_token_when_configured(monkeypatch):
    monkeypatch.setenv(CANNED_API_KEY_ENV, "expected-token")
    assert canned_mod.auth_ok("Bearer expected-token")
    assert not canned_mod.auth_ok("Bearer wrong")
    assert not canned_mod.auth_ok("expected-token")  # no scheme
    assert not canned_mod.auth_ok("")
    monkeypatch.delenv(CANNED_API_KEY_ENV)
    assert canned_mod.auth_ok("")  # auth disabled


def test_metrics_and_models_from_state(manager, monkeypatch):
    monkeypatch.delenv(CANNED_API_KEY_ENV, raising=False)
    monkeypatch.setattr(canned_mod, "manager", manager)
    manager.saved_canned = [CannedResponse(name="met",
                                           model_id="switchyard/decline-met",
                                           message="no.")]
    assert [d["id"] for d in canned_mod.models()["data"]] == \
        ["switchyard/decline-met"]
    canned_mod.handle_completion({"model": "switchyard/decline-met"})
    body = canned_mod.metrics().body.decode()
    assert "# TYPE switchyard_canned_responses_total counter" in body
    assert 'switchyard_canned_responses_total{model="switchyard/decline-met"}' in body


# ---------------------------------------------------------------------------
# Drafts, save persistence, seed sync
# ---------------------------------------------------------------------------

def test_canned_edits_count_as_unsaved_and_discard_reverts(manager):
    _add_provider(manager)
    assert manager.has_unsaved_changes() is False
    assert manager.upsert_canned(-1, {"name": "d", "message": "x"})["ok"]
    assert manager.has_unsaved_changes() is True
    r = manager.discard_draft()
    assert r["ok"] and r["had_changes"]
    assert r["state"]["canned"] == []
    assert manager.has_unsaved_changes() is False


def test_save_writes_sidecar_and_reload_recovers(manager):
    _add_provider(manager)
    assert manager.upsert_canned(-1, {
        "name": "pii", "message": "saved decline",
        "finish_reason": "content_filter",
    })["ok"]
    assert manager.save()["ok"]
    assert (state_mod.C.CANNED_META_FILE).exists()
    m2 = ConfigManager()
    rows = [(c.name, c.model_id, c.message, c.finish_reason)
            for c in m2.state.canned]
    assert rows == [("pii", "switchyard/decline-pii", "saved decline",
                     "content_filter")]
    assert m2.saved_canned == m2.state.canned or [
        c.__dict__ for c in m2.saved_canned] == [
        c.__dict__ for c in m2.state.canned]


def test_plan_seed_sync_carries_canned_key():
    seed = {"routes.toml": "x", "canned_responses.json": "CANNED"}
    runtime = {"data": {"routes.toml": "old"},
               "metadata": {"annotations": {
                   "switchyard.nvidia.com/seed-checksum": "stale"}}}
    plan = plan_seed_sync(seed, runtime)
    assert plan["action"] == "sync"
    assert plan["data"]["canned_responses.json"] == "CANNED"
    # A seed without the key removes a stale runtime sidecar on sync.
    plan2 = plan_seed_sync({"routes.toml": "y"}, runtime)
    assert plan2["action"] == "sync"
    assert plan2["data"]["canned_responses.json"] is None
