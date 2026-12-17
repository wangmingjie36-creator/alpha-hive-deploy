// 接货页：接货型卖 put 纸面账本（XOM / WMT / NVDA；先卖 put、被行权接货后卖 covered call）。全部只读，不写账本。
// 规则冻结在 experiments/sell_put_wheel_prereg.md；它是测量账本、不是检验——页面不给「推荐」「综合分」。
// 数字（盈亏 / 基准 / 占用）全由服务端算好，前端只排版；会变的规则常量取自 /api/method 的 wheel.*（经 d.rules）。
import { api, h, helpLink, num, money, panel, table, isNum, fill } from "../lib.js";
import { renderWheelHedge } from "./wheel_hedge.js";
import { renderWheelLive } from "./wheel_live.js";

const sMoney = (v, dp = 0) => (isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}$${num(Math.abs(v), dp)}` : "—");
const sPct = (v, dp = 2) => (isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}${num(Math.abs(v), dp)}%` : "—");
const tone = (v) => (isNum(v) ? (v > 0 ? "up" : v < 0 ? "down" : "") : "");
const kpi = (k, v, cls = "", sub) => h("div", { class: "kpi" }, h("div", { class: "k" }, k), h("div", { class: `v ${cls}` }, v),
  sub ? h("div", { class: "small muted" }, sub) : null);
const OUTCOME = { assigned: "被行权接货", expired: "作废" };

function legCell(leg) {
  if (!leg) return "—";
  const left = isNum(leg.days_to_expiry) ? (leg.days_to_expiry >= 0 ? `还有 ${leg.days_to_expiry} 天` : `已过期 ${-leg.days_to_expiry} 天`) : "";
  return h("span", {}, `${num(leg.strike, 2)} · ${leg.expiry}`, h("span", { class: "sub" }, ` ${left}`),
    leg.settle_deferred_since ? h("span", { class: "chip warn", title: leg.settle_deferred_reason_zh || leg.settle_deferred_reason || "" }, `结算延期（自 ${leg.settle_deferred_since}）`) : null);
}

// v0.45.809：成交按 bid，另记开仓那一刻的 mid——「按 mid 成交会多收多少」只测量，不进任何决定
const midSub = (f) => (f && isNum(f.mid) ? h("div", { class: "sub" }, `开仓 mid ${num(f.mid, 2)}`
  + (isNum(f.mid_gap_usd) ? ` · 按 mid 多 ${money(f.mid_gap_usd, 0)}` : "")) : null);

function lotsPanel(d) {
  const cols = [
    { label: "标的", render: (r) => h("b", {}, r.ticker) },
    { label: "状态", render: (r) => r.state_zh },
    { label: "张数", cls: "r", render: (r) => num(r.contracts, 0) },
    { label: "put（行权价 · 到期）", render: (r) => legCell(r.put) },
    { label: "put 权利金", cls: "r", render: (r) => (r.put ? h("span", {}, num(r.put.premium, 2),
      r.put.rule_version === "manual" ? h("span", { class: "chip warn", title: r.put.price_source || "用户指示的手动开仓" }, "手动") : null,
      h("div", { class: "sub" }, `年化 ${isNum(r.put.annual_yield_pct) ? num(r.put.annual_yield_pct, 1) + "%" : "—"}`
        + (isNum(r.put.iv_rv) ? ` · IV÷RV ${num(r.put.iv_rv, 2)}` : "")),
      midSub(r.put.fill)) : "—") },
    { label: "接货价", cls: "r", render: (r) => (r.put ? h("span", {}, num(r.put.accept_price, 2),
      r.put.accept_price_source === "placeholder" ? h("span", { class: "chip warn", title: "用户还没给接货价，这是开仓当天现价打折的占位" }, "占位") : null) : "—") },
    { label: "持股", cls: "r", render: (r) => (r.shares ? `${r.shares.n} 股 @ ${num(r.shares.assigned_price, 2)}` : "—") },
    { label: "call（行权价 · 到期）", render: (r) => (r.call ? h("span", {}, legCell(r.call),
      h("div", { class: "sub" }, `权利金 ${num(r.call.premium, 2)} · 年化 ${isNum(r.call.annual_yield_pct) ? num(r.call.annual_yield_pct, 1) + "%" : "—"}`
        + (isNum(r.call.iv_rv) ? ` · IV÷RV ${num(r.call.iv_rv, 2)}` : "")), midSub(r.call.fill))
      : (r.shares && isNum(r.shares.call_trigger) ? h("span", { class: "sub" }, `收盘到 ${num(r.shares.call_trigger, 2)} 才卖`) : "—")) },
    { label: "累计权利金", cls: "r", render: (r) => money(r.premiums_collected_usd, 0) },
    { label: "持股浮动（收盘）", cls: "r", render: (r) => (r.shares ? h("span", { class: tone(r.shares.unrealized_usd) }, sMoney(r.shares.unrealized_usd)) : "—") },
  ];
  return panel("当前持仓", { sub: "每个循环一条（加仓后同一只会有多条，各自到期、各自结算）；put 作废或被叫走后那一圈结束" },
    d.lots.length ? table(cols, d.lots) : h("div", { class: "empty" }, "现在没有持仓（还没开过，或这一圈刚结束、下一个交易日再开）。"));
}

