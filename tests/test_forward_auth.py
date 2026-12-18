"""Provider forward_auth: modeled [llm_clients.*] key (server forwards caller
headers — Authorization, user-agent — upstream). Parsed off extras, emitted
only when true, round-trips through the UI dicts, and validates against the
server's mutual exclusion with api_key_env."""

import tomllib

from switchyard_config.models import ConfigState, Provider
from switchyard_config.routes import generate_toml, parse_routes_text

from configurator.state import provider_from_dict, provider_to_dict, validate_provider

CONFIG = """
schema_version = 1

[llm_clients.vllm]
format = "openai_chat"
base_url = "http://vllm:8000/v1"
max_retries = 2
forward_auth = true

[llm_clients.plain]
format = "openai_chat"
base_url = "http://plain:8000/v1"
max_retries = 1

[targets.t0]
id = "m1"
llm_client = "vllm"

[targets.t1]
id = "m2"
llm_client = "plain"

[routes.p0]
id = "m1"
type = "passthrough"
target = "t0"

[routes.p1]
id = "m2"
type = "passthrough"
target = "t1"
"""


def _parse_state(text: str = CONFIG) -> ConfigState:
    routes, providers, m_ex, t_ex, top_ex, dc, dt, _err = parse_routes_text(text)
    return ConfigState(providers=providers, routes=routes, model_extras=m_ex,
                       target_extras=t_ex, top_extras=top_ex,
                       decision_clients=dc, decision_targets=dt)


def test_forward_auth_is_modeled_not_extras():
    s = _parse_state()
    vllm = next(p for p in s.providers if p.name == "vllm")
    assert vllm.forward_auth is True
    assert "forward_auth" not in vllm.extra
    plain = next(p for p in s.providers if p.name == "plain")
    assert plain.forward_auth is False


def test_generate_emits_forward_auth_only_when_true():
    out = generate_toml(_parse_state())
    data = tomllib.loads(out)
    assert data["llm_clients"]["vllm"]["forward_auth"] is True
    assert "forward_auth" not in data["llm_clients"]["plain"]


def test_forward_auth_survives_roundtrip():
    out = generate_toml(_parse_state())
    s2 = _parse_state(out)
    assert next(p for p in s2.providers if p.name == "vllm").forward_auth is True


def test_provider_dict_roundtrip_keeps_forward_auth():
    p = Provider(name="vllm", endpoint="http://vllm:8000/v1", forward_auth=True)
    assert provider_from_dict(provider_to_dict(p)).forward_auth is True
    # Absent or non-boolean payload values keep the default.
    assert provider_from_dict({"name": "x"}).forward_auth is False
    assert provider_from_dict({"name": "x", "forward_auth": "yes"}).forward_auth is False


def test_forward_auth_conflicts_with_api_key_env():
    s = ConfigState()
    both = Provider(name="p", endpoint="http://x/v1",
                    api_key_env="P_API_KEY", forward_auth=True)
    err = validate_provider(both, s)
    assert err and "forward_auth" in err
    assert validate_provider(
        Provider(name="p", endpoint="http://x/v1", forward_auth=True), s) is None
    assert validate_provider(
        Provider(name="p", endpoint="http://x/v1", api_key_env="P_API_KEY"), s) is None
