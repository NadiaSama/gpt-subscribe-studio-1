# 付款链接生成接口文档（`POST /api/checkout-link`）

无状态对外接口：传入 ChatGPT 账号 `session`、目标国家与套餐，生成对应的付款链接；如果过程中服务端自动刷新了会话，会一并返回最新的 `new_session`（JSON 对象），方便调用方同步更新本地凭证。

支持**两种调用模式**：
- **异步回调模式（推荐，适合 Cloudflare Worker 等短超时调用方）**：请求中传入 `callback_url`，服务端做完基础参数校验后**立即返回 `202 Accepted`**（含 `job_id` 与 `status: "pending"`），后台处理完成后自动将结果（成功或失败）`POST` 到 `callback_url`。
- **同步模式（适合本地脚本 / 调试）**：不传 `callback_url`，服务端等提链完成后直接返回 `200 OK` 和付款链接。

---

## 1. 接口基本信息

| 项目 | 说明 |
| --- | --- |
| 请求方法与路径 | `POST /api/checkout-link` |
| 默认本地地址 | `http://127.0.0.1:18120/api/checkout-link` |
| 请求头 | `Content-Type: application/json` |
| 响应头 | `Content-Type: application/json`，并附带 `Cache-Control: no-store`（禁止缓存敏感会话） |
| 持久化说明 | 本接口无状态，**不创建业务订单，也不落盘保存 session** |
| 耗时参考 | 异步回调模式下首包响应 < 50 ms；后台实际提链常规 Plus/Go/Pro 约 8–20 秒、Team 约 12–30 秒，遇住宅代理抖动或重试可能延长至 30–90 秒 |

---

## 2. 请求格式

### 异步回调模式请求示例（推荐）

```json
{
  "session": {
    "accessToken": "eyJhbGciOi...",
    "sessionToken": "eyJhbGciOiJkaXIi...",
    "deviceId": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "cookies": {
      "__Secure-next-auth.session-token": "eyJhbGciOiJkaXIi..."
    },
    "fingerprint": {}
  },
  "country": "US",
  "plan": "plus",
  "callback_url": "https://your-worker.workers.dev/webhook/checkout-link",
  "callback_headers": {
    "Authorization": "Bearer your-webhook-secret"
  },
  "callback_metadata": {
    "order_id": "ord_123456"
  }
}
```

### 同步模式最小请求示例

```json
{
  "session": {
    "accessToken": "eyJhbGciOi...",
    "sessionToken": "eyJhbGciOiJkaXIi..."
  },
  "country": "US",
  "plan": "plus"
}
```

### 请求字段说明

