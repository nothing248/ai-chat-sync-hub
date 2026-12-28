# Gemini Dashboard 产品化 TODO

定位：本地部署、用户自备 cookie、数据不出用户机器。付费支持可做，付费托管不做。

## P0 阻断项
- [x] Cookie 获取引导：浏览器扩展一键导出或图文教程，看板内嵌向导
- [x] Docker 一键部署：Dockerfile + docker-compose，环境变量配置
- [x] 本地认证：单用户密码保护（本地部署防局域网误访问）
- [x] 隐私说明：cookie 存储方式、数据不出机器的明确声明

## P1 产品基础
- [x] 用户文档：安装指南、FAQ、故障排查（面向用户非开发者）
- [x] 数据备份/恢复：导出导入全部数据
- [x] 同步稳定性：失败重试、cookie 失效提醒、错误分类提示
- [x] 版本更新机制：检查新版本、更新日志
- [x] 多平台验证：Windows/macOS/Linux 部署实测（Linux 已实测，Windows/macOS 步骤已就绪见 docs/platforms.md）
- [x] Google Takeout 导入：上传 Takeout ZIP 解析 `MyActivity.json`，按 `cid` 去重补全历史会话

## P2 商业化
- [ ] 落地页：功能截图、演示视频、目标用户文案
- [ ] 定价与授权：开源免费 + 付费支持方案
- [ ] 支付通道：Waffo 或香港账户收款
- [ ] 反馈渠道：Issue 模板、用户群
- [x] 许可证选择：MIT License（已明确开源免费与商业支持边界）

## P3 增强
- [x] 会话全文搜索（跨平台全局搜索）
- [x] 多 AI 平台扩展（ChatGPT / Claude Web + 6 个 Agent CLI 已上线）
- [x] 完整国际化（中英双语语言包、独立文档、自定义控件、结构化英文日志）
- [ ] 导出到 Obsidian/Notion
- [ ] 统计分析：用量趋势、话题分布
- [ ] 浏览器扩展辅助入口：自动同步 cookie 到看板（免手动脚本）、单条会话同步到看板；批量回复仍靠服务端低频续传/Takeout，扩展不解决 JS 挑战批量问题（2026-12-28）