// v0.45.877：对冲与牛市价差。几条腿一起开、一起到期结算；「现在值」是收盘盯市价，此刻的在「此刻浮动」
const COST_WHY = { hedge_over_budget: "超过单次预算", hedge_year_cap: "超过年度上限", bad_quote: "两条腿的报价对不上" };
function spreadsPanel(d) {
  const netText = (v) => (isNum(v) ? (v >= 0 ? `付 ${money(v, 0)}` : `收 ${money(-v, 0)}`) : "—");
  const cols = [
    { label: "标的", render: (r) => h("b", {}, r.ticker) },
    { label: "仓位", render: (r) => h("span", {}, `${r.kind === "hedge" ? "对冲 · " : ""}${r.structure_zh}`, h("div", { class: "sub" }, r.legs_text)) },
    { label: "张数", cls: "r", render: (r) => num(r.contracts, 0) },
    { label: "到期", render: (r) => h("span", {}, r.expiry, h("span", { class: "sub" }, isNum(r.days_to_expiry) ? ` 还有 ${r.days_to_expiry} 天` : ""),
      r.settle_deferred_since ? h("span", { class: "chip warn" }, `结算延期（自 ${r.settle_deferred_since}）`) : null) },
    { label: "开仓净付", cls: "r", render: (r) => netText(r.net_cost_usd) },
    { label: "这几条腿最多亏", cls: "r", render: (r) => money(r.max_loss_usd, 0) },
    { label: "收盘浮动", cls: "r", render: (r) => h("span", {}, h("b", { class: tone(r.unrealized_usd) }, sMoney(r.unrealized_usd)),
      r.stale_days > 0 ? h("div", { class: "sub" }, `盯市价 ${r.stale_days} 天没更新`) : null) },
    { label: "开仓时怎么选的", render: (r) => ((r.considered || []).length ? h("div", {}, r.considered.map((c) => h("div", { class: "small" },
      `${c.structure === "put" ? "保护性 put" : "熊市 put 价差"}：花费占现价 ${num(c.cost_pct, 1)}%，跌 10~40% 平均 ${sMoney(c.avg_down_usd)} / 100 股`
      + (c.excluded ? `（${COST_WHY[c.excluded] || c.excluded}，没参选）` : c.structure === r.structure ? "（选中）" : "")))) : "—") },
  ];
  return panel("对冲与牛市价差", { sub: "0.45.877 起盘中那一轮自动开；几条腿一起开，持有到到期按收盘现金结算，没有提前平仓" },
    (d.spreads || []).length ? table(cols, d.spreads) : h("div", { class: "empty" }, "现在没有对冲或价差。"));
}

function benchmarkPanel(d) {
  const cols = [
    { label: "标的", render: (r) => h("b", {}, r.ticker) },
    { label: "开仓 → 到期", render: (r) => `${r.opened} → ${r.expiry}` },
    { label: "行权价 / 权利金", cls: "r", render: (r) => `${num(r.strike, 2)} / ${num(r.premium, 2)}` },
    { label: "开仓价 → 到期收盘", cls: "r", render: (r) => `${num(r.spot_at_open, 2)} → ${num(r.close_at_expiry, 2)}` },
    { label: "结果", render: (r) => OUTCOME[r.outcome] || r.outcome },
    { label: "卖 put 这一腿", cls: "r", render: (r) => h("b", { class: tone(r.wheel_put_pnl_usd) }, sMoney(r.wheel_put_pnl_usd)) },
    { label: "同价位限价买入", cls: "r", render: (r) => h("span", { class: tone(r.limit_buy_pnl_usd) },
      sMoney(r.limit_buy_pnl_usd), r.limit_buy_filled ? "" : h("span", { class: "sub" }, " 没成交")) },
    { label: "一直持有", cls: "r", render: (r) => h("span", { class: tone(r.hold_pnl_usd) }, sMoney(r.hold_pnl_usd)) },
  ];
  return panel("已结算的 put 与两条基准并排", { sub: "都在到期那一场的收盘上比，不含 covered call；不是检验，只是并排摆出来" },
    d.benchmarks.length ? table(cols, d.benchmarks) : h("div", { class: "empty" }, "还没有到期结算的 put（第一张要等到它的到期日之后）。"),
    h("p", { class: "note small muted" }, "限价买入：开仓后任一天收盘 ≤ 行权价就算成交（只有收盘价，所以是保守的成交判据）。三条线都不含手续费、不含提前行权。"),
    h("p", { class: "note small muted" }, `提前买回的 put 不在这张表里（自动 ${num(d.kpis?.n_put_closed_auto ?? 0, 0)} 笔、手动 ${num(d.kpis?.n_put_closed_manual ?? 0, 0)} 笔）。自动买回的都是赚到权利金的那些，所以剩下的会偏向被行权的，别拿这张表当整体表现。`));
}

