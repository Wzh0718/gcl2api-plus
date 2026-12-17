# agy CLI 1.5.31 适配与 Gemini Business 验证（2026-12-17）

## 1. 版本与抓包基线

- 官方二进制：`google-antigravity/antigravity-cli` 1.5.31（2026-12-15 发布，
  `agy_cli_linux_x64.tar.gz`，`cl=1044443475`）。
- TUI（`-p` 非交互路径）与 ACP（`agy acp`）都实抓了
  `loadCodeAssist → fetchUserInfo → fetchAdminControls →
  retrieveUserQuotaSummary → fetchAvailableModels → listExperiments →
  writeTrajectoryAcls → streamGenerateContent` 全链路。
- 生产账号只使用账号自己的 refresh_token 与既有出口；抓包与验证完成后
  已删除凭据文件并恢复本机 keyring。

## 2. 1.5.31 相对旧基线的变化

| 项 | 1.5.31 实抓结果 |
|---|---|
| TUI UA | `antigravity/cli/1.5.31 (aidev_client; os_type=linux; arch=amd64; cl=1044443475; auth_method=consumer)` |
| ACP UA | 在 TUI UA 基础上追加 `datacollection_opt_in=false; host_path=<clientInfo.name>/<clientInfo.version>`；不传 `clientInfo` 时为 `unknown/unknown` |
| System 基线 | 隔离环境实抓后落盘为占位模板（TUI 16996 字节、ACP 17111 字节）；ACP 多 `<cli_overrides>` 里一句 plan/artifact 审批说明；1.5.20 的 `<terminal_sandbox>` 已删除，新增 `<cli_overrides>` |
| 生成信封 | `request` 内部用 camelCase `sessionId`（int64 字符串）；顶层 `userAgent` 恒为 `antigravity`，无 `metadata`；`requestType=agent` |
| Gemini 4 思考配置 | `generationConfig.thinkingConfig = {includeThoughts: true, thinkingLevel: "HIGH"}`（low/medium/high/xhigh 随模型档位） |
| 工作区/业务账号 | 用带 `isWorkspaceUser=true` 与 `ws-ai-ultra-business-tier` 的响应复跑官方 TUI，生成请求仍为 `userAgent=antigravity`、无 `metadata`，说明非 Gmail 邮箱不应改用 jetski 指纹 |
| ACP authMethods | 1.5.31 只返回 `oauth-personal`、`gemini-api-key`、`agent-platform`；1.5.28 的 `oauth-business` 已移除 |

## 3. 代码适配

- `src/utils.py`：CLI 默认版本/构建号改为 1.5.31/1044443475；新增
  `ANTIGRAVITY_CLI_SURFACE=tui|acp`、`ANTIGRAVITY_CLI_HOST_PATH`、
  `ANTIGRAVITY_CLI_DATACOLLECTION_OPT_IN`，按形态生成 UA。
- `src/converter/antigravity_system_prompt.py` 与
  `src/prompts/antigravity-cli-1.5.31*.txt`：升级 CLI 基线，TUI/ACP 分开落盘；
  动态字段仍用占位符。
- `src/api/antigravity.py`：出站 `sessionId` 恢复 camelCase；CLI 通道非 Gmail
  账号继续使用 `antigravity`，不再用 `jetski`；`ws-ai-ultra-business-tier`
  等业务/工作区付费档按 paid 处理。
- `src/converter/gemini_fix.py`：补 Gemini 4 的 thinkingLevel 解析与
  antigravity 请求下发。
- `src/agy_acp_client.py`：initialize 携带 `clientInfo`；`authenticate` 按
  初始化返回的 `authMethods` 回退，旧 `oauth-business` 配置自动切到
  `oauth-personal`。
- 面板「兼容与模型 → CLI 客户端（TUI / ACP）」新增 `antigravity_cli_surface` 与
  全部 `antigravity_acp_*` 配置项；面板值优先于环境变量，桌面/移动端模板与
  `front/common.js` 均支持加载、保存和校验。
- `src/bridge_audit.py`：CLI 基线识别兼容 1.5.20（`terminal_sandbox`）与
  1.5.31（`cli_overrides`）。
- 文档：`docs/AGY-ACP.md`、`docs/CUSTOMIZATION.md`、`.env.example`。

## 4. 验证结果

```text
.venv/bin/python -m pytest tests/ -q
→ 2461 passed, 68 skipped

.venv/bin/python -m compileall -q src scripts config.py web.py
→ 通过

node --check front/common.js
→ 通过
```

ACP 真实子进程（1.5.31，生产 free 号）：

```text
agentInfo = Antigravity ACP Server 1.5.31
authMethods = ['oauth-personal', 'gemini-api-key', 'agent-platform']
auth_method_used = oauth-personal（显式配置 oauth-business 时自动回退）
UA = antigravity/cli/1.5.31 (...; datacollection_opt_in=false; host_path=gcli2api/1.0)
session/new 返回 4 个 Hydrogen 模型；session/prompt 返回 stopReason=end_turn
正文：⚠ Verification Required
```

生产账号请求信封对比：用 `normalize_gemini_request` + `wrap_cli_request` +
`build_antigravity_headers` 生成请求，经生产账号绑定出口发往
`daily-cloudcode-pa.googleapis.com`，返回与官方 CLI 1.5.31 相同的账号级 403
（`VALIDATION_REQUIRED`）；请求体已确认 `sessionId`、thinkingLevel、
`userAgent=antigravity` 和 1.5.31 system 基线均与实抓一致。

## 5. 当前环境阻塞

生产 `47.88.89.58` 账号池没有可成功的账号可供端到端 200 验证：

- 7 个未禁用账号全部为 `validation_required`（`Verify your account to continue`）；
- 2 个 `eligible` 的 disabled pro 账号 refresh_token 已失效（`invalid_grant`）；
- 历史导出的 `3131b9e4` 账号 refresh 有效、`loadCodeAssist` 为 eligible 且
  `paidTier=g1-plus-tier`，但生成请求返回 403
  `TOS_VIOLATION`（“This service has been disabled in this account for violation
  of Terms of Service”）。

因此本轮已完成官方 1.5.31 TUI/ACP 实抓对齐、单元/全量测试和 ACP 真实子进程
验证；生产账号的 200 端到端验证需要在五个 Gemini Business 席位完成登录/
验证后再跑一次。

## 6. 后续注意

- 1.5.32 已于 2026-12-16 发布，release notes 明确包含非 consumer（Gemini
  Enterprise 等）会话把 startup/quota 请求发往 consumer 端点的修复；Gemini
  Business 账号正式上线前建议再评估升级到 1.5.32。
- 版本与构建号必须成对更新；换版本前先重新实抓 UA 的 `cl`。