| 字段 | 类型 | 必填 | 默认值 | 字段作用 | 什么情况下使用 |
| --- | --- | --- | --- | --- | --- |
| `session` | `object` \| `string` | 是 | — | ChatGPT 账号会话凭证 | **每次必传**。推荐直接传完整 session JSON 对象（含 `accessToken`、`sessionToken`、`cookies`、`fingerprint`）；也兼容传 JSON 字符串、裸 `accessToken`（3 段 JWT）或裸 `sessionToken`（5 段 JWE）。只传 `sessionToken` 时，服务端会自动先换取 `accessToken`。 |
| `country`（别名 `billing_country`） | `string` | 是 | — | 账单国家 / 地区代码（2 位 ISO 字母，不区分大小写，服务端自动转大写） | **每次必传**。决定结账币种、地区默认税费地址与出口代理地区（例如 `US`、`JP`、`NG`）。也兼容传 `billing_country`。 |
| `plan` | `string` | 是 | — | 目标订阅套餐档位 | **每次必传**。可选值：`plus`、`go`、`pro_lite`、`pro`、`pro_max`、`team`。 |
| `callback_url` | `string` \| `null` | 否 | `null` | 异步回调接收地址（必须是 `http://` 或 `https://` 完整 URL） | **在 Cloudflare Worker 或任何不希望长连接干等的服务里调用时传入**。传入后本接口立即返回 `202 Accepted`，后台处理完毕后自动 `POST` 结果到该地址；不传则走同步阻塞返回。 |
| `callback_headers` | `object` \| `null` | 否 | `null` | 服务端回调 `callback_url` 时附带的自定义 HTTP 请求头（键值均为字符串） | 配合 `callback_url` 使用，用于给回调接口做鉴权（如 `{"Authorization": "Bearer xxx"}` 或 `{"X-API-Key": "xxx"}`）。无需鉴权时省略；`Content-Type` 固定为 `application/json`，无需传。 |
| `callback_metadata` | `object` \| `null` | 否 | `null` | 调用方自定义透传上下文（任意 JSON 对象） | 配合 `callback_url` 使用，服务端会在回调请求体的 `metadata` 字段里原样带回（例如本地 `order_id`、`account_id`），方便回调端直接关联业务记录。 |
| `promo` | `boolean` | 否 | `false` | 是否启用促销计费模式 | 仅当账号具备官方促销资格且服务端已开启促销模式（`GSS_ENABLE_PROMO=1`）时设为 `true`；普通正价订阅保持默认 `false`。 |
| `promo_code` | `string` | 否 | `""` | 优惠码 | 有明确折扣码/优惠码需要带入结账时传入；无优惠码时省略。 |
| `promo_campaign_id` | `string` | 否 | `""` | 官方促销活动 ID（如 `plus-1-month-free`、`plus-3-months-50-pct-off`） | 配合 `promo=true` 或指定特定活动页提链时传入；普通订阅省略。 |
| `workspace_name` | `string` | 否 | `""` | Team 工作区名称 | 仅在 `plan="team"` 时使用，指定新建 Team 的工作区名称；不传默认 `Team Workspace`。非 Team 套餐忽略。 |
| `seat_quantity` | `integer` \| `null` | 否 | `team` 为 `1`，其余为 `5` | 席位数量 | 仅在 `plan="team"` 时有意义。当前策略限制 Team 仅允许单席位（`1`），传其他值会返回 `400`；非 Team 套餐无需传。 |
| `price_interval` | `string` | 否 | `"month"` | 计费周期：`month`（月付）或 `year`（年付） | 需要开年付套餐（尤其是 Team 年付）时传 `"year"`；默认月付可省略。 |
| `proxy` | `string` \| `null` | 否 | `null` | 覆盖本次提链使用的出口代理 URL | 仅在需要为本次请求单独指定代理（如 `http://user:pass@ip:port`）时传入；不传则自动使用服务端配置并对齐到 `country` 对应的出口地区。 |

### 支持的 `country` 国家代码列表（共 25 个）

`US`（美国/USD）、`PH`（菲律宾/PHP）、`CL`（智利/CLP）、`EG`（埃及/EGP）、`JP`（日本/JPY）、`GB`（英国/GBP）、`TR`（土耳其/TRY）、`BR`（巴西/BRL）、`MX`（墨西哥/MXN）、`IN`（印度/INR）、`ID`（印尼/IDR）、`VN`（越南/VND）、`TH`（泰国/THB）、`MY`（马来西亚/MYR）、`SG`（新加坡/SGD）、`KR`（韩国/KRW）、`AU`（澳大利亚/AUD）、`CA`（加拿大/CAD）、`DE`（德国/EUR）、`NL`（荷兰/EUR）、`PL`（波兰/PLN）、`AR`（阿根廷/ARS）、`SA`（沙特/SAR）、`AE`（阿联酋/AED）、`ZA`（南非/ZAR）。

---

## 3. 异步回调模式：首次响应与回调推送格式

### 3.1 首次调用响应（HTTP `202 Accepted`）

传入 `callback_url` 且基础参数校验通过后，服务端**立即返回**（不等待上游提链）：

```json
{
  "job_id": "550e8400-e29b-41d4-a716-446655440000",
  "status": "pending",
  "callback_url": "https://your-worker.workers.dev/webhook/checkout-link",
  "plan": "plus",
  "country": "US"
}
```

| 字段 | 类型 | 字段作用 | 什么情况下使用 |
| --- | --- | --- | --- |
| `job_id` | `string` | 本次异步任务的唯一 UUID | 用于日志追踪、幂等去重，或与回调请求头 `X-GSS-Job-Id` / 请求体 `job_id` 做关联。 |
| `status` | `string` | 固定为 `"pending"`，表示任务已受理并在后台执行 | 确认任务已被接收，客户端可直接结束本次 HTTP 等待。 |
| `callback_url` | `string` | 实际生效的回调目标地址 | 核对回调地址无误。 |
| `plan` | `string` | 标准化后的套餐名 | 核对入参。 |
| `country` | `string` | 标准化后的大写国家代码 | 核对入参。 |

### 3.2 服务端回调推送（`POST {callback_url}`）

后台提链完成后（无论成功还是失败），服务端会向 `callback_url` 发送一次 `POST` 请求：
- **请求头**：
  - `Content-Type: application/json`
  - `X-GSS-Job-Id: <job_id>`
  - 以及调用方在 `callback_headers` 中传入的全部自定义请求头
