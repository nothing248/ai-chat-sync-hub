# Agent CLI 会话接入看板方案研究

本文档记录主流 Agent CLI 工具（**Antigravity、Pi、Claude Code、Grok、DeepSeek `dsh`、Hermes**）的会话存储位置与格式调研结果，并给出跨设备汇聚、统一 Markdown 映射、增量同步去重、隐私边界与分阶段推荐实施路径。

> 说明：本阶段**仅做调研与方案设计，暂不修改业务代码**。文档中路径统一使用 `~/`、`<encoded-cwd>`、`<session-id>` 等占位符，不记录任何凭证、API Key 或真实私有对话内容。

---

## 1. 调研总览

### 1.1 本机实测盘点表

| 工具 | 平台 ID 建议 | 本机状态 | 会话主存储位置 | 格式 / 压缩 | 实测会话数 / 体积 | 索引 / 元数据辅助文件 | 接入难度 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Antigravity (`agy`)** | `antigravity` | 已安装 | `~/.gemini/antigravity-cli/brain/<cid>/.system_generated/logs/transcript.jsonl`（另有 `transcript_full.jsonl`） | JSONL（明文） | 8 个目录 / 12 MB（另有 `conversations/*.db` 共 22 MB） | `conversation_summaries.db`（含 `conversation_summaries`、`conversations_fts`）、`annotations/*.pbtxt` | 低 |
| **Pi** | `pi` | 已安装 | `~/.pi/agent/sessions/<encoded-cwd>/<ts>_<uuid>.jsonl` | JSONL（明文，`version=3`） | 10 个文件 / 1.4 MB | 无独立索引；首行 `type=session` 自带 `cwd`、`id`、`timestamp` | 低 |
| **Claude Code** | `claude_code` | 已安装 | `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl` | JSONL（明文） | 4 个项目目录、4 个主文件 / 1.2 MB | `~/.claude/history.jsonl`（仅用户 prompt 索引） | 低–中 |
| **Grok (`@xai-official/grok`)** | `grok` | 已安装 | `~/.grok/sessions/<url-encoded-cwd>/<session-id>/` | 目录 + JSONL/JSON（明文） | 1 个会话目录 / 204 KB | `summary.json`、`session_search.sqlite`（含 FTS5） | 低 |
| **DeepSeek (`@deepseek-ai/dsh`)** | `deepseek_dsh` | 已安装 | `~/.dsh/sessions/<encoded-cwd>/<session-id>/session.v4.jsonl.zstd` | **Zstd 压缩 JSONL** | 9 个文件 / 224 KB | `storages/workspace.json`、`storages/session_projcache/sessions/*.json` | 中（需 zstd 解压） |
| **Hermes Agent (Nous)** | `hermes` | **未安装**（公开规范） | `~/.hermes/state.db`（Profile：`~/.hermes/profiles/<name>/state.db`）；旧版/导出 `~/.hermes/sessions/*.jsonl` | SQLite（含 `messages_fts`）/ JSONL | —（待实测） | 同库表结构自带 | 中（需实测表结构） |

> 补充说明：本机还存在 `~/.gemini/antigravity/`（旧版/桌面端目录，`brain/` 为空但有 `conversation_summaries.db`）以及 `~/.cc-switch/`（跨工具配置/会话扫描缓存，只读参考，不作为数据源主依赖）。

---

## 2. 各工具存储格式细节

### 2.1 Antigravity (`agy`)

- **路径**：
  - CLI：`~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`（精简版，含 `truncated_fields`）与 `transcript_full.jsonl`（完整版）。
  - 索引库：`~/.gemini/antigravity-cli/conversation_summaries.db`（SQLite WAL）。
  - 兼容旧路径：`~/.gemini/antigravity/brain/<conversation-id>/`（结构一致，扫描时可作为备选根）。
- **核心表 `conversation_summaries` 关键列**：
  - `conversation_id`（主键）、`title`、`preview`、`step_count`、`last_modified_time`、`workspace_uris`、`status`、`source`、`project_id`、`agent_name`、`parent_conversation_id`、`nesting_depth`、`spawner_conversation_id`、`pinned`。
