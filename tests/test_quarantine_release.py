"""TOS 隔离：出口释放口径与一次性直放。"""

from __future__ import annotations

import time

import pytest

from src.antigravity_quarantine import FIRST_RELEASE_FLAG, release_egress


class _FakeStorage:
    def __init__(self, *, egress_ip="138.59.205.6", config=None, unbound=True):
        self.egress_ip = egress_ip
        self.config = dict(config or {})
        self.unbound = unbound
        self.calls = []

    async def get_antigravity_account_health(self, name):
        return {"egress_ip": self.egress_ip}

    async def detach_antigravity_egress(self, name, cooldown_seconds=300):
        self.calls.append(("unbind", name, cooldown_seconds))
        return {"node_id": 1, "fixed_proxy_ip": "", "detached": self.unbound}

    async def reserve_antigravity_egress(self, name, ip, reason="account_deleted", *, expires_at=None):
        self.calls.append(("reserve", name, ip, reason, expires_at))
        return expires_at

    async def update_antigravity_account_health(self, name, **updates):
        self.calls.append(("health", name, updates))
        return updates

    async def get_config(self, key, default=None):
        return self.config.get(key, default)

    async def set_config(self, key, value):
        self.config[key] = value
        return True


@pytest.mark.asyncio
async def test_release_egress_direct_release_frees_ip_immediately(monkeypatch):
    async def fake_first():
        return False

    async def fake_retention():
        return 7 * 86400

    monkeypatch.setattr("config.get_antigravity_quarantine_first_release_direct", fake_first)
    monkeypatch.setattr("config.get_antigravity_quarantine_retention_seconds", fake_retention)

    storage = _FakeStorage()
    before = time.time()
    result = await release_egress("a.json", retention_seconds=0, storage=storage)

    assert result["unbound"] is True
    assert result["egress_ip"] == "138.59.205.6"
    reserve = [c for c in storage.calls if c[0] == "reserve"][0]
    assert reserve[3] == "quarantine_tos"
    assert reserve[4] <= before + 5, "直接释放必须把 expires_at 压到当前时刻"
    unbind = [c for c in storage.calls if c[0] == "unbind"][0]
    assert unbind[2] == 300, "隔离释放后节点应保留 5 分钟冷却，避免出口立刻复用"
    health = [c for c in storage.calls if c[0] == "health"][0]
    assert health[2]["binding_status"] == "quarantined"


@pytest.mark.asyncio
async def test_first_tos_uses_direct_release_then_falls_back(monkeypatch):
    async def fake_first():
        return True

    async def fake_retention():
        return 7 * 86400

    monkeypatch.setattr("config.get_antigravity_quarantine_first_release_direct", fake_first)
    monkeypatch.setattr("config.get_antigravity_quarantine_retention_seconds", fake_retention)

    storage = _FakeStorage()
    first = await release_egress("a.json", storage=storage)
    assert first["retention_seconds"] == 0
    assert storage.config.get(FIRST_RELEASE_FLAG) is True

    second = await release_egress("b.json", storage=storage)
    assert second["retention_seconds"] == 7 * 86400, "一次性直放用掉后应回到配置的保留期"


@pytest.mark.asyncio
async def test_release_without_known_egress_still_unbinds(monkeypatch):
    async def fake_retention():
        return 7 * 86400

    monkeypatch.setattr("config.get_antigravity_quarantine_retention_seconds", fake_retention)

    storage = _FakeStorage(egress_ip="")
    result = await release_egress("c.json", retention_seconds=60, storage=storage)
    assert result["egress_ip"] == ""
    assert result["unbound"] is True
    assert not [c for c in storage.calls if c[0] == "reserve"], "没有出口 IP 时不应写保留记录"


@pytest.mark.asyncio
async def test_should_release_covers_every_rotating_out_category():
    from src.antigravity_quarantine import should_release_after_403

    for category in (
        "account_forbidden",
        "validation_required",
        "auth_invalid",
        "unknown_403",
    ):
        assert should_release_after_403(category) is True, category

    for category in (
        "geo_blocked", "proxy_binding", "proxy_drift", "proxy_failed", "model_forbidden"
    ):
        assert should_release_after_403(category) is False, category


def test_unknown_403_and_validation_are_always_disabled():
    from src.antigravity_quarantine import should_disable_after_403

    assert should_disable_after_403("unknown_403") is True
    assert should_disable_after_403("validation_required") is True
    assert should_disable_after_403("account_forbidden", True) is True
    assert should_disable_after_403("geo_blocked") is False
    assert should_disable_after_403("model_forbidden") is False