- **投递与重试策略**：单次回调超时 `30s`；接收方返回任意 `2xx` 即视为投递成功；遇网络错误、`429` 或 `5xx` 自动重试最多 `3` 次（退避间隔 `1s`、`3s`）；返回其他 `4xx` 视为调用方拒绝，不再重试。

#### 回调体示例 A：提链成功（含刷新后的 `new_session`）

```json
{
  "job_id": "550e8400-e29b-41d4-a716-446655440000",
  "status": "succeeded",
  "result": {
    "checkout_url": "https://chatgpt.com/checkout/openai_llc/oaics_live_xxxxxxxx",
    "checkout_session_id": "oaics_live_xxxxxxxx",
    "checkout_kind": "custom",
    "plan": "plus",
    "country": "US",
    "amount": "20.00",
    "currency": "USD",
    "session_refreshed": true,
    "new_session": {
      "accessToken": "eyJhbGciOi...",
      "sessionToken": "eyJhbGciOiJkaXIi...",
      "deviceId": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
      "sessionId": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
      "cookies": {
        "__Secure-next-auth.session-token": "eyJhbGciOiJkaXIi...",
        "oai-did": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
      },
      "fingerprint": {
        "ua": "Mozilla/5.0 ...",
        "locale": "en-US",
        "timezone": "America/New_York"
      }
    }
  },
  "error": null,
  "metadata": {
    "order_id": "ord_123456"
  }
}
```

#### 回调体示例 B：提链失败

```json
{
  "job_id": "550e8400-e29b-41d4-a716-446655440000",
  "status": "failed",
  "result": null,
  "error": {
    "status_code": 401,
    "code": "session_expired",
    "message": "上游返回 401，session 已失效"
  },
  "metadata": {
    "order_id": "ord_123456"
  }
}
```

#### 回调顶层字段说明

| 字段 | 类型 | 字段作用 | 什么情况下使用 |
| --- | --- | --- | --- |
| `job_id` | `string` | 任务唯一 ID，与 `202` 响应和 `X-GSS-Job-Id` 头一致 | 用于匹配任务与做幂等去重（防止重试导致重复处理）。 |
| `status` | `string` | `"succeeded"` 或 `"failed"` | **先判断此字段**：`"succeeded"` 时读 `result`，`"failed"` 时读 `error`。 |
| `result` | `object` \| `null` | 提链结果对象（结构与同步模式 `200` 响应完全一致）；失败时为 `null` | `status === "succeeded"` 时读取其中的 `checkout_url`，并检查 `session_refreshed` / `new_session` 更新本地数据。 |
| `error` | `object` \| `null` | 失败详情（含 `status_code`、`code`、`message`）；成功时为 `null` | `status === "failed"` 时根据 `status_code` / `code` 决定标记账号失效、提示错误或换代理重试。 |
| `metadata` | `object` \| `null` | 请求时传入的 `callback_metadata` 原样回传 | 直接定位本地订单/账号记录，无需额外查 `job_id` 映射表。 |

---

## 4. 提链结果对象（同步模式 `200` 响应 / 回调 `result` 字段）

同步模式直接返回本对象；异步回调模式放在 `result` 字段中。

```json
{
  "checkout_url": "https://chatgpt.com/checkout/openai_llc/oaics_live_xxxxxxxx",
  "checkout_session_id": "oaics_live_xxxxxxxx",
  "checkout_kind": "custom",
  "plan": "plus",
  "country": "US",
  "amount": "20.00",
  "currency": "USD",
  "session_refreshed": false,
  "new_session": null
}
```