// 「今天没取到期权链」那一条：说的是 CBOE 的状态；收盘盯市有没有改用备用源（v0.45.854）接在后面说
export function chainErrorText(tk, why, fb) {
  const head = `${tk} 今天没取到 CBOE 期权链：${why}`;
  if (!fb) return head;
  const src = fb.source === "nasdaq" ? "纳斯达克" : (fb.source || "备用源");
  const when = fb.date ? `${fb.date} 收盘` : "最近一次收盘";
  if (fb.ok) return `${head}。${when}盯市时持仓已改用${src}的报价（开仓、到期结算仍只认 CBOE）。`;
  const marked = (fb.marked || []).length ? `；${fb.marked.join("、")} 已按${src}盯市` : "";
  const missed = (fb.missed || []).length ? `（${fb.missed.join("、")}）` : "";
  return `${head}。${when}盯市时改问${src}也没取全：${fb.reason_text || fb.reason || "—"}${missed}，这些腿沿用上次的盯市价${marked}。`;
}

function eventsPanel(d) {
  const cols = [
    { label: "日期", render: (r) => r.date }, { label: "标的", render: (r) => h("b", {}, r.ticker) },
    { label: "事件", render: (r) => h("span", {}, r.event_zh,
      isNum(r.close_price) ? h("div", { class: "sub" }, `买回价 ${num(r.close_price, 2)}`) : null) },
    { label: "行权价", cls: "r", render: (r) => r.legs_text || num(r.strike, 2) },
    { label: "到期", render: (r) => r.expiry || "—" },
    { label: "权利金", cls: "r", render: (r) => (isNum(r.premium) ? num(r.premium, 2) : isNum(r.net_cost_usd) ? `${r.net_cost_usd >= 0 ? "付" : "收"} ${money(Math.abs(r.net_cost_usd), 0)}` : "—") },
    { label: "到期收盘", cls: "r", render: (r) => (isNum(r.close) ? num(r.close, 2) : "—") },
    { label: "一圈盈亏", cls: "r", render: (r) => (isNum(r.pnl_usd) ? h("b", { class: tone(r.pnl_usd) }, sMoney(r.pnl_usd)) : "—") },
  ];
  return panel("事件流（最近的在前）", { sub: "一圈结束那一行才有盈亏（作废 / 买回 / 被叫走 / 价差结算）；开仓行是「—」，还没结束的看上面「此刻浮动」" }, d.events.length ? table(cols, d.events) : h("div", { class: "empty" }, "还没有事件。"));
}

