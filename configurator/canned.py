"""Canned-response endpoint: static policy declines as OpenAI completions.

Served by the configurator under ``/canned`` (mounted in
``configurator/app.py``) and referenced from generated routes.toml through
the synthetic ``switchyard_canned`` provider. When a classifier decision
routes to a canned model — or a client calls the model directly through
its auto passthrough route — switchyard sends the request here and this
module answers with the configured static message instead of calling any
upstream. The caller (agent/chatbot) displays the decline as a normal
assistant turn and can end the conversation.

Design rules:

- The request body carries the very prompt being declined (possibly PII),
  so nothing but the ``model``/``stream`` fields is ever read, and the
  body is never logged or echoed.
- Only the openai_chat format is implemented; the switchyard proxy
  translates to/from Anthropic Messages and OpenAI Responses callers, so
  this endpoint never needs to.
- Serving reads :attr:`manager.saved_canned` — the last *saved* config —
  so unsaved UI edits never answer live traffic.
- ``CANNED_API_TOKEN`` (set by the Helm chart on both deployments) guards
  POSTs with a shared bearer token; unauthenticated GETs expose only
  canned model ids and counters.
"""

from __future__ import annotations

import hmac
import json
import os
import time
import uuid
from typing import Iterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from switchyard_config.constants import CANNED_API_KEY_ENV
from switchyard_config.models import CannedResponse

from .state import canned_served_counts, manager, record_canned_served

app = FastAPI(
    title="Switchyard canned responses",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# ---------------------------------------------------------------------------
# Auth & lookup
# ---------------------------------------------------------------------------

def auth_ok(authorization: str) -> bool:
    """Bearer check against CANNED_API_TOKEN; empty env disables auth."""
    expected = os.environ.get(CANNED_API_KEY_ENV, "")
    if not expected:
        return True
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return False
    return hmac.compare_digest(authorization[len(prefix):].strip(), expected)


def lookup_canned(model_id: object) -> CannedResponse | None:
    """Find the saved canned response serving *model_id* (exact id match)."""
    if not isinstance(model_id, str):
        return None
    for c in manager.saved_canned:
        if c.model_id == model_id:
            return c
    return None


def _model_not_found(model_id: object) -> dict:
    return {
        "error": {
            "message": f"The model '{model_id}' does not exist (no canned response)",
            "type": "invalid_request_error",
            "param": "model",
            "code": "model_not_found",
        }
    }


# ---------------------------------------------------------------------------
# Completion core (pure, so tests can drive it without an HTTP client)
# ---------------------------------------------------------------------------

def completion_payload(c: CannedResponse) -> dict:
    """A minimal, valid chat.completion carrying the canned message."""
    return {
        "id": f"chatcmpl-canned-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": c.model_id,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": c.message},
            "finish_reason": c.finish_reason,
        }],
        # The reply is static; usage is deliberately zero (the proxy's
        # per-model request/error metrics still count the served call).
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
    }


def sse_events(c: CannedResponse) -> Iterator[str]:
    """The same completion as an OpenAI SSE chunk sequence."""
    base = {
        "id": f"chatcmpl-canned-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": c.model_id,
    }

    def chunk(delta: dict, finish: str | None) -> str:
        payload = dict(base)
        payload["choices"] = [{
            "index": 0, "delta": delta, "finish_reason": finish,
        }]
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield chunk({"role": "assistant", "content": ""}, None)
    yield chunk({"content": c.message}, None)
    yield chunk({}, c.finish_reason)
    yield "data: [DONE]\n\n"


def handle_completion(body: dict):
    """Route a completion request; returns (status, payload) or a stream.

    The only body fields read are ``model`` (which canned response) and
    ``stream`` (transport shape). Everything else — messages, tools,
    images — is intentionally ignored: the reply is static.
    """
    c = lookup_canned(body.get("model"))
    if c is None:
        return 404, _model_not_found(body.get("model"))
    record_canned_served(c.model_id)
    if body.get("stream") is True:
        return StreamingResponse(
            sse_events(c),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return 200, completion_payload(c)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    if not auth_ok(request.headers.get("authorization", "")):
        return JSONResponse(
            status_code=401,
            content={
                "error": {
                    "message": "missing or invalid bearer token",
                    "type": "authentication_error",
                    "code": "invalid_api_key",
                }
            },
        )
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        body = {}
    result = handle_completion(body if isinstance(body, dict) else {})
    if isinstance(result, StreamingResponse):
        return result
    status, payload = result
    return JSONResponse(status_code=status, content=payload)


@app.get("/v1/models")
def models() -> dict:
    """Canned model ids (also lets the configurator's probe/refresh see them)."""
    return {
        "object": "list",
        "data": [
            {
                "id": c.model_id,
                "object": "model",
                "created": 0,
                "owned_by": "switchyard-configurator",
            }
            for c in manager.saved_canned
        ],
    }


@app.get("/metrics")
def metrics() -> PlainTextResponse:
    """Prometheus text: served-declines per canned model id.

    Exempt from auth (GET, no prompt data). The proxy-side counters
    (switchyard_requests_total per model) mirror these from the routing
    side; this exporter is the data-plane view.
    """
    counts = canned_served_counts()
    lines = [
        "# HELP switchyard_canned_responses_total "
        "Canned responses served since start, by model id.",
        "# TYPE switchyard_canned_responses_total counter",
    ]
    for model_id in sorted(counts):
        safe = model_id.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(
            f'switchyard_canned_responses_total{{model="{safe}"}} {counts[model_id]}'
        )
    return PlainTextResponse("\n".join(lines) + "\n")
