"""
Main Web Integration - Integrates all routers and modules
集合router并开启主服务
"""

import asyncio
import ctypes
import gc
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from config import get_server_host, get_server_keep_alive_timeout, get_server_port
from log import log

# Import managers and utilities
from src.credential_manager import credential_manager
from src.converter.remote_images import RemoteImageError

# Import all routers
from src.router.antigravity.openai import router as antigravity_openai_router
from src.router.antigravity.responses import router as antigravity_responses_router
from src.router.antigravity.gemini import router as antigravity_gemini_router
from src.router.antigravity.anthropic import router as antigravity_anthropic_router
from src.router.antigravity.model_list import router as antigravity_model_list_router
from src.router.vertex.gemini import router as vertex_gemini_router
from src.router.vertex.openai import router as vertex_openai_router
from src.router.vertex.model_list import router as vertex_model_list_router
from src.task_manager import shutdown_all_tasks
from src.panel import router as panel_router
from src.panel.auth import refresh_import_worker
from src.request_features import RequestContentMiddleware
from src.request_timing import RequestTimingMiddleware
from src.keeplive import keepalive_service
from src.antigravity_403_recheck import recheck_service

# 全局凭证管理器
global_credential_manager = None

# ==================== 内存管理 ====================

# 尝试获取 libc 的 malloc_trim 函数
_libc = None
_malloc_trim = None
try:
    _libc = ctypes.CDLL("libc.so.6")
    _malloc_trim = _libc.malloc_trim
    _malloc_trim.argtypes = [ctypes.c_size_t]
    _malloc_trim.restype = ctypes.c_int
except (OSError, AttributeError):
    pass  # 非 Linux 或不支持 malloc_trim


def _get_rss_mb() -> float:
    """获取当前进程的 RSS（MB），仅 Linux 可用"""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    return 0.0


async def _memory_trim_loop():
    """
    定期执行 GC + malloc_trim，将 glibc 堆中的空闲页归还给操作系统。
    glibc 的 malloc 默认不会主动归还内存，导致 Python 进程的 RSS 持续增长。
    每 60 秒执行一次，每次开销极低（< 1ms）。
    """
    while True:
        try:
            await asyncio.sleep(60)

            rss_before = _get_rss_mb()

            # 强制 GC 回收循环引用
            gc.collect()

            # 调用 malloc_trim 归还空闲内存给 OS
            if _malloc_trim is not None:
                _malloc_trim(0)

            rss_after = _get_rss_mb()
            freed = rss_before - rss_after

            if freed > 10:  # 只在释放了 >10MB 时记录
                log.info(f"[MEM] malloc_trim: {rss_before:.0f}MB → {rss_after:.0f}MB (释放 {freed:.0f}MB)")
            elif rss_after > 500:  # RSS > 500MB 时始终记录
                log.debug(f"[MEM] malloc_trim: {rss_before:.0f}MB → {rss_after:.0f}MB")

        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"[MEM] malloc_trim 异常: {e}")

