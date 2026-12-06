import { Alert, Button, Group, Paper, Select, Stack, Stepper, Text } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { useRef, useState } from "react";

import {
  createOrder,
  checkPromoEligibility,
  type Order,
  type Plan,
  type PromoEligibility,
  type ProtocolPayResult,
} from "../api/client";
import { SUCCESS_STATUSES, isSettled, readTeamOrderReference } from "../api/history";
import { CheckoutLinkCard } from "../components/CheckoutLinkCard";
import { OrderSummary } from "../components/OrderSummary";
import { PlanPicker } from "../components/PlanPicker";
import { ProtocolPayPanel } from "../components/ProtocolPayPanel";
import { ResultPanel } from "../components/ResultPanel";
import { SessionField } from "../components/SessionField";
import { TeamOrderNew } from "./TeamOrderNew";

interface Props {
  onRecord: (order: Order) => void;
}

export function OrderNew({ onRecord }: Props) {
  const [plan, setPlan] = useState<Plan>(() => readTeamOrderReference() ? "team" : "plus");
  return plan === "team"
    ? <TeamOrderNew onRecord={onRecord} onPlan={setPlan} />
    : <PersonalOrderNew plan={plan} onRecord={onRecord} onPlan={setPlan} />;
}

type PersonalPlan = Exclude<Plan, "team">;

