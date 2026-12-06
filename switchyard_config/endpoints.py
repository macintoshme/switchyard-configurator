"""Endpoint probing and switchyard runtime status."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

from .constants import SWITCHYARD_URL


def fetch_model_cards_from_endpoint(
    endpoint: str, token: str, timeout: float = 15.0
) -> list[dict]:
    """Fetch the raw model cards from an OpenAI-compatible /models endpoint.

    Returns the ``data`` list as-is (usually dicts with ``id`` and
    ``owned_by``, plus whatever provider-specific fields the server adds —
    vLLM's ``max_model_len``, llama-swap's ``status``, ...), so callers can
    use metadata beyond the model id.
    """
    url = endpoint.rstrip("/") + "/models"
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    models = data.get("data", data) if isinstance(data, dict) else data
    if not isinstance(models, list):
        raise ValueError(f"Unexpected response: {str(data)[:200]}")
    return models


def fetch_models_from_endpoint(
    endpoint: str, token: str, timeout: float = 15.0
) -> list[str]:
    """Fetch model list from an OpenAI-compatible /models endpoint.

    When *token* is empty, no Authorization header is sent — for providers
    that don't require auth (e.g., local vLLM, Ollama). *timeout* is the
    per-request timeout in seconds; the default is generous for refreshing
    known providers, but :func:`probe_endpoint` passes a shorter value
    when scanning many candidate URLs.
    """
    models = fetch_model_cards_from_endpoint(endpoint, token, timeout)
    return sorted(m.get("id", "?") for m in models if isinstance(m, dict))


# ---------------------------------------------------------------------------
# Context-length detection
# ---------------------------------------------------------------------------

# Model-card fields different OpenAI-compatible servers use to carry the
# context length (vLLM: max_model_len; llama.cpp forks / proxies:
# context_length / max_context_length).
_CONTEXT_CARD_KEYS = ("max_model_len", "context_length", "max_context_length", "n_ctx")


def _root_url(endpoint: str) -> str:
    """Provider base URL with any trailing ``/v1`` stripped."""
    base = endpoint.rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")].rstrip("/")
    return base


def _get_json(url: str, token: str, timeout: float) -> object:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _llama_cpp_props_context(props: dict) -> int | None:
    """n_ctx from a llama.cpp /props document (n_ctx or n_ctx_train)."""
    dgs = props.get("default_generation_settings")
    if isinstance(dgs, dict):
        n_ctx = _positive_int(dgs.get("n_ctx"))
        if n_ctx:
            return n_ctx
    for key in ("n_ctx", "total_n_ctx"):
        n_ctx = _positive_int(props.get(key))
        if n_ctx:
            return n_ctx
    return None


def fetch_model_contexts(
    endpoint: str, token: str, timeout: float = 8.0
) -> dict[str, int]:
    """Best-effort per-model context lengths for one provider endpoint.

    Sources, in priority order (per model, first hit wins):

    1. OpenAI model cards carrying a context field — vLLM (``max_model_len``),
       llama.cpp forks and proxies that pass ``context_length`` through.
    2. LM Studio's native API (``GET <root>/api/v0/models``): ``context_length``
       (the user's configured runtime window) falling back to
       ``max_context_length`` (the model's trained window). Only tried when
       the OpenAI cards carried nothing.
    3. llama.cpp-style ``/props`` (``default_generation_settings.n_ctx``).
       llama-swap answers ``/props?model=<id>`` but only for already-loaded
       models — querying an unloaded id could trigger a model swap — so
       llama-swap backends are asked per loaded model (``status`` from the
       model cards); a plain llama.cpp server gets a single ``/props`` call
       attributed by ``model_path``/``model_alias`` match, or applied directly
       when the provider lists exactly one model.

    Any source failing is ignored (the provider simply reports no contexts).
    Returns ``{model id: tokens}`` covering only the models detected.
    """
    contexts: dict[str, int] = {}
    try:
        cards = fetch_model_cards_from_endpoint(endpoint, token, timeout)
    except Exception:
        return {}

    model_ids: list[str] = []
    loaded_ids: list[str] = []
    is_llama_swap = False
    for card in cards:
        if not isinstance(card, dict):
            continue
        mid = card.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        model_ids.append(mid)
        if card.get("owned_by") == "llama-swap":
            is_llama_swap = True
        status = card.get("status")
        if isinstance(status, dict) and status.get("value") == "loaded":
            loaded_ids.append(mid)
        for key in _CONTEXT_CARD_KEYS:
            ctx = _positive_int(card.get(key))
            if ctx:
                contexts[mid] = ctx
                break

    root = _root_url(endpoint)

    # 2. LM Studio native API (not a llama-swap proxy).
    if not contexts and not is_llama_swap:
        try:
            data = _get_json(f"{root}/api/v0/models", token, timeout)
            entries = data.get("data", []) if isinstance(data, dict) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                mid = entry.get("id")
                if not isinstance(mid, str):
                    continue
                for key in ("context_length", "max_context_length"):
                    ctx = _positive_int(entry.get(key))
                    if ctx:
                        contexts[mid] = ctx
                        break
        except Exception:
            pass

    # 3. llama.cpp /props.
    if is_llama_swap:
        for mid in loaded_ids:
            if mid in contexts:
                continue
            try:
                props = _get_json(
                    f"{root}/props?model={urllib.parse.quote(mid, safe='')}",
                    token,
                    timeout,
                )
            except Exception:
                continue
            if not isinstance(props, dict):
                continue
            ctx = _llama_cpp_props_context(props)
            if ctx:
                contexts[mid] = ctx
    elif not contexts:
        try:
            props = _get_json(f"{root}/props", token, timeout)
        except Exception:
            props = None
        if isinstance(props, dict):
            ctx = _llama_cpp_props_context(props)
            if ctx:
                if len(model_ids) == 1:
                    contexts[model_ids[0]] = ctx
                else:
                    blob = (
                        str(props.get("model_path", ""))
                        + str(props.get("model_alias", ""))
                    ).lower()
                    for mid in model_ids:
                        if mid.lower() in blob:
                            contexts[mid] = ctx
    return contexts


# Common ports for LLM servers (ordered by likelihood for auto-probing)
COMMON_LLM_PORTS: list[int] = [
    11434,  # Ollama
    1234,   # LM Studio
    8000,   # vLLM / common API
    8080,   # common API
    5000,   # common (Flask, etc.)
    3000,   # common
    8888,   # sometimes LLM
]


def generate_endpoint_candidates(host: str) -> list[str]:
    """Generate candidate endpoint URLs to probe for a user-entered host.

    Handles three input forms:
      - Full URL (has ``://``): use as-is, plus try appending ``/v1``
      - ``host:port``: try https:// and http://, with and without ``/v1``
      - Bare ``host``: try default ports + common LLM ports, http/https, with
        and without ``/v1``
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        if url not in seen:
            seen.add(url)
            candidates.append(url)

    if "://" in host:
        base = host.rstrip("/")
        add(base)
        if not base.endswith("/v1"):
            add(base + "/v1")
    else:
        clean = host.strip().strip("/")
        host_part = clean.split("/")[0]
        if ":" in host_part:
            for scheme in ("https", "http"):
                add(f"{scheme}://{host_part}")
                add(f"{scheme}://{host_part}/v1")
        else:
            for scheme in ("https", "http"):
                add(f"{scheme}://{host_part}")
                add(f"{scheme}://{host_part}/v1")
            for port in COMMON_LLM_PORTS:
                for scheme in ("http", "https"):
                    add(f"{scheme}://{host_part}:{port}")
                    add(f"{scheme}://{host_part}:{port}/v1")

    return candidates


def probe_endpoint(host: str, api_key: str = "") -> tuple[str, list[str]]:
    """Try to find a working ``/models`` endpoint for *host*.

    Generates candidate URLs (see :func:`generate_endpoint_candidates`) and
    probes them in parallel. Returns ``(working_url, models)`` on the first
    success, or raises ``ConnectionError`` if none work. Each candidate uses
    a short timeout (5s) since these are typically local/fast endpoints;
    parallel probing keeps the worst case at ~5s instead of 8 minutes.
    """
    candidates = generate_endpoint_candidates(host)
    if not candidates:
        raise ConnectionError(f"No candidate URLs to probe for '{host}'")

    probe_timeout = 5.0
    # Cap workers to avoid spawning a thread per candidate when the list is
    # large — 8 is plenty for the ~32-URL worst case (bare hostname).
    max_workers = min(8, len(candidates))

    def try_one(url: str) -> tuple[str, list[str]]:
        return url, fetch_models_from_endpoint(url, api_key, timeout=probe_timeout)

    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        future_to_url: dict = {
            ex.submit(try_one, url): url for url in candidates
        }
        pending: set = set(future_to_url)
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                url = future_to_url[future]
                try:
                    result_url, models = future.result()
                    # First success — cancel any pending futures and return.
                    for f in pending:
                        f.cancel()
                    return result_url, models
                except Exception as e:
                    errors.append(f"  {url}: {type(e).__name__}: {e}")

    tried_list = "\n".join(errors)
    raise ConnectionError(
        f"Could not reach '{host}'. Tried {len(candidates)} URL(s):\n{tried_list}"
    )


def is_switchyard_running() -> bool:
    """Check if the switchyard server answers its /health endpoint.

    In Kubernetes the configurator reaches switchyard via its Service
    (``SWITCHYARD_URL``); locally it defaults to localhost:4000.
    """
    try:
        with urllib.request.urlopen(f"{SWITCHYARD_URL}/health", timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def restart_switchyard() -> tuple[bool, str]:
    """Restart of the switchyard server — not managed by the configurator.

    Rollout is handled by the platform: in Kubernetes the Stakater Reloader
    annotation on the switchyard Deployment restarts the pod whenever the
    config ConfigMap changes (i.e. on every save). The endpoint is kept so
    the UI can surface this to the user.
    """
    return (
        False,
        "Restarts are handled automatically: saving updates the ConfigMap and "
        "Stakater Reloader rolls the switchyard Deployment. "
        "If Reloader is not installed, run: "
        "kubectl rollout restart deployment/<switchyard>",
    )