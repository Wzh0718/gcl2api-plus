"""复现：正常生成路径的 post_async 是否真的进入遥测 begin()。

线上现象：面板测号（同样走 post_async）能产生遥测事件，正常生成请求
（流式与非流式）都不产生，begin() 返回 None。
"""
import pytest


class _FakeResponse:
    status_code = 200
    content = b'{"candidates": []}'
    headers = {}

    def json(self):
        return {"candidates": []}


class _FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *args, **kwargs):
        return _FakeResponse()


class _FakeManager:
    def get_client(self, **kwargs):
        return _FakeClient()


@pytest.mark.asyncio
@pytest.mark.parametrize("bind_later", [False, True])
async def test_post_async_reaches_telemetry_begin(monkeypatch, bind_later):
    """`post = post_async(...)` 再 `await post` 的形态也要触发 begin。"""
    from src import httpx_client as hc
    from src.antigravity_telemetry import telemetry_service

    seen = []

    async def fake_begin(url, payload, headers, proxy_url, transport):
        seen.append((url, transport, type(payload).__name__))
        return None

    monkeypatch.setattr(telemetry_service, "begin", fake_begin)
    monkeypatch.setattr(hc, "http_client", _FakeManager())
    monkeypatch.setattr(
        hc, "get_antigravity_native_transport_enabled_sync", lambda: False, raising=False
    )

    kwargs = dict(
        url="https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
        json={"contents": []},
        headers={"Content-Type": "application/json", "User-Agent": "antigravity/cli/1.5.20"},
        proxy_url=None,
        transport="antigravity",
        timeout=300.0,
    )
    if bind_later:
        call = hc.post_async(**kwargs)
        await call
    else:
        await hc.post_async(**kwargs)

    assert seen, "begin 未被调用"
    url, transport, payload_type = seen[0]
    assert url.endswith(":generateContent")
    assert transport == "antigravity"
    assert payload_type == "dict"
