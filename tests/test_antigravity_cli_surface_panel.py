"""CLI TUI/ACP 形态与 ACP 客户端配置的保存、读取和解析。"""

import httpx
import pytest
from fastapi import FastAPI
from unittest.mock import AsyncMock

import config


@pytest.fixture
def config_app(monkeypatch):
    from src.panel import config_routes

    monkeypatch.setattr(config, "_config_initialized", True)
    monkeypatch.setattr(config, "_config_cache", {})
    values = {}

    class Storage:
        async def set_config(self, key, value):
            values[key] = value
            return True

        async def get_all_config(self):
            return values

    async def reload_config():
        config._config_cache.clear()
        config._config_cache.update(values)

    monkeypatch.setattr(config_routes, "get_storage_adapter", AsyncMock(return_value=Storage()))
    monkeypatch.setattr(config, "reload_config", reload_config)
    app = FastAPI()
    app.include_router(config_routes.router)
    app.dependency_overrides[config_routes.verify_panel_token] = lambda: "ok"
    return app, values


@pytest.mark.asyncio
async def test_cli_surface_and_acp_settings_round_trip(config_app):
    app, values = config_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        initial = await client.get("/config/get")
        assert initial.status_code == 200
        assert initial.json()["config"]["antigravity_cli_surface"] == "tui"

        response = await client.post("/config/save", json={"config": {
            "antigravity_cli_surface": "acp",
            "antigravity_acp_command": "/usr/local/bin/agy",
            "antigravity_acp_subcommand": "acp",
            "antigravity_acp_auth_method": "oauth-business",
            "antigravity_acp_model": "gemini-4-hydrogen-high",
            "antigravity_acp_cwd": "/tmp/work",
            "antigravity_acp_timeout_seconds": 600,
            "antigravity_acp_client_fs_read": True,
            "antigravity_acp_system_prompt_append": "extra rules",
            "antigravity_acp_client_name": "t3code",
            "antigravity_acp_client_version": "1.2.3",
        }})
        assert response.status_code == 200, response.text

        fetched = await client.get("/config/get")
        body = fetched.json()["config"]
        assert body["antigravity_cli_surface"] == "acp"
        assert body["antigravity_acp_command"] == "/usr/local/bin/agy"
        assert body["antigravity_acp_timeout_seconds"] == 600
        assert body["antigravity_acp_client_fs_read"] is True

    from src.agy_acp_client import resolve_acp_config
    from src.utils import antigravity_cli_surface

    assert antigravity_cli_surface() == "acp"
    resolved = resolve_acp_config(None)
    assert resolved.command == "/usr/local/bin/agy"
    assert resolved.subcommand == "acp"
    assert resolved.auth_method == "oauth-business"
    assert resolved.model == "gemini-4-hydrogen-high"
    assert resolved.timeout_seconds == 600
    assert resolved.client_fs_read is True
    assert resolved.client_name == "t3code"
    assert resolved.client_version == "1.2.3"


@pytest.mark.asyncio
async def test_cli_surface_and_acp_values_are_validated(config_app):
    app, _ = config_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for bad in (
            {"antigravity_cli_surface": "headless"},
            {"antigravity_acp_timeout_seconds": 0},
            {"antigravity_acp_timeout_seconds": 3601},
            {"antigravity_acp_client_fs_read": "yes"},
            {"antigravity_acp_client_name": "x" * 65},
        ):
            response = await client.post("/config/save", json={"config": bad})
            assert response.status_code == 400, (bad, response.text)