- **JSONL 事件类型与键名**：
  - `USER_INPUT`：`content`, `created_at`, `source`, `status`, `step_index`, `type`
  - `PLANNER_RESPONSE`：`content`, `thinking`, `tool_calls`, `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `created_at`, `step_index`, `type`
  - `GENERIC`（工具输出等）：`content`, `exit_code`, `status`, `step_index`, `created_at`, `type`
- **解析要点**：
  - 优先读 `transcript_full.jsonl`（若不存在则回退 `transcript.jsonl`）。
  - `conversation_summaries.db` 必须以只读 URI `file:<path>?mode=ro` 打开，避免与运行中的 `agy` 争抢 WAL 锁。
  - 可选过滤 `nesting_depth > 0` 或标记子代理会话（`parent_conversation_id`）。
- **排除的敏感文件**：`antigravity-oauth-token-unified*`、`~/.gemini/jetski-standalone-oauth-token*`、`~/.config/antigravity/credential-user-scope`、`settings.json`、`mcp_config.json`、`conversations/*.db`（体积大且与 `transcript_full.jsonl` 重复，除非需要恢复非文本状态）。

### 2.2 Pi

- **路径**：`~/.pi/agent/sessions/<encoded-cwd>/<ISO-timestamp>_<uuid>.jsonl`
  - `<encoded-cwd>` 将 `/` 编码为 `-` 并在首尾加 `--`，例如 `--home-user-workspace-project--`。
- **JSONL 事件类型与键名**（首行 `version=3`）：
  - `session`（首行元数据）：`type`, `version`, `id`, `timestamp`, `cwd`
  - `session_info`：`id`, `parentId`, `name`（标题）, `timestamp`
  - `model_change`：`provider`, `modelId`, `timestamp`
  - `thinking_level_change`：`thinkingLevel`, `timestamp`
  - `message`：`id`, `parentId`, `timestamp`, `message`（内含 `role`: `system`/`user`/`assistant`, `content`, `model`, `provider`, `usage`, `durationMs`, `stopReason`, `errorMessage`, `thinkingLevel` 等）
- **解析要点**：
  - 格式最干净、最自洽；`parentId` 形成树结构，按主链或时间序展平为线性轮次。
  - 默认跳过 `role=system` 的系统提示词（或折叠为元数据），只提取 `user`/`assistant`。
- **排除的敏感文件**：`~/.pi/agent/models-store.json`（若含 provider 配置/key）、`SYSTEM.md`（按需排除）。

### 2.3 Claude Code

- **路径**：
  - 主会话：`~/.claude/projects/<encoded-cwd>/<session-id>.jsonl`
  - 全局提示词索引：`~/.claude/history.jsonl`（字段：`display`, `pastedContents`, `project`, `sessionId`, `timestamp`）
  - 注意：部分版本子代理日志可能位于项目目录的 `subagents/*.jsonl`（本机当前为 0）。
- **JSONL 事件类型与键名**：
  - `user`：`message`（`role`, `content`）, `cwd`, `gitBranch`, `sessionId`, `uuid`, `parentUuid`, `timestamp`, `isSidechain`, `toolUseResult`
  - `assistant`：`message`（`role`, `content`, `model`, `usage`, `stop_reason`, `id`）, `cwd`, `gitBranch`, `sessionId`, `uuid`, `parentUuid`, `timestamp`, `requestedModel`, `thinkingDurationMs`
  - 其余为控制/调试事件：`api-request*`、`api-request-blob`、`api-request-route`（注意含 `credential`/`provider` 标识！）、`attachment`、`atis-latch`、`last-prompt`、`queue-operation`、`tools-used`。
- **解析要点**：
  - **严格白名单**：只读取 `type in ("user", "assistant")` 且排除 `isSidechain=True`（或作为分支标注）。
  - 严禁读取或导入 `api-request-route`、`api-request-blob`、`settings.json`、`~/.claude.json`。
  - `content` 可能是字符串或内容块数组（`text` / `tool_use` / `tool_result` / `thinking`），需按块类型渲染。

### 2.4 Grok (`@xai-official/grok`)

- **路径**：`~/.grok/sessions/<url-encoded-cwd>/<session-id>/`（环境变量 `GROK_HOME` 可覆盖 `~/.grok`）。
  - 当 URL 编码后的目录名超过 255 字节时，官方文档说明会使用 `slug + hash` 并在目录内写 `.cwd` 文件记录原始路径。
- **核心文件**（来自本机实测与 `~/.grok/docs/user-guide/17-sessions.md`）：
  - `summary.json`：`generated_title`, `session_summary`, `created_at`, `updated_at`, `last_active_at`, `current_model_id`, `num_messages`, `num_chat_messages`, `sandbox_profile`, `session_kind`, `agent_name`。
  - `chat_history.jsonl`：角色含 `system`/`user`/`reasoning`/`assistant`，键含 `type`/`content`/`summary`/`encrypted_content`/`model_id`/`prompt_index`/`status`。
  - `updates.jsonl`：ACP 更新事件流（`timestamp`, `timestamp_us`, `method`, `params`），官方称其为 `/resume` 的权威日志。
  - `session_search.sqlite`：`session_docs(session_id, cwd, updated_at, title, content, content_hash)` + `session_docs_fts`。
- **解析要点**：
  - 索引与标题直接读 `summary.json`（无需扫全量文件）。
  - 正文优先读 `chat_history.jsonl`（跳过 `system` 与 `encrypted_content`，保留 `user`、`assistant` 与可选折叠的 `reasoning.summary`）；若需工具调用时间线再解析 `updates.jsonl`。
  - **排除的敏感文件**：`auth.json`、`agent_id`、`config.toml`、`settings_cache.json`、`system_prompt.txt`（按需排除）、`tool_definitions.json`。

### 2.5 DeepSeek (`@deepseek-ai/dsh`)

- **路径**：`~/.dsh/sessions/<encoded-cwd>/<session-id>/session.v4.jsonl.zstd`
  - 辅助缓存：`~/.dsh/storages/workspace.json` 与 `~/.dsh/storages/session_projcache/sessions/<id>.json`。
- **解压依赖**：系统 `/usr/bin/zstd`（本机已安装）或 Python `zstandard` 包（建议优先使用 `zstandard` 库，缺失时回退 subprocess `zstd -dc`）。
- **JSONL 事件类型与键名**（解压后）：
  - `session`（首行）：`createdAt`, `cwd`, `delegationDepth`, `id`, `isSeeded`, `type`, `version`
  - `session/title`：`data.{messageSeqs, source, title}`
  - `user/message`：`data.{content, id, role, source}`（配合 `seq`, `time`）
  - `assistant/attempt`：`data.{step, stream, turn}`
  - 控制类：`permission/preset`, `sandbox/mode`, `approval/policy`, `agent/inbox/spliced`, `turn/start`, `step/start`, `system/message`, `request/header`, `request/context`, `step/end`, `turn/end`, `session/title-llm-request`。
- **解析要点**：
  - `assistant/attempt` 的 `stream` 需要进一步按实际事件结构聚合为文本与工具调用（正式实现前需抽样 3–5 个多轮会话确认 `stream` 字段结构）。
  - `session/title` 可能出现多次，取最后一个非空标题。
- **排除的敏感文件**：`.credentials.yaml`、`.anonymous-user-id`、`profiles/*/cordis*.yml`。

### 2.6 Hermes Agent (Nous Research) — 未本机实测

- **本机状态**：未找到 `hermes` 可执行文件或 `~/.hermes/` 目录。
- **公开规范路径**：
  - 主数据库：`~/.hermes/state.db`（Profile 模式：`~/.hermes/profiles/<name>/state.db`），SQLite + FTS5（`messages_fts`）。
  - 旧版/导出的原始日志：`~/.hermes/sessions/*.jsonl`。
- **建议策略**：预留适配器接口 `hermes`，待目标设备实际安装后补充只读表结构抽样验证再启用。

---

## 3. 跨设备汇聚方案对比

开发者通常在多台设备（笔记本、台式机、云开发机、服务器）上使用上述 Agent CLI。目标是在**不依赖公网云盘、保证端到端加密、不冲突**的前提下汇聚到中心看板实例。

| 方案 | 原理 | 优点 | 缺点 | 安全性 / 隐私 | 推荐度 |
| --- | --- | --- | --- | --- | --- |
| **A. Tailscale + 定时 `rsync` over SSH** | 各设备将原始会话目录（白名单子集）或导出 MD 增量推送到看板宿主机 `<staging>/<device-id>/<tool>/` | 本机已有 `tailscale` + `rsync` + `ssh`；零新增常驻依赖；可控 `--exclude` 严格剔除凭证 | 设备离线时无法拉取（需在源设备主动 push 或上线后触发） | 极高（WireGuard 加密，不经第三方） | **推荐（MVP）** |
| **B. 轻量 Push Collector Agent（HTTP API）** | 在看板加 `POST /api/ingest/sessions`（Token 鉴权）；各设备跑定时脚本解析本地会话后只上报**脱敏后的结构化 JSON / Markdown** | 跨平台（Win/macOS/Linux）；**源头脱敏**，原始凭证永不离开源设备；不传大体积锁/调试文件 | 需开发一个小上报脚本与 ingest 接口 | 极高（源头最小化） | **推荐（长期/多端）** |
| **C. Syncthing 文件夹同步** | 每台设备共享各自 `<device-id>` 只写子目录，汇总到看板宿主机 | 实时双向/单向同步、NAT 穿透、断点续传、无中心服务器 | 每端需装 Syncthing；SQLite 文件直接同步易损坏（需先导出 JSONL/MD） | 高（端到端 TLS） | 备选 |
| **D. Git 私有仓库** | 各设备定时导出 MD commit & push，看板 `git pull` | 自带版本历史与 diff | 二进制/大体积日志膨胀；多端冲突处理繁琐；误提交凭证风险高 | 中（托管在外部 Git 平台时有风险） | 不推荐 |
| **E. rclone + 对象存储/网盘** | 同步加密后的归档包 | 适合异地冷备 | 依赖第三方存储，违背「数据不出用户私有网络」定位 | 中（需开 rclone crypt） | 仅作备份 |

**组合推荐**：
- **阶段 1（本机 + 同网/Tailscale Linux 服务器）**：直接采用 **方案 A（rsync over SSH 白名单拉取/推送）**，将远端原始目录落盘到隔离的 `<data>/sources/<device-id>/`，看板统一解析，不直接读远端活跃 SQLite（SQLite 类需先 `.backup` 或只读快照）。
- **阶段 2（Windows/macOS 笔记本 + 对外共享能力）**：演进为 **方案 B（源端轻量脚本 + `/api/ingest/sessions`）**，在源设备上完成解析与密钥脱敏，只发送结构化会话或 Markdown，彻底规避跨平台路径与 SQLite 锁问题。

---

## 4. 统一 Markdown 格式映射

### 4.1 目录分层设计

现有看板存储格式为：
```text
<storage_root>/<platform>/<account>/<YYYY-MM-DD>_<title>_<cid后8位>.md
```

接入 Agent CLI 后，自然映射到统一的四级语义（**平台 / 设备 / 项目 / 会话**），对现有 `gemini` 与 `ai_mode` **零破坏**（`account` 列即可复用为 `device-id` 或 `local`）：

```text
<storage_root>/
├── gemini/<account>/<YYYY-MM-DD>_<title>_<cid后8位>.md          # 保持不变
├── ai_mode/<account>/<YYYY-MM-DD>_<title>_<cid后8位>.md         # 保持不变
└── <cli_platform>/                                              # antigravity | pi | claude_code | grok | deepseek_dsh | hermes
    └── <device_id>/                                             # 例如 local / laptop / dev-server
        └── <project_slug>/                                      # 从 cwd 归一化，如 workspace--gemini-sync-dashboard
            └── <YYYY-MM-DD>_<title>_<cid后8位>.md
```

### 4.2 统一 Markdown 模板

保持与看板现有 `## user` / `## model` 渲染器兼容（可选增加 `### 工具调用` 折叠块，避免正文中夹杂巨量输出）：

```markdown
---
platform: claude_code
device: laptop
account: local
project: /home/user/workspace/my-project
project_slug: workspace--my-project
cid: 67a63402-75cc-4ec3-9118-34ed36d7812c
title: 修复会话分页逻辑
model: claude-sonnet-4-x
git_branch: main
created_at: 2026-12-28 01:20:00
updated_at: 2026-12-28 01:45:12
turn_count: 6
source_path: ~/.claude/projects/-home-user-workspace-my-project/67a63402.jsonl
---

# 修复会话分页逻辑

- **平台**: claude_code
- **设备**: laptop
- **项目**: `/home/user/workspace/my-project`
- **会话 ID**: `67a63402-75cc-4ec3-9118-34ed36d7812c`
- **模型**: `claude-sonnet-4-x`
- **更新时间**: `2026-12-28 01:45:12`

---

## user

请修复会话列表只加载 100 条的问题。

## model

我来检查 `app/api/conversations.py` 的分页参数。

<details><summary>工具调用（2 次）</summary>

- `read_file`: `app/api/conversations.py` (ok)
- `edit_file`: `app/api/conversations.py` (ok)

</details>

已完成修复并重启验证。
```

### 4.3 与看板 SQLite `conversations` 表的最小映射

现有 `conversations` 表已具备 `platform`、`account_id`、`cid`、`title`、`remote_timestamp`、`conv_date`、`file_path`、`turn_count`、`change_status`、`extra_meta`。接入 Agent CLI 时建议仅做**向后兼容的增量扩展**：

| 现有字段 | Agent CLI 映射 | 说明 |
| --- | --- | --- |
| `platform` | `antigravity` / `pi` / `claude_code` / `grok` / `deepseek_dsh` / `hermes` | 注册进 `app/platforms/__init__.py`，新增 `source_kind: "local_cli"` |
| `account_id` | 关联 `accounts` 表（`name` = `<platform>:<device_id>`） | 复用账号体系，无需重写权限与筛选 |
| `cid` | 工具原生 `session_id` / `conversation_id`（UUID） | 天然全局唯一 |
| `remote_timestamp` | 源文件 `mtime` 或日志最后一条事件时间戳（Unix 秒） | 驱动增量检测 |
| `extra_meta` (JSON) | `{ "device": ..., "project": ..., "project_slug": ..., "model": ..., "git_branch": ..., "input_tokens": ..., "output_tokens": ..., "content_hash": ..., "is_subagent": ... }` | 先存 JSON，检索高频时再升格独立列（如 `project_slug`） |

---

## 5. 增量同步与去重

### 5.1 增量判定（两级快检）

1. **文件级快检（零解析开销）**：维护扫描台账（记录 `(platform, device_id, source_path, file_size, mtime_ns, last_line_offset)`）。若 `file_size` 与 `mtime_ns` 未变，直接跳过。
2. **内容级判定（防 `touch`/rsync 时间戳抖动）**：
   - 明文 JSONL：若文件仅追加（`size > old_size`），可只读尾部新增字节并验证首行哈希未变；否则全量解析后计算 `sha256` 内容指纹 `content_hash`。
   - `.zstd`（`dsh`）：直接解压后计算 `content_hash`。
   - SQLite（`hermes`）：按 `updated_at > last_cursor` 增量查询。

### 5.2 去重策略

- **主键去重**：`UNIQUE(account_id, cid)`（即同平台 + 同设备 + 同 `session_id` 仅保留一条）。
- **跨设备同会话合并**（如同一仓库/会话被复制到另一台设备）：
  - 以 `(platform, cid)` 为逻辑身份，若发现另一 `device_id` 上存在相同 `cid`：比较 `turn_count` 与 `remote_timestamp`，保留更完整/更新的一份，或按设置保留各自设备副本（默认推荐按 `UNIQUE(account_id, cid)` 独立存，UI 按 `cid` 折叠重复标识）。
- **回收站 / 防拉回联动**：直接复用看板现有 `deleted_blocklist` 表——用户在看板删除某条 Agent CLI 会话后，定时扫描命中 `(platform, account_id, cid)` 时自动跳过，不重新导入。
- **空会话 / 子代理降噪**：
  - 0 轮用户输入或仅含系统初始化的空会话默认跳过（可选开关）。
  - Antigravity / Claude Code / Grok 的子代理会话通过 `extra_meta.is_subagent = true` 标记，列表默认折叠或提供筛选开关。

---

## 6. 隐私与安全边界

Agent CLI 会话相比网页版对话包含更高风险的本地信息（文件路径、环境变量、命令输出、API Key 误粘贴等）。接入必须遵守以下硬边界：

1. **凭证文件严格黑名单**（扫描器与 `rsync` 双重排除）：
   - **Antigravity**：`*oauth-token*`、`credential-user-scope`、`settings.json`、`mcp_config.json`、`*.log`
   - **Claude Code**：`.claude.json*`、`settings.json*`、`api-request-route` / `api-request-blob` 记录、`credentials*`
   - **Grok**：`auth.json`、`agent_id`、`config.toml`、`settings_cache.json`
   - **DeepSeek (`dsh`)**：`.credentials.yaml`、`.anonymous-user-id`、`profiles/*/cordis*.yml`
   - **Pi**：`models-store.json`
   - **Hermes**：`.env`、认证/网关配置表
2. **内容级敏感信息脱敏（入库前可选强制开启）**：
   - 正则扫描并掩码常见 Secret 模式（如 `sk-*`、`ghp_*`、`AKIA*`、`AIza*`、`Bearer <token>`、PEM 私钥块、`password=`/`token=`），替换为 `[REDACTED:<type>]`。
   - **工具输出体积控制**：默认截断单条 tool output（例如 > 8 KB 时截断并标注原始字节数），避免敏感大文件 dump 或把看板库撑爆。
3. **只读访问原则**：
   - 看板同步器**永远只读**各工具源目录，绝不修改、删除、锁定或写入任何源工具文件；SQLite 索引库必须使用 `mode=ro` 或快照副本打开。
4. **存储与网络边界**：
   - 延续看板原则：默认绑定 `127.0.0.1:8787`，敏感暂存目录权限 `700`，文件 `600`。
   - 跨设备同步仅走加密通道（Tailscale WireGuard / SSH / HTTPS Bearer Token），禁止明文 HTTP 上报。
   - **绝不默认同步**到公网第三方服务或 AI 云端。

---

## 7. 推荐实施路径（分阶段）

| 阶段 | 范围 | 核心交付 | 预估工作量 |
| --- | --- | --- | --- |
| **Phase 1: MVP 本机接入** | `pi` + `claude_code` + `antigravity`（均为明文 JSONL，结构最清晰） | 1. 新增 `app/platforms/cli_base.py` 通用适配器基类与脱敏器<br>2. 新增 `pi.py` / `claude_code.py` / `antigravity.py` 解析器<br>3. `app/platforms/__init__.py` 注册 `source_kind="local_cli"`<br>4. 总览与筛选支持按 `project` / `device` 维度查看 | 1–2 天 |
| **Phase 2: 其余本机工具** | `grok` + `deepseek_dsh`（引入 `zstandard` 解压） | 1. 补全 `dsh` 的 `assistant/attempt.stream` 聚合测试<br>2. 接入 `grok`（`summary.json` + `chat_history.jsonl`） | 0.5–1 天 |
| **Phase 3: 跨设备汇聚** | 多设备同步（SSH/rsync 或 HTTP Push Agent） | 1. 提供脱敏版 `scripts/sync_cli_sessions.sh`（Tailscale + rsync 白名单）<br>2. 或新增 `POST /api/ingest/sessions`（Bearer Token + 源端脱敏） | 1 天 |
| **Phase 4: Hermes 预留** | `hermes` | 待实际安装设备验证 `~/.hermes/state.db` 表结构后接入 | 0.5 天 |

### 关键架构决策建议

1. **复用 `accounts` 表达设备（`device_id`）**：不新建冗余的多租户表，最小化改动；`platform` 区分工具，`account` 区分设备。
2. **适配器插件化**：每个工具一个轻量文件实现 `scan(root_dir) -> list[SessionMeta]` 和 `parse(session_ref) -> ParsedConversation`，统一交由公共层做 Secret 脱敏、Markdown 渲染、哈希去重、`deleted_blocklist` 检查与落盘。
3. **工具调用默认折叠**：会话详情阅读体验优先，正文聚焦 `user` / `model` 文本，工具调用与精简输出放 `<details>` 折叠块。

---

## 8. 待后续实现前确认项

1. **DeepSeek `dsh` `assistant/attempt.stream` 内部结构**：当前仅完成顶层键名探测，正式编写解析器前需抽样解压 3–5 个含多轮工具调用的会话确认事件流拼接规则。
2. **Grok `updates.jsonl` vs `chat_history.jsonl` 取舍**：若只需问答正文，读 `chat_history.jsonl` 即可；若需要完整工具调用时间线，需补充 `updates.jsonl` 的 `method/params` 解析。
3. **Hermes 真实表结构**：待有安装 Hermes 的机器后，以只读方式导出一份 `sqlite_master` 建表 SQL 进行对齐。
4. **跨设备方式选择**：若近期仅涉及 Linux/Tailscale 节点，先落 `rsync over SSH` 最快；若包含多台个人笔记本，直接上 `POST /api/ingest/sessions` 更干净。
