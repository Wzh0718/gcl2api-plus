"""pytest 全局夹具。

2026-10-21：Antigravity 账号请求节奏（pacing）默认开启会让全量测试慢一个数量级
（每个伪造账号的上游尝试都要等 1.5s 基准间隔），并破坏基于严格时序的取消/释放断言。
测试环境默认关闭 pacing；专项测试（tests/test_antigravity_pacing_quota.py）
用自己的夹具显式打开。
"""

import pytest


@pytest.fixture(autouse=True)
def _disable_antigravity_pacing(monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_PACING_ENABLED", "false")
    yield


@pytest.fixture(autouse=True)
def _sqlite_test_backend(monkeypatch):
    """隔离宿主机的主库配置，使用默认 SQLite。"""
    monkeypatch.delenv("MAIN_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("GCLI_COMPOSE_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("MAIN_MYSQL_DSN", raising=False)
    monkeypatch.delenv("MAIN_POSTGRES_DSN", raising=False)
    yield


@pytest.fixture(autouse=True)
def _reset_capacity_windows():
    """模型级容量窗口是进程内全局状态：每个用例前后清空，避免顺序影响断言。"""
    from src.antigravity_capacity_window import reset_capacity_windows

    reset_capacity_windows()
    yield
    reset_capacity_windows()


@pytest.fixture(autouse=True)
def _disable_telemetry_heartbeat(monkeypatch):
    """遥测心跳按随机概率附带；测试里固定为 0，避免断言随随机数抖动。

    需要验证心跳的用例自行 monkeypatch 成 1.0。
    """
    try:
        import src.antigravity_telemetry as telemetry

        monkeypatch.setattr(telemetry, "HEARTBEAT_PROBABILITY", 0.0, raising=False)
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _disable_telemetry_snapshot(monkeypatch):
    """会话快照同样按概率发送；测试里固定为 0，避免事件数抖动。"""
    try:
        import src.antigravity_telemetry as telemetry

        monkeypatch.setattr(telemetry, "SNAPSHOT_PROBABILITY", 0.0, raising=False)
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _reset_telemetry_account_cache():
    """遥测账号/国家缓存在模块级；每个用例前后清空，避免跨用例污染。"""
    try:
        import src.antigravity_telemetry as telemetry

        telemetry._ACCOUNT_CACHE.clear()
        telemetry._COUNTRY_INFLIGHT.clear()
    except Exception:
        pass
    yield
    try:
        import src.antigravity_telemetry as telemetry

        telemetry._ACCOUNT_CACHE.clear()
        telemetry._COUNTRY_INFLIGHT.clear()
    except Exception:
        pass