_memory_trim_task = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global global_credential_manager

    from src.antigravity_telemetry import telemetry_service
    telemetry_service.closed = False

    log.info("启动 GCLI2API 主服务")

    # 初始化配置缓存（优先执行）
    try:
        import config
        await config.init_config()
        log.info("配置缓存初始化成功")
    except Exception as e:
        log.error(f"配置缓存初始化失败: {e}")

    # 初始化全局凭证管理器（通过单例工厂）
    try:
        # credential_manager 会在第一次调用时自动初始化
        # 这里预先触发初始化以便在启动时检测错误
        await credential_manager._get_or_create()
        log.info("凭证管理器初始化成功")
    except Exception as e:
        log.error(f"凭证管理器初始化失败: {e}")
        global_credential_manager = None

    # AGY 原生传输只在显式启用时启动；失败时不静默退回另一套指纹。
    try:
        from config import get_antigravity_native_transport_enabled

        if await get_antigravity_native_transport_enabled():
            from src.agy_native_transport import agy_native_transport

            await agy_native_transport.start()
            log.info("AGY Go 原生传输已启动")
    except Exception as e:
        log.error(f"AGY 原生传输启动失败: {type(e).__name__}")
        raise

    # Health probes run after transport startup and never block inference.
    from src.antigravity_health_refresh import start_health_refresh
    await start_health_refresh()

    # OAuth回调服务器将在需要时按需启动

    # 启动保活服务（未配置URL时自动跳过，零开销）
    try:
        await keepalive_service.start()
    except Exception as e:
        log.error(f"保活服务启动失败: {e}")

    # 启动 403 封禁账号定期复检服务（配置关闭时自动跳过）
    try:
        await recheck_service.start()
    except Exception as e:
        log.error(f"403复检服务启动失败: {e}")

    # 启动 PX6 代理池定时同步（未保存 key 时自动跳过）
    try:
        from src.px6_refresh import px6_refresh_service
        await px6_refresh_service.start()
    except Exception as e:
        log.error(f"PX6 同步服务启动失败: {e}")

    # 额度/档位低频对账（整池轮次租约、每轮 2 个号、每号 1h 租约）
    try:
        from src.antigravity_quota_sweep import start_sweep
        await start_sweep()
    except Exception as e:
        log.error(f"额度对账服务启动失败: {e}")

    # 调用监控：预热内存缓冲并按保留期执行一次启动清理
    try:
        from src.call_monitor import get_call_monitor

        call_monitor = await get_call_monitor()
        await call_monitor.preload()
        await call_monitor.cleanup()
    except Exception as e:
        log.error(f"调用监控初始化失败: {e}")

    # 启动内存回收任务（定期 GC + malloc_trim）
    global _memory_trim_task
    _memory_trim_task = asyncio.create_task(
        _memory_trim_loop(), name="memory_trim"
    )
    if _malloc_trim is not None:
        log.info("[MEM] 内存回收任务已启动（每60秒执行 gc.collect + malloc_trim）")
    else:
        log.info("[MEM] 内存回收任务已启动（仅 gc.collect，malloc_trim 不可用）")

    from src.request_capture import capture_maintenance_loop, capture_writer_lifespan

    async with capture_writer_lifespan():
        capture_task = asyncio.create_task(capture_maintenance_loop(), name="request_capture_cleanup")
        import_task = asyncio.create_task(refresh_import_worker(), name="refresh_import_worker")
        try:
            yield
        finally:
            capture_task.cancel()
            import_task.cancel()
            await asyncio.gather(capture_task, import_task, return_exceptions=True)

    # 清理资源
    log.info("开始关闭 GCLI2API 主服务")

    from src.antigravity_health_refresh import stop_health_refresh
    await stop_health_refresh()

    # 停止保活服务
    from src.dingtalk_alert import flush_status_alerts
    await flush_status_alerts()

    try:
        await keepalive_service.stop()
    except Exception as e:
        log.error(f"关闭保活服务时出错: {e}")

    # 停止 403 复检服务
    try:
        await recheck_service.stop()
    except Exception as e:
        log.error(f"关闭403复检服务时出错: {e}")

    # 停止 PX6 定时同步
    try:
        from src.px6_refresh import px6_refresh_service
        await px6_refresh_service.stop()
    except Exception as e:
        log.error(f"关闭 PX6 同步服务时出错: {e}")

    # 停止额度/档位对账
    try:
        from src.antigravity_quota_sweep import stop_sweep
        await stop_sweep()
    except Exception as e:
        log.error(f"关闭额度对账服务时出错: {e}")

    # 停止内存回收任务
    if _memory_trim_task and not _memory_trim_task.done():
        _memory_trim_task.cancel()
        try:
            await _memory_trim_task
        except asyncio.CancelledError:
            pass

    # 首先关闭所有异步任务
    try:
        await shutdown_all_tasks(timeout=10.0)
        log.info("所有异步任务已关闭")
    except Exception as e:
        log.error(f"关闭异步任务时出错: {e}")

    # Drain account telemetry before closing credential storage and transport.
    from src.antigravity_telemetry import telemetry_service
    await telemetry_service.close()

    # 然后关闭凭证管理器（使用单例实例而非未赋值的全局变量）
    try:
        await credential_manager.close()
        log.info("凭证管理器已关闭")
    except Exception as e:
        log.error(f"关闭凭证管理器时出错: {e}")

    try:
        from src.agy_native_transport import agy_native_transport

        await agy_native_transport.stop()
    except Exception as e:
        log.error(f"关闭 AGY 原生传输时出错: {type(e).__name__}")

    # 关闭复用的 Shadowsocks SOCKS5 监听器
    try:
        from src.shadowsocks import close_shared_bridges

        await close_shared_bridges()
        log.info("Shadowsocks 桥接监听器已关闭")
    except Exception as e:
        log.error(f"关闭 Shadowsocks 桥接监听器时出错: {e}")

    log.info("GCLI2API 主服务已停止")


# 创建FastAPI应用
app = FastAPI(
    title="GCLI2API",
    description="Gemini API proxy with OpenAI compatibility",
    version="2.0.0",
    lifespan=lifespan,
)

# CORS中间件
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Content/capture must outlive timing's post-send billing and monitor callbacks.
# Starlette wraps later registrations around earlier registrations.
app.add_middleware(RequestTimingMiddleware)
app.add_middleware(RequestContentMiddleware)
# 最外层：让来源 IP 在整个请求（含流式响应）期间可用
from src.client_ip import ClientIpMiddleware

