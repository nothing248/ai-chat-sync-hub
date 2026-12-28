# Gemini 多账号会话同步看板 — 设计文档

本文档记录系统的架构设计、核心模块、数据存储格式与安全约束。

## 技术选型与约束

- **依赖管理**：Python 3.11+，使用 `uv`（`pyproject.toml` + `uv.lock`）管理环境与依赖。
- **后端与存储**：FastAPI + SQLite（WAL 模式），配合轻量 `asyncio` 每日定时调度循环。
- **前端**：原生单页 HTML/CSS/JS，无前端构建步骤，通过安全转义渲染 Markdown。
- **网络绑定**：默认绑定本机地址 `127.0.0.1:8787`，不暴露公网（可通过 `GSD_HOST` / `GSD_PORT` 按需调整）。
- **隐私安全**：
  - Cookie 文件目录权限 `700`、文件权限 `600`，API 响应、日志与界面永不回显 Cookie 值。
  - 本地单用户密码采用随机盐 `scrypt` 哈希存储；未登录访问受保护 API 一律返回 `401`。
  - Telegram Token 仅展示脱敏字符。
- **文档与提交**：双轨维护 `README.md`（用户）与 `AGENTS.md`（开发者/Agent），Git 提交遵循 Conventional Commits 规范。

## 功能模块

1. **总览**：账号数、会话总数、今日新增/变更、异常数、最近同步结果，以及空状态三步向导（加账号 → 传 Cookie → 首次同步）。
2. **账号管理**：新增账号（名称 + 邮箱标识）、上传/更新 JSON 列表格式 Cookie（`name`/`value`/`domain`/`path`/`secure`）、检测 `SNlM0e` 登录态有效性、启用/停用、删除。
3. **同步管理**：手动触发单账号或全部启用账号同步（后台任务，支持中止）、每日定时计划、运行状态、同步历史（时间、新增/变更/未变/失败及分类原因）、Google Takeout ZIP 导入。
4. **会话浏览**：按账号、日期、变更状态、关键词筛选，`offset` 分页与滚动自动加载更多，按日期/标题/轮次升序或降序排序（后端白名单防注入），安全渲染 Markdown。
5. **存储设置**：配置存储根目录、目录结构预览、占用空间统计、导出 Markdown ZIP、全部数据包备份导出与导入恢复（含回滚快照与 Zip Slip 校验）。
6. **推送设置**：Telegram Bot Token 与 Chat ID 配置（保存至 `~/.config/notify/`，`600` 权限）、测试推送、通知开关（同步汇总 / Cookie 失效 / 失败告警）。
7. **Cookie 获取引导**：内嵌图文向导页与本地 Python 导出脚本下载（`/api/guide/export-script`）。
8. **隐私说明**：明示 Cookie 存储方式、出站请求边界与数据不出本机承诺。
9. **日志查看**：双写文件与 SQLite，支持按级别和关键词筛选。

## 同步与导入引擎

- **在线同步**：使用 `httpx.Cookies` 完整域名匹配请求 `gemini.google.com/app` 提取 `SNlM0e` token，结合 `gemini-webapi` 客户端调用 `LIST_CONVERSATIONS` 分页（`flag=1` 置顶 40，`flag=0` 最近 100/页游标分页）。
- **并发与隔离**：对 `GeminiClient._init_rpc` 的临时补丁在 `_init_patch_lock` 锁内执行并恢复；`_sync_run_lock` 保证单任务串行；单账号/单会话失败隔离，内置指数退避重试与错误分类。
- **增量台账**：SQLite `conversations` 表记录 `(account_id, cid, remote_timestamp)`，远端 `timestamp` 变新或本地文件缺失时重抓覆盖，并在各账号目录下输出 `ledger.json`。
- **Takeout 导入**：解析 Google Takeout ZIP 中 `My Activity/Gemini Apps/MyActivity.json`，按 `details[].url` 的 `/app/<cid>` 分组，`safeHtmlItem` 清洗转为 Markdown，按 `cid` 与已有会话去重（已有跳过、缺失补充）。
- **Markdown 落盘格式**：`<存储根>/<平台>/<账号>/<日期>_<标题>_<cid后8位>.md`，头部包含 `platform`、`cid`、`timestamp`、`updated_at`、`account` 等元信息。
- **Google AI Mode 同步**：调用 `AimThreadsService/ListThreads`（`res[5]` 回填 `reqpld[4]` 翻页）与按需低频调用 `GetThread`（携带 `mtid`/`mstk`/`csuir=1`/`udm=50`）；支持复用 Gemini 账号 Cookie，同步前独立探活（`myaccount.google.com` 或 `SNlM0e`），严格限速防 `HTTP 429` 退避，按 `cid + updated` 增量早停。
- **告警通知**：同步完成汇总、Cookie 失效与同步失败按通知开关发送 Telegram 提醒。

## 部署与运行验证

- 支持 Docker Compose 一键部署（默认绑定 `127.0.0.1:8787`）与 `uv run gemini-sync-dashboard` 原生运行。
- 健康检查：`GET /api/health` 返回 `{"status":"ok"}`；版本检查：`GET /api/version` 返回当前版本号。
- 端到端验证包括：首次密码设置与未登录 `401` 拦截、上传 Cookie 权限 `600` 与 `SNlM0e` 检测、在线同步与 Takeout 导入去重、备份导出恢复与 Telegram 测试推送。
