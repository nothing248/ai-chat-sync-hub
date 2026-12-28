# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/) 与 [Conventional Commits](https://www.conventionalcommits.org/zh-hans/)。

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
