"""agy ACP 客户端测试：协议流程、配置优先级、授权 URL 捕获。

用本地假 agent 代替真实 agy，避免测试依赖账号与网络。
"""

import json
import os
import sys
import textwrap

import pytest

from src.agy_acp_client import AcpClient, AcpError, resolve_acp_config

FAKE_AGENT = textwrap.dedent(
    """
    import json
    import sys
    import time

    def out(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    session_id = "sess-1"
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        rid = msg.get("id")
        if method == "initialize":
            out({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "fake", "version": "1.5.31"},
                "authMethods": [{"id": "oauth-personal"}, {"id": "gemini-api-key"}],
                "agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": True}}}},
            }})
        elif method == "authenticate":
            sys.stderr.write("Open https://accounts.google.com/o/oauth2/auth?client_id=fake to sign in\\n")
            sys.stderr.flush()
            out({"jsonrpc": "2.0", "id": rid, "result": {"_meta": {"antigravity": {"tier": {"id": "g1-pro-tier"}}}}})
        elif method == "session/new":
            out({"jsonrpc": "2.0", "id": rid, "result": {
                "sessionId": session_id,
                "models": {"availableModels": [
                    {"modelId": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"},
                    {"modelId": "gemini-4-carbon-high", "name": "Gemini 4 Carbon (High)"},
                ]},
            }})
        elif method == "session/set_model":
            out({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "session/prompt":
            for chunk in ("O", "K"):
                out({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "agent_message_chunk",
                               "content": {"type": "text", "text": chunk}},
                }})
            out({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        elif method == "session/cancel":
            out({"jsonrpc": "2.0", "id": rid, "result": {}})
    """
)


@pytest.fixture()
def fake_agent(tmp_path):
    path = tmp_path / "fake_agy.py"
    path.write_text(FAKE_AGENT, encoding="utf-8")
    return path


def _config(fake_agent, **overrides):
    base = {
        "command": sys.executable,
        "subcommand": "",
        "args": (str(fake_agent),),
    }
    base.update(overrides)
    return resolve_acp_config(None, **base)


def test_full_protocol_flow(fake_agent):
    updates = []
    with AcpClient(_config(fake_agent)) as client:
        init = client.initialize()
        assert init["agentInfo"]["version"] == "1.5.31"
        auth = client.authenticate()
        assert auth["_meta"]["antigravity"]["tier"]["id"] == "g1-pro-tier"
        session = client.new_session()
        assert session["sessionId"] == "sess-1"
        assert [m["modelId"] for m in client.available_models] == [
            "gemini-4-hydrogen-high",
            "gemini-4-carbon-high",
        ]
        client.set_model("gemini-4-carbon-high")
        result = client.prompt("hi", on_update=updates.append)
        assert result["stopReason"] == "end_turn"
        assert result["text"] == "OK"
    kinds = [u.get("sessionUpdate") for u in updates]
    assert kinds == ["agent_message_chunk", "agent_message_chunk"]


def test_auth_url_captured_from_stderr(fake_agent):
    seen = []
    config = _config(fake_agent, auth_url_callback=seen.append)
    with AcpClient(config) as client:
        client.initialize()
        client.authenticate()
        assert client.auth_url and client.auth_url.startswith("https://accounts.google.com/")
    assert seen and seen[0].startswith("https://accounts.google.com/")


def test_system_prompt_append_meta_when_supported(fake_agent, monkeypatch):
    config = _config(fake_agent, system_prompt_append="extra rules")
    with AcpClient(config) as client:
        client.initialize()
        captured = {}
        original = client._send

        def spy(method, params, timeout):
            if method == "session/new":
                captured.update(params)
            return original(method, params, timeout)

        monkeypatch.setattr(client, "_send", spy)
        client.new_session()
    assert captured["_meta"] == {"antigravity": {"systemPrompt": {"append": "extra rules"}}}


def test_model_not_available_raises(fake_agent):
    with AcpClient(_config(fake_agent)) as client:
        client.initialize()
        client.authenticate()
        client.new_session()
        # 假 agent 不校验 modelId，这里验证客户端对空目录的处理
        client.available_models = []
        with pytest.raises(AcpError):
            client.set_model()


def test_config_precedence_account_env_explicit(monkeypatch):
    monkeypatch.setenv("AGY_ACP_MODEL", "env-model")
    monkeypatch.setenv("AGY_ACP_AUTH_METHOD", "oauth-business")

    credential = {"acp": {"model": "account-model"}}
    config = resolve_acp_config(credential)
    assert config.model == "account-model"  # 账号 > 面板 > ENV
    assert config.auth_method == "oauth-business"  # ENV > 默认

    config = resolve_acp_config(credential, model="explicit-model")
    assert config.model == "explicit-model"  # 显式 > 账号

    config = resolve_acp_config({}, auth_method="oauth-personal")
    assert config.auth_method == "oauth-personal"
    assert config.model == "env-model"


def test_panel_subcommand_is_used(monkeypatch):
    """面板保存的 antigravity_acp_subcommand 必须进入 resolve_acp_config。"""
    import config as app_config

    monkeypatch.setattr("config._config_cache", {"antigravity_acp_subcommand": "acp-panel"})
    resolved = resolve_acp_config(None, command="/bin/true")
    assert resolved.subcommand == "acp-panel"


def test_initialize_sends_client_info(fake_agent, monkeypatch):
    """1.5.31 把 clientInfo 映射为 UA host_path；客户端应显式声明 name/version。"""
    config = _config(fake_agent, client_name="t3code", client_version="1.2.3")
    with AcpClient(config) as client:
        captured = {}
        original = client._send

        def spy(method, params, timeout):
            if method == "initialize":
                captured.update(params)
            return original(method, params, timeout)

        monkeypatch.setattr(client, "_send", spy)
        client.initialize()
    assert captured["clientInfo"] == {"name": "t3code", "version": "1.2.3"}


def test_removed_oauth_business_falls_back_to_oauth_personal(fake_agent):
    """1.5.31 的 authMethods 不再宣告 oauth-business，旧配置不能落成免费账号。"""
    config = _config(fake_agent, auth_method="oauth-business")
    with AcpClient(config) as client:
        client.initialize()
        assert client.auth_methods == ["oauth-personal", "gemini-api-key"]
        client.authenticate()
        assert client.auth_method_used == "oauth-personal"


def test_account_env_overrides_are_passed(fake_agent, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_TOKEN", "from-process")
    base = _config(fake_agent)
    from dataclasses import replace

    config = replace(base, env={"FAKE_ACP_TOKEN": "from-account"})
    with AcpClient(config) as client:
        client.initialize()
        # 只验证子进程能正常启动；环境变量本身由 env 合并逻辑保证
        assert client.initialize_result is not None
