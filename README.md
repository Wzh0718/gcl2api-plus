# gcl2api-plus

**提供 Antigravity 与 Vertex 接入、API Key 管理、用量计费和多账号凭证管理**

Antigravity 提供 OpenAI Chat Completions / Responses、Gemini 和 Anthropic Messages 兼容接口；Vertex 提供 OpenAI Chat Completions 和 Gemini 兼容接口。当前版本不再提供 GeminiCLI 通道。

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![License: CNC-1.0](https://img.shields.io/badge/License-CNC--1.0-red.svg)](LICENSE)
[![Docker](https://img.shields.io/badge/docker-available-blue.svg)](https://github.com/Wzh0718/gcl2api-plus/pkgs/container/gcl2api-plus)

[![最近提交](https://img.shields.io/github/last-commit/Wzh0718/gcl2api-plus/dev?label=最近提交)](https://github.com/Wzh0718/gcl2api-plus/commits/dev/)
[![每月提交活跃度](https://img.shields.io/github/commit-activity/m/Wzh0718/gcl2api-plus/dev?label=每月提交活跃度)](https://github.com/Wzh0718/gcl2api-plus/graphs/commit-activity)

更新活跃度按 `dev` 分支提交统计，徽章可能有缓存延迟；提交次数不等于镜像发布次数。可安装版本以 [Packages](https://github.com/Wzh0718/gcl2api-plus/packages) 为准，项目不承诺固定发布周期。

中文 | [English](docs/README_EN.md)

---

## 关于本仓库

本仓库 [Wzh0718/gcl2api-plus](https://github.com/Wzh0718/gcl2api-plus) 基于上游项目 [su-kaka/gcli2api](https://github.com/su-kaka/gcli2api) 二次开发，遵循上游原有许可证。

本项目修改部分版权归 © 2026 Wzh0718（wangzehang）所有；保留上游版权声明，完整许可条款见 [LICENSE](LICENSE)。

### 当前版本功能

本仓库在上游基础上持续独立维护，主要能力与定制改进如下：

| 功能 | 具体说明 |
| --- | --- |
| API 协议接入 | Antigravity 支持 OpenAI Chat Completions / Responses、Gemini 和 Anthropic Messages；Vertex 支持 OpenAI Chat Completions 和 Gemini。当前不提供 GeminiCLI 通道。 |
| API Key 管理 | 签发、复制、启停和吊销独立密钥；配置金额额度、到期时间，以及手动或每月额度重置；查看各密钥用量和剩余额度。 |
| 登录与凭证池 | 支持 Antigravity OAuth 登录、Refresh Token（RT）导入和多账号凭证管理；按可用账号轮转，控制每账号并发并在异常时切换凭证。 |
| 账号检查与恢复 | 检查账号健康、模型额度与网络资格；对可恢复的 403 定期复检，明确的 TOS / account_forbidden 账号仅人工复检；提供额度对账。 |
| 动态养号与渐进放量 | 可按账号或批量开启，按观察天数将账号并发和请求间隔从初始值线性过渡到目标值，到期保持目标限制；不按成功次数升档，不做 IP 分组限流。详见[状态机说明](docs/ANTIGRAVITY_DYNAMIC_WARMUP_SPEC.md)。 |
| 账号代理与出口管理 | 支持继承全局代理、独立代理、直连及代理组；可启用一账号一节点的独占绑定，并检查出口 IP、地区资格和代理健康。 |
| Token 用量与费用统计 | 配置模型 Token 单价，按请求去重入账，查看汇总、排行和密钥账单；历史账单保留当时价格。SQLite 持久化，Redis 可选作计费镜像和看板数据源，故障时回退 SQLite。 |
| 调用监控与日志 | 查看实时调用、用量和日志；对照请求模型与上游返回的实际执行模型 `modelVersion`，并持久化实际模型记录。 |
| 流式响应与抗截断 | 支持流式空闲超时守护，以及 `假流式/`、`流式抗截断/`、`抗截断/` 三种模型前缀；抗截断仅对流式请求执行续传，旧前缀继续兼容。 |
| 文本模型降级 | 使用配置管理中的模型顺序；发前无可用凭证或首次有效响应超时才尝试后续模型。默认链为空。 |
| 图片参数与传输 | 兼容 Gemini 图片参数及 OpenAI Chat Completions 顶层 `size`，保留历史尺寸后缀；图片请求使用独立的传输、容量错误处理和有限重试策略。详见[图片 API 说明](docs/ANTIGRAVITY_IMAGE_API.md)。 |
| 客户端名称过滤 | 支持对 system prompt 中的客户端名称执行替换或本地拦截，可配置内置词与自定义规则；不修改用户消息和工具调用。 |
| AGY 基础提示 | 默认开启，向 Antigravity 请求注入官方 AGY 2.31.2 基础模块（随账号 hub 版本）；可用面板或环境变量显式关闭。内容来源与约束见[强制说明](#agy-基础提示强制说明)。 |
| 部署与发布 | 提供桌面及移动控制面板、Docker / Compose 部署，以及 GHCR 多架构镜像；通过本地脚本或手动触发 GitHub Actions 发布，无自动上游同步。 |


## AGY 基础提示（强制说明）

向 Antigravity 通道注入 system 时，**AGY 基础提示默认开启，且注入内容必须是官方 Antigravity 基础模块**。这两点是明确的交付约束，不是可选项：

1. **默认开启**：`antigravity_system_prompt_enabled` 的代码默认值为 `true`。未保存过该配置的部署，第一个 Antigravity 请求即注入基础提示；面板「内容与提示 → AGY 基础提示」默认勾选。
2. **提示词必须是 AGY 的**：注入文本取自 `src/prompts/antigravity-2.35.2.txt`，即官方 hub 2.35.2 的完整 system（identity / terminal_sandbox / artifacts / guidelines / work_efficiently / communication_style / slash_commands / messaging），去掉运行时 `<user_information>` 块后整段落盘（SHA256 见 [AGY system 注入说明](docs/ANTIGRAVITY_SYSTEM_PROMPT.md)），后接收口语（`=== SESSION MODE: CALLER-MANAGED ===`：官方块仅作参考，客户端 system 优先），再跟客户端 system。不做分段提取或拼接；禁止用自定义前置文本、其他模型或产品的提示词、提示词融合结果替代这段基线。
3. **版本跟随账号**：选号后按该账号 hub 版本整段替换基线；仓库缺少对应版本文件时回退 2.35.2，不在线生成未核验内容。
4. **历史配置迁移**：旧版本只保存开关值，无法区分默认写入与手动关闭。升级时，主库在同一事务内把历史 `false` 一次性改为 `true`，并写入标记 `agy_base_prompt_default_migrated_v1`。升级后在面板关闭并保存，后续正常重启或多个实例同时启动都会保留 `false`。如需在首次升级时也保持关闭，请提前设置 `ANTIGRAVITY_SYSTEM_PROMPT_ENABLED=false`。
5. **关闭方式**：面板取消勾选并保存，或设置 `ANTIGRAVITY_SYSTEM_PROMPT_ENABLED=false`（环境变量优先并锁定面板）。显式设置该环境变量的部署不改动存储，由环境变量决定开关状态。
6. **与另外两个功能的边界**：「AGY 提示词融合」默认关闭，用模型改写客户端指导，启用会额外调用并计费用量；「自定义系统提示 / 前置文本」只做追加。两者都不改变“基础提示必须是 AGY 的”这一约束。

**官方工具声明形态**（`antigravity_official_tool_alignment_enabled`，默认关闭）是独立开关：开启后把请求里的 `tools` 重排为官方 2.35.2 顺序、合并成单个 `functionDeclarations` entry，并把 schema 的 `type` 改成大写、数值约束改成字符串。只改形态，不改工具名与参数语义；关闭时请求不变。面板位置在「AGY 系统提示与客户端指导 → 更多设置」。

详细配置、默认值和启用条件见[开发与发布指南](docs/CUSTOMIZATION.md)。

### 官方镜像

```bash
docker pull ghcr.io/wzh0718/gcl2api-plus:latest
```

日期版本使用 `vYYYYMMDD` 标签，例如：

```bash
docker pull ghcr.io/wzh0718/gcl2api-plus:v20260910
```

本仓库为独立完整项目（无覆盖层、无自动上游同步），开发与发布流程见 [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md)。

## 快速部署

### Docker Run

```bash
docker run -d \
  --name gcli2api \
  --network host \
  -e PASSWORD=pwd \
  -e PORT=7861 \
  -v "$(pwd)/data/creds:/app/creds" \
  ghcr.io/wzh0718/gcl2api-plus:latest
```

生产环境建议把 API 和控制面板密码分开：

```bash
docker run -d \
  --name gcli2api \
  --network host \
  -e API_PASSWORD=your_api_password \
  -e PANEL_PASSWORD=your_panel_password \
  -e PORT=7861 \
  -v "$(pwd)/data/creds:/app/creds" \
  ghcr.io/wzh0718/gcl2api-plus:latest
```

### Docker Compose

```bash
docker compose up -d
```

仓库内的 [`docker-compose.yml`](docker-compose.yml) 已默认使用 `ghcr.io/wzh0718/gcl2api-plus:latest`。修改 `.env` 后重新执行 `docker compose up -d`，不需要重新构建镜像。

## 配置建议

先复制示例文件：

```bash
cp .env.example .env
```

| 配置 | 作用 | 默认/建议 |
| --- | --- | --- |
| `API_PASSWORD` | API 端点密码 | 生产环境单独设置 |
| `PANEL_PASSWORD` | 控制面板密码 | 生产环境单独设置 |
| `PASSWORD` | 兼容旧部署的通用密码 | 设置后优先级最高 |
| `MAIN_STORAGE_BACKEND` | 显式选择 `sqlite`、`postgresql` 或 `mysql` | 未设置时按主库 DSN 选择 |
| `MAIN_POSTGRES_DSN` | PostgreSQL 主库连接串 | 可选，Compose 用户可通过服务的 `env_file` 注入 |
| `MAIN_MYSQL_DSN` | MySQL 8.4 主库连接串，格式为 `mysql://user:password@host:3306/database` | 可选，部署时先创建数据库并授予应用账号建表和读写权限 |
| `MAIN_MYSQL_SSL_CA` | MySQL CA 证书在容器内的路径，设置后校验证书及主机名 | 可选 |
| `CREDENTIALS_DIR` | SQLite 数据库和凭证目录 | `./creds` |
| `PROXY` | 全局代理 | 按需设置 `http` / `https` / `socks5` |
| `REDIS_URL` | 计费镜像和看板加速 | 可选，故障时回退 SQLite |
| `REDIS_USER` / `REDIS_PASSWORD` | Redis 分离认证 | 推荐单独设置 |
| `ANTIGRAVITY_MODEL_FALLBACK_CHAIN` | Antigravity 文本模型降级链（无可用凭证、首字超时、模型级容量 503） | 逗号分隔，留空关闭 |
| `ANTIGRAVITY_CAPACITY_WINDOW_SECONDS` | 模型级容量 503 的熔断窗口（无 RetryInfo 时） | 默认 `30` 秒，范围 5–300 |
| `ANTIGRAVITY_TTFT_FALLBACK_SECONDS` | 从发往上游到首个有效输出的降级阈值 | 默认 `30` 秒；`0` 只关闭超时降级 |
| `MAX_NON_STREAM_BUFFER_BYTES` | 非流响应最大缓冲区 | `16777216` |
| `CREDENTIAL_CANDIDATE_LIMIT` | 单次账号候选上限 | `32` |

配置优先级为：显式环境变量 > `.env` > 主库配置 > 代码默认值。未指定后端和主库 DSN 时，服务使用 `CREDENTIALS_DIR/credentials.db`。显式设置 `MAIN_STORAGE_BACKEND=sqlite` 优先于 DSN。只配置一个外部主库 DSN 时自动选择该库；配置两个时须显式选择。外部主库连接失败会报错。Compose 用户通过服务的 `environment` 或 `env_file` 注入 DSN。原 SQLite 用户保留原数据卷，更新镜像并重建容器即可。切换主库类型不会复制历史账单。

上面只是常用项。全部环境变量（含本 fork 新增的 ★ 标记变量，如 403 复检、网络检查、计费看板等）按功能分组收录在 [环境变量参考](docs/CUSTOMIZATION.md#环境变量参考)；`.env.example` 中每个变量也带默认值注释。

### 模型降级链示例

默认关闭（留空）。需要启用时显式配置，例如：

```dotenv
ANTIGRAVITY_MODEL_FALLBACK_CHAIN=gemini-3.8-flash,gemini-3.8-flash-tiered
```

客户端流式请求使用上游 SSE；非流式请求使用上游普通 JSON 接口。计时从发出上游请求开始，到流式首个有效事件（不限文字）或非流式首批非空白正文为止。流式心跳和用量帧不会重置计时。只有请求仍在等待且达到阈值，才取消本次尝试并切到配置链下一项；提前报错、断流或空回复按原策略处理。链尾、链外、限模型密钥和图片请求不参与延迟降级。

### 普通模型与流式抗截断

普通模型和流式抗截断模型可按需选择，例如：

| 请求模型名 | 行为 |
| --- | --- |
| `gemini-2.5-flash` | 正常调用，不启用抗截断 |
| `流式抗截断/gemini-2.5-flash` | 调用同一基础模型，流式请求启用抗截断续传 |
| `抗截断/gemini-2.5-flash` | 兼容旧前缀，行为与 `流式抗截断/` 相同 |

模型列表保留普通模型，并使用 `流式抗截断/` 展示抗截断选项；旧客户端已保存的 `抗截断/` 模型名仍可使用。基础模型是否可用取决于对应通道的模型列表和账号权限。

抗截断模式保留 `emit_answer` 合成工具包装，并将收到的工具回答还原成普通文本；它与普通模型的原生文本流不同。如果上游缓冲完整工具参数后才返回，客户端正文仍会整段出现，SSE 本身不能消除这段等待。上游逐段返回的工具回答会即时转发，截断续传机制继续保留。

抗截断仅对流式请求生效：OpenAI / Anthropic 请求需设置 `stream: true`，Gemini 请求需使用 `:streamGenerateContent`。非流式请求仍接受这两种前缀，会剥离前缀并正常调用基础模型，但不执行抗截断续传。该前缀兼容适用于 Antigravity 通道。

## 控制面板功能展示

### API Key 管理

<img width="1827" height="919" alt="API Key management" src="https://github.com/user-attachments/assets/a3f498a2-0693-4391-a55c-9fbc345f3736" />

### RT 与 Antigravity 登录

<img width="1816" height="920" alt="RT and Antigravity login" src="https://github.com/user-attachments/assets/c714e6ee-1ce3-4a93-858c-076f3571936b" />

### 凭证管理优化

<img width="1806" height="914" alt="Credential management" src="https://github.com/user-attachments/assets/49963ed8-0c50-4466-afdf-e14834d4626a" />

### 统计模块

<img width="1794" height="915" alt="Statistics" src="https://github.com/user-attachments/assets/fe81dd96-5ae9-4600-b9ef-96dbcd2691f6" />

### 设置页优化

<img width="1852" height="917" alt="Settings" src="https://github.com/user-attachments/assets/66ab8494-3ccd-499f-a9ba-987955e73f12" />

### Token 统计

<img width="1831" height="931" alt="Token statistics" src="https://github.com/user-attachments/assets/2eec6103-190a-4237-803b-3c619abcb0c8" />

### 调用监控：请求模型 vs 实际执行模型

上游 Antigravity 会把不同请求模型归一到同一物理后端（实测 gemini-3.6/3.7/3.8 各档位、pro-agent 等请求实际均由 `gemini-3.8-flash-n` 执行，响应中的 `modelVersion` 是唯一可信来源）。本仓库在三个层面透出真实执行模型：

- 调用监控「实时」视图逐条显示 `请求模型 → 实际模型`，不一致时高亮实际模型，一致或上游未返回时保持原样；
- OpenAI 兼容（流式/非流式）与 Anthropic Messages 响应附加顶层 `modelVersion` 字段（`model` 仍按协议回显请求名，客户端兼容性不受影响）；
- 每条调用记录（`call_records.upstream_model`）持久化实际上游模型，重启不丢。

<img width="1812" height="823" alt="Request model vs actual upstream model" src="docs/assets/call-monitor-model-compare.jpg" />

### 日志模块优化

<img width="1832" height="920" alt="Logs" src="https://github.com/user-attachments/assets/05593f22-7c89-4021-b7de-bd70d53d4222" />

## 相关文档

- [English README](docs/README_EN.md)
- [开发与发布指南](docs/CUSTOMIZATION.md)
- [Antigravity 图片 API](docs/ANTIGRAVITY_IMAGE_API.md)
- [账号出口与地区检测方案](docs/ANTIGRAVITY_ACCOUNT_IP_BINDING_PLAN.md)

## 致谢

- 感谢上游项目 [su-kaka/gcli2api](https://github.com/su-kaka/gcli2api)，本仓库在其基础上二次开发，遵循上游原有许可证。
- 感谢 [LINUX DO](https://linux.do) 社区提供的交流与开源推广平台，本项目认可并链接 LINUX DO 社区。

## 免责声明

- 本项目仅供学习与技术研究使用，**严禁用于任何违反 Google 服务条款、上游项目许可证或当地法律法规的用途**。
- 本项目与 Google 无任何关联，并非官方产品；Gemini、GeminiCLI、Antigravity 等名称与商标归其各自权利人所有。
- 使用本项目可能涉及账号限制、封禁、额度扣除等风险，**使用者须自行承担由此产生的一切后果与责任**。
- 本项目按「现状」提供，不附带任何明示或默示的保证；作者不对因使用本项目而产生的任何直接或间接损失承担责任。
- 请勿将本项目用于任何商业转售、批量滥用或侵犯第三方权益的行为。
- 如本项目内容侵犯了您的合法权益，请通过 GitHub Issue 联系，确认后将及时处理。
