"""Route-level context_window: the token count the switchyard server
advertises as data[].context_length in GET /v1/models.

Covers the routes.toml round-trip (all route types), validation, the
manager surface (per-model set via the Models tab, refresh auto-apply,
snapshot rows) and the best-effort provider detection in
switchyard_config.endpoints.fetch_model_contexts.
"""

import pytest
from switchyard_config import endpoints
from switchyard_config.models import ConfigState, Provider, Route
from switchyard_config.routes import generate_toml, parse_routes_text

from configurator import state as state_mod


def _state_with_model(model="Qwen3.8-27B-FP8", context_window=""):
    prov = Provider(name="vllm", endpoint="http://example/v1")
    prov.selected_models = [model]
    route = Route(
        name="m", id=model, type="passthrough", target=model,
        context_window=context_window,
    )
    return ConfigState(providers=[prov], routes=[route])


# ---------------------------------------------------------------------------
# TOML round-trip
# ---------------------------------------------------------------------------

def test_context_window_roundtrip():
    s = _state_with_model(context_window="262144")
    text = generate_toml(s)
    assert "context_window = 262144" in text
    routes, providers, extras, _, _, _, _, err = parse_routes_text(text)
    assert err is None
    assert routes[0].context_window == "262144"


def test_context_window_omitted_when_blank():
    s = _state_with_model()
    text = generate_toml(s)
    assert "context_window" not in text
    routes, _, _, _, _, _, _, err = parse_routes_text(text)
    assert err is None
    assert routes[0].context_window == ""


def test_context_window_on_non_passthrough_route():
    """context_window is a common route key - random routes advertise it too."""
    prov = Provider(name="vllm", endpoint="http://example/v1")
    prov.selected_models = ["a", "b"]
    route = Route(
        name="rnd", id="switchyard/rnd", type="random",
        targets=["a", "b"], context_window="131072",
    )
    s = ConfigState(providers=[prov], routes=[route])
    text = generate_toml(s)
    assert "context_window = 131072" in text
    routes, _, _, _, _, _, _, err = parse_routes_text(text)
    assert err is None
    assert routes[0].type == "random"
    assert routes[0].context_window == "131072"


def test_parse_hand_written_context_window():
    text = """
schema_version = 1

[llm_clients.vllm]
format = "openai_chat"
base_url = "http://192.168.42.155:8000/v1"

[targets.target_0]
id = "Qwen3.8-27B-FP8"
llm_client = "vllm"

[routes.default]
id = "Qwen3.8-27B-FP8"
type = "passthrough"
target = "target_0"
context_window = 200000
"""
    routes, _, _, _, _, _, _, err = parse_routes_text(text)
    assert err is None
    assert routes[0].context_window == "200000"


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["", "1", "262144"])
def test_validate_route_context_window_ok(value):
    s = _state_with_model()
    route = Route(name="x", id="switchyard/x", type="passthrough",
                  target="Qwen3.8-27B-FP8", context_window=value)
    assert state_mod.validate_route(route, s, -1) is None


@pytest.mark.parametrize("value", ["abc", "0", "-5", "1.5"])
def test_validate_route_context_window_rejected(value):
    s = _state_with_model()
    route = Route(name="x", id="switchyard/x", type="passthrough",
                  target="Qwen3.8-27B-FP8", context_window=value)
    assert state_mod.validate_route(route, s, -1)


# ---------------------------------------------------------------------------
# Manager: set_model_context + snapshot rows + refresh auto-apply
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
    m.state = _state_with_model()
    m.load_errors = []
    return m


