"""L0 养号账号排除的业务判定：只在「warming 且 level<1」成立时排除。

背景：养号阶梯是 24h/档 + 20/40/80/160 次成功，但选号路径原本不看养号状态，
新号导入当天就接真实业务，"24 小时一档"只控制升档、不控制被使用。排除开关
打开后 L0 账号只承接养号探针；排除到没有号可用时必须回退，不能把池子判空。
"""

import asyncio

from src.credential_manager import _WARMUP_L0_CACHE, _is_warmup_level0


class _FakeBackend:
    def __init__(self, state=None, raise_error=False):
        self.state = state or {}
        self.raise_error = raise_error
        self.calls = 0

    async def get_antigravity_warmup(self, name):
        self.calls += 1
        if self.raise_error:
            raise RuntimeError("db down")
        return self.state


class _FakeStorage:
    def __init__(self, backend):
        self._backend = backend


def run(coro):
    return asyncio.run(coro)


def setup_function(_func=None):
    _WARMUP_L0_CACHE.clear()


def test_warming_level0_is_excluded():
    storage = _FakeStorage(_FakeBackend({"status": "warming", "level": 0}))
    assert run(_is_warmup_level0(storage, "a.json")) is True


def test_warming_level1_is_not_excluded():
    storage = _FakeStorage(_FakeBackend({"status": "warming", "level": 1}))
    assert run(_is_warmup_level0(storage, "b.json")) is False


def test_active_account_is_not_excluded():
    storage = _FakeStorage(_FakeBackend({"status": "active", "level": 3}))
    assert run(_is_warmup_level0(storage, "c.json")) is False


def test_missing_state_treats_as_not_level0():
    storage = _FakeStorage(_FakeBackend({}))
    assert run(_is_warmup_level0(storage, "d.json")) is False


def test_lookup_failure_keeps_the_account_usable():
    storage = _FakeStorage(_FakeBackend(raise_error=True))
    assert run(_is_warmup_level0(storage, "e.json")) is False


def test_result_is_cached_for_repeated_selections():
    backend = _FakeBackend({"status": "warming", "level": 0})
    storage = _FakeStorage(backend)
    assert run(_is_warmup_level0(storage, "f.json")) is True
    assert run(_is_warmup_level0(storage, "f.json")) is True
    assert backend.calls == 1