function PersonalOrderNew({ plan, onRecord, onPlan }: Props & { plan: PersonalPlan; onPlan: (plan: Plan) => void }) {
  const [country, setCountry] = useState("");
  const [session, setSession] = useState("");
  const [sessionLoginId, setSessionLoginId] = useState("");
  const [order, setOrder] = useState<Order | null>(null);
  const currentOrderId = useRef<string | null>(null);
  currentOrderId.current = order?.id || null;
  const [result, setResult] = useState<Order | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [promo, setPromo] = useState<PromoEligibility | null>(null);
  const [promoCampaignId, setPromoCampaignId] = useState("");
  const [promoBusy, setPromoBusy] = useState(false);
  const [promoError, setPromoError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [protocolBusy, setProtocolBusy] = useState(false);
  const [protocolResult, setProtocolResult] = useState<ProtocolPayResult | null>(null);
  const protocolResumeAllowed = protocolResult?.state === "pending" && protocolResult.resume_allowed === true
    && (protocolResult.stage === "setup" || protocolResult.stage === "payment");
  const step = result ? 2 : order ? 1 : 0;

  function finish(next: Order) {
    setResult(next);
    onRecord(next);
  }

  function reset() {
    if (busy || protocolBusy) return;
    setOrder(null);
    setResult(null);
    setSession("");
    setSessionLoginId("");
    setError(null);
    setPromo(null);
    setPromoCampaignId("");
    setPromoError(null);
    setProtocolBusy(false);
    setProtocolResult(null);
    const url = new URL(window.location.href);
    url.searchParams.delete("setup_order");
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy || protocolBusy || order) return;
    setError(null);
    setBusy(true);
    try {
      if (!session.trim()) {
        setError("请粘贴 ChatGPT session。");
        return;
      }
      if (!country) {
        setError("请先选择创建结账的地区。");
        return;
      }
      const created = await createOrder({
        plan,
        billing_country: country,
        session,
        session_login_id: sessionLoginId || undefined,
        promo_campaign_id: plan === "plus" ? promoCampaignId : "",
      });
      if (created.plan !== plan) throw new Error("返回的订单套餐与所选套餐不符。");
      setOrder(created);
      onRecord(created);
      setSession("");
      setSessionLoginId("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建结账失败");
    } finally {
      setBusy(false);
    }
  }

  const errorAlert = error && step < 2 ? (
    <Alert mt="md" color="red" variant="light" icon={<IconAlertCircle size={18} />} role="alert">
      {error}
    </Alert>
  ) : null;

  const protocolExit = (order?.billing?.country || order?.billing_country || country || "").toUpperCase() || undefined;

  return (
    <form onSubmit={submit}>
      <div className={`order-layout${step === 1 && order ? " order-layout--split" : ""}`}>
        <Paper className="order-main" withBorder p="lg" radius="md">
          <Stepper active={step} size="sm" mb="lg" allowNextStepsSelect={false}>
            <Stepper.Step label="配置订单" description="session、套餐、地区" />
            <Stepper.Step label="提链 / 付款" description="复制链接或直接填卡" />
            <Stepper.Step label="结果" description="开通状态" />
          </Stepper>

          {step === 0 && (
            <Stack gap="lg">
              <PlanPicker
                plan={plan}
                onPlan={(nextPlan) => {
                  onPlan(nextPlan);
                  if (nextPlan !== "plus") {
                    setPromo(null);
                    setPromoCampaignId("");
                    setPromoError(null);
                  }
                }}
                country={country}
                onCountry={setCountry}
                disabled={busy}
              />
              <SessionField value={session} country={country} disabled={busy}
                onChange={(value) => {
                  setSession(value);
                  setSessionLoginId("");
                  setPromo(null);
                  setPromoCampaignId("");
                  setPromoError(null);
                }}
                onLoginSession={(value, id, region) => {
                  setSession(value);
                  setSessionLoginId(id);
                  setCountry(region);
                  setPromo(null);
                  setPromoCampaignId("");
                  setPromoError(null);
                }} />
              {plan === "plus" && <Paper withBorder p="md" radius="md">
                <Stack gap="sm">
                  <Group justify="space-between" align="center">
                    <Text fw={600}>Plus 优惠资格</Text>
                    <Button
                      type="button"
                      variant="light"
                      size="xs"
                      loading={promoBusy}
                      disabled={busy || !session.trim()}
                      onClick={async () => {
                        setPromoBusy(true);
                        setPromoError(null);
                        try {
                          const result = await checkPromoEligibility(session.trim());
                          setPromo(result);
                          setPromoCampaignId("");
                        } catch (err) {
                          setPromo(null);
                          setPromoCampaignId("");
                          setPromoError(err instanceof Error ? err.message : "优惠资格查询失败");
                        } finally {
                          setPromoBusy(false);
                        }
                      }}
                    >
                      检测资格
                    </Button>
                  </Group>
                  {promoError && <Alert color="red">{promoError}</Alert>}
                  {promo && promo.campaigns.length > 0 && (
                    <Select
                      label="选择优惠"
                      description="按账号资格返回；默认不使用，选中后创建结账时提交对应 campaign id。"
                      value={promoCampaignId || ""}
                      onChange={(value) => setPromoCampaignId(value ?? "")}
                      data={[
                        { value: "", label: "不使用优惠（正价结账）" },
                        ...promo.campaigns.map((item) => ({
                          value: item.campaign_id,
                          label: `${item.discount_percentage ?? 0}% off · ${item.duration_num_periods ?? "?"} ${item.duration_period ?? "month"} · ${item.title ?? item.campaign_id}`,
                        })),
                      ]}
                    />
                  )}
                  {promo?.applied_promo && (
                    <Alert color="blue" variant="light">
                      账号当前已用优惠：{promo.applied_promo.promo_campaign_id}
                      {promo.applied_promo.discount_percentage != null
                        ? ` · ${promo.applied_promo.discount_percentage}% · ${promo.applied_promo.duration_num_periods ?? "?"} 期`
                        : ""}
                    </Alert>
                  )}
                  {promo && promo.campaigns.length === 0 && (
                    <Text size="sm" c="dimmed">
                      当前账号没有可用优惠{typeof promo.default_offer_id === "string" && promo.default_offer_id ? `（默认套餐 ${promo.default_offer_id}）` : ""}，将按正价结账。
                    </Text>
                  )}
                  {!promo && !promoError && (
                    <Text size="xs" c="dimmed">检测会通过服务端配置的代理读取账号活动；不会创建结账。</Text>
                  )}
                </Stack>
              </Paper>}
              <Text size="xs" c="dimmed">
                创建结账后会同时提供「官方付款链接（可复制/手动打开）」和「协议填卡直付面板」，你可以自由选择直接填卡测试或手动打开链接付款。
              </Text>
            </Stack>
          )}

          {step === 1 && order && (
            <Stack gap="md">
              {order.checkout_url ? (
                <CheckoutLinkCard url={order.checkout_url} />
              ) : (
                <Alert color="yellow" icon={<IconAlertCircle size={18} />}>
                  结账已创建，但上游未返回可用的付款链接（订单号：{order.id}）。
                </Alert>
              )}
              <Text size="xs" c="dimmed">
                可直接复制上方链接在已登录同账号的浏览器手动付款，或在右侧面板填卡与账单地址测试协议自动付款。
              </Text>
            </Stack>
          )}

          {step === 2 && result && (
            <Stack gap="md">
              {result.checkout_url && <CheckoutLinkCard url={result.checkout_url} />}
              <ResultPanel order={result} protocolOnly onReset={reset} />
            </Stack>
          )}

          {errorAlert}
          {step === 0 && (
            <Group mt="md" justify="flex-end">
              <Button type="submit" size="md" loading={busy}>
                创建结账（提取链接）
              </Button>
            </Group>
          )}
        </Paper>

        {step === 1 && order && (
          <div className="order-payment">
            <Stack gap="md">
              <ProtocolPayPanel
                key={order.id}
                plan={plan}
                orderId={order.id}
                bindBeforePay
                submissionDisabled={isSettled(order.status) || order.status === "refunded"
                  || (order.status !== "awaiting_payment" && !protocolResumeAllowed)}
                sessionEmail={order.session_email}
                country={order.billing_country || country}
                amount={order.amount}
                currency={order.currency}
                quotationError={order.quote_error}
                exitLabel={protocolExit}
                checkoutUrl={order.checkout_url}
                disabled={busy}
                onBusyChange={setProtocolBusy}
                onDone={(out) => {
                  const latest = out.order;
                  if (!latest || latest.id !== currentOrderId.current) return;
                  setProtocolResult(out);
                  setOrder((current) => current?.id === latest.id ? latest : current);
                  onRecord(latest);
                  if (latest.subscription?.active || SUCCESS_STATUSES.includes(latest.status)) finish(latest);
                }}
              />
            </Stack>
          </div>
        )}

        <div className="order-side">
          <OrderSummary plan={plan} country={country} order={order} />
          {order && step < 2 && (
            <Stack gap="xs" mt="xs">
              <Text size="xs" c="dimmed">想换账号、套餐或地区？点击「重新开始」。</Text>
              <Button type="button" variant="subtle" disabled={busy || protocolBusy} onClick={reset}>重新开始</Button>
            </Stack>
          )}
        </div>
      </div>
    </form>
  );
}
