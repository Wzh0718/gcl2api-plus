"""agy ACP（Agent Client Protocol）stdio 客户端。

按 t3code 的接法实现（`AntigravityAcpSupport.ts`）：

1. ``initialize`` 之后立即 ``authenticate``（默认 ``oauth-personal``）；
2. keyring 有登录态时 authenticate 直接返回 tier，否则由 stdout/stderr 抛
   ``https://accounts.google.com/...``，交给调用方打开浏览器；
3. ``session/new`` 返回 ``sessionId`` 与 ``availableModels``；
4. ``session/set_model`` 的 modelId 必须来自上一步的目录；
5. ``session/prompt`` 以 ``session/update`` 流回增量，最终返回 ``stopReason``。

配置优先级（高 → 低）：显式参数 > 账号级（credential["acp"]）> 面板配置
（``antigravity_acp_*``）> 环境变量（``AGY_ACP_*``）> 模块默认值。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

DEFAULT_COMMAND = "agy"
DEFAULT_AUTH_METHOD = "oauth-personal"
DEFAULT_TIMEOUT = 300.0
DEFAULT_CLIENT_NAME = "gcli2api"
DEFAULT_CLIENT_VERSION = "1.0"

AUTH_URL_RE = re.compile(r"https://accounts\.google\.com/\S+")
VERSION_RE = re.compile(r"^(?:v|agy_acp_server_)?(\d+)\.(\d+)\.(\d+)")

# t3code 的版本门：>=1.5.1 模型对所有 ACP 客户端开放；>=1.5.0 下一条 prompt
# 可以 steer 运行中的 turn。
OPEN_MODEL_ACCESS_RELEASE = (1, 5, 1)
PROMPT_STEERING_RELEASE = (1, 5, 0)


class AcpError(RuntimeError):
    """ACP 进程/协议错误。"""


@dataclass(frozen=True)
class AcpConfig:
    command: str = DEFAULT_COMMAND
    subcommand: str = "acp"
    args: tuple[str, ...] = ()
    auth_method: str = DEFAULT_AUTH_METHOD
    model: Optional[str] = None
    cwd: Optional[str] = None
    timeout_seconds: float = DEFAULT_TIMEOUT
    client_fs_read: bool = False
    system_prompt_append: Optional[str] = None
    client_name: str = DEFAULT_CLIENT_NAME
    client_version: str = DEFAULT_CLIENT_VERSION
    env: Mapping[str, str] = field(default_factory=dict)
    auth_url_callback: Optional[Callable[[str], None]] = None


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _cached(key: str) -> Any:
    try:
        from config import _get_cached_config

        return _get_cached_config(key)
    except Exception:
        return None


def _first(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def resolve_acp_config(
    credential: Optional[Mapping[str, Any]] = None,
    **overrides: Any,
) -> AcpConfig:
    """按 显式 > 账号 > ENV > 面板 > 默认 解析 ACP 配置。

    ``credential`` 是凭证 JSON；账号级配置放在 ``credential["acp"]``：

    .. code-block:: json

        {"acp": {"auth_method": "oauth-personal", "model": "gemini-4-hydrogen-high",
                 "cwd": "/workspace", "timeout_seconds": 600}}

    未知键会被忽略，方便前后端版本错位时保持可用。
    """
    account = dict((credential or {}).get("acp") or {})
    env = os.environ

    def pick(key: str, env_key: str, config_key: str, default: Any) -> Any:
        # 账号级 > 面板配置 > ENV > 默认；显式参数始终最高。面板配置排 ENV 之前，
        # 与 hub 版本键的约定一致（部署期用 ENV 兜底，运行期面板可改）。
        return _first(
            overrides.get(key),
            account.get(key),
            _cached(config_key),
            env.get(env_key),
            default,
        )

    command = pick("command", "AGY_ACP_COMMAND", "antigravity_acp_command", DEFAULT_COMMAND)
    auth_method = pick(
        "auth_method", "AGY_ACP_AUTH_METHOD", "antigravity_acp_auth_method", DEFAULT_AUTH_METHOD
    )
    model = pick("model", "AGY_ACP_MODEL", "antigravity_acp_model", None)
    cwd = pick("cwd", "AGY_ACP_CWD", "antigravity_acp_cwd", None)
    timeout_raw = pick(
        "timeout_seconds", "AGY_ACP_TIMEOUT_SECONDS", "antigravity_acp_timeout_seconds", DEFAULT_TIMEOUT
    )
    try:
        timeout = float(timeout_raw)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT

    fs_read_raw = pick(
        "client_fs_read", "AGY_ACP_CLIENT_FS_READ", "antigravity_acp_client_fs_read", False
    )
    append = pick(
        "system_prompt_append",
        "AGY_ACP_SYSTEM_PROMPT_APPEND",
        "antigravity_acp_system_prompt_append",
        None,
    )
    client_name = pick(
        "client_name", "AGY_ACP_CLIENT_NAME", "antigravity_acp_client_name", DEFAULT_CLIENT_NAME
    )
    client_version = pick(
        "client_version", "AGY_ACP_CLIENT_VERSION", "antigravity_acp_client_version",
        DEFAULT_CLIENT_VERSION,
    )

    resolved_command = shutil.which(str(command)) or str(command)
    extra_env = dict(account.get("env") or {})
    extra_env.update(overrides.get("env") or {})
    args = tuple(overrides.get("args") or account.get("args") or ())

    if "subcommand" in overrides:
        # 显式传空串表示“直接执行 command，不追加 acp 子命令”（测试桩/自定义 wrapper）。
        subcommand = overrides["subcommand"]
    else:
        subcommand = _first(
            account.get("subcommand"),
            _cached("antigravity_acp_subcommand"),
            env.get("AGY_ACP_SUBCOMMAND"),
            "acp",
        )
    return AcpConfig(
        command=str(resolved_command),
        subcommand="" if subcommand in (None, "-") else str(subcommand),
        args=tuple(str(a) for a in args),
        auth_method=str(auth_method),
        model=str(model) if model else None,
        cwd=str(cwd) if cwd else None,
        timeout_seconds=timeout,
        client_fs_read=_truthy(fs_read_raw),
        system_prompt_append=str(append) if append else None,
        client_name=str(client_name),
        client_version=str(client_version),
        env=extra_env,
        auth_url_callback=overrides.get("auth_url_callback"),
    )


def parse_version(text: Optional[str]) -> Optional[tuple[int, int, int]]:
    match = VERSION_RE.match((text or "").strip())
    if not match:
        return None
    return tuple(int(x) for x in match.groups())  # type: ignore[return-value]


class AcpClient:
    """一条 ACP stdio 会话。

    只负责协议；凭证注入（keyring / ADC / 环境变量）由调用方决定，通过
    ``config.env`` 传入。
    """

    def __init__(self, config: AcpConfig):
        self.config = config
        self._proc: Optional[subprocess.Popen[str]] = None
        self._next_id = 0
        self._lock = threading.Lock()
        self._responses: Dict[int, dict] = {}
        self._notifications: List[dict] = []
        self._stderr_lines: List[str] = []
        self._auth_url: Optional[str] = None
        self._readers: List[threading.Thread] = []
        self.initialize_result: Optional[dict] = None
        self.auth_methods: List[str] = []
        self.auth_method_used: Optional[str] = None
        self.session_id: Optional[str] = None
        self.available_models: List[dict] = []

    # ---------- lifecycle ----------

    def __enter__(self) -> "AcpClient":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def start(self) -> "AcpClient":
        if self._proc is not None:
            return self
        env = dict(os.environ)
        env.update(self.config.env)
        args = [self.config.command]
        if self.config.subcommand:
            args.extend([self.config.subcommand, "--disable-telemetry"])
        args.extend(self.config.args)
        try:
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
                cwd=self.config.cwd,
            )
        except FileNotFoundError as exc:
            raise AcpError(f"找不到 ACP 可执行文件: {self.config.command}") from exc
        self._readers = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._readers:
            thread.start()
        return self

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    # ---------- transport ----------

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" in message and ("result" in message or "error" in message):
                with self._lock:
                    self._responses[int(message["id"])] = message
            else:
                with self._lock:
                    self._notifications.append(message)
                self._scan_auth_url(line)

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            line = line.rstrip("\n")
            if not line:
                continue
            with self._lock:
                self._stderr_lines.append(line)
            self._scan_auth_url(line)

    def _scan_auth_url(self, line: str) -> None:
        match = AUTH_URL_RE.search(line)
        if match and self._auth_url is None:
            self._auth_url = match.group(0)
            callback = self.config.auth_url_callback
            if callback is not None:
                try:
                    callback(self._auth_url)
                except Exception:
                    pass

    @property
    def auth_url(self) -> Optional[str]:
        return self._auth_url

    @property
    def stderr_tail(self) -> List[str]:
        with self._lock:
            return list(self._stderr_lines[-20:])

    def _send(self, method: str, params: Mapping[str, Any], timeout: float) -> dict:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AcpError("ACP 进程未启动")
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise AcpError(f"ACP 写入失败: {exc}") from exc

        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                response = self._responses.pop(request_id, None)
            if response is not None:
                if "error" in response:
                    error = response["error"]
                    raise AcpError(f"{method} 失败: {error.get('code')} {error.get('message')}")
                return response.get("result") or {}
            if proc.poll() is not None:
                raise AcpError(f"ACP 进程提前退出: {self.stderr_tail[-3:]}")
            time.sleep(0.02)
        raise AcpError(f"{method} 超时（{timeout:.0f}s）")

    def drain_notifications(self) -> List[dict]:
        with self._lock:
            items, self._notifications = self._notifications, []
        return items

    # ---------- protocol ----------

    def initialize(self, timeout: Optional[float] = None) -> dict:
        result = self._send(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": self._client_capabilities(),
                # 1.5.31 的 ACP UA 会把 clientInfo 映射成 host_path=<name>/<version>；
                # 缺省时客户端只能报 unknown/unknown。显式声明自身身份更接近真实接入。
                "clientInfo": {
                    "name": self.config.client_name,
                    "version": self.config.client_version,
                },
            },
            timeout or 60.0,
        )
        self.initialize_result = result
        self.auth_methods = [
            str(method.get("id"))
            for method in result.get("authMethods", [])
            if isinstance(method, Mapping) and method.get("id")
        ]
        return result

    def authenticate(self, method_id: Optional[str] = None, timeout: Optional[float] = None) -> dict:
        requested = method_id or self.config.auth_method
        chosen = requested
        # 1.5.28 及更早版本由 ACP 单独宣告 oauth-business；1.5.31 已移除该
        # method，业务账号统一走 oauth-personal（登录后按 license 识别）。
        # 旧配置若仍指定 oauth-business，按初始化返回的 authMethods 回退，
        # 避免把“方法不存在”误当成无权益而落入免费态。
        if self.auth_methods and requested not in self.auth_methods:
            if "oauth-personal" in self.auth_methods:
                chosen = "oauth-personal"
            else:
                chosen = self.auth_methods[0]
        self.auth_method_used = chosen
        return self._send(
            "authenticate",
            {"methodId": chosen},
            timeout or 90.0,
        )

    def new_session(
        self,
        cwd: Optional[str] = None,
        mcp_servers: Optional[Iterable[Mapping[str, Any]]] = None,
        timeout: Optional[float] = None,
    ) -> dict:
        params: Dict[str, Any] = {
            "cwd": cwd or self.config.cwd or os.getcwd(),
            "mcpServers": list(mcp_servers or []),
        }
        append = self.config.system_prompt_append
        if append and self._meta_supports_system_prompt_append():
            params["_meta"] = {"antigravity": {"systemPrompt": {"append": append}}}
        result = self._send("session/new", params, timeout or 90.0)
        self.session_id = result.get("sessionId")
        models = (result.get("models") or {}).get("availableModels") or []
        self.available_models = [dict(m) for m in models if isinstance(m, Mapping)]
        return result

    def set_model(self, model_id: Optional[str] = None, timeout: Optional[float] = None) -> dict:
        sid = self._require_session()
        model_id = model_id or self.config.model or self._first_model_id()
        if not model_id:
            raise AcpError("没有可用模型：session/new 未返回 availableModels，且未显式配置 model")
        return self._send(
            "session/set_model", {"sessionId": sid, "modelId": model_id}, timeout or 60.0
        )

    def prompt(
        self,
        text: str,
        timeout: Optional[float] = None,
        on_update: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        sid = self._require_session()
        chunks: List[str] = []

        result = self._send_collecting(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
            timeout or self.config.timeout_seconds,
            on_update,
            chunks,
        )
        result.setdefault("text", "".join(chunks))
        return result

    def cancel(self, timeout: Optional[float] = None) -> None:
        sid = self._require_session()
        try:
            self._send("session/cancel", {"sessionId": sid}, timeout or 15.0)
        except AcpError:
            # cancel 是尽力而为；进程可能已经结束当前 turn。
            pass

    # ---------- helpers ----------

    def _send_collecting(
        self,
        method: str,
        params: Mapping[str, Any],
        timeout: float,
        on_update: Optional[Callable[[dict], None]],
        chunks: List[str],
    ) -> dict:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AcpError("ACP 进程未启动")
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}) + "\n")
        proc.stdin.flush()

        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                response = self._responses.pop(request_id, None)
                pending, self._notifications = self._notifications, []
            for note in pending:
                self._handle_update(note, on_update, chunks)
            if response is not None:
                if "error" in response:
                    error = response["error"]
                    raise AcpError(f"{method} 失败: {error.get('code')} {error.get('message')}")
                return response.get("result") or {}
            if proc.poll() is not None:
                raise AcpError(f"ACP 进程提前退出: {self.stderr_tail[-3:]}")
            time.sleep(0.02)
        raise AcpError(f"{method} 超时（{timeout:.0f}s）")

    @staticmethod
    def _handle_update(note: Mapping[str, Any], on_update: Optional[Callable[[dict], None]], chunks: List[str]) -> None:
        if note.get("method") != "session/update":
            return
        update = ((note.get("params") or {}).get("update") or {})
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text" and content.get("text"):
                chunks.append(str(content["text"]))
        if on_update is not None:
            try:
                on_update(dict(update))
            except Exception:
                pass

    def _client_capabilities(self) -> dict:
        return {
            "fs": {"readTextFile": bool(self.config.client_fs_read), "writeTextFile": False},
            "terminal": False,
        }

    def _meta_supports_system_prompt_append(self) -> bool:
        caps = (self.initialize_result or {}).get("agentCapabilities") or {}
        meta = caps.get("_meta") or {}
        antigravity = meta.get("antigravity") or {}
        system_prompt = antigravity.get("systemPrompt") or {}
        return bool(system_prompt.get("append"))

    def _first_model_id(self) -> Optional[str]:
        for model in self.available_models:
            model_id = model.get("modelId") or model.get("id")
            if model_id:
                return str(model_id)
        return None

    def _require_session(self) -> str:
        if not self.session_id:
            raise AcpError("尚未创建会话：先调用 new_session()")
        return self.session_id


def run_prompt(
    text: str,
    credential: Optional[Mapping[str, Any]] = None,
    on_update: Optional[Callable[[dict], None]] = None,
    **overrides: Any,
) -> dict:
    """一次性跑完整链路：initialize → authenticate → session/new → set_model → prompt。"""
    config = resolve_acp_config(credential, **overrides)
    if overrides.get("auth_url_callback"):
        config = replace(config, auth_url_callback=overrides["auth_url_callback"])
    with AcpClient(config) as client:
        client.initialize()
        auth = client.authenticate()
        session = client.new_session()
        client.set_model()
        result = client.prompt(text, on_update=on_update)
        return {
            "auth": auth,
            "session": session,
            "models": client.available_models,
            "result": result,
            "auth_url": client.auth_url,
        }
