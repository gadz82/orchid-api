"""
FastAPI entry point — the ONLY place where identity resolution happens.

Endpoints:
  POST /chats                     — create a new chat session
  GET  /chats                     — list user's chat sessions
  GET  /chats/{id}/messages       — load chat history
  DELETE /chats/{id}              — delete a chat
  POST /chats/{id}/messages       — send a message (invokes agent graph)
  POST /chats/{id}/share          — promote chat RAG data to user-common
  POST /chats/{id}/upload         — upload documents for chat-scoped RAG
  POST /index                     — manually index test data (admin)
  GET  /health                    — readiness check
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from orchid_ai.observability import configure_perf_logger

from .context import app_ctx
from .lifecycle import setup_orchid, teardown_orchid
from .middleware import ConfigReloadMiddleware
from .routers import (
    admin,
    auth_exchange,
    auth_identity,
    auth_info,
    chat_events,
    chats,
    diagnostics,
    jobs,
    mcp_auth,
    mcp_gateway,
    mcp_gateway_state,
    messages,
    pipelines,
    resume,
    runs,
    schedules,
    session,
    sharing,
    signals,
    streaming,
)
from .settings import get_settings


class _RedactingFormatter(logging.Formatter):
    """Drops ``Bearer <token>`` substrings before any log handler sees them.

    Bearer tokens leak into logs via two routes the request handlers
    cannot fully prevent: structured log calls that interpolate a
    header verbatim, and exception tracebacks raised from upstream HTTP
    libraries that include the full request line. The formatter runs
    after :meth:`logging.Formatter.format` so it scrubs both the
    interpolated message and any rendered exception text.
    """

    _PATTERN = re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=~]+", re.IGNORECASE)

    def format(self, record: logging.LogRecord) -> str:
        return self._PATTERN.sub("Bearer ****", super().format(record))


_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_LOG_DATEFMT = "%H:%M:%S"

logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT)

# Replace each root handler's formatter with the redacting one so every
# log line — from this app, FastAPI, uvicorn, libraries — passes through
# the scrubber.
_redactor = _RedactingFormatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT)
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(_redactor)

logger = logging.getLogger(__name__)

# ── Performance logger — opt-in via ORCHID_ENABLE_PERF_LOGS env var ──
# When unset (default), the ``orchid.perf`` logger is at WARNING so the
# scattered ``[PERF] …`` info() calls stay silent.  Set
# ``ORCHID_ENABLE_PERF_LOGS=true`` in the container env to flip it on
# for profiling sessions.
_perf_enabled = configure_perf_logger()
if _perf_enabled:
    logger.warning("[API] Perf logs ENABLED via %s — expect verbose [PERF] lines", "ORCHID_ENABLE_PERF_LOGS")

# ── Optional LangChain debug — toggle with LANGCHAIN_DEBUG=true ─────
# Captures every LLM/tool/chain call shape (verbose). Useful only for
# diagnosing where time is spent inside LangChain itself; leave OFF in
# normal runs because it floods the container output.
if os.getenv("LANGCHAIN_DEBUG", "").lower() in ("1", "true", "yes"):
    try:
        from langchain.globals import set_debug, set_verbose

        set_debug(True)
        set_verbose(True)
        logger.warning("[API] LangChain debug + verbose mode ENABLED via LANGCHAIN_DEBUG env var")
    except Exception as exc:  # pragma: no cover — best-effort toggle
        logger.warning("[API] Could not enable LangChain debug: %s", exc)


# ── Lifespan (delegates to lifecycle helpers) ──────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Build graph and HTTP client once at startup, clean up on shutdown.

    The heavy lifting lives in ``lifecycle.setup_orchid`` / ``teardown_orchid``
    so integrators can reuse them in their own FastAPI apps (see README).
    """
    await setup_orchid()
    # Mount the HTTPIngestionProducer router after setup so it is registered
    # before the first request arrives.  This cannot use @app.on_event("startup")
    # because Starlette skips those handlers when a custom lifespan= is provided.
    if (
        app_ctx.events is not None
        and getattr(app_ctx.events, "enabled", False)
        and app_ctx.events.http_producer is not None
    ):
        app.include_router(app_ctx.events.http_producer.router, tags=["events"])
    yield
    await teardown_orchid()


# ── App factory ─────────────────────────────────────────────

# ORCHID-MEM: 01a1a0c1-dbab-773f-bd34-55ed5aa4fea5 — FastAPI composition root and lifespan
app = FastAPI(
    title="Orchid API",
    version="0.2.0",
    lifespan=lifespan,
)
app.add_exception_handler(pipelines.PipelineAPIError, pipelines.pipeline_error_handler)

