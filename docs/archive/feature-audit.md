# 多平台重构 v1 功能清单核对表

> 核对日期：2026-12-28  
> 核对范围：对照多平台重构前全部已有功能，逐项确认接口与前端交互无缺失；本次补回全局搜索的升降序切换与滚动分页。

| 模块 | 功能点 | 后端接口 | 前端位置 | 状态 |
| --- | --- | --- | --- | --- |
| **总览** | 平台卡片统计（Gemini / Google AI Mode） | `GET /api/platforms` | `#page-overview` `#platform-cards-grid` | ✅ 正常 |
| **总览** | 汇总统计 + 最近同步结果 + 空状态三步向导 | `GET /api/overview` | `#page-overview` | ✅ 正常 |
| **会话排序（平台工作区）** | 排序字段（日期/标题/轮次）+ 升降序切换 + 重置分页 | `GET /api/conversations?sort=&order=`（白名单防注入） | `#conv-sort-field`、`#btn-conv-sort-order` | ✅ 正常 |
| **会话排序（全局搜索）** | 排序字段（日期/标题/轮次）+ 升降序切换 + 重置分页 | `GET /api/search?sort=&order=`（白名单防注入） | `#global-search-sort`、`#btn-global-search-order` | ✅ 已补回 |
| **分页无限滚动（平台工作区）** | `offset` 分页 + 滚到底自动加载下一页 | `GET /api/conversations?limit=&offset=`（含 `has_more`） | `#conv-list` + `#conv-list-footer` | ✅ 正常 |
| **分页无限滚动（全局搜索）** | `offset` 分页 + 滚到底自动加载下一页 | `GET /api/search?limit=&offset=`（含 `has_more`） | `#global-search-list` + `#global-search-footer` | ✅ 已补回 |
| **账号管理** | 新增/筛选/启用停用/删除、上传 Cookie（600 权限不回显）、复用 Cookie、`SNlM0e` / Google 探活 | `/api/accounts*` | 平台工作区 → 账号 Tab | ✅ 正常 |
| **同步管理** | 单账号/单平台/全部后台触发、中止、每日定时计划、同步历史、错误分类徽章、自动重试 | `/api/sync*` | 平台工作区 → 同步 Tab | ✅ 正常 |
| **AI Mode 回复抓取** | `search?udm=50` + `/async/folwr` 完整多轮 `## user`/`## model` 抓取与后台断点续传回填 | `POST /api/platforms/ai_mode/backfill` | 平台工作区（AI Mode） | ✅ 正常 |
| **Takeout 导入** | ZIP 上传解析 `MyActivity.json`、按 `cid` 去重、生成报告、AI Mode 预留入口 | `POST /api/takeout/import` | 平台工作区 → 同步 Tab `#form-takeout-import` | ✅ 正常 |
| **存储设置** | 存储根目录配置、两层目录树 `<platform>/<account>/` 预览、占用统计、ZIP 导出 | `/api/storage*` | 系统设置 → 存储设置 | ✅ 正常 |
| **备份与恢复** | 一键导出全部备份包（DB+Cookie+Markdown）、导入恢复（Zip Slip 防护 + 回滚快照） | `GET /api/backup/export`、`POST /api/backup/restore` | 系统设置 → 存储设置 | ✅ 正常 |
| **推送设置** | Telegram Token 脱敏、Chat ID、通知开关、测试推送 | `/api/notify*` | 系统设置 → 推送设置 | ✅ 正常 |
| **Cookie 引导** | 4 步 SVG 图文教程、本地 Python 导出脚本下载 | `GET /api/guide/export-script`、`GET /api/guide/sample-format` | 系统设置 → Cookie 引导 | ✅ 正常 |
| **日志查看** | 按级别与关键词筛选运行日志 | `GET /api/logs`、`GET /api/logs/file` | 系统设置 → 日志查看 | ✅ 正常 |
| **本地认证** | 单用户 `scrypt` 密码、首次设置向导、登录/退出、未登录 API 返回 `401` | `/api/auth/*` | `#auth-overlay` + `#btn-logout` | ✅ 正常 |
| **版本更新机制** | 版本号显示、检查更新接口、`CHANGELOG.md` | `GET /api/version`、`/check`、`/changelog` | 侧边栏底部 `#app-version-label` | ✅ 正常 |
| **隐私说明** | 数据不出机器声明页 | 静态内嵌页 | 系统设置 → 隐私说明 | ✅ 正常 |