export async function renderWheel(root, alive) {
  const d = await api("/api/wheel");
  if (!alive()) return;
  const r = d.rules || {};
  const head = h("div", { class: "page-head" }, h("div", {},
    h("h1", {}, "接货型卖 put", h("span", { class: "sub" }, d.available ? `账本 ${d.as_of || "—"}` : "")),
    h("p", { class: "lede" }, `纸面账本（模拟成交，不连券商）。新开仓名单：${(r.universe || []).join(" / ") || "—"}（退出名单的标的，已开的那笔照常持有到结算）。先卖 put（30~50 天内、不高于接货价、年化够高的合格合约里，按账本规则「年化 × IV/RV」选一张），每个交易日美东 15:30 在盘中开仓、按那一刻报价（约延迟 15 分钟）的 bid 成交（0.45.810 起；此前按收盘那份报价），到期收盘低于行权价就接货，`
      + `接货后卖 covered call，被叫走一圈结束。0.45.850 起未到期 put 赚到权利金的 ${num(r.put_close_profit_pct, 0)}% 就在盘中那一轮按 ask 自动买回；没有止损。0.45.877 起还会自动给接来的持股买保护、并在收盘高于均线时开牛市价差。` + "这是测量账本，不是检验，也不给任何推荐。")),
    helpLink("wheel"));
  const tabs = h("p", { class: "small" }, h("b", {}, "账本"), "　·　", h("a", { href: "#/wheel/screen" }, "筛选：30 只标的里卖 put 好不好做 →"));
  if (!d.available && d.state_reason === "demo") {
    fill(root, head, tabs, panel(null, {}, h("div", { class: "empty" }, "演示模式不展示这本账（合成数据不是它的记录）。")));
    return;
  }
  if (!d.available) {
    fill(root, head, tabs, panel(null, {}, h("div", { class: "empty" }, "接货型卖 put 账本还没开：每日扫描跑过一次才会有（数据根里还没有 sell_put_state/）。"),
      h("p", { class: "small muted" }, `原因：${d.state_reason || "—"}。桌面程序用 --reset 重选数据根；终端运行要设 ALPHA_HIVE_HOME。`)));
    return;
  }
  const a = d.account || {};
  const warns = [];
  if ((d.lots || []).some((l) => l.put && l.put.accept_price_source === "placeholder")) {
    warns.push("接货价现在是占位（开仓当天现价打折，见规则），不是估值判断：用户还没给每只的具体接货价。");
  }
  for (const x of d.deferred || []) warns.push(`${x.ticker} 的 ${x.leg_zh || x.leg}（到期 ${x.expiry}）还没结算：${x.reason_zh || x.reason}——拿不到到期那一场的收盘，不会拿前一天的价顶替。`);
  for (const [tk, why] of Object.entries(d.chain_errors || {})) warns.push(chainErrorText(tk, why, (d.mark_fallback || {})[tk]));
  for (const x of d.close_unjudged || []) warns.push(`${x.ticker} put ${num(x.strike, 2)} · ${x.expiry}：盘中那一轮判不了要不要自动买回——${x.reason_zh || x.reason}${x.detail ? `（${x.detail}）` : ""}；没有平，${d.open_run?.date >= x.expiry ? "今天到期，等到期结算" : "下一个交易日再判"}。`);
  const o = d.open_run;
  if (o && o.outcome && o.outcome !== "ran") warns.push(`盘中开仓 ${o.date}：${o.outcome_zh}${o.detail ? `（${o.detail}）` : ""}`);
  const skippedBits = (d.skipped || []).map((s) => `${s.ticker} ${s.leg_zh || s.leg}：${s.reason_zh}${s.leg !== "put" && s.detail ? `（${s.detail}）` : ""}`);
  const kpis = h("div", { class: "kpis" },
    kpi("净值", money(a.nav, 0), "", `起始 ${money(a.starting_capital, 0)}`),
    kpi("收益", sPct(a.return_pct, 2), tone(a.return_pct)),
    kpi("现金", money(a.cash, 0)), kpi("put 担保占用", money(a.reserved_puts, 0)),
    kpi("持股市值", money(a.shares_value, 0)),
    isNum(a.spreads_value) && (d.spreads || []).length ? kpi("对冲与价差市值", sMoney(a.spreads_value), "", a.reserved_spreads ? `另占担保 ${money(a.reserved_spreads, 0)}` : "") : null,
    kpi("累计权利金", money(d.kpis?.premium_collected_usd, 0), "",
      d.kpis?.buyback_cost_usd ? `毛收入，买回 put 另花掉 ${money(d.kpis.buyback_cost_usd, 0)}` : ""),
    d.kpis?.n_with_mid ? kpi("按 mid 会多收", money(d.kpis.mid_gap_usd, 0), "", `${d.kpis.n_with_mid} 笔有开仓 mid（0.45.809 起）`) : null);
  const liveHost = h("div");     // 此刻浮动（v0.45.801）：另一个接口、现取 CBOE 报价，盘中自动续刷，不阻塞本页其余部分
  const hedgeHost = h("div");    // 期权对冲候选（v0.45.876）：另一个接口、取整条期权链，只读
  fill(root, head, tabs, ...warns.map((w) => h("p", { class: "callout warn" }, w)), kpis,
    o && o.outcome === "ran" ? h("p", { class: "small muted" }, `盘中开仓 ${o.date}：${o.outcome_zh}`) : null,
    skippedBits.length ? h("p", { class: "small muted" }, `今天没开 / 没卖的：${skippedBits.join("；")}`) : null,
    lotsPanel(d), spreadsPanel(d), liveHost, hedgeHost, benchmarkPanel(d), eventsPanel(d),
    h("p", { class: "note small muted" }, "卖出按 bid、买入与买回按 ask 成交（保守）、未到期的腿按 mid 盯市，所以刚开仓那天净值会比起始略低（点差）。0.45.809 起每笔开仓另记当时的 mid，「按 mid 会多收」= 若挂 mid 成交多收的合计——能不能真按 mid 成交没有核对。"
      + "美式提前行权、保证金、分红、手续费都不建模。"));
  renderWheelLive(liveHost, alive);
  renderWheelHedge(hedgeHost, alive);
}
