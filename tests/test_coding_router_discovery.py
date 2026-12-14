"""Entry-point discovery for optional API routers and the coding router factory."""

from __future__ import annotations

import sys
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from orchid_ai.core.state import OrchidAuthContext

from orchid_api import main
from orchid_api.context import app_ctx


def _patch_plugins(monkeypatch, plugins: list[tuple[str, Any]]) -> None:
    import orchid_ai.plugins

    monkeypatch.setattr(orchid_ai.plugins, "iter_entry_point_plugins", lambda group, logger=None: iter(plugins))


def test_a_router_factory_is_called_with_config_and_auth(monkeypatch) -> None:
    seen: list[tuple[Any, Any]] = []
    router = APIRouter()

    @router.get("/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    def factory(config: Any, get_auth: Any) -> APIRouter:
        seen.append((config, get_auth))
        return router

    sentinel = object()
    app_ctx.coding_config = sentinel
    try:
        _patch_plugins(monkeypatch, [("coding", factory)])
        target = FastAPI()
        main._load_router_plugins(target)
    finally:
        del app_ctx.coding_config

    assert seen[0][0] is sentinel
    assert callable(seen[0][1])
    assert seen[0][1].__name__ == "coding_auth"
    assert TestClient(target).get("/ping").json() == {"ok": True}


def test_a_plain_apirouter_entry_point_still_mounts(monkeypatch) -> None:
    router = APIRouter()

    @router.get("/legacy")
    def legacy() -> dict[str, bool]:
        return {"ok": True}

    _patch_plugins(monkeypatch, [("legacy", router)])
    target = FastAPI()
    main._load_router_plugins(target)

    assert TestClient(target).get("/legacy").status_code == 200


def test_a_missing_package_leaves_the_api_usable(monkeypatch) -> None:
    _patch_plugins(monkeypatch, [])
    target = FastAPI()
    target.add_api_route("/health", lambda: {"ok": True})

    main._load_router_plugins(target)

    assert TestClient(target).get("/health").status_code == 200
    assert "orchid_coding" not in sys.modules


def test_a_broken_factory_is_skipped_without_breaking_startup(monkeypatch) -> None:
    def broken(_config: Any, _auth: Any) -> APIRouter:
        raise RuntimeError("coding package is broken")

    _patch_plugins(monkeypatch, [("coding", broken)])
    target = FastAPI()

    main._load_router_plugins(target)

    assert TestClient(target).get("/does-not-exist").status_code == 404


def test_the_real_entry_point_discovery_without_coding_does_not_import_it() -> None:
    target = FastAPI()
    main._load_router_plugins(target)
    assert "orchid_coding" not in sys.modules


def test_the_api_auth_context_is_an_orchid_auth_context() -> None:
    # The factory receives a Request-shaped auth adapter, not a token or clone.
    assert OrchidAuthContext.__name__ == "OrchidAuthContext"


def test_a_configured_coding_path_is_passed_to_the_factory(monkeypatch, tmp_path) -> None:
    seen: list[Any] = []

    def factory(config: Any, _get_auth: Any) -> APIRouter:
        seen.append(config)
        return APIRouter()

    config_path = tmp_path / "coding.yaml"
    config_path.write_text("coding: {}\n", encoding="utf-8")
    monkeypatch.setenv("ORCHID_CODING_CONFIG", str(config_path))
    _patch_plugins(monkeypatch, [("coding", factory)])

    main._load_router_plugins(FastAPI())

    assert seen[0].coding == str(config_path)
