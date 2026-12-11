# agy ACP 客户端配置

`src/agy_acp_client.py` 按 t3code（`AntigravityAcpSupport.ts`）的接法实现：
`initialize → authenticate → session/new → session/set_model → session/prompt`。
授权走 ACP 原生 `authenticate`（默认 `oauth-personal`）：keyring 有登录态时直接
返回 tier，否则从 stdout/stderr 捕获 `https://accounts.google.com/...` 交给调用方。

## 配置优先级

```
显式参数 > 账号级 credential["acp"] > 面板配置 antigravity_acp_* > 环境变量 AGY_ACP_* > 默认值
```

面板键即使暂时没有 UI，也可以由配置系统写入；键名固定，便于后续加面板项。

## 全局（面板 / ENV）

| 面板键 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `antigravity_acp_command` | `AGY_ACP_COMMAND` | `agy` | 可执行文件；自动走 `which` |
| `antigravity_acp_auth_method` | `AGY_ACP_AUTH_METHOD` | `oauth-personal` | `oauth-personal` / `oauth-business` |
| `antigravity_acp_model` | `AGY_ACP_MODEL` | 空 | 空则取 `session/new` 的第一个 `availableModels` |
| `antigravity_acp_cwd` | `AGY_ACP_CWD` | 进程 cwd | 会话工作目录 |
| `antigravity_acp_timeout_seconds` | `AGY_ACP_TIMEOUT_SECONDS` | `300` | 单轮 prompt 超时 |
| `antigravity_acp_client_fs_read` | `AGY_ACP_CLIENT_FS_READ` | `false` | 声明 `fs.readTextFile`；写文件始终 false |
| `antigravity_acp_system_prompt_append` | `AGY_ACP_SYSTEM_PROMPT_APPEND` | 空 | 仅当 agent 声明 `_meta.antigravity.systemPrompt.append` 时生效 |
| `antigravity_acp_subcommand` | `AGY_ACP_SUBCOMMAND` | `acp` | 传空串表示直接执行 command（测试桩/wrapper） |

## 账号级（凭证 JSON）

```json
{
  "project_id": "aicode-consumers",
  "refresh_token": "...",
  "acp": {
    "auth_method": "oauth-personal",
    "model": "gemini-4-hydrogen-high",
    "cwd": "/workspace",
    "timeout_seconds": 600,
    "system_prompt_append": "extra rules",
    "env": {"HTTPS_PROXY": "http://127.0.0.1:7890"},
    "args": ["--process-per-session"]
  }
}
```

账号级只会被显式参数覆盖；`env` 会叠加到子进程环境（不写回凭证存储）。

## 探测

```bash
python scripts/agy_acp_probe.py --model gemini-4-hydrogen-high \
    --prompt "Reply with exactly OK" --timeout 120
```

输出包含 `agent`、`auth`（tier）、`session`、模型数量和流式正文；`--json` 打印完整结果。
`--credential creds/ag_xxx.json` 可验证账号级配置生效。

## 版本门

- `>=1.5.1`：模型对所有 ACP 客户端开放（更早只给白名单编辑器）；
- `>=1.5.0`：下一条 prompt 可 steer 运行中的 turn；
- `>=1.5.22`：不再声明 `mcpCapabilities`，但仍接受用户配置的 HTTP MCP。

## 测试

```bash
python -m pytest tests/test_agy_acp_client.py -q
```

测试用本地假 agent 覆盖握手、授权 URL 捕获、系统提示 `_meta`、配置优先级，
不依赖真实账号与网络。
