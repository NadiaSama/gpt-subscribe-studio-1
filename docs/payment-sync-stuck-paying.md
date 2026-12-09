# 支付成功但订单卡在「支付中」同步异常排查记录

> **结论先行**：Stripe 扣款与 ChatGPT 订阅开通实际已经完成，但本工具的订单状态同步链路存在三处缺陷——**单次查询无轮询、非 Plus 套餐硬编码判定、订阅查询异常静默吞掉**——导致订单卡死在 `paying`（「支付中」）而不再更新最终结果。

- **关联案例**：本地 `18120` 端口（`gss_api`），订单 `0bee48d4`（完整 UUID 前 8 位）
- **排查日期**：2026-12-07（核对代码基线：`de54e69`）

---

## 一、问题现象

- 卡片已实际扣款，且目标 ChatGPT 账号侧已确认订阅生效。
- 本工具界面上订单状态始终停留在「支付中」（`OrderStatus.PAYING`），未流转到「已开通」/「订阅已生效」，历史记录表中也长期维持旧状态。

---

## 二、三大直接根因

### 1. 后端只查一次不轮询，前端也不会自动同步（最常见）

- Stripe 扣款完成后，[plus_har_protocol.py](../packages/core/src/gss_core/plus_har_protocol.py#L1320-L1391) 中的 `_settle()` 只立即查询一次 `checkout` 和订阅状态，没有任何等待或重试。Stripe 扣款到 ChatGPT 回调把订阅置为生效通常存在数秒延迟，只要这一瞬间上游尚未落库，`_settle()` 就会返回 `state="pending"`（文案：`付款已确认，等待 Plus 订阅生效` 或 `付款已确认，等待结账状态更新`）。
- [protocol_cards.py](../services/api/src/gss_api/routers/protocol_cards.py#L206-L220) 收到 `stage="payment"` 且 `state="pending"`（且 `app_confirmation_started` 为真）时，会将非 Team 订单标记为 `OrderStatus.PAYING`；前端 [OrderSummary.tsx](../apps/web/src/components/OrderSummary.tsx#L11) 将其渲染为「支付中」。
- 之后**后端没有定时对账任务**，前端 [PlusProtocolPayPanel.tsx](../apps/web/src/components/PlusProtocolPayPanel.tsx#L169-L176) 也没有自动轮询，必须手动点击「查询协议状态」才会再次触发 `getBindAndPayProtocol(orderId)`。
- 历史记录表 [HistoryTable.tsx](../apps/web/src/components/HistoryTable.tsx#L88) 只读取浏览器 `localStorage` 中保存的旧快照，不会向后端重新拉取最新状态。

### 2. 非 Plus 套餐存在硬编码判定 Bug（Go / Pro Lite / Pro / Pro Max 必现）

- [orders.py](../services/api/src/gss_api/routers/orders.py#L788-L791) 将 `Plan.PLUS`、`Plan.GO`、`Plan.PRO_LITE`、`Plan.PRO`、`Plan.PRO_MAX` 全部路由到了 `PlusHarProtocol`。
- 但 [plus_har_protocol.py](../packages/core/src/gss_core/plus_har_protocol.py#L1276-L1287) 中的 `_subscription_active()` 硬编码只识别 Plus 套餐：

```python
return (plan in {"plus", "chatgptplusplan"} and active
        and payload.get("is_delinquent") is not True
        and entitlement.get("is_delinquent") is not True)
```

- 因此只要下单的是 Go / Pro Lite / Pro / Pro Max，即便账号已经开通成功，`_subscription_active()` 也永远返回 `False`。无论手动点击多少次「查询协议状态」，订单都会一直停在 `pending`（「支付中」）。

### 3. 订阅查询异常被静默吞掉

- 同样在 [plus_har_protocol.py](../packages/core/src/gss_core/plus_har_protocol.py#L1277-L1280)，调用 `self.client.subscription_payload()`（请求 `/backend-api/subscriptions`）时，如果遇到住宅代理断连、请求超时或 session 失效，所有异常都会被 `except Exception: return False` 直接吞掉。
- 上层 `_settle()` 无法区分「订阅确实尚未生效」和「查询订阅接口本身失败」，最终一律返回 `state="pending"`，使订单无声无息地停在「支付中」。

---

## 三、附带排查观察

- **短订单号不可直接查后端**：[HistoryTable.tsx](../apps/web/src/components/HistoryTable.tsx#L88) 展示的 `0bee48d4` 只是完整 UUID 截断后的前 8 位（`item.id.slice(0, 8)`）。后端仅按完整 UUID 索引订单且未暴露订单列表接口，直接请求 `/api/orders/0bee48d4` 会返回 `404`。
- **内存存储**：`gss_api` 当前使用 `InMemoryStore`（[store.py](../services/api/src/gss_api/store.py#L46-L94)）存放订单状态，进程重启后内存订单即清空，仅浏览器 `localStorage` 保留历史快照。

---

## 四、后续修复方向

1. **放开非 Plus 套餐的订阅生效判定**：在 `_subscription_active()` 中按订单实际 `self.plan` 映射对应的上游 `plan_type` / `subscription_plan`，不再硬编码仅认 `{"plus", "chatgptplusplan"}`。
2. **补齐状态同步轮询**：在 `_settle()` 扣款已确认但订阅未即时生效时增加有限次退避重试，或在前端 `PlusProtocolPayPanel` 收到 `pending` / `paying` 时自动轮询 `getBindAndPayProtocol` 直至进入终态或超时。
3. **透出订阅查询异常**：区分「上游明确返回未生效」与「代理/网络/session 查询报错」，避免把查询异常静默折叠成 `pending` 卡死在「支付中」。
