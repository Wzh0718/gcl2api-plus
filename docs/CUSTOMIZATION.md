# 开发与发布指南

本仓库 [Wzh0718/gcl2api-plus](https://github.com/Wzh0718/gcl2api-plus) 是独立维护的完整项目：
以 `su-kaka/gcli2api` 为代码基线二次开发，所有定制直接落在仓库主树，**不再有 custom-overlay 覆盖层，也不再做每日自动上游同步**（2026-10-16 起，见 `docs/ADR-001-完整项目化与agy-exe补充环境.md`）。

唯一发布入口：

```bash
./scripts/build-and-push.sh
```

脚本从本仓库当前 HEAD 用 `git archive` 导出干净源码，跑质量门禁后构建并推送 GitHub Container Registry。**只有已提交进 Git 的内容会进入镜像**，未提交改动不会被打包。

## 日常开发流程

1. 直接修改仓库主树代码（`src/`、`front/`、`web.py`、`config.py`、`tests/` 等）。
2. 本地验证：

   ```bash
   .venv/bin/python -m pytest tests/ -q
   python3 -m compileall -q src tests web.py config.py
   node --check front/common.js
   ```

3. 提交后执行 `./scripts/build-and-push.sh` 发布。

## 上游挑拣流程（人工）

上游 remote 保留只读，用于不定期挑拣修复：

```bash
git fetch upstream
git log --oneline HEAD..upstream/master        # 看上游新增提交
git cherry-pick <sha>                          # 按需挑拣，冲突按我方定制为准解决
```

- 挑拣是**人工、按需**行为，不再有自动同步；挑拣后必须跑全量 pytest。
- 冲突解决原则：定制功能（计费、调用监控、凭证池、403 复检、模型降级链、敏感词、图像协议等）以我方版本为准；上游在共享函数上的通用修复手工移植。

## 发布结果

脚本用 Docker Buildx 一次构建 `linux/amd64` 与 `linux/arm64` 双架构镜像（可用 `PLATFORMS` 调整），然后为同一个多架构镜像清单添加并推送两个 Tag：

```text
ghcr.io/wzh0718/gcl2api-plus:vYYYYMMDD
ghcr.io/wzh0718/gcl2api-plus:latest
```

amd64 与 arm64 主机直接 `docker pull` 同名 Tag 即可，无需指定平台。

日期固定按 `Asia/Shanghai` 生成。例如 2026 年 7 月 27 日发布：

```text
ghcr.io/wzh0718/gcl2api-plus:v20260727
ghcr.io/wzh0718/gcl2api-plus:latest
```

同一天重复执行会重新推送当天 Tag 和 `latest`。如果仓库启用了不可变 Tag 策略，已经存在的日期 Tag 可能拒绝覆盖，此时应使用新的日期 Tag。

## GitHub Actions 发布（ghcr.io）

`.github/workflows/ghcr-release.yml` 与 `build-and-push.sh` 等价：导出本仓库源码 → 质量门禁 → 用 QEMU + Buildx 构建多架构镜像，推送到 GitHub Container Registry。

- **仅手动触发**：在 Actions 页面 workflow_dispatch 执行，无定时任务；
- 认证使用内置 `GITHUB_TOKEN`（`packages: write`），无需配置额外 secret；
- 通过环境变量 `IMAGE_NAME=ghcr.io/wzh0718/gcl2api-plus` 复用同一套发布逻辑。

## 首次准备

发布机器需要：

- `git`
- `uv`
- `python3`
- `node`
- 可用的 Docker 服务（含 Docker Buildx 插件；本地构建 arm64 需要 QEMU binfmt，Docker Desktop 自带，普通 Linux 主机执行一次 `docker run --privileged --rm tonistiigi/binfmt --install arm64`）
- 访问 Python 包源、基础镜像仓库和 GitHub Container Registry 的网络

GitHub Container Registry 登录只需要提前执行一次，密码不写入脚本：

```bash
echo "$CR_PAT" | docker login ghcr.io -u <GitHub 用户名> --password-stdin
```

## 一键发布流程

`scripts/build-and-push.sh` 顺序执行：

1. 校验 `BUILD_REF`（默认 `HEAD`）可解析为 commit。
2. 检查 Docker 服务与 Buildx 可用。
3. 在 `/tmp` 下创建临时目录，用 `git archive` 导出 `BUILD_REF` 的干净源码。
4. 运行计费、Proxy、SQLite 迁移专项测试和完整 pytest。
5. 运行 Python 编译、JavaScript 语法和合并标记检查。
6. 使用 Buildx 按 `PLATFORMS`（默认 `linux/amd64,linux/arm64`）构建多架构镜像，同时添加日期 Tag 和 `latest`，并通过 `--push` 直接推送。
7. 输出镜像名和实际构建的 Git Commit，然后删除临时目录。

任何测试、构建或推送步骤失败，脚本立即退出，不继续后续步骤。

## 当前定制功能

### SQLite 单库存储

- `src/storage_adapter.py` 固定选择 SQLite。
- `src/storage/sqlite_manager.py` 管理账号、配置、Proxy 上下文和账单数据。
- 默认数据库为 `${CREDENTIALS_DIR:-./creds}/credentials.db`。
- Redis 只作为计费汇总镜像，不能阻塞 SQLite 主记录。看板默认直接查询 SQLite 预聚合账本；只有 `BILLING_DASHBOARD_SOURCE=redis` 时才优先读取 Redis，镜像不可用或未就绪时自动回退 SQLite，看板 GET 请求不会同步重建镜像。

### Antigravity 账号 Proxy 与独立出口

- `proxy_mode` 支持 `inherit`、`custom`、`direct` 和 `group`；代理组账号固定保存 `bound_proxy_node_id`，不会逐请求轮换。
- 代理组启用 `exclusive_assignment` 后，节点只能绑定一个账号，节点不足时失败关闭；实际 `egress_ip` 与其他账号重复、IP 漂移、代理失败、地区不合格或检查过期都会阻止请求。
- 独占组必须配置可信的 `ANTIGRAVITY_EGRESS_IP_CHECK_URL`，且始终要求 TTL 内 `healthy + eligible`，不沿用普通账号的检测失败放行逻辑。
- 「Antigravity 认证」支持粘贴凭证 JSON 数组并逐条导入 `refresh_token`，进度保存在导入批次中。选择代理组后，随机分配经出口检测且未占用的固定节点。出口探测被上游限流（HTTP 429）或超时时，条目会延后 30 秒自动重试（最多 10 次），不会因此判为禁用；只有确实没有空闲出口时才标为「已禁用」，巡查时可点击「检查并启用」。已禁用或失败的条目可以编辑凭证及代理。固定绑定的节点失效时暂停使用，管理员可在账号管理中手动调整代理策略。
- PX6 可手动导入 **IPv4 Individual（version=4）** 的 `host:port:user:pass`，一账号至少准备一个节点并开启续费；不要选 IPv4 Shared。PX6 个人代理不等于住宅或低风控 IP，系统仍需实测出口和资格。
- `src/api/antigravity.py:get_effective_proxy_url` 是有效代理入口。账号重试切换会同时切换凭证、Token、Project、Proxy 和请求体；OAuth、项目发现、额度检查和生成请求使用同一账号网络上下文。

### 客户端名称过滤

- 默认启用 Rewrite：仅将 system prompt 中的客户端名称替换为 Antigravity，不修改用户消息和工具调用。
- 内置 Claude Code、Codex、Cursor、Windsurf 等客户端名称；匹配不区分大小写、长词优先，替换结果不再次参与匹配。
- 面板支持切换 Block：命中返回本地 HTTP 403，错误码 `blocked_by_antigravity_coding_filter`，不调用上游、不触发账号换号重试。
- `SENSITIVE_WORD_REPLACE_ENABLED=true`、`SENSITIVE_WORD_FILTER_MODE=rewrite|block`、`SENSITIVE_WORD_USE_DEFAULT_KEYWORDS=true` 控制策略。
- `SENSITIVE_WORD_REPLACE_RULES` 每行 `查找词=>替换词`，无分隔符表示删除；自定义同名规则覆盖内置规则。Block 忽略替换值，删除规则也会触发拦截。
- 旧的环境变量或面板显式配置继续优先；已有 `sensitive_word_replace_enabled=false` 的安装需手动开启。

### Token 计费

- `src/billing.py` 负责用量解析、价格计算、请求去重和 Redis 镜像。
- `src/api/antigravity.py` 的 `record_billing_once` 是计费记录入口。
- 同一个 `request_id` 在去重有效期内只入账一次。
- 价格按每 1M Token 配置，金额保存 8 位小数。
- 后续价格变化不重算历史账单。
- 统计日期按上海自然日计算。

### Antigravity 账号用量限制

在配置面板开启「启用全局用量限制」，可独立填写滚动 1 分钟和 1 小时的实发次数与已确认生成 Token 上限。默认预填每账号 `160` 次/分钟、`100,000` 生成 Token/分钟和 `1,250,000` 生成 Token/小时。小时请求次数默认不限，其他单项也可填 `0` 表示不限。开关默认关闭。「填入推荐值」会填充四个上限，点击「保存更改」后生效。计数按上游账号汇总，所有 Key 和模型共享。计数从启用后的新尝试开始，实发重试也计次，生成量按回执的输出与思考 Token 结算。

在凭证卡片点击「调整用量」可逐项设置账号上限。已填写的账号值优先，留空继承全局，填 `0` 表示该项不限。关闭全局开关后，只有账号单独填写的上限生效。弹窗内的「单独关闭」解除该账号的限制并保留已保存的账号上限。「恢复继承」清空账号设置，保存后按窗口内已有用量判断。凭证卡片显示当前滚动用量和实际生效的上限。

达限时暂停向该账号派发，沿用现有换号策略，没有放行候选时返回本地 `429` 和 `Retry-After`。生成用量在收到回执后确认，在飞请求仍可能让结算值超过设定线。

### 全池闸门与账号静默窗口

「Antigravity 配置」里的「全池闸门（极端负载保护）」是跨账号的总量准入：全池在飞并发上限 + 每分钟令牌桶，突发先在闸前**有界排队**吸收（默认 60 秒），排不下才失败，并返回按令牌补充速度算出的真实 `Retry-After`。墙钟上游限流不解决「批量任务永远失败」——网关自己给出的 429 若不是有界退避，客户端会按固定 1 秒热重试，把池子打穿。

同一区域还有「账号每日静默窗口」：每个账号每天有一段不参与调度，起始小时按账号名稳定分配，让整池不再呈现「24 小时恒定在线」的机器画像。选号时直接跳过，不改 SQL，也不消耗一次上游尝试。两项默认关闭。

**后端**：`ANTIGRAVITY_FLEET_BACKEND=auto`（默认）时，配了 `REDIS_URL` 就把在飞许可与令牌桶放在 Redis，多 worker / 多副本共享同一份额度；没配或 `memory` 则用进程内计数。Redis 不可用时自动降级进程内计数并限频告警 30 秒，不阻断请求。

Redis 侧状态自愈，没有额外清理任务：

- 在飞许可在 ZSET `gcli:fleet:v1:inflight`（member=许可 id，score=过期时刻），每次准先前清理过期成员，进程崩溃/漏释放的许可在 TTL（`ANTIGRAVITY_FLEET_SLOT_TTL_SECONDS`，默认 900 秒）后自动回收；
- 令牌桶在 HASH `gcli:fleet:v1:tokens`（`tokens` / `ts`），准入时按时间差补充；
- 准入是一个 Lua 脚本（清过期 + 判在飞 + 补令牌 + 记账）一次完成，`release()` 仍是同步函数：Redis 释放投递到进程内队列，由后台协程合批执行。

### 计费 API 与控制面板

- `src/panel/billing.py` 提供汇总、排行和价格管理 API。
- `src/panel/__init__.py` 与 `web.py` 挂载计费路由。
- `front/common.js` 加载计费数据并保存价格。
- 桌面和移动控制面板提供 Token 计费入口。

## SQLite 迁移规则

1. 迁移必须兼容已有 `credentials.db`。
2. 使用可重复执行的 `CREATE TABLE IF NOT EXISTS` 或缺列后 `ALTER TABLE ADD COLUMN`。
3. 不在启动时删除表、删除列或清空历史账单。
4. 新列必须有兼容旧数据的默认值或允许为空。
5. 修改结构后必须通过 `tests/test_sqlite_billing_schema.py`。
6. 生产更新前备份 `credentials.db`，数据库文件不得进入仓库或镜像。

## 环境变量参考

优先级：显式环境变量 > `.env` > 控制面板/SQLite 配置 > 代码默认值。布尔值接受 `true/1/yes/on` 与 `false/0/no/off`。带 ★ 的变量为本 fork 新增或语义有调整。权威映射见 `config.py` 的 `ENV_MAPPINGS` 与各 getter 的 docstring。

### 服务器与认证

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `HOST` | 监听地址 | `0.0.0.0` |
| `PORT` | 监听端口 | `7861` |
| `WORKERS` | Hypercorn worker 进程数（直接运行 `python web.py` 时生效） | `1` |
| `HTTP_KEEP_ALIVE_TIMEOUT` ★ | HTTP 连接空闲回收秒数；环境变量配置，单/多 worker 均在启动时读取 | `60` |
| `API_PASSWORD` | 聊天 API 端点密码 | 继承 `PASSWORD`，否则 `pwd` |
| `PANEL_PASSWORD` | 控制面板登录密码 | 继承 `PASSWORD`，否则 `pwd` |
| `PASSWORD` | 通用密码，设置后覆盖上面两个专用密码 | `pwd` |
| `CREDENTIALS_DIR` | SQLite 数据库与凭证目录 | `./creds` |

`HTTP_KEEP_ALIVE_TIMEOUT` 应高于调用方连接池的空闲保留时间。原先服务端和 HTTPX
连接池默认都是 5 秒，客户端在回收边界附近复用旧连接时可能收到
`RemoteProtocolError: Server disconnected without sending a response`。服务端默认延长到
60 秒，让使用默认 5 秒保留时间的客户端先淘汰旧连接。该设置只影响两次请求之间的
空闲连接，不改变模型请求总超时或流式读取超时；修改后需重启。空值使用默认值，
非法值、零、负数及无穷值会阻止启动并报告配置错误。更长的空闲时间会增加暂存连接及
文件描述符占用；显式设为 `5` 并重启可恢复旧回收策略。客户端仍需处理网络中断等连接错误。

### 代理与上游端点

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `PROXY` | 全局代理，支持 `http/https/socks5`；`inherit` 账号使用 | 空 |
| `OAUTH_PROXY_URL` | Google OAuth2 端点 | `https://oauth2.googleapis.com` |
| `GOOGLEAPIS_PROXY_URL` | Google APIs 端点 | `https://www.googleapis.com` |
| `RESOURCE_MANAGER_API_URL` | Resource Manager API 端点 | `https://cloudresourcemanager.googleapis.com` |
| `SERVICE_USAGE_API_URL` | Service Usage API 端点 | `https://serviceusage.googleapis.com` |
| `CODE_ASSIST_ENDPOINT` | Code Assist API 端点 | `https://cloudcode-pa.googleapis.com` |
| `ANTIGRAVITY_API_URL` ★ | Antigravity 上游地址；保持默认 daily 地址时自动按 sandbox→daily→prod 降级，自定义反代地址后不再降级 | `https://daily-cloudcode-pa.googleapis.com` |
| `ANTIGRAVITY_BUSINESS_API_URL` ★ | Gemini Teams / Workspace / Enterprise 业务账号的 Business AI Code 上游（`fetchConfig` / `fetchQuotaStatus` / `generateContent`） | `https://businessaicode.googleapis.com` |

### Antigravity 行为

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `ENABLE_GEMINICLI` ★ | 是否启用 GeminiCLI 路由 | `false` |
| `ANTIGRAVITY_AGY_CLI_VERSION` ★ | 模拟的 agy CLI 版本号（与构建号成对核验；低于 1.5.31 可能被上游按 free 档处理，1.5.32 修复了非 consumer 会话误打 consumer 启动/额度端点的问题） | `1.5.32` |
| `ANTIGRAVITY_AGY_CLI_BUILD` ★ | 与 `ANTIGRAVITY_AGY_CLI_VERSION` 配套的 UA `cl`，必须从对应官方二进制实抓 | `1045645575` |
| `ANTIGRAVITY_CLI_SURFACE` ★ | 模拟的客户端形态：`tui`（默认）或 `acp`；决定 UA 的 `host_path` 字段和 CLI system 基线（`<cli_overrides>`）。面板「兼容与模型 → CLI 客户端（TUI / ACP）」的 `antigravity_cli_surface` 优先于本变量 | `tui` |
| `ANTIGRAVITY_CLI_HOST_PATH` ★ | ACP 形态 UA 的 `host_path`，对应 `initialize.clientInfo` 的 `name/version` | `unknown/unknown` |
| `ANTIGRAVITY_CLI_DATACOLLECTION_OPT_IN` ★ | ACP 形态 UA 是否追加 `datacollection_opt_in`（`true`/`false`）；留空不追加 | 空 |
| `ANTIGRAVITY_CLI_OS_TYPE` ★ | User-Agent os_type 字段 | `linux` |
| `ANTIGRAVITY_CLI_ARCH` ★ | User-Agent arch 字段（仅标识串，与镜像架构无关） | `amd64` |
| `ANTIGRAVITY_AGY_CLI_AUTH_METHOD` ★ | User-Agent auth_method 字段 | `consumer` |
| `ANTIGRAVITY_HUB_VERSION` ★ | 正式请求使用的 Antigravity hub 版本 | `2.35.2` |
| `ANTIGRAVITY_HUB_CL` ★ | 与 hub 版本配套的 changelist，由官方二进制 `--stamp` 核验 | `1029311855` |
| `ANTIGRAVITY_NATIVE_TRANSPORT_ENABLED` ★ | AGY/OAuth 使用 Go 原生传输；OAuth 为 HTTP/2、CloudCode 为无 ALPN 的 HTTP/1.1，helper 失败不静默降级 | `false` |
| `ANTIGRAVITY_NATIVE_TRANSPORT_BINARY` ★ | Go helper 路径 | `native/agytransport/agytransport` |
| `ANTIGRAVITY_NATIVE_TRANSPORT_SOCKET` ★ | helper 的 0600 Unix socket | `${CREDENTIALS_DIR}/agytransport.sock` |
| `ANTIGRAVITY_NATIVE_TRANSPORT_ALLOWED_HOSTS` ★ | 默认 Google 主机之外额外允许的逗号分隔主机 | 空 |
| `ANTIGRAVITY_NATIVE_TRANSPORT_CA_FILE` ★ | 自定义 CA bundle；仅私有证书或本地 TLS 捕获需要 | 空 |
| `ANTIGRAVITY_OAUTH_USER_AGENT` ★ | 兼容探测用 UA 覆盖；正式原生刷新省略自定义 UA，使用官方 `Go-http-client/2.0` | `Go-http-client/2.0` |
| `ANTIGRAVITY_STREAM2NOSTREAM` ★ | 已停用；上游协议跟随客户端，旧的假流式前缀按普通模型别名处理 | `false` |
| `ANTIGRAVITY_SYSTEM_PROMPT_ENABLED` ★ | 注入官方 AGY 基础提示（`src/prompts/antigravity-2.31.2.txt`，随账号 hub 版本）；升级时历史面板保存的 `false` 会一次性纠正为 `true`，之后用户选择保留。内容约束见 [AGY 基础提示强制说明](../README.md#agy-基础提示强制说明) | `true` |
| `ANTIGRAVITY_SYSTEM_AS_USER_ENABLED` ★ | 将客户端 system 转为会话开头一条 user 指导 | `false` |
| `ANTIGRAVITY_SYSTEM_OBFUSCATION_MODE` ★ | 客户端 system 混淆：`off` / `full` / `protected` | `protected` |
| `MAX_NON_STREAM_BUFFER_BYTES` ★ | 非流式响应收集缓冲上限（字节） | `16777216` |
| `CREDENTIAL_CANDIDATE_LIMIT` ★ | 单次请求候选凭证上限（1–32） | `32` |
| `ANTIGRAVITY_SWITCH_CREDENTIAL` | 重试时是否切换凭证；关闭则固定当前凭证，直到其对该模型进入冷却或被禁用 | `false` |
| `ANTIGRAVITY_MODEL_FALLBACK_CHAIN` ★ | 发送前无可用凭证、首次有效响应超时，或上游模型级容量 503（`MODEL_CAPACITY_EXHAUSTED`）时，只尝试链内后续文本模型；逗号分隔，留空关闭 | 空（关闭） |
| `ANTIGRAVITY_CAPACITY_WINDOW_SECONDS` ★ | 上游 503 未给 RetryInfo 时的模型级容量窗口秒数（5–300）；窗口内入口直接改投降级链下一跳，未配链则照常尝试 | `30` |
| `ANTIGRAVITY_TTFT_FALLBACK_SECONDS` ★ | 首次有效响应超时降级阈值（整数秒，0–86400）；0 仅关闭延迟降级。已因错误码换号后，若触发此超时则返回 504，不再发起模型降级请求 | `30` |
| `ANTIGRAVITY_PACING_CONCURRENCY` ★ | 每账号同时在飞的上游请求上限；健康号池按请求原子轮转，历史及分钟次数不参与选号 | `15` |
| `ANTIGRAVITY_PACING_SLOT_WAIT_SECONDS` ★ | 单账号并发占满时的最长排队等待秒数；超时先在本轮请求内换空闲账号，无候选时才返回 429；0 表示立即换号 | `30` |
| `ANTIGRAVITY_FLEET_ENABLED` ★ | 全池闸门开关（面板优先，默认关闭） | `false` |
| `ANTIGRAVITY_FLEET_INFLIGHT` ★ | 全池在飞并发上限，`0` 表示不限 | `0` |
| `ANTIGRAVITY_FLEET_RPM` ★ | 全池每分钟请求上限（令牌桶，突发容量按 10 秒计），`0` 表示不限 | `0` |
| `ANTIGRAVITY_FLEET_WAIT_SECONDS` ★ | 闸前排队上限（秒），超时才返回 429 | `60` |
| `ANTIGRAVITY_FLEET_BACKEND` ★ | `auto` / `redis` / `memory`；`auto` 在配了 `REDIS_URL` 时用 Redis | `auto` |
| `ANTIGRAVITY_FLEET_REDIS_PREFIX` | 闸门在 Redis 里的键前缀 | `gcli:fleet:v1` |
| `ANTIGRAVITY_FLEET_SLOT_TTL_SECONDS` | 在飞许可的自愈 TTL（30–7200 秒） | `900` |
| `ANTIGRAVITY_DORMANT_ENABLED` ★ | 账号每日静默窗口开关（面板优先） | `false` |
| `ANTIGRAVITY_DORMANT_HOURS` ★ | 每账号每天静默小时数（0–20） | `6` |
| `ANTIGRAVITY_NETWORK_CHECK_ENABLED` ★ | 出口 IP 与地区资格检查门禁 | `false` |
| `ANTIGRAVITY_NETWORK_CHECK_TTL_SECONDS` ★ | 检查结果有效期（秒，最小 60） | `1800` |
| `ANTIGRAVITY_EGRESS_IP_CHECK_URL` ★ | 出口 IP 回显接口，返回至少 `{"ip":"..."}`；启用检查前必填 | 空 |
| `ANTIGRAVITY_403_RECHECK_ENABLED` ★ | 可恢复 403 账号是否定期复检解封；明确 account_forbidden/TOS 账号仅人工复检 | `true` |
| `ANTIGRAVITY_403_RECHECK_INTERVAL` ★ | 复检轮询间隔（秒，最小 60） | `3600` |

### 账号健康检查的后台刷新

出口 IP 与资格探测在后台执行，业务请求不再同步等待 IP 回显限流队列。后台每 10 秒扫描主库中的检查时间，正常结果在 TTL 的三分之二处提前刷新（提前量最多 600 秒）；错误结果最多间隔 60 秒重检。默认 TTL 为 1800 秒时，正常账号约每 1200 秒进入刷新。IP 回显仍保留原有的全局限速。

开启网络检查的账号以及独占代理账号，必须具有未过期且符合现有门禁规则的检查结果才能参与选号；独占代理的出口绑定、资格要求及既有回显读取故障例外均保留。关闭网络检查时，普通账号沿用原来的绕过行为。检查未完成或已过期时，业务请求会换用其他就绪账号；全池无可用账号时立即返回 429 并附带 `Retry-After`，不会在请求内等待几十秒探测。冷启动时尚无检查结果的池需要先由后台建立检查结果。面板手动检测和显式强制检查仍会等待结果。

配置 Redis 时，由主库隔离的 Redis 租约协调唯一刷新执行者；续租失败会取消本轮探测，Redis 不可用时暂停刷新并重试，不切换为各进程独立探测。未配置 Redis 时记录 `backend=memory (single process)`，只协调当前进程。主库中的检查时间充当持久待办，重启和 Redis 恢复后重新扫描，无需迁移数据或新增配置。后台写入会核对当前凭证版本、代理绑定和较新的健康/403 证据，丢弃已失效的旧探测结果。

### 每账号动态发起间隔

「配置管理 → 兼容与模型 → 账号请求节奏与并发控制」提供动态发起间隔下限和上限（秒/账号），桌面与移动端均可读取、保存并热更新。配置键为 `antigravity_pacing_min_interval_seconds` 和 `antigravity_pacing_max_interval_seconds`；对应环境变量为 `ANTIGRAVITY_PACING_MIN_INTERVAL_SECONDS` 和 `ANTIGRAVITY_PACING_MAX_INTERVAL_SECONDS`，优先级为已保存配置 > 环境变量 > 默认值。

两项默认均为 `0`，上限为 `0` 时关闭动态间隔。启用时须满足 `0 ≤ 下限 ≤ 上限 ≤ 600`，对普通文本、图片和提示词融合请求均生效；实际发起间隔为区间内随机值乘账号系数 `0.6`、`1` 或 `1.6`，例如配置 `2–10` 秒时，不同账号实际为 `1.2–6`、`2–10` 或 `3.2–16` 秒。间隔越大，吞吐越低，并发请求可能长时间排队。页面的「并发排队放行等待」只约束图片和提示词融合的账号并发槽位，不覆盖动态节奏队列。

动态间隔关闭时，普通文本不使用固定错峰；图片和提示词融合沿用错峰基准及百分比抖动。关闭请求节奏开关后不执行这两种间隔，独立的养号准入仍生效。

### 动态养号与渐进放量

「账号管理 → 养号看板」按账号显示当前并发、请求间隔、目标值、观察百分比和预计完成时间。配置初始/目标并发、初始/目标间隔及观察天数（默认 3 天，可设 0.01–365 天），从开始养号时间线性过渡；目标并发 0 跟随全局。到期或提前完成后保持目标限制，取消养号才恢复普通调度。成功次数仅作统计，旧 IP 分组、成功阈值和小时预算不参与养号调度。详见 [养号规格](ANTIGRAVITY_DYNAMIC_WARMUP_SPEC.md)。

默认参数收在「养号设置」中，新导入账号以及开启/重新开始养号时使用；已有账号可在「管理」中修改后重新开始。功能只使用真实业务请求，不额外生成养号流量。

- 新账号落库后强制登记为 `warming`；覆盖导入、token 刷新不重置起点和配置。
- 每个账号独立控制在飞并发和请求发起间隔，同出口账号互不共享养号限制。
- 取消养号后恢复普通调度；恢复沿用原起点和配置；重新开始重置起点；提前完成直接采用目标限制。
- 观察按自然时间计算，暂停、停机或无请求期间也计时。429 短暂退避但不回退进度，验证/地区/代理异常会暂停，TOS/account_forbidden 退出且不参与自动复检。
- 养号租约和状态由选定主库共享，原有账号轮转与用量计费行为保持不变。

完整状态机和验收标准见 `docs/ANTIGRAVITY_DYNAMIC_WARMUP_SPEC.md`。

### 失败枚举与处置表

所有链路（文本流式、文本非流式、图像、面板「消息测试」）共用同一张归因表 `src/antigravity_failure_policy.py`：先把状态码与上游正文归一成 `FailureKind` 枚举，再查动作表决定做什么。链路不再各自判断要不要冷藏、要不要冷模型，避免同一故障被写成互相矛盾的结论。

| 枚举值 | 触发 | 动作 |
| --- | --- | --- |
| `relay_transport` | 侧车合成 502（上游未应答） | 换号；冷藏 `60` 秒；不写面板错误码 |
| `request_invalid` | 400 且正文不指向凭证失效 | 不罚账号、不换号（换号只会把同样的错误打给整池） |
| `auth_invalid` | 401，或 400 被判为凭证失效 | 停用账号并换号 |
| `account_forbidden` | 403 条款/账号级封禁 | 停用账号并换号 |
| `geo_blocked` | 403 地区限制 | 只换号，不罚账号 |
| `proxy_binding` | 403 绑定漂移 | 换号，重建出口绑定 |
| `validation_required` | 403 需二次验证 | 冷该模型并换号 |
| `model_forbidden` | 403 模型不可用 | 冷该模型并换号 |
| `rate_limited` | 429 | 按重置时间冷该模型、换号，并把 `Retry-After` 回给客户端 |
| `model_capacity` | 503 带 `MODEL_CAPACITY_EXHAUSTED` | 轮转队列降 2 位 + 一次原号重试；不冷藏、不写冷却 |
| `quota_exhausted` | 503 配额/限流 | 冷该模型并换号 |
| `model_overloaded` | 503 模型过载 | 冷藏账号 + 冷模型 + 换号 |
| `service_unavailable` | 503 服务级，或正文为空/无法识别 | 冷藏账号 + 冷模型 + 换号 |
| `upstream_internal` | 500 | 冷藏账号 + 换号 |
| `upstream_bad_gateway` | 502（上游应答过） | 冷藏账号 + 换号 |
| `unknown` | 其它状态码 | 不产生账号级处置，交给自动封禁配置与调用方 |

动作的执行也只有一个入口：`apply_action()` 负责「停用 + 冷藏」两次写入。403 处理器只做分类、账号健康更新与「是否停用」的判定（需要 `AUTO_BAN_ERROR_CODES` 与健康上下文），不再自己写账号字段；文本流式、文本非流式、图像、面板「消息测试」与 403 复检都通过同一入口落地。恢复流程（复检通过解禁、成功清除错误）仍走各自路径，它不属于失败处置。

「冷藏账号」的时长只有一个来源：`ANTIGRAVITY_TRANSIENT_HOLD_SECONDS`（配置键 `antigravity_transient_hold_seconds`，默认 `43200` 秒）。窗口内重复或并发失败只保持已有截止时间，不叠加、不延长；窗口到期后账号退回轮转，并先转入养号 level 0（并发 1、间隔 5 秒）渐进放量。到期恢复只看冷却窗口本身，不看 `transient_error_count`：窗口内的成功请求会清零计数，若以计数为前提，账号会在到期时被漏掉、直接满速回到轮转。

面板「消息测试」只做验活，不产生账号级副作用：探测命中 503 时仅记录分类日志并按需要回 `Retry-After`，不写冷藏窗口。

新增状态码或新的上游 `reason` 时，只在动作表加一行；不要在链路里再写「如果是 5xx 就……」。

### 重试、封禁与输出

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `RETRY_429_ENABLED` | 可恢复错误重试总开关（含文本换号重试） | `true` |
| 面板 `text_account_retry_status_codes` | Antigravity / GeminiCLI 文本换号状态码。修改后新请求生效；清空停用换号。400/401/403 不可配置；已输出的流和图片不参与。Antigravity 的 `503` 命中后先试备选账号；备选仍遇到模型容量 `503` 时直接透传上游错误（含 `Retry-After`），不再在备选账号上补试——同一容量窗口里换哪个号都会失败。未选到备选账号时才保留一次原号重试。容量型 `503` 不冷藏账号、也不写冷却，只做**软降权**：把这个号在轮转队列里往后挪 2 位（`routing_turn = MAX + 2`），它仍然可以被选中，只是要等前面的号先轮过，避免同一个号在容量窗口内被连着反复选中。该账号的其他模型不受影响，容量窗口过去后自动回到正常轮转位置。已保存的列表不会自动加入 `503`。 | `429,502,503` |
| `RETRY_429_MAX_RETRIES` | 可恢复错误最大重试次数 | `5` |
| `RETRY_429_INTERVAL` | 可恢复错误重试间隔（秒） | `1` |
| `AUTO_BAN` | 命中错误码自动封禁凭证；Antigravity 明确 TOS_VIOLATION 不受此开关影响，始终立即禁用 | `false` |
| `AUTO_BAN_ERROR_CODES` | 触发封禁的状态码，逗号分隔 | `403` |
| `ANTI_TRUNCATION_MAX_ATTEMPTS` | 流式抗截断最大续写尝试（`流式抗截断/` 前缀模型） | `3` |
| `STREAM_IDLE_TIMEOUT` ★ | 上游流式空闲超时（秒），超时主动断开防僵尸流；`0` 禁用 | `300` |
| `COMPATIBILITY_MODE` | 兼容模式：system 消息全部转 user，可避免流式空回但可能降低理解 | `false` |
| `RETURN_THOUGHTS_TO_FRONTEND` | 是否把思维链返回前端，关闭则过滤 | `true` |
| `MODEL_THINKING_POLICY` | 全局模型思考策略：`auto` 允许按请求开档；`lowest` 不允许提档、压到该模型最低可用档；`off` 优先不思考（2.5 系发 `thinkingBudget=0` 真正关闭，3.x 系思考深度由档位表达无法关闭，退最低档）。密钥级 `thinking_policy` 可单独覆盖 | `auto` |
| `ANTHROPIC_DEBUG` | Anthropic 协议转换调试日志 | `true` |

Antigravity 文本换号在「调用监控 → 实时」的同一行显示两次上游状态和账号；「查看详情」显示每次的模型、耗时及已知的限流原因和 Retry-After。无需开启正文采集。无备选、选中未发送和已发送但未收到响应分别标识；历史无摘要的记录保持原样。调用数、成功率和费用仍按整次请求计算。

### Redis（可选，共享状态）

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `REDIS_URL` | Redis 地址；留空则完全不用 Redis（会话、计费镜像、全池闸门都退进程内） | 空 |
| `REDIS_USER` / `REDIS_PASSWORD` | 认证；配置后 `REDIS_URL` 里不能再带账号密码 | 空 |
| `REDIS_SOCKET_CONNECT_TIMEOUT` / `REDIS_SOCKET_TIMEOUT` | 客户端连接与读写超时（秒，上限 60） | `3` |

Redis 承载三件事：会话状态（`antigravity:session:*`，6 小时 TTL）、计费镜像（`gcli:billing:*`，默认 45 天 TTL，SQLite 仍是真相源）、全池闸门计数（见上）。任一不可用时都回退到本地实现，不影响请求成功与否。

### 计费与看板

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `BILLING_CURRENCY` ★ | 计费币种 | `CNY` |
| `BILLING_DEDUPE_TTL_DAYS` ★ | 请求去重保留天数 | `7` |
| `BILLING_DASHBOARD_SOURCE` ★ | 看板数据源：`sqlite` 或 `redis`；Redis 不可用或未就绪时回退 SQLite | `sqlite` |
| `BILLING_REDIS_PREFIX` ★ | Redis 计费键前缀 | `gcli:billing` |
| `BILLING_REDIS_TTL_DAYS` ★ | Redis 镜像保留天数 | `45` |
| `BILLING_REDIS_SCAN_BATCH_SIZE` ★ | 显式 Redis 看板的单批扫描键数，最大 `1000` | `200` |
| `BILLING_REDIS_SCAN_MAX_KEYS` ★ | 显式 Redis 看板的单次扫描安全上限，超过则回退 SQLite | `100000` |
| `REDIS_URL` | Redis 地址；启用计费镜像，显式 Redis 看板不可用时自动回退 SQLite | 空 |
| `REDIS_USER` ★ | Redis 用户名，推荐与密码分离配置（如 `default`） | 空 |
| `REDIS_PASSWORD` ★ | Redis 密码，特殊字符无需 URL 编码 | 空 |

### 运维

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `DINGTALK_WEBHOOK_URL` ★ | 全账号不可用钉钉告警：首次立即发送，之后每小时最多一次；机器人关键词设为 `Gemini反代` | 空 |
| `KEEPALIVE_URL` | 保活目标 URL，定期 GET；留空禁用 | 空 |
| `KEEPALIVE_INTERVAL` | 保活请求间隔（秒） | `60` |
| `ENABLE_LOG` | 设为 `0/false/no/off` 时彻底关闭日志（最高性能） | `1`（开启） |
| `LOG_LEVEL` | 日志级别：`debug/info/warning/error/critical` | `info` |
| `LOG_FILE` | 日志文件路径 | `log.txt` |

历史兼容（SQLite 单库版不会读取）：`POSTGRESQL_URI`、`MONGODB_URI`、`MONGODB_DATABASE`。

直接运行 `python web.py` 时，服务会自动读取项目根目录 `.env`；系统或容器已经显式注入的变量优先，不会被 `.env` 覆盖。Docker Compose 会将 `.env` 中的 `REDIS_URL`、`REDIS_USER`、`REDIS_PASSWORD` 传入容器。推荐让 `REDIS_URL` 只包含协议、主机、端口和数据库，将用户名、密码分别配置；这样密码中的 `#`、`@`、`:` 会原样传给 Redis 客户端，不需要 URL 编码。旧的完整 URL 仍兼容，但其中的特殊字符必须百分号编码，且不能和分离认证混用。修改 `.env` 后，直接运行方式需要重启进程，Compose 方式执行 `docker compose up -d` 以重建容器；仅修改 `.env` 不需要重建镜像。

## 发布脚本配置

通常不需要传参数。必要时可以通过环境变量覆盖：

```bash
BUILD_REF=main \
IMAGE_NAME=ghcr.io/wzh0718/gcl2api-plus \
./scripts/build-and-push.sh
```

可用变量：

| 变量 | 默认值 |
| --- | --- |
| `BUILD_REF` | `HEAD`；要构建的 commit/分支/tag，只有已提交内容会进镜像 |
| `IMAGE_NAME` | `ghcr.io/wzh0718/gcl2api-plus` |
| `SOURCE_URL` | `https://github.com/Wzh0718/gcl2api-plus`；写入 `org.opencontainers.image.source` 标签 |
| `PLATFORMS` | `linux/amd64,linux/arm64`；只需 amd64 时设为 `linux/amd64` |
| `IMAGE_DESCRIPTION` | GHCR 包描述，默认与 `Dockerfile` 的 `description` 标签一致 |
| `RELEASE_DATE` | 上海时区当天，格式 `YYYYMMDD` |
| `KEEP_BUILD_DIR` | `0`；设为 `1` 时保留临时源码用于排查 |

镜像元数据标签的含义：

| 标签 / 注释 | 内容 |
| --- | --- |
| `org.opencontainers.image.source` | 本仓库（真正构建发布方）；GitHub 用它做「包 → 仓库」关联 |
| `org.opencontainers.image.revision` | 本次构建使用的本仓库 commit sha |
| `org.opencontainers.image.created` | 构建时间（上海时区） |
| `org.opencontainers.image.title` / `description` | 来自 `Dockerfile`；多架构时同时写入 manifest index 注释 |

`RELEASE_DATE` 主要用于补发或测试。例如：

```bash
RELEASE_DATE=20260727 ./scripts/build-and-push.sh
```

## 回滚

`latest` 始终指向最近一次成功推送的构建。需要回滚时，部署明确的历史日期 Tag，而不是重新构建旧代码：

```text
ghcr.io/wzh0718/gcl2api-plus:v20260727
```

日期 Tag 提供可追溯的发布锚点；镜像标签中还记录了构建使用的 Git Commit。

### PX6 API Key 读取已有代理

在「配置 → 代理组 → 实时导入节点」展开「从 PX6 API Key 获取已有代理」，填写 Key 后点击「验证并查看已有 IP」，即可查看账号下有效代理的 IP、协议和到期时间；选择目标代理组后点击「导入目标代理组」。Key 仅随此次请求使用，不写入配置或数据库，导入成功后清空输入框。代理连接所需的账号密码随节点保存在现有代理组存储中。

服务端使用 [PX6 官方 `getproxy` 接口](https://px6.net/developers) 读取已持有的有效代理，支持分页，默认使用 HTTP CONNECT，自动协议节点可选 SOCKS5。若 PX6 返回来源 IP 限制错误，面板会提示检查 PX6 API IP 白名单。验证包含 API 授权与节点字段检查，不代表已逐条测试出口连通性；到期时间用于预览，导入后不会自动续费或同步。

### PostgreSQL 模型调用统计

设置 `MODEL_STATS_POSTGRES_DSN` 后，服务将新增的按模型累计、按日统计写入 PostgreSQL。连接池每个进程最多 4 个连接，需为应用账号提供独立 schema 的建表权限。面板按“凭证 × 模型”累加 SQLite 历史和 PostgreSQL 增量；日账、额度和凭证状态仍由 SQLite 维护。撤掉 DSN 后界面仅显示 SQLite 数据，再次接入同一 PostgreSQL 后会重新合并历史。启用期间请保留两处存储。PostgreSQL 写失败会记录错误，可能缺失该次模型统计。

### PostgreSQL 主库

应用通过 `MAIN_POSTGRES_DSN` 选择 PostgreSQL 主库，`MAIN_POSTGRES_SCHEMA` 默认是 `gcli_main`。未配置主库 DSN 的安装继续使用 SQLite。通过容器的服务级 `env_file` 提供连接信息。已有单独模型统计库的安装保留原 `MODEL_STATS_POSTGRES_DSN`，看板将导入的历史统计和现有增量合并。保留原凭证目录挂载，API 密钥和导入队列的加密密钥仍从该目录加载。

主库异步连接池按需建立连接，`MAIN_POSTGRES_POOL_MAX_SIZE` 设置每个 worker 的上限，默认 100。此前的上限是 6；数据库容量较小的部署可在升级前显式设为 6。容量预算按所有实例的 worker 总数计算：每个 worker 除主池外，还要预留同步池 4、领取池配置上限，以及模型统计库与主库共用 PostgreSQL 时的统计池 4。另需保留数据库管理连接和其他客户端的额度。例如，单 worker 使用默认连接池配置时，四个池的上限合计 112，PostgreSQL 的 `max_connections` 可设为 128，并按主机资源和实际负载验证。修改数据库的 `max_connections` 需要重启 PostgreSQL。

活跃凭证领取使用独立连接池，`MAIN_POSTGRES_CLAIM_CONNECTIONS` 设置每个 worker 的并发领取上限，默认 4，范围 1–16。多实例部署按 worker 总数预留数据库连接，设为 1 并重启即可恢复单路领取。

切换现有安装时，在已确认的维护窗口内停止接收新流量，排空在途结算、监控队列及后台写入任务，再停止旧应用的所有写入进程。使用有权在目标空 schema 创建对象的数据库角色运行导入程序。设定 `MAIN_POSTGRES_DSN` 后，从新版本代码目录运行：

```bash
python scripts/postgres/import_main.py /app/creds/credentials.db gcli_main --import-all
```

省略 `--import-all` 可在独立空 schema 演练；样本导入完成后回滚。全量导入会在同一事务中检查表、列和行数，重建索引、序列并迁移同目录提示词缓存的有效条目。对账时核对日账请求数、token、金额、密钥当前额度及最近监控记录。应用应报告 `backend_type=postgresql`。重新开放流量前验证鉴权、凭证选取、准入和结算。恢复写流量后若需回切，先对齐新增业务数据。