| 字段 | 类型 | 字段作用 | 什么情况下使用 |
| --- | --- | --- | --- |
| `checkout_url` | `string` | 生成好的付款链接 | **核心返回字段**。直接展示给用户复制、在浏览器打开或交给下游支付流程使用。 |
| `checkout_session_id` | `string` \| `null` | 上游结账会话 ID（如 `oaics_...` 或 `cs_live_...`） | 用于日志追踪、对账或排查某次结账问题；仅拿链接付款时可忽略。 |
| `checkout_kind` | `string` | 结账类型，通常为 `"custom"`（ChatGPT 站内自定义结账）或 `"hosted"`（Stripe 托管页） | 需要区分结账页形态做不同前端/协议处理时判断；直接打开链接时可忽略。 |
| `plan` | `string` | 实际生效的标准化套餐名 | 核对返回结果与请求套餐是否一致。 |
| `country` | `string` | 实际生效的大写 2 位国家代码 | 核对返回结果与请求地区是否一致。 |
| `amount` | `string` \| `null` | 结账金额（十进制字符串，避免浮点精度误差，如 `"20.00"`）；上游未返回报价时为 `null` | 需要在发给用户前展示价格或做金额校验时使用。 |
| `currency` | `string` \| `null` | 结账币种（3 位 ISO 货币代码，如 `"USD"`、`"JPY"`） | 与 `amount` 搭配展示或核对地区币种。 |
| `session_refreshed` | `boolean` | 本次提链过程中是否实际请求 `/api/auth/session` 并成功刷新了会话 | **每次必须检查**。为 `true` 表示旧 session 已被刷新（可能发生 token/cookie 轮换），应当用 `new_session` 更新本地数据；为 `false` 表示未刷新，本地原 session 无需改动。 |
| `new_session` | `object` \| `null` | 刷新后的完整 session JSON 对象；当 `session_refreshed=false` 时固定为 `null` | 当 `session_refreshed === true && new_session !== null` 时，**直接用该对象覆盖更新本地保存的 session**。其格式与请求体 `session` 完全兼容，下次可直接原样传回。 |

#### `new_session` 对象内部字段说明

| 子字段 | 说明 |
| --- | --- |
| `accessToken` | 刷新后的最新 JWT 访问令牌 |
| `sessionToken` | 最新的 `__Secure-next-auth.session-token` 值（若上游轮换了 cookie，这里已是新值） |
| `deviceId` | 本次会话绑定的设备 ID（`oai-did`） |
| `sessionId` | 本次会话的 `oai-session-id` |
| `cookies` | 合并同步后的完整 cookie 键值字典 |
| `fingerprint` | 本次请求使用的浏览器指纹快照（UA、locale、timezone 等），下次复用可保持指纹一致 |

---

## 5. 错误响应格式与常见状态码

基础参数校验不通过（同步与异步模式均在首包立即返回），或同步模式下上游失败时，返回标准 JSON 错误体：

```json
{
  "detail": {
    "code": "invalid_session",
    "message": "JSON 中没有 accessToken",
    "detail": null
  }
}
```

| HTTP 状态码 | 典型 `code` | 触发场景 | 建议处理方式 |
| --- | --- | --- | --- |
| `400` | `compliance_blocked` / `team_single_seat_only` / `billing_country_mismatch` / `checkout_upstream_error` | 套餐名非法、国家不支持、`callback_url` 非法、未开启促销模式却传 `promo=true`、Team 传多席位、账单国家与出口代理不一致、账号已是付费订阅或上游拒绝建单 | 检查请求参数或代理地区；不要盲目原样重试。 |
| `401` | `invalid_session` / `session_expired` | `session` 格式错误、缺少 `accessToken`、`sessionToken` 失效或上游返回 401 且刷新失败 | 标记该账号 session 失效，提示重新登录/导出 session。 |
| `422` | FastAPI 参数校验错误 | 缺少必填字段或字段类型不对（如 `country` 长度不足 2 位） | 按接口文档修正请求 JSON 结构。 |
| `503` | `proxy_error`（同步模式下返回 `{"detail": "出口代理连接 chatgpt.com 失败..."}`） | 住宅代理断连、TLS 中断或超时 | 可更换代理线路 / SID 后重试。 |

---

## 6. 调用示例

### 异步回调模式（`curl`）

```bash
curl -X POST http://127.0.0.1:18120/api/checkout-link \
  -H "Content-Type: application/json" \
  -d '{
    "session": {"accessToken": "eyJ...", "sessionToken": "eyJ..."},
    "country": "US",
    "plan": "plus",
    "callback_url": "https://your-worker.workers.dev/webhook/checkout-link",
    "callback_headers": {"Authorization": "Bearer your-secret"},
    "callback_metadata": {"order_id": "ord_123456"}
  }'
```

### 使用仓库自带 `client.py` 调用

```bash
# 异步回调模式：立即返回 202 任务信息，并保存到 accepted.json
.venv/bin/python client.py checkout-link \
  --session-file session.json \
  --country US \
  --plan plus \
  --callback-url https://your-worker.workers.dev/webhook/checkout-link \
  --callback-header "Authorization=Bearer your-secret" \
  --callback-metadata '{"order_id":"ord_123456"}' \
  -o accepted.json

# 同步模式：等待结果并保存到 result.json，若刷新了 session 自动写回 session.json
.venv/bin/python client.py checkout-link \
  --session-file session.json \
  --country US \
  --plan plus \
  -o result.json \
  --save-session session.json
```
