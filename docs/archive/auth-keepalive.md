# Google 登录状态失效机制与保活方案

> **探查日期**：2026-12-28  
> **安全原则**：全程未打印、未记录、未输出任何 Cookie 值，仅记录字段名、域属性、HTTP 状态码与 `Set-Cookie` 键名/过期属性。

---

## 一、实测核心发现（2026-12-28 07:55 UTC）

对本地共享 Cookie 文件（更新于 `05:49:58 UTC`，距探查仅约 **2 小时 5 分钟**）执行了字段核查与 3 个端点只读探查：

### 1. 本地 Cookie 文件字段盘点
- 文件总条数：`173` 条，仅包含键 `['domain', 'name', 'path', 'secure', 'value']`（**不含**浏览器原生 `expires` / `max-age` 字段）。
- 关键认证字段分布：

| 字段名 | 数量 | 所在域 | 角色说明 |
| --- | :---: | --- | --- |
| `SID` / `HSID` / `SSID` / `APISID` / `SAPISID` | 各 3 | `.google.com`, `.google.com.sg`, `.google.com.hk` | 基础身份认证凭证（长周期） |
| `__Secure-1PSID` / `__Secure-3PSID` | 各 3 | `.google.com`, `.google.com.sg`, `.google.com.hk` | 核心会话标识 |
| `__Secure-1PSIDTS` / `__Secure-3PSIDTS` | 各 1 | `.google.com` | **短期轮转令牌（失效主因）** |
| `SIDCC` / `__Secure-1PSIDCC` / `__Secure-3PSIDCC` | 各 1 | `.google.com` | **高频轮转校验令牌** |

### 2. 服务端响应与 `Set-Cookie` 实测证据

| 探测端点 | HTTP 状态 | 关键特征 | `Set-Cookie` 响应头键名与属性 |
| --- | :---: | --- | --- |
| `GET https://myaccount.google.com/` | `302` | `Location: https://myaccount.google.com/intro`（**已失效**） | `NID` (`expires=Tue, 29-Jun-2027`, `Secure`, `HttpOnly`, `SameSite=none`) |
| `GET https://gemini.google.com/app` | `200` | `len=873,861`, `SNlM0e=False`（**访客模式**） | `NID` (`expires=Tue, 29-Jun-2027`, `Secure`, `HttpOnly`, `SameSite=none`) |
| `POST https://accounts.google.com/RotateCookies` | `200` | `len=39` | **空（`[]`）** — 已彻底失效时不再下发新 `PSIDTS`/`SIDCC` |

### 3. 根本原因分析
1. **缺少 `Set-Cookie` 自动回写**：原同步引擎只读加载 `cookies.json`，不会将服务端在响应中下发的最新 `__Secure-1PSIDTS`、`__Secure-3PSIDTS`、`SIDCC` 等轮转令牌写回磁盘。
2. **缺少主动保活心跳**：在静默超过短期令牌窗口后，仅凭旧文件会直接失效；一旦完全失效，`RotateCookies` 也不会再下发新令牌。
3. **浏览器侧登出/刷新也会使旧副本失效**：如果在浏览器内刷新、退出或重新登录 Google 账号，服务器端轮转后旧 Cookie 副本会同步过期。

---

## 二、失效判定准确性与防误报设计

| 判定方式 | 失效特征 | 是否会误报？ | 结论 |
| --- | --- | :---: | --- |
| `ListThreads` 返回 `200 []` | 静默空数组 | **严重漏报** | ❌ 严禁单独使用 |
| 单测 `myaccount.google.com` | `302 -> /intro` | 偶发网络抖动误报 | 需配合双重校验 |
| 单测 `gemini.google.com/app` | 无 `SNlM0e` | 偶发访客缓存/风控页 | 需配合双重校验 |
| **双重探活 + 连续 2 次防抖** | `myaccount→/intro` **且** `SNlM0e=False` 连续 2 次 | **极低** | ✅ **已落地采用** |

网络超时、连接中断等异常一律标记为 `error`（不标记为 `invalid`，不发送 Cookie 失效告警）。

---

## 三、已落地的保活实现（[app/keepalive.py](../../app/keepalive.py)）

1. **`Set-Cookie` 原子回写（`persist_set_cookies`）**
   - 仅回写白名单中的认证 Cookie（`__Secure-1PSIDTS`, `__Secure-3PSIDTS`, `__Secure-1PSIDCC`, `__Secure-3PSIDCC`, `SIDCC`, `SID`, `HSID`, `SSID`, `APISID`, `SAPISID`, `__Secure-1PSID`, `__Secure-3PSID`）。
   - 使用临时文件 + `os.replace()` 原子替换，全程保持文件权限 **`0o600`**，绝不打印 value。
2. **定时保活心跳（已集成至 [app/scheduler.py](../../app/scheduler.py)）**
   - 默认每 **`30` 分钟** 自动执行一次 `run_keepalive_once()`（可通过 `keepalive_enabled` / `keepalive_interval_minutes` 配置）。
   - **按 `cookie_path` 去重**：Gemini 与 Google AI Mode 共用同一份 Cookie 文件时只发起 1 轮心跳，降低风控。
   - 调用流程：`POST accounts.google.com/RotateCookies`（带 `Origin: https://gemini.google.com`）→ 回写 `Set-Cookie` → 双重探活（`myaccount` + `gemini`）→ 连续 2 次均失效才标记 `invalid` 并发送 Telegram 告警。

---

## 四、使用建议与边界

- **上传新 Cookie 后即可生效**：在看板上传一次最新有效 `cookies.json` 后，每 30 分钟的保活心跳会自动在有效期内轮转并回写 `__Secure-1PSIDTS`/`SIDCC`，显著延长可用周期。
- **无法突破的边界**：若 Google 主动吊销会话、修改账号密码、触发安全风控或在浏览器中执行登出，`RotateCookies` 将停止下发新令牌，此时仍需用户手动重新导出上传一次 `cookies.json`。
