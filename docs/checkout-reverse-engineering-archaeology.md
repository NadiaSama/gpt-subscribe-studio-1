# 第一步「提链」协议逆向还原：代码为什么写成这样？

> **结论先行**：提链流程里的每一步请求、每一组看似奇怪的 Header 和“绕路”逻辑，都**不是拍脑袋设计的**，而是团队结合**早期上游直卡协议参考**、**至少 5 份真实浏览器全量 HAR 抓包**，以及**线上实测踩坑**一步步对齐、修正出来的。

本文根据仓库 `docs/` 目录留存的一手核对报告，还原“抓到什么数据 → 得出什么结论 → 代码为什么这样写”的完整证据链。

---

## 一、原始证据档案（来自 `docs/` 目录）

开发团队采用的方法论是：**真实浏览器跑通一次完整结账 → 导出完整 HAR（几十到几百 MB）→ 脚本流式解析并提取脱敏子集（用 REA 工具固化 Evidence 哈希）→ 按 HAR Entry 序号逐请求、逐字段比对代码**。

仓库文档中明确记录的核心抓包与参考源如下：

| 档案 / 来源 | 浏览器与环境 | 规模（Entry 数 / 大小） | 关键业务场景 | 仓库对应文档 |
|---|---|---|---|---|
| **早期上游参考** | `GPT-Register-Tool` / `gpt-checkout-studio` / `zkky` | — | 初始直卡提链框架、`accounts/check` 活动资格规则 | [upstream-integration.md](./upstream-integration.md) |
| **2026-10-29 Plus HAR** (`23033005…`) | macOS / Chrome 156 | 614 条 / 81.7 MB | Plus 正价（JP/JPY，US/OR 免税地址），确立 `oaics_` 单结账主链 | [har-checkout-20261029.md](./har-checkout-20261029.md)、[plus-har-protocol.md](./plus-har-protocol.md) |
| **2026-11-03 Team HAR** (`04a0d37b…`) | Firefox 159.0 | 807 条 / 354.5 MB | Team 成功支付（USD 125 → 25），`cs_` Stripe Custom Checkout 分支 | [har-checkout-20261103.md](./har-checkout-20261103.md) |
| **Team 单席月付 HAR** (`cf8d9285…`) | 浏览器实抓 | 464 条 | Team 单席（EGP 5,244 → 1,048.80 → 920.00），`oaics_` + Sentinel PoW 证据 | [team-billing.md](./team-billing.md#L136-L151) |
| **2026-11-14 Plus 半价 HAR** (`72aa07e9…`) | Firefox 160.0 | 573 条 / 84.8 MB | Plus 50% 优惠（PH/PHP 550 → 491.07），确立当前 Plus 主链基准 | [har-checkout-20261114-half.md](./har-checkout-20261114-half.md) |
| **2026-11-25 / 11-29 Plus 对比 HAR** | Firefox 160 / Chrome 158 | 338 条 / 694 条 | 排查拒付码与可选遥测，推翻多项错误假设 | [PAYMENT_HAR_REVIEW.md](./PAYMENT_HAR_REVIEW.md) |
| **2026-12-01 实测排查记录** | 线上服务实测 | 8 单三州计税对比 | 定位并修复免税州与税费响应嵌套解析缺陷 | [PROTOCOL_SCOPE_REPAIR.md](./PROTOCOL_SCOPE_REPAIR.md#L115-L160) |

---

## 二、从抓包到代码的逆向推导链

```mermaid
flowchart LR
    A["真实浏览器手工结账\n导出全量 HAR 抓包"] --> B["流式解析全部 Entry\n提取核心支付脱敏子集"]
    B --> C["按 Entry 序号还原时序\n比对请求路径 / Header / Body"]
    C --> D["发现线上差异或报错\n做对照实验验证因果"]
    D --> E["固化进 ChatGPTClient\n与离线契约回归测试"]
```

下面按提链流程里的 **6 个核心疑问**，逐一还原他们当年是怎么看懂协议并写出对应代码的。

---

### 1. 为什么不能裸调 `POST /payments/checkout`，前面非要塞 `warmup` + Node 跑 `sentinel_sdk.js`？

- **抓包里看到了什么**：
  - 在 **10 月 29 日 Plus HAR** 中，建单请求（Entry #35 `POST /backend-api/payments/checkout`）正前方紧挨着 **Entry #33 / #34**：`POST /backend-api/sentinel/req` 和 `/ping`，`flow` 明确标为 `chatgpt_checkout`（见 [plus-har-protocol.md](./plus-har-protocol.md#L29-L30)）。
  - 在 **Team 单席 HAR**（`cf8d9285…`）中，建单和付款确认都携带了 Sentinel 凭据；抓包里 4 个可解析为 JSON 的 Sentinel 请求都带非空小写字段 `p`，且 4 份服务端响应都明确要求 **工作量证明（PoW）**（见 [team-billing.md](./team-billing.md#L110-L113)）。
- **推导出什么结论**：
  - OpenAI 建单接口同时校验两个东西：页面下发的部署证明 `webDeploymentAttestation`，以及 Sentinel 签发的 `openai-sentinel-token`（含 PoW 答案 `p`）和 `openai-sentinel-so-token`（设备传感器指纹 `so`）。
  - 纯 Python 无法还原混淆后的 `sentinel_sdk.js` 里采集浏览器传感器生成 `so` 的逻辑（见 [sentinel_bridge.js](../packages/core/src/gss_core/sentinel_assets/sentinel_bridge.js#L3-L9)）。
- **代码因此怎么写**：
  - 先发 `warmup`（`GET https://chatgpt.com/`）从真实首页 HTML 里正则提取 `prod-...` 版本号、`buildNumber` 和 `webDeploymentAttestation`。
  - 再由 Python 拉起本地 Node VM 沙箱（[sentinel.py](../packages/core/src/gss_core/sentinel.py#L75-L191)），铺好浏览器环境 shim 并直接执行官方混淆的 `sentinel_sdk.js`，通过**同一代理出口**打 `POST /backend-api/sentinel/req`，在本地用 FNV-1a 算完 PoW 后拼出两个风控头带给建单接口。

---

### 2. 为什么请求头里硬加了一堆奇怪的 `Codex Browser` 标识？

代码里 `TEAM_SESSION_HEADERS` / `_CODEX_WEB_HEADERS` 固定发送了这几个头（[chatgpt.py](../packages/core/src/gss_core/chatgpt.py#L147-L154)）：
- `originator: Codex Browser`
- `x-openai-web-frontend: codex_webview`
- `x-openai-codex-window-type: browser`
- `x-openai-checkout-source: chatgpt_web_merged`

- **抓包里看到了什么**：
  - 在 **11 月 3 日 HAR** 与 **11 月 14 日半价 HAR** 的逐字段对照中，这组 Header 稳定出现在 `payments/checkout` 与 `checkout/confirm` 请求里（见 [har-checkout-20261103.md](./har-checkout-20261103.md#L91-L97)），甚至 CES 埋点里的 `app identifier` 也是 `codex-browser`。
- **推导出什么结论（关键实测）**：
  - 不仅是为了让前端标识与真实抓包对齐，更关键的是实测对照发现：**同一个账号，只有带上这组 Codex Browser 头去建单和读单时，上游才会下发 `business_minimum_seats=1`**（允许买单席 Team），不带这组头就拿不到 1 席资格。
- **代码因此怎么写**：
  - 所有 `/backend-api/payments/` 路由统一注入 `_CODEX_WEB_HEADERS`，Team 建单/读单/更新/计税额外叠加 `TEAM_SESSION_HEADERS`。

---

### 3. 为什么 `POST /payments/checkout` 拿到链接后，还要立刻补一次 `GET` 和一次 `POST /taxes`？

- **抓包里看到了什么**：
  - **10 月 29 日 Plus HAR**：
    - Entry #35 `POST /backend-api/payments/checkout` 建单（JP/JPY）。
    - Entry #40 `GET /backend-api/payments/checkout/{processor}/{id}` 读出初始总额 **1,499 JPY**。
    - Entry #267 `POST /backend-api/payments/checkout/taxes` 传入 **US/OR（俄勒冈免税州）** 账单地址后，币种保持 JPY，最终总额降为 **1,363 JPY**（见 [har-checkout-20261029.md](./har-checkout-20261029.md#L16-L19)）。
  - **11 月 14 日 Plus 半价 HAR**：
    - Entry #21 / #27 建单并读出初始应付 **550.00 PHP**。
    - Entry #234 `POST /backend-api/payments/checkout/taxes` 传入 US/OR 地址后，应付降为 **491.07 PHP**（正好去掉税费，等于小计 982.14 的 50%）（见 [har-checkout-20261114-half.md](./har-checkout-20261114-half.md#L17-L20)）。
- **线上踩坑与三州实测（2026-12-01）**：
  - 早期版本虽然调了 `/taxes`，但订单金额还是经常变成 21.78 USD 或 23.00 USD，并在付款前跳出多余的“金额变化”提示。
  - 团队在 [PROTOCOL_SCOPE_REPAIR.md](./PROTOCOL_SCOPE_REPAIR.md#L117-L134) 里记录了三层根因：
    1. 本地 US 随机地址表里只有 NY/CA/IL，根本抽不到免税州（OR/DE/MT/NH/AK）。
    2. 建单算税调了一次 `address_for()`，构造回执又调了一次 `address_for()`，同一单出现两个地址。
    3. **决定性 Bug**：`/taxes` 响应把算完税的新金额藏在嵌套字段 `checkout_session.checkout_state.total.total.minorUnitsAmount` 里，老代码只读顶层，读不到就返回 `None`，直接把免税报价丢掉了。
  - 团队拿**同一个 checkout** 连续打了三个州做对照实验，结果一清二楚：
    - 传 `OR`（Portland 97206）→ 税额 `0.00`，总额 **`20.00`**
    - 传 `IL`（Chicago 60601）→ 税额 `3.00`，总额 **`23.00`**
    - 传 `NY`（New York 10001）→ 税额 `1.78`，总额 **`21.78`**
- **代码因此怎么写**：
  - 在 [adapter.py](../services/checkout/src/gss_checkout/adapter.py#L229-L231) 中一单只生成一次 `billing` 地址并全程复用；建完单立刻在提链阶段完成 `GET checkout` + `POST /taxes` 并从嵌套 `checkout_session` 读出真实含税金额，确保前端展示的报价和第二步实扣金额完全一致。

---

### 4. 为什么 Team 提链要“先按 2~5 席建单 → 读一次 `supports_business_seat_offer=true` → 再 `POST /update` 降到 1 席”？

- **抓包里看到了什么**：
  - **Team 单席月付 HAR**（`cf8d9285…`，464 条，见 [team-billing.md](./team-billing.md#L138-L148)）：
    - Entry #183：`custom` 结账初始创建时是 **5 席**（应付 5,244.00 EGP）。
    - Entry #211：**同一个结账会话**通过更新接口被改成 **1 席**，响应返回 `business_minimum_seats=1`（范围 1–200），小计 1,150.00、减免 230.00、税费 128.80、应付 1,048.80 EGP。
    - Entry #420：同一单席报价税费更新后变为 920.00 EGP。
  - **11 月 3 日 Team HAR**：Entry #48 建单初始应付 125.00 USD（5 席）→ Entry #167 / #171 更新席位后变为 25.00 USD（1 席）。
- **推导出什么结论**：
  - ChatGPT 的 `POST /payments/checkout` 创建接口存在全局最低席位校验（直接传 1 席会被平台直接拒绝），必须先按临时席位（2~5 席）建出 `oaics_` 会话。
  - 实测还发现：如果目标是 1 席，必须先发一次 `GET /backend-api/payments/checkout/{processor}/{id}?supports_business_seat_offer=true`，服务端才会为该会话开放单席 offer，否则紧接着的 `/update` 会被拒（见 [chatgpt.py](../packages/core/src/gss_core/chatgpt.py#L1261-L1276)）。
  - 此外，如果该账号本身最低就是 2 席或 5 席，上游 `/update` 有时会静默把席位维持在 `business_minimum_seats`，不能盲信 HTTP 200。
- **代码因此怎么写**：
  - Team 建单采用“**临时席位建单 (`provisional_seats`) → 1 席先 GET 触发 offer → `POST /payments/checkout/update` 改回目标席位/周期/优惠码 → 校验返回席位是否真等于目标值 → `POST /taxes` 锁定最终报价**”的四连步骤。只要优惠码被拒或席位降不下来，直接抛错中止，绝不降级成正价或高席位订单。

---

### 5. 为什么抓包里既有 `cs_` 又有 `oaics_`，最后却定死了 `oaics_` 主链？

- **抓包里看到了什么**：
  - **11 月 3 日 Team HAR** 走的是 `cs_`（Stripe Custom Checkout）：初始化 `payment_pages` → `POST /v1/payment_pages/{id}/confirm` → `POST /backend-api/payments/checkout/approve`（见 [har-checkout-20261103.md](./har-checkout-20261103.md#L38-L52)）。
  - **10 月 29 日 Plus HAR**、**11 月 14 日半价 HAR** 和 **Team 单席 HAR** 全部走 `oaics_`（OpenAI 内部结账）：`POST /payments/checkout` → `POST /taxes` → `POST /v1/confirmation_tokens` → `POST /payments/checkout/confirm`（四字段 JSON）→ `POST /v1/payment_intents/{id}/confirm`（见 [har-checkout-20261029.md](./har-checkout-20261029.md#L16-L27)）。
- **推导出什么结论**：
  - `cs_` 和 `oaics_` 是两套完全不能混用的支付契约（请求路径、金额字段、确认方式全不同）。同时在 10 月 29 日 614 条全量清点中，确认了新版页面**完全没有**旧版的 `/v1/payment_methods` 或 `/v1/setup_intents` 独立绑卡前置步骤。
- **代码因此怎么写**：
  - 放弃旧的“先 SetupIntent 绑卡再重提链”方案，提链统一要求 `checkout_ui_mode: "custom"`，优先提取 `oaics_` 内部会话 ID；对 Team 更是硬校验必须返回 `oaics_`，避免误入未验证的 `cs_` 分支。

---

### 6. 为什么建单前要“冻结浏览器身份 + 绑定同一代理 SID + 校验 TLS 预设”？

- **抓包与踩坑证据**：
  - [plus-har-protocol.md](./plus-har-protocol.md#L66-L78)：早期 HAR 是在 macOS 上抓的，代码在 Linux 服务器跑时随机报 macOS UA，导致 UA 与底层环境、TLS 指纹互相打架。
  - [session-browser-identity.md](./session-browser-identity.md#L1-L33)：如果建单、Sentinel、Stripe 预检、后续付款各自拼一套 UA / 语言 / 代理 SID，上游很容易直接判“异常流量”。
  - [PAYMENT_HAR_REVIEW.md](./PAYMENT_HAR_REVIEW.md#L28-L55)：团队还通过对比 11 月 25 日（无 `m.stripe.com/6`、有 `hcaptcha_token`）和 11 月 29 日（有 `m.stripe.com/6`、无 `hcaptcha_token`）两份 HAR，**主动撤回了多个拍脑袋的归因**（比如“必须发 `m/6` 才能到银行”），把可证伪的事实和未经证实的猜测严格分开。
- **代码因此怎么写**：
  - 在 `UpstreamCheckoutAdapter` 进入建单前就把 Session 里的 UA、Client Hints、语言、时区、屏幕和 `curl_cffi` 的 TLS `impersonate` 版本冻结成一份不可变快照（`browser_identity`），并通过 `export_session()` 在“代理预检 → 刷新 Session → 首页预热 → Node Sentinel → 建单 → 付款”整条链路中传递同一份身份与同一个代理 SID。

---

## 三、一句话总结

这套“提链”代码之所以看起来步骤繁琐（预检、刷新、预热、Node 算 Sentinel、建单、拉公钥、Team 降席、算税），**每一步都对应着一次真实抓包里的具体 Entry 或一次线上实测踩过的坑**——本质上是用纯 HTTP + 轻量 Node 沙箱，把真实浏览器点下“升级订阅”后发生的关键网络对话，按抓包验证过的最小闭环精准复现了出来。
