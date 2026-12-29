# AGENTS.md

本文件面向在此仓库中协作的 AI Agent，说明项目结构、关键约定与运维操作。架构与模块设计详见 [docs/design.md](docs/design.md)。

## 架构概览

```text
gemini-sync-dashboard/
├── pyproject.toml           # uv 项目定义与依赖（含 gemini-webapi git 源）
├── app/
│   ├── main.py              # FastAPI 入口、路由注册、lifespan 启动定时调度器
│   ├── config.py            # 路径与默认配置常量（GSD_* 环境变量）
│   ├── db.py                # SQLite 建表、平滑迁移与存储分层迁移（WAL 模式）
│   ├── logging_util.py      # 双写日志：规范英文落盘 + event_code/event_params
│   ├── keepalive.py         # 通用多平台 Cookie 保活 Provider 注册中心
│   ├── notify.py            # Telegram 推送与 ~/.config/notify/ 读写（600 权限）
│   ├── sync_engine.py       # Gemini 同步引擎与按平台分发调度
│   ├── platforms/
│   │   ├── __init__.py      # 平台注册中心（4 个在线平台 + 6 个 Agent CLI）
│   │   ├── ai_mode.py       # Google AI Mode 同步引擎（AimThreadsService，独立探活+防429）
│   │   ├── chatgpt.py       # ChatGPT 同步引擎（backend-api + 官方 Data Export）
│   │   ├── claude_web.py    # Claude Web 同步引擎（官方 Data Export + 可选增量）
│   │   ├── web_fetch.py     # 聚合 Web Fetch 多账户有序 Fallback 引擎与质量门禁
│   │   └── cli_sync.py      # Agent CLI 本地/SSH 只读发现与脱敏导入
│   ├── scheduler.py         # 轻量 asyncio 每日定时任务循环（按账号独立计划）
│   └── api/
│       ├── overview.py      # GET /api/overview
│       ├── platforms.py     # GET /api/platforms、AI Mode 回填守护状态/启停
│       ├── cli_sync.py      # 全局 SSH 主机 CRUD、探测与拉取
│       ├── search.py        # GET /api/search（全局跨平台搜索）
│       ├── accounts.py      # /api/accounts CRUD、复用 Cookie、检测/启停
│       ├── sync.py          # /api/sync/status, trigger, stop, schedule, accounts/{id}/schedule
│       ├── conversations.py # GET /api/conversations, /{id}
│       ├── takeout.py       # POST /api/takeout/import（Gemini / AI Mode / ChatGPT / Claude）
│       ├── storage.py       # GET/PUT /api/storage, GET /api/storage/export
│       ├── backup.py        # /api/backup/export, restore（含回滚快照）
│       ├── trash.py         # /api/trash 回收站、删除名单与危险区全量删除
│       ├── notify_api.py    # GET/PUT /api/notify, POST /api/notify/test
│       ├── guide.py         # /api/guide/export-script
│       ├── web_fetch_api.py # /api/web-fetch/{meta,accounts,reorder,sync-settings,batch}
│       └── logs.py          # GET /api/logs, /api/logs/file（含 event_code/is_legacy）
└── static/
    ├── index.html           # 无构建单页应用骨架（多平台工作区 + 顶部栏）
    ├── styles.css           # 样式表（桌面 + 375px 移动端响应式）
    ├── i18n.js              # 中英双语语言包（541 词条，data-i18n/html/placeholder/title）
    ├── privacy.zh.md        # 中文隐私说明正文（按语言动态 fetch）
    ├── privacy.en.md        # 英文隐私说明正文
    ├── guide.zh.md          # 中文引导教程正文（按语言动态 fetch）
    ├── guide.en.md          # 英文引导教程正文
    └── app.js               # 前端 SPA 逻辑（安全转义渲染 + 自定义日期选择器 + 事件码）
```

## 开发约束

- **包管理**：一律使用 `uv`（`uv sync` / `uv run`），禁止 `pip` 直装。
- **网络绑定**：默认绑定 `127.0.0.1:8787`（本机回环），不要默认改成 `0.0.0.0`。
- **隐私安全**：
  - Cookie 文件保存后必须 `chmod 0o600`。
  - 严禁在 API 响应、日志或前端回显任何 Cookie 值或完整 Telegram Token。
- **同步引擎并发安全**：
  - `app/sync_engine.py` 对 `GeminiClient._init_rpc` 做临时 monkey-patch 注入 `SNlM0e` token 和 `.google.com` 域 cookie，必须在 `_init_patch_lock` 锁内完成并在 `finally` 中恢复。
  - `_sync_run_lock` 确保同一时刻只有一个同步任务执行；单账号失败必须被捕获并记录到 `sync_runs`，不得影响其他账号。
- **国际化与日志规范**（对齐 `agent-ops-standards/docs/i18n.md`）：
  - 所有用户可见文案必须走 `static/i18n.js` 词条，新增文案同步补齐 `zh-CN` 与 `en-US`。
  - 长文本（隐私/引导）拆分独立 `*.zh.md` / `*.en.md`，单页容器按语言 fetch 渲染。
  - 所有 `log_event()` 必须传递 `event_code`（与可选 `event_params`），禁止向 `event_params` 传入中文硬编码；落盘日志统一为规范英文。
- **Git 提交**：使用 Conventional Commits 前缀（`feat:`、`fix:`、`docs:`、`chore:` 等）。

## 常用命令

```bash
# 同步依赖
uv sync

# 启动服务
uv run gemini-sync-dashboard

# 健康检查
curl -sf http://127.0.0.1:8787/api/health
```

## 验证清单

1. `http://127.0.0.1:8787` 首页与 `/api/overview` 可正常访问（未登录返回 `401`）。
2. 上传 JSON 列表格式 Cookie（如本地导出的 `cookies.json`）后，确认文件权限为 `600`、API 不回显 Cookie 值、`POST /api/accounts/{id}/check` 能检测 `SNlM0e` token。
3. 触发同步后，确认 `sync_runs` 有记录、Markdown 文件落盘至 `<存储根>/<账号>/<日期>_<标题>_<cid后8位>.md`，`/api/conversations` 可查到内容。
4. `POST /api/notify/test` 能成功发送 Telegram 测试消息。