# ── CORS (origins configurable via Settings.cors_allowed_origins) ──
_cors_origins = [o.strip() for o in get_settings().cors_allowed_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Config hot-reload middleware (no-op when interval=0 or not MD) ──
_settings = get_settings()
if _settings.orchid_reload_interval > 0:
    app.add_middleware(
        ConfigReloadMiddleware,
        orchid_ref=app_ctx.orchid,  # resolved lazily at each dispatch
        interval_s=float(_settings.orchid_reload_interval),
    )

# ── Built-in Routers ───────────────────────────────────────
app.include_router(chats.router)
app.include_router(messages.router)
app.include_router(resume.router)
app.include_router(sharing.router)
app.include_router(mcp_auth.router)
app.include_router(mcp_gateway.router)
app.include_router(mcp_gateway_state.router)
app.include_router(auth_info.router)
app.include_router(auth_exchange.router)
app.include_router(auth_identity.router)
app.include_router(session.router)
app.include_router(streaming.router)
app.include_router(diagnostics.router)
app.include_router(admin.router)
# Pollen + Bloom routers — return 503 from each endpoint when
# ``events.enabled: false`` (the default).  Mounting them
# unconditionally keeps the app schema stable across config flips.
app.include_router(signals.router)
app.include_router(jobs.router)
app.include_router(runs.router)
app.include_router(schedules.router)
app.include_router(chat_events.router)
app.include_router(pipelines.router)


# ── File exports (static mount) ────────────────────────────
# Files written by export tools under ORCHID_EXPORT_DIR (default: orchid_exports)
# are served at GET /exports/{tenant_key}/{path}.
_export_dir = os.environ.get("ORCHID_EXPORT_DIR", "orchid_exports")
try:
    os.makedirs(_export_dir, exist_ok=True)
    from fastapi.staticfiles import StaticFiles

    app.mount("/exports", StaticFiles(directory=_export_dir), name="exports")
    logger.info("[API] Export directory mounted at /exports → %s", _export_dir)
except Exception as _export_err:
    logger.warning("[API] Could not mount /exports (%s) — exports will not be served: %s", _export_dir, _export_err)

# ── Plugin router discovery ────────────────────────────────


def _load_router_plugins(target: FastAPI | None = None) -> None:
    """Discover and register custom FastAPI routers and router factories.

    Consumer packages declare either an ``APIRouter`` or a factory in their
    ``pyproject.toml``::

        [project.entry-points."orchid_api.routers"]
        my_admin = "my_package.api.admin:router"
        coding = "orchid_coding.api:build_router"

    A callable entry point receives ``(config, get_auth)``: the loaded agents
    config (or ``app_ctx`` fallback) and the API's authentication dependency.
    Individual load/factory failures log a warning but never block startup —
    see :func:`orchid_ai.plugins.iter_entry_point_plugins`.  This module never
    imports the coding package; discovery is the only coupling point.
    """
    from fastapi import APIRouter
    from orchid_ai.plugins import iter_entry_point_plugins

    from .auth import get_auth_context
    from .settings import get_settings

    async def coding_auth(request: Request):
        return await get_auth_context(
            authorization=request.headers.get("authorization", ""),
            x_auth_domain=request.headers.get("x-auth-domain"),
            settings=get_settings(),
        )

    destination = target or app
    config = _coding_plugin_config()
    for name, plugin in iter_entry_point_plugins("orchid_api.routers", logger=logger):
        router = plugin
        if callable(plugin) and not isinstance(plugin, APIRouter):
            try:
                router = plugin(config, coding_auth)
            # One broken plugin must not stop the API from starting.
            except Exception as exc:
                logger.warning("[API] Router plugin '%s' factory failed — skipping: %s", name, exc)
                continue
        if isinstance(router, APIRouter):
            destination.include_router(router)
            logger.info("[API] Loaded router plugin: %s", name)
        else:
            logger.warning("[API] Plugin '%s' is not an APIRouter — skipping", name)


def _coding_plugin_config() -> Any:
    """Pass a usable coding config/facade without importing orchid_coding."""

    facade = getattr(app_ctx, "coding_facade", None) or getattr(app_ctx, "coding_agent", None)
    if facade is not None:
        return SimpleNamespace(facade=facade)
    configured = getattr(app_ctx, "coding_config", None)
    if configured is not None:
        return configured
    path = os.environ.get("ORCHID_CODING_CONFIG") or os.environ.get("ORCHID_CONFIG")
    if path:
        return SimpleNamespace(coding=path)
    return app_ctx


_load_router_plugins()