def test_set_model_context(manager):
    r = manager.set_model_context("Qwen3.8-27B-FP8", 262144)
    assert r["ok"], r.get("error")
    route = next(rt for rt in manager.state.routes if rt.id == "Qwen3.8-27B-FP8")
    assert route.context_window == "262144"
    # It reaches the generated TOML through preview/save.
    assert "context_window = 262144" in manager.preview()["toml"]

    # String input with whitespace is accepted too.
    assert manager.set_model_context("Qwen3.8-27B-FP8", " 131072 ")["ok"]
    assert route.context_window == "131072"

    # Empty / None clears it (field omitted again).
    assert manager.set_model_context("Qwen3.8-27B-FP8", "")["ok"]
    assert route.context_window == ""
    assert manager.set_model_context("Qwen3.8-27B-FP8", "131072")["ok"]
    assert manager.set_model_context("Qwen3.8-27B-FP8", None)["ok"]
    assert route.context_window == ""


def test_set_model_context_validation(manager):
    assert not manager.set_model_context("", "1024")["ok"]
    assert not manager.set_model_context("no-such-model", "1024")["ok"]
    assert not manager.set_model_context("Qwen3.8-27B-FP8", "abc")["ok"]
    assert not manager.set_model_context("Qwen3.8-27B-FP8", "0")["ok"]
    assert not manager.set_model_context("Qwen3.8-27B-FP8", "-1")["ok"]
    # Clearing is always valid.
    assert manager.set_model_context("Qwen3.8-27B-FP8", "")["ok"]


def test_set_model_context_shared_model_rejected(manager):
    """A model served by two providers gets no auto passthrough, so there
    is nothing to advertise on - the error must point at routed routes."""
    manager.state.routes = [
        Route(name="rnd", id="switchyard/rnd", type="random",
              targets=["vllm|Qwen3.8-27B-FP8"]),
    ]
    prov2 = Provider(name="arc", endpoint="http://other/v1")
    prov2.selected_models = ["Qwen3.8-27B-FP8"]
    manager.state.providers.append(prov2)
    manager._sync()
    r = manager.set_model_context("vllm|Qwen3.8-27B-FP8", "131072")
    assert not r["ok"]
    assert "passthrough" in r["error"]


def test_models_summary_context_fields(manager):
    manager.state.providers[0].model_context = {"Qwen3.8-27B-FP8": 262144}
    snap = manager.snapshot()
    row = next(m for m in snap["models"] if m["model"] == "Qwen3.8-27B-FP8")
    assert row["context_window"] == ""
    assert row["detected_context"] == 262144
    assert row["has_passthrough_route"] is True
    assert snap["providers"][0]["model_context"] == {"Qwen3.8-27B-FP8": 262144}

    manager.set_model_context("Qwen3.8-27B-FP8", "131072")
    row = next(m for m in manager.snapshot()["models"]
               if m["model"] == "Qwen3.8-27B-FP8")
    assert row["context_window"] == "131072"


def test_apply_detected_contexts(manager):
    prov = manager.state.providers[0]
    prov.model_context = {"Qwen3.8-27B-FP8": 262144}
    assert manager._apply_detected_contexts() == 1
    route = next(r for r in manager.state.routes if r.id == "Qwen3.8-27B-FP8")
    assert route.context_window == "262144"

    # Detected values never override a user-set number.
    route.context_window = "131072"
    assert manager._apply_detected_contexts() == 0
    assert route.context_window == "131072"

    # Models without a matching passthrough route are skipped.
    prov.model_context["unknown-model"] = 4096
    assert manager._apply_detected_contexts() == 0


def test_route_dict_roundtrip_carries_context_window(manager):
    d = state_mod.route_to_dict(
        Route(name="x", id="y", type="passthrough", context_window="4096")
    )
    assert d["context_window"] == "4096"
    assert state_mod.route_from_dict(d).context_window == "4096"
    # Old draft dicts without the key default to empty.
    del d["context_window"]
    assert state_mod.route_from_dict(d).context_window == ""


