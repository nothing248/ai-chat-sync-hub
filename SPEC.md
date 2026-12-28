# Gemini 多账号会话同步看板 — 开发任务

在当前目录开发一个服务器网页看板，新用户打开即可管理多 Gemini 账户会话同步。

## 技术约束
- Python 用 uv 管理（pyproject.toml + uv sync / uv run），不用 pip 直装
- FastAPI + SQLite，前端单页 HTML/JS 无构建步骤
- 只绑 Tailscale 地址 100.116.77.98，端口 8787，不暴露公网
- cookie 文件 600 权限，页面永不回显 cookie 值
- 仓库文档双轨：README.md（人）+ AGENTS.md（Agent），自包含
- Git 提交用 Conventional Commits 前缀

## 功能清单
1. 总览：账号数、会话总数、今日新增/变更、异常数、最近同步结果
2. 账号管理：新增账号（名称+邮箱标识）、上传/更新 cookie 文件（JSON 列表格式 name/value/domain/path/secure）、cookie 状态检测（请求 gemini.google.com/app 看 SNlM0e token 是否存在）、启用/停用、删除
3. 同步管理：手动触发单账号/全部同步（后台任务）、每日定时计划设置、运行状态、同步历史（时间/新增/变更/失败原因）
4. 会话浏览：按账号/日期/关键词搜索列表，查看 Markdown 内容，变更标记
5. 存储设置：存储根目录配置、目录结构预览、占用空间、打包导出下载
6. 推送设置：Telegram token/chat_id 配置（存 ~/.config/notify/）、测试推送、通知开关（同步汇总/cookie失效/失败告警）
7. 日志查看
8. 空状态三步向导：加账号→传 cookie→首次同步

## 同步引擎
- 参考 ~/workspace/self/gemini-export/export.py 的已验证逻辑：httpx CookieJar 提取 SNlM0e、gemini-webapi 客户端、LIST_CONVERSATIONS 分页（flag1 置顶40、flag0 最近100/页游标分页）
- 台账记 cid+timestamp，timestamp 变新则重抓覆盖；单账号失败隔离
- 会话存 Markdown：<存储根>/<账号>/<日期>_<标题>_<cid后8位>.md，含 cid/timestamp 头
- 同步完成/cookie失效/失败按推送开关发 Telegram

## 验收标准
- uv run 启动后 http://100.116.77.98:8787 可访问，七个页面功能可用
- 用现有账号 nothing80042 的 cookie（~/.config/gemini-export/cookies.json）导入后能检测有效、能触发同步并在会话浏览看到结果
- 测试推送能收到
- README/AGENTS 完整，git 仓库初始化并提交