app.add_middleware(ClientIpMiddleware)


@app.exception_handler(RemoteImageError)
async def invalid_image_url(request: Request, exc: RemoteImageError) -> JSONResponse:
    path = request.scope["route"].path
    message = str(exc)
    if path.endswith("/messages"):
        body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    elif "/models/" in path:
        body = {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": message}}
    else:
        body = {"error": {
            "type": "invalid_request_error", "code": "invalid_image_url", "message": message,
        }}
    return JSONResponse(status_code=400, content=body)


# 挂载路由器
# GeminiCLI 路由已下线：/v1/models、/v1beta/models 等 OpenAI/Gemini 格式
# 模型列表路径由 Antigravity model_list 路由接管（见 src/router/antigravity/model_list.py）。

# Antigravity路由 - 处理OpenAI格式请求并转换为Antigravity API
app.include_router(antigravity_openai_router, prefix="", tags=["Antigravity OpenAI API"])

# Antigravity路由 - OpenAI Responses API 格式兼容（/v1/responses）
app.include_router(antigravity_responses_router, prefix="", tags=["Antigravity OpenAI Responses API"])

# Antigravity路由 - 处理Gemini格式请求并转换为Antigravity API
app.include_router(antigravity_gemini_router, prefix="", tags=["Antigravity Gemini API"])

# Antigravity模型列表路由 - 处理Gemini格式的模型列表请求
app.include_router(antigravity_model_list_router, prefix="", tags=["Antigravity Model List"])

# Antigravity Anthropic Messages 路由 - Anthropic Messages 格式兼容
app.include_router(antigravity_anthropic_router, prefix="", tags=["Antigravity Anthropic Messages"])

# Panel路由 - 包含认证、凭证管理和控制面板功能
app.include_router(panel_router, prefix="", tags=["Panel Interface"])
from src.panel.antigravity_ops import router as antigravity_ops_router
app.include_router(antigravity_ops_router, prefix="", tags=["Antigravity Ops"])

# Vertex AI 路由 - Gemini 原生格式
app.include_router(vertex_gemini_router, prefix="", tags=["Vertex Gemini API"])

# Vertex AI 路由 - OpenAI 兼容格式
app.include_router(vertex_openai_router, prefix="", tags=["Vertex OpenAI API"])

# Vertex AI 路由 - 模型列表
app.include_router(vertex_model_list_router, prefix="", tags=["Vertex Model List"])

# 静态文件路由 - 服务docs目录下的文件
app.mount("/docs", StaticFiles(directory="docs"), name="docs")

# 静态文件路由 - 服务front目录下的文件（HTML、JS、CSS等）
app.mount("/front", StaticFiles(directory="front"), name="front")


# 保活接口（仅响应 HEAD）
@app.head("/keepalive")
async def keepalive() -> Response:
    return Response(status_code=200)

def main():
    """主启动函数"""
    from hypercorn.asyncio import serve
    from hypercorn.config import Config
    from hypercorn.run import run

    workers = int(os.environ.get("WORKERS", 1))
    # Keep the server's idle window above HTTPX's default 5s pool expiry.
    # This does not limit an active model request or stream.
    keep_alive_timeout = get_server_keep_alive_timeout()
    log.info(f"HTTP 空闲连接超时: {keep_alive_timeout:g} 秒")

    async def _run():
        port = await get_server_port()
        host = await get_server_host()

        log.info("=" * 60)
        log.info("启动 GCLI2API")
        log.info("=" * 60)
        log.info(f"控制面板: http://127.0.0.1:{port}")
        if workers > 1:
            log.info(f"Worker 数量: {workers}")
        log.info("=" * 60)

        config = Config()
        config.bind = [f"{host}:{port}"]
        config.accesslog = "-"
        config.errorlog = "-"
        config.loglevel = "INFO"
        config.keep_alive_timeout = keep_alive_timeout

        await serve(app, config)

    if workers == 1:
        asyncio.run(_run())
    else:
        # 多 worker 模式下 hypercorn run 自行管理进程，先同步获取配置
        port = int(os.environ.get("PORT", 7861))
        host = os.environ.get("HOST", "0.0.0.0")

        log.info("=" * 60)
        log.info("启动 GCLI2API")
        log.info("=" * 60)
        log.info(f"控制面板: http://127.0.0.1:{port}")
        log.info(f"Worker 数量: {workers}")
        log.info("=" * 60)

        config = Config()
        config.bind = [f"{host}:{port}"]
        config.accesslog = "-"
        config.errorlog = "-"
        config.loglevel = "INFO"
        config.keep_alive_timeout = keep_alive_timeout
        config.workers = workers
        config.application_path = "web:app"

        run(config)


if __name__ == "__main__":
    main()