# ---------------------------------------------------------------------------
# Provider context detection (endpoints.fetch_model_contexts)
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_http(monkeypatch):
    """Patch the two HTTP helpers; record every _get_json URL."""
    class Http:
        cards: list = []
        json_responses: dict = {}
        error: Exception | None = None
        urls: list = []

        def cards_for(self, endpoint, token, timeout=15.0):
            if self.error:
                raise self.error
            return self.cards

        def get_json(self, url, token, timeout):
            self.urls.append(url)
            for needle, payload in self.json_responses.items():
                if needle in url:
                    if isinstance(payload, Exception):
                        raise payload
                    return payload
            raise OSError(f"404 {url}")

    h = Http()
    monkeypatch.setattr(endpoints, "fetch_model_cards_from_endpoint", h.cards_for)
    monkeypatch.setattr(endpoints, "_get_json", h.get_json)
    return h


def test_detect_context_from_vllm_cards(fake_http):
    fake_http.cards = [
        {"id": "a", "max_model_len": 262144},
        {"id": "b", "max_model_len": 32768},
    ]
    assert endpoints.fetch_model_contexts("http://x/v1", "") == {
        "a": 262144, "b": 32768,
    }
    # Card-level values need no follow-up probes.
    assert fake_http.urls == []


def test_detect_context_llama_swap_loaded_only(fake_http):
    fake_http.cards = [
        {"id": "loaded-one", "owned_by": "llama-swap",
         "status": {"value": "loaded"}},
        {"id": "not-loaded", "owned_by": "llama-swap",
         "status": {"value": "disabled"}},
    ]
    fake_http.json_responses["/props?model=loaded-one"] = {
        "default_generation_settings": {"n_ctx": 200000},
    }
    got = endpoints.fetch_model_contexts("http://x/v1", "")
    assert got == {"loaded-one": 200000}
    # The unloaded model must never be probed (a query could swap models in).
    assert any("model=loaded-one" in u for u in fake_http.urls)
    assert not any("not-loaded" in u for u in fake_http.urls)


def test_detect_context_llm_studio_native(fake_http):
    """LM Studio's /v1/models cards are bare; the native API carries the
    configured context_length with max_context_length as fallback."""
    fake_http.cards = [{"id": "qwen/qwen3.8-27b", "object": "model"}]
    fake_http.json_responses["/api/v0/models"] = {
        "data": [
            {"id": "qwen/qwen3.8-27b", "context_length": 4096,
             "max_context_length": 262144},
            {"id": "other", "context_length": None,
             "max_context_length": 131072},
        ],
    }
    got = endpoints.fetch_model_contexts("http://x:1234/v1", "")
    # Configured runtime window wins over the trained maximum.
    assert got == {"qwen/qwen3.8-27b": 4096, "other": 131072}


def test_detect_context_single_llama_cpp_server(fake_http):
    """A plain llama.cpp server exposes one /props; with exactly one model
    listed it can be attributed directly."""
    fake_http.cards = [{"id": "solo"}]
    fake_http.json_responses["/props"] = {
        "default_generation_settings": {"n_ctx": 8192},
        "model_path": "/models/solo.Q4.gguf",
    }
    assert endpoints.fetch_model_contexts("http://x:8080", "") == {"solo": 8192}


def test_detect_context_multi_llama_cpp_needs_alias_match(fake_http):
    """With several models on one plain server, /props applies only when the
    served model is identifiable (model_path/model_alias match)."""
    fake_http.cards = [{"id": "alpha"}, {"id": "beta"}]
    fake_http.json_responses["/props"] = {
        "default_generation_settings": {"n_ctx": 8192},
        "model_alias": "beta",
    }
    assert endpoints.fetch_model_contexts("http://x:8080", "") == {"beta": 8192}
    fake_http.json_responses["/props"] = {
        "default_generation_settings": {"n_ctx": 8192},
    }
    assert endpoints.fetch_model_contexts("http://x:8080", "") == {}


def test_detect_context_failures_are_silent(fake_http):
    fake_http.error = OSError("connection refused")
    assert endpoints.fetch_model_contexts("http://x/v1", "") == {}
