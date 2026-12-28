# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/) 与 [Conventional Commits](https://www.conventionalcommits.org/zh-hans/)。

## [0.3.0] - 2026-12-28（第一阶段收官）

### Added
- 多平台接入：新增 **ChatGPT**、**Claude Web**（官方 Data Export 导入主力 + 可选网页 Cookie 增量同步）以及 **6 个 Agent CLI**（Antigravity、Pi、Claude Code、Grok、DeepSeek DSH、Hermes）本地/SSH 只读发现与脱敏导入。
- 通用 Cookie 保活架构：`app/keepalive.py` Provider 注册中心（Google / ChatGPT / Claude Web），持久化冷却时间与连续失败计数。
- 按账号独立定时计划：支持每账号独立开关与执行时间，全局默认值移入「存储与备份」。
- 回收站与删除名单：支持单条/批量软删、恢复、防拉回名单与危险区确认全量删除。
- 完整国际化（i18n）：
  - `static/i18n.js` 完整双语词条（541 键，`zh-CN` / `en-US` 对称，独立顶部切换按钮即时生效）。
  - 隐私页与引导页长文本拆分独立 `privacy.{zh|en}.md`、`guide.{zh|en}.md` 按语言动态 fetch 渲染。
  - 自定义文件选择器与移动端友好自定义日期选择器，彻底替代原生控件语言锁定。
  - 后端 API 响应返回结构化 `message_code` / `message_params`；全仓 **91/91** 处 `log_event()` 接入 `event_code` 并统一规范英文落盘；历史旧日志兼容展示 `[Legacy]` 标注。
- AI Mode 回填守护支持服务重启后冷却自动恢复。

### Changed
- 重构左侧导航（总览 / 全局搜索 / 在线平台 / 本地 Agent）与顶部栏（同步状态胶囊、语言切换、设置、帮助、账号菜单），优化 375px 移动端响应式与防溢出。
- 仓库收官脱敏与规范对齐（`agent-ops-standards`）。

## [0.2.0] - 2026-12-28

### Added
- Docker 一键部署：`Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.env.example`（容器内通过同步自测）。
- 本地单用户认证：随机盐 `scrypt` 密码哈希、首次设置向导、`HttpOnly` 会话 Cookie、未登录 API 返回 `401`。
- Cookie 获取引导：看板内嵌 4 步 SVG 图文向导页 + 本地 Python 导出脚本下载接口（`/api/guide/export-script`）。
- 隐私说明页与 `README.md` 本地化声明（明示数据不出用户机器）。
- 面向非开发者的用户文档：`docs/user-guide.md`（安装指南、FAQ、故障排查）。
- 全部数据备份与恢复：一键导出 ZIP 备份包（数据库 + Cookie + Markdown）与导入恢复（含本地回滚快照与路径安全校验）。
- 同步稳定性增强：指数退避自动重试、Cookie 失效 Telegram 告警、错误分类标签（`cookie_invalid` / `missing_cookie` / `network_timeout` / `rate_limit` / `parse_error` / `unknown`）。
- 版本更新机制：统一版本号、`GET /api/version`、`GET /api/version/check`、`GET /api/version/changelog`、`CHANGELOG.md`。
- 多平台部署验证说明：`docs/platforms.md`（Windows / macOS / Linux）。

## [0.1.0] - 2026-12-28

### Added
- 初始版本：多 Gemini 账号会话同步看板（7 个功能页面 + 空状态三步向导）。
- 同步引擎：`httpx` CookieJar 提取 `SNlM0e`、`LIST_CONVERSATIONS` 分页、台账比对增量更新、Markdown 落盘。
- 会话浏览：`offset` 分页与滚动自动加载更多（支持全部 940+ 条会话），支持按日期/标题/轮次升序或降序排序（白名单防 SQL 注入）。
- Telegram 推送通知与日志查看功能。
