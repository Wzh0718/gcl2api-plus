# agy ACP 客户端配置

`src/agy_acp_client.py` 按 t3code（`AntigravityAcpSupport.ts`）的接法实现：
`initialize → authenticate → session/new → session/set_model → session/prompt`。
授权走 ACP 原生 `authenticate`（默认 `oauth-personal`）：keyring 有登录态时直接
返回 tier，否则从 stdout/stderr 捕获 `https://accounts.google.com/...` 交给调用方。

## 配置优先级

```
显式参数 > 账号级 credential["acp"] > 面板配置 antigravity_acp_* > 环境变量 AGY_ACP_* > 默认值
```

面板「兼容与模型 → CLI 客户端（TUI / ACP）」已提供全部 `antigravity_acp_*` 配置项；
键名固定，也可由配置系统写入。

## 全局（面板 / ENV）

| 面板键 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `antigravity_acp_command` | `AGY_ACP_COMMAND` | `agy` | 可执行文件；自动走 `which` |
| `antigravity_acp_auth_method` | `AGY_ACP_AUTH_METHOD` | `oauth-personal` | `oauth-personal`；1.5.31 起不再宣告 `oauth-business`，旧配置会自动回退到 `oauth-personal` |
| `antigravity_acp_model` | `AGY_ACP_MODEL` | 空 | 空则取 `session/new` 的第一个 `availableModels` |
| `antigravity_acp_cwd` | `AGY_ACP_CWD` | 进程 cwd | 会话工作目录 |
| `antigravity_acp_timeout_seconds` | `AGY_ACP_TIMEOUT_SECONDS` | `300` | 单轮 prompt 超时 |
| `antigravity_acp_client_fs_read` | `AGY_ACP_CLIENT_FS_READ` | `false` | 声明 `fs.readTextFile`；写文件始终 false |
| `antigravity_acp_system_prompt_append` | `AGY_ACP_SYSTEM_PROMPT_APPEND` | 空 | 仅当 agent 声明 `_meta.antigravity.systemPrompt.append` 时生效 |
| `antigravity_acp_client_name` | `AGY_ACP_CLIENT_NAME` | `gcli2api` | `initialize.clientInfo.name`；1.5.31 会把它映射为 UA `host_path` 的前半段 |
| `antigravity_acp_client_version` | `AGY_ACP_CLIENT_VERSION` | `1.0` | `initialize.clientInfo.version`；未声明时为 `unknown/unknown` |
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
- `>=1.5.22`：一度不再声明 `mcpCapabilities`；`>=1.5.26` 起在默认单进程模式重新
  声明 `mcpCapabilities.http` 并支持 HTTP MCP（旧配置仍兼容）。
- `>=1.5.31`：`authenticate` 的 `authMethods` 只保留 `oauth-personal` / `gemini-api-key` /
  `agent-platform`，移除 `oauth-business`；业务账号登录后按 license 识别。
  `initialize` 的 `clientInfo` 会进入 UA 的 `host_path=<name>/<version>`；
  同时 ACP 的 `/usage` 通过 `available_commands_update` 宣告。

## 1.5.31 适配说明

- **UA 形态**：1.5.31 TUI 的 UA 以 `...; auth_method=consumer)` 结尾；ACP 在其后
  追加 `; host_path=<clientInfo.name>/<clientInfo.version>`，使用
  `--disable-telemetry` 时还会追加 `; datacollection_opt_in=false`。
  网关侧用面板「兼容与模型 → CLI 客户端（TUI / ACP）」的 `antigravity_cli_surface`
  （或 `ANTIGRAVITY_CLI_SURFACE=tui|acp`）选择对应形态，面板值优先于环境变量；
  ACP 形态的
  `host_path` 默认 `unknown/unknown`，可用 `ANTIGRAVITY_CLI_HOST_PATH` 覆盖；
  `ANTIGRAVITY_CLI_DATACOLLECTION_OPT_IN=false` 可补齐遥测关闭字段。
- **System 基线**：`src/prompts/antigravity-cli-1.5.31.txt`（TUI）与
  `antigravity-cli-1.5.31-acp.txt`（ACP）均来自 1.5.31 隔离环境实抓；两者只有
  `<cli_overrides>` 的 plan/artifact 审批说明不同。基线由同一 surface 开关选择。
- **生成信封**：1.5.31 的 `streamGenerateContent.request` 使用 camelCase
  `sessionId`（int64 字符串）而不是旧网关曾使用的 `session_id`；Gemini 4 系在
  `generationConfig.thinkingConfig` 使用 `thinkingLevel`（low/medium/high/xhigh）。
- **版本/构建号**：UA 默认 `antigravity/cli/1.5.32` + `cl=1045645575`。
  1.5.31 能识别 `ws-ai-ultra-business-tier` 等业务档位；低于 1.5.31 的 CLI
  可能把 Gemini Business 账号显示/回落为 free，因此不要回退到旧版本。

## 1.5.32 适配补充（Gemini Teams / Business）

- **启动与额度端点**：1.5.32 修复非 consumer 会话把 startup/quota 请求发往
  consumer 端点的问题。业务账号（Gemini Teams Standard/Premium、Workspace
  PAYG、Gemini Enterprise）改用 `businessaicode.googleapis.com/v1beta`：
  `:fetchConfig` / `:fetchQuotaStatus`（带 `entitlement.userTier` 查询参数），
  生成请求走 `:generateContent` / `:streamGenerateContent`。
- **账号轨道头**：API 请求新增 `X-Aicode-Account-Track: consumer|business`；
  业务账号 UA 为 `...; auth_method=gcp; datacollection_opt_in=false;
  telemetry_force_disabled=true`。
- **统一登录令牌**：官方 `agy login` 生成的
  `~/.gemini/antigravity-cli/antigravity-oauth-token-unified` 可直接上传到面板；
  网关会识别其 `token` 嵌套结构与 `auth_method/user_tier/project_id/region`
  元数据，使用 `antigravity_unified` client 刷新，并按业务/消费轨道带
  `aicode` scope（业务账号需要）。
- **System 基线**：比对 1.5.32 二进制内的 system 模板与 1.5.31 实抓基线未发现
  变更（见 `reports/agy-cli-1.5.32-业务通道-2026-12-17.md`），继续使用
  `antigravity-cli-1.5.31*.txt`。

## 测试

```bash
python -m pytest tests/test_agy_acp_client.py -q
```

测试用本地假 agent 覆盖握手、授权 URL 捕获、系统提示 `_meta`、配置优先级，
不依赖真实账号与网络。
