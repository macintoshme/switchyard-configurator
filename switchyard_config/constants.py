"""Paths and shared constants for the switchyard configurator."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ROUTES_TOML = PROJECT_ROOT / "switchyard" / "config" / "routes.toml"
ENV_FILE = PROJECT_ROOT / ".env"

# Draft files capture unsaved edits so they survive a crash or quit-without-save.
# On save, the live config is rotated to a timestamped .bak (keeping MAX_BACKUPS)
# and the draft files are cleaned up.
#
# In Kubernetes the final config lives in a ConfigMap (see kube.py); drafts go
# to a dedicated writable directory set via CONFIGURATOR_DRAFT_DIR (e.g. an
# emptyDir volume). Locally, drafts default to the project root.
DRAFT_DIR = Path(os.environ.get("CONFIGURATOR_DRAFT_DIR", str(PROJECT_ROOT)))
ROUTES_DRAFT = DRAFT_DIR / "routes.toml.draft"
ENV_DRAFT = DRAFT_DIR / ".env.draft"
MAX_BACKUPS = 5

# Sidecar file for provider metadata (display names) that doesn't fit in
# routes.toml's llm_clients table (which rejects unknown fields).
PROVIDER_META_FILE = ROUTES_TOML.parent / "provider_meta.json"
PROVIDER_META_DRAFT = DRAFT_DIR / "provider_meta.json.draft"

# Canned responses: static "decline" replies (e.g. policy / PII refusals)
# served by the configurator's /canned endpoint in place of a real model.
# The messages cannot live in routes.toml (the server's schema rejects
# unknown fields), so they ride in this sidecar — same pattern as the
# provider metadata above.
CANNED_META_FILE = ROUTES_TOML.parent / "canned_responses.json"
CANNED_META_DRAFT = DRAFT_DIR / "canned_responses.json.draft"

# Synthetic provider whose "models" are the canned responses. Generated
# routes.toml points its base_url at the configurator's canned endpoint
# (env CANNED_BASE_URL; the default fits local dev, where the configurator
# and the switchyard server run on the same host).
CANNED_PROVIDER_NAME = "switchyard_canned"
CANNED_DEFAULT_MODEL_PREFIX = "switchyard/decline-"
CANNED_BASE_URL_ENV = "CANNED_BASE_URL"
CANNED_DEFAULT_BASE_URL = "http://localhost:8080/canned/v1"
# Env var holding the shared bearer token between switchyard and the
# canned endpoint. Set on both deployments by the Helm chart; when unset,
# the endpoint is unauthenticated (local dev / compose).
CANNED_API_KEY_ENV = "CANNED_API_TOKEN"

# Base URL of the running switchyard server (Kubernetes: the Service DNS name;
# locally: localhost). Used for status checks; restarts are not managed here.
SWITCHYARD_URL = os.environ.get("SWITCHYARD_URL", "http://localhost:4000")

SWITCHYARD_DEFAULT_PORT = "4000"
SELF_PROVIDER_NAME = "self"

TOTAL_STEPS = 4  # 0=welcome, 1=providers, 2=routes, 3=review