# Claude 网页版会话同步可行性调研（仅研究，暂未实现）

> 调研日期：2026-12-28  
> 原则：严格区分官方导出与内部接口，遇 Cloudflare 挑战/验证立即安全停止，不绕过任何反爬或访问控制。

---

## 一、方案总览与推荐优先级

| 方案 | 完整度 | 稳定性 / 风控 | 实施难度 | 推荐结论 |
| --- | --- | --- | --- | --- |
| **A. 官方 Data Export（ZIP / `conversations.json`）** | 高（全量历史、含 Artifacts 文本） | **极高**（零风控、100% 离线） | 低 | **主力首选**（首次全量 + 定期归档） |
| **B. 网页内部接口（`claude.ai/api/...`）** | 高（支持增量拉取） | **中低**（Cloudflare TLS 指纹与 JS Challenge 拦截较严） | 中 | **可选增量补充**（需 `curl_cffi` + 限速 + 遇挑战安全中止） |
| **C. 官方开发者 API（`api.anthropic.com`）** | 不包含网页版消费级对话历史 | 极高 | — | 不适用（Enterprise Compliance API 仅限企业版） |

---

## 二、方案 A：官方 Data Export 格式分析

- **导出入口**：`claude.ai` → **Settings → Privacy → Export Data** → 通过绑定邮箱下载 `.zip`（内含 `conversations.json`）。
- **核心 Schema**（JSON 数组，每项一个会话）：

```json
[
  {
    "uuid": "chat-uuid-string",
    "name": "会话标题",
    "created_at": "2026-01-01T00:00:00.000000Z",
    "updated_at": "2026-01-01T01:00:00.000000Z",
    "chat_messages": [
      {
        "uuid": "message-uuid-string",
        "sender": "human",
        "text": "用户输入...",
        "created_at": "2026-01-01T00:00:05.000000Z",
        "attachments": [],
        "files": []
      }
    ]
  }
]
```

- **看板映射约定**：
  - `platform`: `claude_web`（与本地 CLI 的 `claude_code` 区分）
  - `cid`: `claude_web_<uuid>`
  - `sender`: `human` → `## user`、`assistant` → `## model`（与 Gemini / AI Mode / ChatGPT 保持统一）
  - **注意**：官方导出不含上传的大文件本体，但文本类代码 Artifacts 会保留在消息文本中；编辑/重新生成较多的会话可按需扩展分支解析。

---

## 三、方案 B：网页内部接口（逆向参考）

- **认证凭证**：浏览器登录 `https://claude.ai` 后导出的 JSON Cookie（核心字段：`sessionKey=sk-ant-sid01...`，建议同时包含 `cf_clearance`）。
- **主要端点**：
  1. 获取组织 ID：`GET https://claude.ai/api/organizations`（返回用户所属 org 的 `uuid` 列表）
  2. 会话列表：`GET https://claude.ai/api/organizations/{org_uuid}/chat_conversations`
  3. 会话详情：`GET https://claude.ai/api/organizations/{org_uuid}/chat_conversations/{conversation_uuid}`
- **主要约束与风险**：
  - `claude.ai` 前置 Cloudflare WAF 与 TLS 指纹检测，普通 `httpx` 请求容易被拦截返回 `403` / `503`。
  - 需优先复用项目已有依赖 `curl_cffi`（`AsyncSession(impersonate="chrome")`），并严格限速（默认 2.0–2.5s + 随机抖动）。
  - 遇 `cf-mitigated: challenge` / `Just a moment` / `403` / `429` 必须立即安全停止并提示改用官方 Data Export 导入，绝不尝试绕过挑战。

---

## 四、开源参考

- `risaacr/claude-chats`：面向 Claude `conversations.json` 的解析与 SQLite 归档参考。
- 官方帮助中心：*Export your Claude data*（`Settings > Privacy > Export Data`）。

---

## 五、后续落地建议

1. **第一阶段（低风险）**：接入 `claude_web` 平台元数据与官方 Data Export `.zip` / `conversations.json` 离线导入，复用统一 Markdown 输出路径 `<storage_root>/claude_web/<账号>/`。
2. **第二阶段（可选）**：接入基于 `curl_cffi` 的只读增量同步（`organizations` → `chat_conversations` → `detail`），遇 Cloudflare 挑战自动降级提示使用官方导出。
3. **保活机制**：复用本仓库新增的通用 `app/keepalive.py` Provider 架构（已预留 `claude_web` 保活占位）。
