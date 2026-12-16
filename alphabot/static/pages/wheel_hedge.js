// 接货页「期权对冲候选」（v0.45.876）：接货账本的敞口 + 每笔持股的几种期权结构并排。数全由 /api/wheel/hedge 算好，这里只排版。
// 只摆事实：没有推荐、不按效果排序；不写账本、不成交。没有定时器（一份链约 1.5MB），要新报价点「重新拉取」。
import { api, h, num, money, isNum, panel, table, fill, fetchReasonText } from "../lib.js";

// 负号后面跟一个词连接符（U+2060）：列窄时浏览器会在「−」后断行，负号单独落在上一行
const sMoney = (v, dp = 0) => (isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−\u2060" : ""}$${num(Math.abs(v), dp)}` : "—");
const tone = (v) => (isNum(v) ? (v > 0 ? "up" : v < 0 ? "down" : "") : "");
const FLAG_TONE = { exit_below_cost: "warn", illiquid: "warn", no_downside: "warn" };

// 行权价有 .5 / .25 档：不取整，免得 162.5 显示成另一档
const strike = (v) => num(v, Number.isInteger(v) ? 0 : Number.isInteger(v * 10) ? 1 : 2);

export function legText(l) {
  return `${l.qty > 0 ? "买" : "卖"} ${Math.abs(l.qty)} 张 ${strike(l.strike)}${l.cp === "P" ? " put" : " call"}`;
}

function exposureTable(d) {
  const reasons = d.rules?.reasons || {};
  const cols = [
    { label: "标的", render: (r) => h("b", {}, r.ticker) },
    { label: "构成（折合股数）", render: (r) => r.parts.map((p) => h("div", { class: "small" },
      `${p.label}${isNum(p.strike) ? ` ${strike(p.strike)} · ${p.expiry}` : ""}：`,
      p.reason ? h("span", { class: "chip warn" }, reasons[p.reason] || p.reason) : `${num(p.share_equiv, 0)} 股`)) },
    { label: "合计折合", cls: "r", render: (r) => (isNum(r.share_equiv) ? `${num(r.share_equiv, 0)} 股` : "—") },
    { label: "金额", cls: "r", render: (r) => money(r.usd, 0) },
    { label: "占净值", cls: "r", render: (r) => (isNum(r.pct_nav) ? `${num(r.pct_nav, 1)}%` : "—") },
    { label: `股价${num(d.rules?.shock_pct, 0)}% 约`, cls: "r", render: (r) => h("b", { class: tone(r.shock_usd) }, sMoney(r.shock_usd)) },
  ];
  return table(cols, d.exposures);
}

function candidateBlock(c, d) {
  const flags = d.rules?.flags || {};
  const title = h("h3", {}, `${c.ticker} · 接货价 ${num(c.assigned_price, 2)} · 每股成本 ${num(c.basis, 2)}`);
  if (!c.available) return h("div", {}, title, h("div", { class: "empty" }, `算不出来：${c.reason_zh || c.reason}`));
  const ok = c.structures.filter((s) => s.available);
  const pcts = (d.rules?.grid_pct || []);
  const at = (s, p) => (s.grid || []).find((g) => g.spot_pct === p);
  const priceAt = (p) => at(ok[0] || {}, p)?.price;
  const cols = [
    { label: "结构", render: (s) => h("span", {}, h("b", {}, s.name),
      s.legs.map((l) => h("div", { class: "sub", title: `bid ${num(l.bid, 2)} / ask ${num(l.ask, 2)} · IV ${num(l.iv_pct, 1)}% · OI ${num(l.oi, 0)}` }, `${legText(l)} @ ${num(l.fill, 2)}`)),
      s.flags.map((f) => h("span", { class: `chip ${FLAG_TONE[f] || ""}`, title: flags[f] || f }, flags[f] || f)),
      s.available ? null : h("div", {}, h("span", { class: "chip warn" }, s.reason_zh || s.reason))) },
    { label: h("span", {}, "净付", h("div", { class: "sub" }, "占现价")), cls: "r", render: (s) => (s.available ? h("span", {}, money(s.net_cost_usd, 0),
      s.legs.length ? h("div", { class: "sub" }, `${num(s.cost_pct_spot, 1)}%`) : null) : "—") },
    ...pcts.map((p) => ({ label: h("span", {}, p === 0 ? "不动" : `${p > 0 ? "+" : "−"}${Math.abs(p)}%`, h("div", { class: "sub" }, num(priceAt(p), 0))), cls: "r",
      render: (s) => { const v = at(s, p)?.pnl_usd; return h("span", { class: tone(v) }, sMoney(v)); } })),
    { label: "回本股价", cls: "r", render: (s) => (!s.available ? "—" : isNum(s.breakeven_vs_cost) ? num(s.breakeven_vs_cost, 1) : h("span", { class: "sub" }, "回不到")) },
    { label: "被叫走相对成本", cls: "r", render: (s) => (isNum(s.exit_vs_cost_usd) ? h("span", { class: tone(s.exit_vs_cost_usd) }, sMoney(s.exit_vs_cost_usd)) : "—") },
  ];
  return h("div", {}, title,
    h("p", { class: "small muted" }, `到期 ${c.expiry}（${c.dte} 天）· 现价 ${num(c.spot, 2)} · 下面都是每 100 股（这笔持有 ${num(c.shares, 0)} 股），持有到期、以现价为起点的盈亏。`
      + (c.earnings_flag ? ` ${flags[c.earnings_flag] || c.earnings_flag}${c.earnings_date ? `（${c.earnings_date}）` : ""}。` : ` 记录里的下次财报 ${c.earnings_date}，在到期之后。`)),
    c.held_call ? h("p", { class: "callout warn" }, `这笔持股已经卖出 ${strike(c.held_call.strike)} call（${c.held_call.expiry} 到期）。下面的盈亏没有算它：股价涨过 ${strike(c.held_call.strike)} 时，实际会比表里少。`) : null,
    c.held_hedge ? h("p", { class: "note small" }, `这笔持股已经有账本自动开的${c.held_hedge.name}（${c.held_hedge.expiry} 到期）。下面的盈亏没有算它。`) : null,
    c.unassigned_puts ? h("p", { class: "note small" }, `${c.ticker} 另有 ${c.unassigned_puts.n} 笔还没接货的卖出 put`
      + (isNum(c.unassigned_puts.share_equiv) ? `（现在约合 ${num(c.unassigned_puts.share_equiv, 0)} 股）` : "（折合股数算不出）") + "，不在下面这些结构之内。") : null,
    table(cols, c.structures));
}

function sourceLine(d) {
  const bits = Object.entries(d.sources || {}).map(([tk, s]) => (s.ok
    ? `${tk}：${String(s.underlying_price_source || "").startsWith("yf") ? "Yahoo 备用链" : "CBOE 延迟报价"}${s.vintage_date ? ` ${s.vintage_date}` : ""}${s.payload_last_trade_time ? `，最后成交 ${String(s.payload_last_trade_time).slice(11, 16)} ET` : ""}${s.session_live ? "" : "（不在交易时段，是最近一次的报价）"}`
    : `${tk}：没取到（${fetchReasonText(s.reason)}）`));
  return h("p", { class: "small muted" }, bits.join(" · "));
}

export function renderWheelHedge(host, routeAlive) {
  const alive = () => routeAlive() && host.isConnected;
  const sub = "账本自动对冲只在「保护性 put」和「put 价差」里选（见上面「对冲与牛市价差」）；这里并排更多结构，只算给你看，不成交、不写账本";
  let seq = 0;
  async function load(force) {
    const mine = ++seq;
    const button = (busy) => h("div", { class: "controls" }, h("button", { class: "btn", type: "button", disabled: busy, onclick: () => load(true) }, busy ? "拉取中…" : "重新拉取"));
    fill(host, panel("期权对冲候选", { sub }, button(true), h("div", { class: "empty" }, "正在取期权链…")));
    let d;
    try { d = await api(`/api/wheel/hedge${force ? "?force=1" : ""}`); } catch (e) {
      if (alive() && mine === seq) fill(host, panel("期权对冲候选", { sub }, button(false), h("div", { class: "empty err" }, `取不到：${e.message}`)));
      return;
    }
    if (!alive() || mine !== seq) return;
    if (!d.available) {
      fill(host, panel("期权对冲候选", { sub }, button(false), h("div", { class: "empty" }, `算不出来：${d.state_reason || "账本不可得"}`)));
      return;
    }
    fill(host, panel("期权对冲候选", { sub }, button(false), sourceLine(d),
      d.exposures.length ? exposureTable(d) : h("div", { class: "empty" }, "现在没有持仓。"),
      h("p", { class: "note small muted" }, `折合股数按现在的 Delta 线性估。卖出的 put 越跌 Delta 越大，真跌下去会比「股价${num(d.rules?.shock_pct, 0)}% 约」那一列亏得多一些。`),
      d.candidates.length ? d.candidates.map((c) => candidateBlock(c, d)) : h("p", { class: "small muted" }, "现在没有接来的持股，所以没有候选（还没接货的 put 没有股票可担保，只算进上面的敞口）。"),
      h("p", { class: "note small muted" }, "买按 ask、卖按 bid。行权价按现价的比例取最近一档，期限与比例都是主观设定、没有检验过；顺序固定，不代表好坏。"
        + "价差类结构跌破下面那条腿后保护不再增加。不含提前行权、分红、手续费。")));
  }
  load(false);
}
