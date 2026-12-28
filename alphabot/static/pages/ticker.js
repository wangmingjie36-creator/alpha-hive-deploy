// 标的页：水平 / 希腊值 / 期限 / 卖权 / 价格。一次现算（服务端 60 秒缓存）喂全部子页。
import { api, h, helpLink, num, money, pct, pctPts, usdShort, signedPct, distPct, signChip, seg, table, panel, isNum,
  downloadCSV, loading, pref, setPref, timeAgo, SIGN_LABEL, CURVE_LABEL, ROUTE_LABEL, STRUCT_LABEL, TENOR_LABEL,
  EARN_LABEL, SOURCE_LABEL, fill, plain, reasonInfo, fetchReasonText, enterTicker, tickerSignal } from "../lib.js";
import { strikeBars, gammaCurve, lines, columns, payoff, candles, release, C } from "../charts.js";
import { minutePrice } from "./price_minute.js";
import { profilePanel } from "./price_profile.js";
import { premium } from "./premium.js";
import { volume } from "./volume.js";
import { flow } from "./flow.js";
import { occ } from "./occ.js";
import { howtoPanel } from "./howto.js";
import { alertsPanel } from "./alerts.js";
import { rsPanel } from "./price_rs.js";
import { zgDecompBody, zgDecompPanel } from "./zg_decomp.js";
import { state, tickers, refreshMeta } from "../app.js";
import { createRetryGate } from "../retry_gate.js";

const RETRY_NOTE = {
  scheduled: "冷却一结束就会自动重试一次；也可以随时点「重新拉取」。",
  tried: "已自动重试过一次、仍被限流；过一会儿再点「重新拉取」。（同一时段单独开的进程取同一条链往往是通的——是间歇限流，不是数据不可用。）",
  manual: "过一会儿再点「重新拉取」。",
  none: "",
};
const TABS = [["levels", "水平"], ["greeks", "希腊值"], ["term", "期限"], ["sell", "卖权"], ["premium", "溢价"], ["volume", "成交"], ["flow", "资金"], ["occ", "账户"], ["price", "价格"]];
const TAB_HELP = { levels: "levels", greeks: "greeks", term: "greeks", sell: "sell", premium: "premium", volume: "volume", flow: "flow", occ: "occ", price: "price" };
const VIEWS = [["next_expiry", "下一到期"], ["le_45dte", "≤45 天（路由用）"], ["full", "全部到期"]];

// Yahoo 限流时页面每一轮限流**自动重试一次**（等多久由服务端给的冷却剩余决定）：连着撞只会多挨几条 429，之后让用户自己点「重新拉取」。
// 状态机在 retry_gate.js（无 DOM，tests 用 node 跑它）：新渲染先取消待触发的定时器、成功清记号、页面切走则作废。
const retry = createRetryGate();

// 数据不来自期权链的子页（v0.45.883）：先画出来，期权链在后面自己跑，到了再补页头和图上的今日水平，拿不到只在页头说一句。
// 此前整页先等 /api/live：每个交易日开盘头约二十分钟 CBOE 的文件还停在昨天、要绕去 Yahoo，等半分钟后多半失败，
// 那段时间连 K 线都打不开——而它正是最想看价格的时候。
const CHAINLESS = new Set(["price", "flow", "occ"]);

// 还没回来的期权链请求：同一只票共用一个。浏览器对本机服务只开 6 条连接，开盘头二十分钟每个 /api/live 要挂半分钟，
// 连切几个子页就把连接占满，连 K 线自己的请求都发不出去。换到别的票 ⇒ 上一只的请求全部断开（`enterTicker`）
let pendingLive = null;            // { t, force, promise }
function fetchLive(t, force) {
  const p = pendingLive;
  if (p && p.t === t && (p.force || !force)) return p.promise;      // 强制重拉的能给普通的用，反过来不行
  const signal = tickerSignal(t);
  const me = { t, force };
  me.promise = api(`/api/live/${encodeURIComponent(t)}${force ? "?force=1" : ""}`, { signal })
    .catch((e) => { if (signal?.aborted) return { data_available: false, reason: "superseded" }; throw e; })   // 已换票：谁也不会画它
    .finally(() => { if (pendingLive === me) pendingLive = null; });
  pendingLive = me;
  return me.promise;
}

const serviceDown = (e) => ({ data_available: false, reason: `连不上本机服务或它出错了（${e.message}）` });

export async function renderTicker(root, t, tab, alive, force = false) {
  if (!alive()) return;              // 过期的调用（点完「加入自选」就切走、还没载入完就换页）不许盖掉新页面；放在 begin 之前，别取消新页面的重试
  retry.begin(t);
  enterTicker(t);
  const main = h("div", {}), headBox = h("div", {}), oops = h("div", {}), body = h("div", {});
  const favs = () => state.meta?.settings?.favorites || [];
  const favText = () => (favs().includes(t) ? "移出自选" : "加入自选");
  // 指数常驻侧栏「指数」组，不进自选（服务端也会把它们从自选里滤掉）⇒ 不给按钮
  const inWatch = (state.meta?.watchlist?.watchlist || []).includes(t) || (state.meta?.watchlist?.indices || []).includes(t);
  const favBtn = inWatch ? null : h("button", { class: "btn", type: "button", onclick: async () => {
    const cur = favs(), next = cur.includes(t) ? cur.filter((x) => x !== t) : [...cur, t];
    await api("/api/settings", { body: { favorites: next } });
    await refreshMeta(); renderTicker(root, t, tab, alive);
  } }, favText());
  const retryNote = h("p", { class: "small muted" });      // 失败页上「会不会自动重试」那句
  // 按钮与限流后的自动重试共用。服务断了 / 回了 500：旧内容还在，但要说清楚这次没拉到（否则按钮变回来、数还是旧的，看着像刷新成功）
  const reload = () => {
    fetching(true);
    renderTicker(root, t, tab, alive, true).catch((e) => {
      console.error(e); fetching(false);
      fill(retryNote, RETRY_NOTE.manual);      // 一开始重拉，排着的那次自动重试就取消了：别还写着「会自动重试」
      fill(oops, h("p", { class: "callout warn" }, `重新拉取失败：${e.message}。下面还是上一次的内容。`));
    });
  };
  const refresh = h("button", { class: "btn", type: "button", onclick: reload }, "重新拉取");
  // 取的时候（首次打开等链时也算）按钮保持灰色：服务端对强制重拉不合并，点一次就多排一次整套重取，页头要等最后那次才有结论
  const fetching = (on) => { refresh.disabled = on; refresh.textContent = on ? "拉取中…" : "重新拉取"; };
  const tabs = h("nav", { class: "tabs", "aria-label": "标的子页" },
    TABS.map(([k, label]) => h("a", { href: `#/t/${t}/${k}`, "aria-current": k === tab ? "page" : null }, label)));
  // 子页导航任何时候都在：期权链没到、拿不到时也能换到不靠它的子页
  const show = () => {
    if (favBtn) favBtn.textContent = favText();      // 重拉期间可能点过自选：壳是早先造的，字要按现在的名单写
    fill(root, h("div", { class: "with-side" }, sidebar(t, `#/t/{T}/${tab}`), main));
    fill(main, headBox, oops, tabs, body);
  };
  const tools = () => h("div", { class: "controls" }, helpLink(TAB_HELP[tab] || "levels"), favBtn, refresh);
  const plainHead = (note) => h("div", { class: "page-head" },
    h("div", {}, h("h1", {}, tLabel(t)), note ? h("div", { class: "fresh" }, h("span", {}, note)) : null), tools());
  const liveHead = (d) => h("div", { class: "page-head" },
    h("div", {},
      h("h1", {}, tLabel(t), h("span", { class: "sub num" }, money(d.underlying_price))),
      h("div", { class: "fresh" },
        signChip(d.views?.le_45dte?.zero_gamma?.sign_at_spot),
        h("span", {}, "报价 ", h("b", {}, SOURCE_LABEL[d.underlying_price_source] || d.underlying_price_source || "—")),
        h("span", {}, "最后成交 ", h("b", { class: "num" }, (d.payload_last_trade_time || "—").replace("T", " "))),
        h("span", {}, "IV30 ", h("b", { class: "num" }, isNum(d.iv30) ? `${num(d.iv30, 1)}%` : "—")),
        h("span", {}, "OI 为前一交易日"),
        h("span", {}, `取于 ${timeAgo(d.cache_age_sec)}`))), tools());
  const planRetry = (d, run) => retry.plan(t, { limited: d.reason === "yf_rate_limited", retryAfterSec: d.retry_after_sec, alive, run });
  const draw = { levels, greeks, term, sell, premium, volume, flow, occ, price }[tab] || levels;

  if (CHAINLESS.has(tab)) {
    // `chain.d`：还没到 / 拿不到都是 null；到了通知一次（价格图据此补画今日水平）
    const chain = { d: null, waiting: [], onArrive(fn) { if (!this.d) this.waiting.push(fn); } };
    const load = async (f) => {
      let d;
      try { d = await fetchLive(t, f); } catch (e) { d = serviceDown(e); }
      if (!alive() || !headBox.isConnected) return;      // 页面切走，或点了「重新拉取」换了一套壳
      if (d.data_available) {
        retry.ok(t);
        fill(headBox, liveHead(d));
        chain.d = d;
        chain.waiting.splice(0).forEach((fn) => fn(d));
        return;
      }
      const plan = planRetry(d, () => load(true));
      fill(headBox, plainHead(`期权链现在拿不到：${fetchReasonText(d.reason, d.retry_after_sec)}。这一页不靠期权链，照常能看`
        + `${tab === "price" ? "，只是补不上此刻的水平" : ""}。${RETRY_NOTE[plan]}`));
    };
    show();
    fill(headBox, plainHead("期权链读取中…（这一页不等它）"));
    fetching(true);
    const chainDone = load(force);
    try { await draw(body, chain, t, alive, force); } catch (e) {
      if (alive() && body.isConnected) {      // 换票断开的不算出错
        console.error(e);
        fill(body, panel(null, {}, h("p", { class: "callout warn" }, `这一页的数据没取到：${e.message}。点「重新拉取」再试。`)));
      }
    } finally { chainDone.then(() => fetching(false)); }
    return;
  }

  if (!force) {                      // 「重新拉取」时旧内容留到新的到了再换
    show();
    fill(headBox, plainHead(null));
    fill(body, loading("拉取期权链…"));
    fetching(true);
  }
  let d;
  try { d = await fetchLive(t, force); } catch (e) {
    if (force) throw e;              // 旧内容还在：由按钮那边写「重新拉取失败」
    d = serviceDown(e);              // 首次打开：导航留着，能换子页、能重拉
  } finally { fetching(false); }
  if (!alive() || (!force && !body.isConnected)) return;
  if (force) show();
  if (!d.data_available) {
    fill(retryNote, RETRY_NOTE[planRetry(d, reload)]);
    fill(headBox, plainHead(null));
    fill(body, panel(null, {}, h("div", { class: "empty" }, "这只标的现在拿不到期权链。"),
      h("p", { class: "callout warn" }, `原因：${fetchReasonText(d.reason, d.retry_after_sec)}`),
      d.reason === "yf_rate_limited"
        ? retryNote
        : h("p", { class: "small muted" }, "CBOE 延迟行情覆盖挂牌期权的美股 / ETF，指数只接了左侧「指数」里的几只（其他指数在 CBOE 上的写法没验证过）。"),
      h("p", { class: "small muted" }, "不靠期权链的子页照常能看：",
        ...TABS.filter(([k]) => CHAINLESS.has(k)).map(([k, label]) => h("a", { class: "chip", href: `#/t/${t}/${k}` }, label)))));
    return;
  }

  retry.ok(t);                       // 取到了：这一轮限流结束，下一轮重新有一次自动重试
  fill(headBox, liveHead(d));
  fill(body);
  await draw(body, d, t, alive, force);
}

// 展示名：指数显示 SPX / XSP（链接与接口仍用 CBOE 文件名），其余原样。名单只取 /api/meta 的 index_labels
export const tLabel = (t) => state.meta?.watchlist?.index_labels?.[t] || t;

export function sidebar(current, pattern) {
  const wl = state.meta?.watchlist?.watchlist || [];
  const favs = state.meta?.watchlist?.favorites || [];
  const idx = state.meta?.watchlist?.indices || [];
  const link = (x, cls) => h("a", { href: pattern.replace("{T}", x), class: cls || "", "aria-current": x === current ? "true" : null }, tLabel(x));
  const extra = !wl.includes(current) && !favs.includes(current) && !idx.includes(current) ? [h("h3", {}, "当前"), link(current)] : [];
  return h("aside", { class: "side", "aria-label": "标的列表" },
    ...extra,
    favs.length ? [h("h3", {}, "自选"), ...favs.map((x) => link(x, "fav"))] : null,
    idx.length ? [h("h3", {}, "指数"), ...idx.map((x) => link(x))] : null,
    h("h3", {}, `观察列表 · ${wl.length}`), ...wl.map((x) => link(x)));
}

// ─────────────────────────────── 水平
function levels(body, d, t, alive) {
  let view = pref("levelsView", "le_45dte", VIEWS.map(([k]) => k));
  const alertBox = h("div", {});      // 到价提醒（v0.45.836）：只建一次，切视图时原样挂回去
  alertsPanel(alertBox, d, d.ticker, alive);
  // 日间拆解只算一次（两份存档不随视图切换而变）；失败照实显示，不吞成「没有这一栏」
  const zgd = api(`/api/zg-decompose/${encodeURIComponent(d.ticker)}`).catch((e) => ({ available: false, reason: `exception:${e.message}` }));
  let mode = pref("levelsMode", "net");
  let basis = "oi";
  const S = d.underlying_price;
  const c = C();

  function draw() {
    const v = d.views?.[view] || {};
    const zg = v.zero_gamma || {};
    const mj = v.majors || {};
    const rows = basis === "oi" ? (v.strikes || []) : (v.volume_strikes || []);
    const lv = [];
    (zg.crossings || []).forEach((x, i) => lv.push({ value: x, label: `零点 ${num(x)}`, color: c.ink3, type: "dashed", pos: "insideStartTop", key: `zg${i}` }));
    if (isNum(mj.net_major_pos_strike)) lv.push({ value: mj.net_major_pos_strike, label: `Major+ ${num(mj.net_major_pos_strike, 0)}`, color: c.pos, type: "dotted" });
    if (isNum(mj.net_major_neg_strike)) lv.push({ value: mj.net_major_neg_strike, label: `Major− ${num(mj.net_major_neg_strike, 0)}`, color: c.neg, type: "dotted", pos: "insideEndBottom" });
    const series = mode === "net"
      ? [{ name: "净 GEX", value: (r) => r.net_gex_usd_per_1pct }]
      : [{ name: "call GEX", value: (r) => r.call_gex_usd_per_1pct, color: c.pos },
        { name: "put GEX", value: (r) => r.put_gex_usd_per_1pct, color: c.neg }];

    const ladderEl = h("div", { class: "chart tall", role: "img", "aria-label": "按行权价的 GEX 梯子" });
    const curveEl = h("div", { class: "chart short", role: "img", "aria-label": "总 GEX 随假想现价变化的曲线" });
    const zgEl = h("div", {}, h("div", { class: "empty" }, "拆解中…"));
    const controls = h("div", { class: "controls" },
      seg(VIEWS, view, (x) => { view = x; setPref("levelsView", x); draw(); }, "期限视图"),
      seg([["net", "净值"], ["split", "call / put"]], mode, (x) => { mode = x; setPref("levelsMode", x); draw(); }, "显示方式"),
      seg([["oi", "按 OI"], ["volume", "按成交量"]], basis, (x) => { basis = x; draw(); }, "口径"));
    const csvCols = [
      { label: "strike", csv: (r) => r.strike }, { label: "net_gex_usd_per_1pct", csv: (r) => r.net_gex_usd_per_1pct },
      { label: "call_gex_usd_per_1pct", csv: (r) => r.call_gex_usd_per_1pct }, { label: "put_gex_usd_per_1pct", csv: (r) => r.put_gex_usd_per_1pct },
      { label: "net_dex_usd", csv: (r) => r.net_dex_usd }, { label: "call_oi", csv: (r) => r.call_oi }, { label: "put_oi", csv: (r) => r.put_oi }];

    fill(body, 
      h("div", { class: "grid two" },
        panel("GEX 梯子", {
          sub: `美元 / 现价每变动 1% · ${basis === "oi" ? "按持仓 OI" : "按当日成交量（仅展示：成交量看不出买卖方向）"} · 现价 ±${Math.round((d.band_pct || 0.2) * 100)}%`,
          right: h("button", { class: "btn", type: "button", onclick: () => downloadCSV(`alphabot-${d.ticker}-gex-${view}.csv`, csvCols, v.strikes || []) }, "导出 CSV"),
        }, controls, h("div", { style: { height: "10px" } }), rows.length ? ladderEl : h("div", { class: "empty" }, "这个视图没有可用合约。"),
        h("p", { class: "note" }, "正值（绿）= 做市商被假设为净多 gamma，价格波动时倾向反向对冲、压低波动；负值（红）相反。符号用朴素 OI 口径：call 记正、put 记负——个股上 put 侧可能整个反了，所以只作环境参考。")),
        panel("水平", { sub: `${VIEWS.find((x) => x[0] === view)[1]} · ${v.n_contracts ?? "—"} 个合约（行权价 × call/put）` }, levelCards(d, v, S))),
      h("div", { style: { height: "20px" } }),
      alertBox,
      h("div", { style: { height: "20px" } }),
      panel("Gamma 曲线", { sub: "每个合约固定自身 IV，在现价 ±20% 的假想价格上重算总 GEX；过零点就是 Zero Gamma（路由读的正是 ≤45 天视图的这条线）" },
        (v.curve?.total || []).length ? curveEl : h("div", { class: "empty" }, "没有可用于扫描的合约（需要 IV 与 OI）。")),
      h("div", { style: { height: "20px" } }),
      zgDecompPanel(zgEl));
    const shownView = view;
    zgd.then((r) => { if (shownView === view && zgEl.isConnected) fill(zgEl, ...zgDecompBody(r, view)); });
    if (rows.length) strikeBars(ladderEl, { rows, series, spot: S, levels: lv });
    if ((v.curve?.total || []).length) gammaCurve(curveEl, v.curve, S);
  }
  draw();
}

function levelCards(d, v, S) {
  const zg = v.zero_gamma || {};
  const mj = v.majors || {};
  const card = (k, val, detail, grade) => h("div", { class: "level" },
    h("div", { class: "k" }, k, grade ? [" ", h("span", { class: "grade", title: gradeTitle(grade) }, `证据 ${grade}`)] : null),
    h("div", { class: "v" }, val), detail ? h("div", { class: "d" }, detail) : null);
  const dist = (x) => (isNum(x) ? signedPct(distPct(x, S)) + " 距现价" : "");
  const r = d.tenors || {};
  const routeTxt = (tn) => { const rt = r[tn]?.route || {}; return `put ${ROUTE_LABEL[rt.put] || "—"} · call ${ROUTE_LABEL[rt.call] || "—"}`; };
  return h("div", { class: "levels" },
    card("现价处净 gamma", SIGN_LABEL[zg.sign_at_spot] || "不可得", `${CURVE_LABEL[zg.curve_state] || "—"} · 现价处总量 ${usdShort(zg.total_at_spot)} / 1%`),
    card("Zero Gamma（最近）", num(zg.nearest), dist(zg.nearest), "C"),
    card("下方零点 / 上方零点", `${num(zg.nearest_below)} / ${num(zg.nearest_above)}`,
      `${isNum(zg.zg_below_pct) ? "下方 " + pctPts(zg.zg_below_pct) : "下方无"} · ${isNum(zg.zg_above_pct) ? "上方 " + pctPts(zg.zg_above_pct) : "上方无"}`),
    card("净 Major+", num(mj.net_major_pos_strike), `${dist(mj.net_major_pos_strike)} · ${usdShort(mj.net_major_pos_gex)}`, "D"),
    card("净 Major−", num(mj.net_major_neg_strike), `${dist(mj.net_major_neg_strike)} · ${usdShort(mj.net_major_neg_gex)}`, "D"),
    card("call / put 单边极值", `${num(mj.call_side_extreme_strike)} / ${num(mj.put_side_extreme_strike)}`, "旧「call wall / put wall」口径，只展示", "D"),
    card("总净 GEX", usdShort(v.totals?.net_gex_usd_per_1pct), `按成交量：${usdShort(v.volume_totals?.net_gex_usd_per_1pct)}`),
    card("路由 · 月度", "", routeTxt("monthly")),
    card("路由 · 周度", "", routeTxt("weekly")));
}
function gradeTitle(g) {
  return { A: "定价数学", B: "有学术证据，幅度中等", C: "依赖模型、口径不一、无独立检验", D: "无同行评审，只展示" }[g] || "";
}

// ─────────────────────────────── 希腊值
function greeks(body, d) {
  let view = pref("greekView", "le_45dte", VIEWS.map(([k]) => k));
  let tenor = "monthly";
  const S = d.underlying_price;
  const c = C();
  const METRICS = {
    dex: { label: "DEX", key: "net_dex_usd", sub: "美元 · 持有者口径（call Δ>0、put Δ<0），与 GEX 的做市商符号不同，不能相加" },
    vanna: { label: "Vanna", key: "net_vanna_usd_per_volpt", sub: "美元 delta / 每 1 个波动率点（做市商符号）" },
    charm: { label: "Charm", key: "net_charm_usd_per_day", sub: "美元 delta / 每个日历日（做市商符号）" },
    oi: { label: "OI", key: null, sub: "持仓张数：call 在右、put 在左" },
  };
  let metric = pref("greekMetric", "dex", Object.keys(METRICS));
  function draw() {
    const v = d.views?.[view] || {};
    const rows = v.strikes || [];
    const m = METRICS[metric];
    const em = d.expected_move?.[tenor] || {};
    const lv = [];
    if (isNum(em.lo)) lv.push({ value: em.lo, label: `−1σ ${num(em.lo)}`, color: c.ink3, type: "dotted" });
    if (isNum(em.hi)) lv.push({ value: em.hi, label: `+1σ ${num(em.hi)}`, color: c.ink3, type: "dotted" });
    const series = metric === "oi"
      ? [{ name: "call OI", value: (r) => r.call_oi, color: c.pos }, { name: "put OI", value: (r) => -r.put_oi, color: c.neg }]
      : [{ name: m.label, value: (r) => r[m.key] }];
    const el = h("div", { class: "chart tall" });
    const smileEl = h("div", { class: "chart short" });
    const sm = d.smile?.[tenor] || [];
    fill(body, 
      panel(`${m.label} 剖面`, { sub: m.sub },
        h("div", { class: "controls" },
          seg(Object.entries(METRICS).map(([k, x]) => [k, x.label]), metric, (x) => { metric = x; setPref("greekMetric", x); draw(); }, "指标"),
          seg(VIEWS, view, (x) => { view = x; setPref("greekView", x); draw(); }, "期限视图"),
          seg([["monthly", "月度 ±1σ"], ["weekly", "周度 ±1σ"]], tenor, (x) => { tenor = x; draw(); }, "期望波动")),
        h("div", { style: { height: "10px" } }), rows.length ? el : h("div", { class: "empty" }, "这个视图没有可用合约。"),
        h("p", { class: "note" }, `±1σ 期望波动 = S·σ·√T（${em.expiry || "—"}，ATM IV ${pct(em.atm_iv)}，${em.dte ?? "—"} 天）：${money(em.move_1sigma)}。`)),
      h("div", { style: { height: "20px" } }),
      panel("IV 微笑", { sub: `${TENOR_LABEL[tenor]} 选中到期日 ${em.expiry || "—"} 的逐行权价隐含波动率` },
        sm.length ? smileEl : h("div", { class: "empty" }, "没有这个到期日的 IV。")));
    if (rows.length) strikeBars(el, { rows, series, spot: S, levels: lv, fmt: metric === "oi" ? (x) => num(Math.abs(x), 0) : usdShort });
    if (sm.length) {
      lines(smileEl, { xType: "value", x: null, yFmt: (x) => pct(x, 0),
        series: [
          { name: "call IV", data: sm.filter((r) => isNum(r.call_iv)).map((r) => [r.strike, r.call_iv]), color: c.pos, symbol: true },
          { name: "put IV", data: sm.filter((r) => isNum(r.put_iv)).map((r) => [r.strike, r.put_iv]), color: c.neg, symbol: true }],
        vmarks: isNum(S) ? [{ value: S, label: `现价 ${num(S)}` }] : [] });
    }
  }
  draw();
}

// ─────────────────────────────── 期限
function term(body, d) {
  const ex = (d.expiries || []).filter((e) => isNum(e.dte));
  const gexEl = h("div", { class: "chart short" });
  const ivEl = h("div", { class: "chart short" });
  const vw = d.views || {};
  const signs = VIEWS.map(([k, label]) => ({ k, label, sign: vw[k]?.zero_gamma?.sign_at_spot, tot: vw[k]?.totals?.net_gex_usd_per_1pct, n: vw[k]?.n_contracts }));
  const flips = new Set(signs.map((s) => s.sign).filter(Boolean)).size > 1;
  const cols = [
    { label: "到期日", render: (e) => e.expiry, csv: (e) => e.expiry },
    { label: "天数", cls: "r", render: (e) => e.dte, csv: (e) => e.dte },
    { label: "净 GEX / 1%", cls: "r", render: (e) => usdShort(e.net_gex_usd_per_1pct), csv: (e) => e.net_gex_usd_per_1pct },
    { label: "call OI", cls: "r", render: (e) => num(e.call_oi, 0), csv: (e) => e.call_oi },
    { label: "put OI", cls: "r", render: (e) => num(e.put_oi, 0), csv: (e) => e.put_oi },
    { label: "P/C（OI）", cls: "r", render: (e) => (e.call_oi > 0 ? num(e.put_oi / e.call_oi, 2) : "—"), csv: (e) => (e.call_oi > 0 ? e.put_oi / e.call_oi : "") },
    { label: "成交量", cls: "r", render: (e) => num(e.volume, 0), csv: (e) => e.volume },
    { label: "ATM IV", cls: "r", render: (e) => pct(e.atm_iv), csv: (e) => e.atm_iv },
  ];
  fill(body, 
    panel("三个期限视图", { sub: "GEX 是带符号求和，截断到期日集合可能翻号——三个视图并列给出，路由固定读 ≤45 天" },
      flips ? h("p", { class: "callout warn" }, "三个视图在现价处的 gamma 符号不一致：环境判断对到期日范围敏感，读路由时要打折。") : null,
      table([{ label: "视图", render: (s) => s.label }, { label: "现价处", render: (s) => signChip(s.sign) },
        { label: "总净 GEX / 1%", cls: "r", render: (s) => usdShort(s.tot) }, { label: "合约个数", cls: "r", render: (s) => num(s.n, 0) }], signs)),
    h("div", { style: { height: "20px" } }),
    h("div", { class: "grid halves" },
      panel("逐到期日净 GEX", { sub: "美元 / 现价每变动 1%" }, ex.length ? gexEl : h("div", { class: "empty" }, "—")),
      panel("ATM 隐含波动率期限结构", { sub: `IV30 ${isNum(d.iv30) ? num(d.iv30, 1) + "%" : "—"}` }, ex.length ? ivEl : h("div", { class: "empty" }, "—"))),
    h("div", { style: { height: "20px" } }),
    panel("到期日明细", { right: h("button", { class: "btn", type: "button", onclick: () => downloadCSV(`alphabot-${d.ticker}-expiries.csv`, cols, ex) }, "导出 CSV") },
      table(cols, ex)));
  if (ex.length) {
    columns(gexEl, { x: ex.map((e) => `${e.expiry.slice(5)}`), values: ex.map((e) => e.net_gex_usd_per_1pct) });
    lines(ivEl, { x: ex.map((e) => e.expiry.slice(5)), yFmt: (x) => pct(x, 0),
      series: [{ name: "ATM IV", data: ex.map((e) => e.atm_iv), color: C().ink2, symbol: true }] });
  }
}

// ─────────────────────────────── 卖权工作台
function sell(body, d) {
  let tenor = pref("sellTenor", "monthly");
  let pick = "short_put";
  const S = d.underlying_price;
  const c = C();
  function draw() {
    const row = d.tenors?.[tenor] || {};
    const rt = row.route || {};
    const a = d.assess?.[tenor] || {};
    const control = seg([["monthly", "月度 21–45 天"], ["weekly", "周度 7–20 天"]], tenor, (x) => { tenor = x; setPref("sellTenor", x); draw(); }, "期限");
    if (row.status !== "recorded") {
      fill(body, h("div", { class: "controls" }, control),
        panel(null, {}, h("div", { class: "empty" }, `这个期限没有候选：${row.unavailable_reason || "—"}`)));
      return;
    }
    const routeRung = { put: rt.put === "far" ? "0.10" : rt.put === "base" ? "0.20" : null,
      call: rt.call === "far" ? "0.10" : rt.call === "base" ? "0.20" : null };
    // 财报日取自账本里最近一次扫描，对**这一行的到期日**现判（v0.45.883）；指数 / 已知 ETF 没有财报，不亮黄
    const E = d.earnings || {};
    const na = E.status === "not_applicable";
    const earnWarn = !na && (row.earnings_status === "before_expiry" || row.earnings_status === "unknown");
    const earnText = na ? "不适用" : EARN_LABEL[row.earnings_status] || "—";
    const from = E.scan_date ? `取自 ${E.scan_date} 的扫描` : "";
    // 「无」有两种：那次扫描里没有下一次的日期；记下的那次已经过了（财报次日、新的扫描还没跑）——后一种别把过去的日期写成「预估日期」
    const earnWhy = na || row.earnings_status === "unknown" ? E.reason_zh
      : row.earnings_status === "none" ? [E.date ? `上次财报 ${E.date} 已过` : "扫描视野内没有财报", from].filter(Boolean).join("，")
        : row.earnings_date ? [row.earnings_date, from && `${from}，预估、未确认`].filter(Boolean).join("，") : null;
    // 单只股票的杠杆 ETF 看正股的（`service.SINGLE_STOCK_ETFS`）
    const earnSub = E.of ? `看正股 ${E.of}：${earnWhy || "—"}` : earnWhy;
    const top = h("div", { class: "page-head" },
      h("div", {}, h("h2", {}, `到期 ${row.expiry} · ${row.dte} 天`),
        h("div", { class: "fresh" },
          h("span", {}, "路由 ", h("b", {}, `put ${ROUTE_LABEL[rt.put] || "—"}`), " · ", h("b", {}, `call ${ROUTE_LABEL[rt.call] || "—"}`)),
          h("span", {}, `理由：${(rt.reasons || []).join("；") || "—"}`),
          h("span", {}, "财报 ", earnWarn ? h("span", { class: "chip warn" }, earnText) : h("b", {}, earnText), earnSub ? `（${earnSub}）` : ""))),
      control);

    // 梯子
    const L = row.ladder || {};
    const rungs = ["0.10", "0.16", "0.20", "0.25", "0.30"];
    const legOf = (side, k) => (L[side] || {})[k] || {};
    const cellsFor = (side, k) => {
      const slot = legOf(side, k); const leg = slot.short;
      const hl = routeRung[side] === k;
      const td = (text, cls = "r") => h("td", { class: `${cls}${hl ? " route-cell" : ""}` }, text);
      if (!leg) return [h("td", { class: "muted small", colspan: "6" }, `无（${(slot.reasons || []).join("，") || "—"}）`)];
      const q = (row.ladder_quotes?.[side] || {})[k] || {};
      const cells = [
        td(h("b", {}, num(leg.strike))), td(num(Math.abs(leg.delta ?? NaN), 3)), td(pct(leg.itm_prob)),
        td(num(leg.sigma_distance, 2)), td(h("span", {}, money(leg.bid), h("span", { class: "sub" }, `点差 ${pct(leg.spread_pct, 0)} · OI ${isNum(leg.oi) ? num(leg.oi, 0) : "—"}`))),
        td(q.quotable ? h("span", {}, pct(q.yield_raw, 2), h("span", { class: "sub" }, `年化 ${pct(q.yield_annualized, 0)}`))
          : h("span", { class: `small ${reasonInfo(q.reason).tone === "warn" ? "reason warn" : "muted"}` }, `不可报价：${reasonInfo(q.reason).text}`)),
      ];
      return side === "put" ? cells.reverse() : cells;
    };
    const ladderTbl = h("div", { class: "table-wrap" }, h("table", { class: "ladder" },
      h("thead", {}, h("tr", {},
        ["单笔回报", "bid", "σ 距离", "P(ITM)", "|Δ|", "put K"].map((x) => h("th", { class: "r" }, x)),
        h("th", { class: "mid" }, "档位"),
        ["call K", "|Δ|", "P(ITM)", "σ 距离", "bid", "单笔回报"].map((x) => h("th", { class: "r" }, x)))),
      h("tbody", {}, rungs.map((k) => h("tr", {}, cellsFor("put", k), h("td", { class: "mid" }, k), cellsFor("call", k))))));

    // 结构
    const st = row.structures || {};
    const structRows = Object.keys(STRUCT_LABEL).map((k) => ({ k, route: st.route?.[k] || {}, base: st.base?.[k] || {} }));
    const qCells = (q) => q.quotable
      ? [h("td", { class: "r" }, money(q.credit)), h("td", { class: "r" }, q.max_loss === null ? "无上限" : money(q.max_loss)),
        h("td", { class: "r" }, h("span", {}, h("b", {}, pct(q.yield_raw, 2)), h("span", { class: "sub" }, `年化 ${pct(q.yield_annualized, 0)}`))),
        h("td", { class: "r" }, (q.breakevens || []).map((b) => num(b)).join(" / ") || "—")]
      : [h("td", { class: `small ${reasonInfo(q.reason).tone === "warn" ? "reason warn" : "muted"}`, colspan: "4" }, `不可报价：${reasonInfo(q.reason).text}`)];
    const structTbl = h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {},
        h("tr", {}, h("th", {}, ""), h("th", { class: "c", colspan: "4" }, "路由档"), h("th", { class: "c", colspan: "4" }, "基线档 0.20Δ")),
        h("tr", {}, h("th", {}, "结构"), ...["权利金", "最大亏损", "单笔回报", "盈亏平衡"].map((x) => h("th", { class: "r" }, x)),
          ...["权利金", "最大亏损", "单笔回报", "盈亏平衡"].map((x) => h("th", { class: "r" }, x)))),
      h("tbody", {}, structRows.map((r) => {
        const tr = h("tr", { class: `link${r.k === pick ? " sel" : ""}`, tabindex: "0", title: "点击查看到期盈亏与怎么卖",
          onclick: () => { pick = r.k; draw(); }, onkeydown: (e) => { if (e.key === "Enter") { pick = r.k; draw(); } } },
        h("td", {}, h("b", {}, STRUCT_LABEL[r.k])), ...qCells(r.route), ...qCells(r.base));
        return tr;
      }))));

    const pf = d.payoff?.[tenor] || {};
    const em = d.expected_move?.[tenor] || {};
    const series = [];
    if (pf.route?.[pick]?.quotable) series.push({ name: `路由档 · ${STRUCT_LABEL[pick]}`, pnl: pf.route[pick].pnl, color: c.ink });
    if (pf.base?.[pick]?.quotable) series.push({ name: `基线档 · ${STRUCT_LABEL[pick]}`, pnl: pf.base[pick].pnl, color: c.ink3, dash: true });
    const pfEl = h("div", { class: "chart short" });

    fill(body, top,
      h("p", { class: `callout ${a.status === "ready" ? "" : "warn"}` }, plain(a.summary) || "就绪度判定不可得"),
      panel("Delta 梯子", { sub: "put 在左、call 在右；框出的格子是路由选中的档。P(ITM) = N(d2) 风险中性概率，不是 |Δ|；单笔回报 = bid ÷ 占用资金" }, ladderTbl),
      h("div", { style: { height: "20px" } }),
      h("div", { class: "grid" },
        panel("六种结构", { sub: "卖按 bid、买按 ask，每股口径（×100 为每张）；点一行，下面看「怎么卖」" }, structTbl,
          h("p", { class: "note" }, plain(d.yield_note))),
        panel(`到期盈亏 · ${STRUCT_LABEL[pick]}`, { sub: `只按到期收盘算，不含存续期内触及；虚线 = ±1σ 期望波动（${money(em.move_1sigma)}）` },
          series.length ? pfEl : h("div", { class: "empty" }, "这个结构两档都不可报价。"))),
      h("div", { style: { height: "20px" } }),
      howtoPanel({ hw: d.howto, tenor, pick, S, redraw: draw }),
      h("div", { style: { height: "20px" } }),
      panel("局限", {}, h("ul", { class: "small muted" }, (d.caveats || []).map((x) => h("li", {}, plain(x))))));
    if (series.length) payoff(pfEl, { grid: pf.grid, series, spot: S, band: { lo: em.lo, hi: em.hi } });
  }
  draw();
}

// ─────────────────────────────── 价格
const PRICE_MODE_KEY = "alphabot.price.mode";
function priceMode() { try { return localStorage.getItem(PRICE_MODE_KEY) === "minute" ? "minute" : "daily"; } catch { return "daily"; } }
function priceSwitch(body, chain, t, alive, mode) {
  return seg([["daily", "日线"], ["minute", "盘中"]], mode, (v) => {
    try { localStorage.setItem(PRICE_MODE_KEY, v); } catch { /* 存不了只是下次不记得 */ }
    price(body, chain, t, alive);
  }, "价格图周期");
}

// 今天的水平与 ±1σ 带（来自期权链）；期权链还没到 / 拿不到（d 为 null）⇒ 都不画，K 线照画
function levelMarks(d) {
  const c = C();
  const v = d?.views?.le_45dte || {}, zg = v.zero_gamma || {}, mj = v.majors || {}, em = d?.expected_move || {};
  const hmarks = [], bands = [];
  if (isNum(zg.nearest)) hmarks.push({ value: zg.nearest, label: `ZG ${num(zg.nearest)}`, color: c.ink3 });
  if (isNum(mj.net_major_pos_strike)) hmarks.push({ value: mj.net_major_pos_strike, label: `Major+ ${num(mj.net_major_pos_strike, 0)}`, color: c.pos, type: "dotted" });
  if (isNum(mj.net_major_neg_strike)) hmarks.push({ value: mj.net_major_neg_strike, label: `Major− ${num(mj.net_major_neg_strike, 0)}`, color: c.neg, type: "dotted" });
  if (isNum(em.monthly?.lo)) bands.push({ lo: em.monthly.lo, hi: em.monthly.hi, label: `月度 ±1σ（到 ${em.monthly.expiry}）`, color: c.sunk });
  return { hmarks, bands };
}

async function price(body, chain, t, alive) {
  if (priceMode() === "minute") return minutePrice(body, chain, t, alive, () => priceSwitch(body, chain, t, alive, "minute"));
  fill(body, h("div", { class: "empty" }, "加载日线…"));
  const signal = tickerSignal(t);
  const url = `/api/bars/${encodeURIComponent(t)}`;
  // 先要「不等开高低」的那份：开高低是一次 Yahoo 请求，开盘头二十分钟要和备用期权链排同一道限流闸。先用收盘价画出来，取到了再换成完整 K 线
  let b = await api(`${url}?ohlc=cached`, { signal });
  if (!alive() || !body.isConnected) return;
  if (!b.available) {
    const profBox = h("div", {});     // 分布不靠日线（日线只用来逐日对账，缺了照画、标「未对账」）
    const rsBox = h("div", {});       // 相对 SPY 强弱（v0.45.839）用自己的复权日线，不靠这份日线
    fill(body, panel("日 K 线与今日水平", { right: priceSwitch(body, chain, t, alive, "daily") }, h("div", { class: "empty" }, "日线不可得。"),
      h("p", { class: "callout warn" }, `原因：${b.reason || "—"}（价格页只走 Twelve Data 共享入口，没配 key 就不画，不换源）`)), rsBox, profBox);
    rsPanel(rsBox, t, alive);
    profilePanel(profBox, t, alive);
    return;
  }
  const el = h("div", { class: "chart tall" }), subEl = h("span", {}), noteBox = h("div", {});
  const evBox = h("div", {}, h("p", { class: "note" }, "正在读事件（财报 / 除息 / 宏观发布 / 期权到期）…"));
  const profBox = h("div", {});      // 价格档成交分布（v0.45.835）：另一个请求，失败只影响这一块
  const rsBox = h("div", {});        // 相对 SPY 强弱（v0.45.839）：另一个请求，失败只影响这一块
  fill(body, panel("日 K 线与今日水平", { right: priceSwitch(body, chain, t, alive, "daily"), sub: subEl }, el, evBox, noteBox), rsBox, profBox);
  const here = () => alive() && el.isConnected;
  // 图要画几次：先画收盘价，开高低、今日水平（期权链）、事件谁先到谁先补。重画时保留用户已经缩放的范围
  let chart = null, extra = {}, evSeq = 0;
  const redraw = () => {
    const z = chart?.getOption()?.dataZoom?.[0];
    if (chart) release(chart);
    chart = candles(el, { bars: b.bars || [], ...levelMarks(chain.d), yFmt: (x) => num(x, 2), ...extra, zoom: z ? { start: z.start, end: z.end } : undefined });
  };
  const show = () => { const d = barsNote(b); fill(subEl, d.sub); fill(noteBox, ...d.notes); redraw(); };
  // 事件标记（v0.45.834）：另一个请求、到了再重画——这块失败只影响标记，不影响 K 线
  const loadEvents = async () => {
    const mine = ++evSeq;
    let ev;
    try { ev = await api(`/api/price-events/${encodeURIComponent(t)}`, { signal }); } catch (e) { ev = { available: false, reason: e?.message || "请求失败" }; }
    if (!here() || mine !== evSeq) return;
    if (!ev?.available) {
      fill(evBox, h("p", { class: "note" }, `事件标记不可得（${ev?.reason || "原因不明"}），K 线不受影响。`));
      return;
    }
    extra = { events: ev.on_chart || [] };
    redraw();
    fill(evBox, ...eventNotes(ev));
  };
  show();
  chain.onArrive(() => { if (here()) redraw(); });
  loadEvents();
  const rest = () => { rsPanel(rsBox, t, alive); profilePanel(profBox, t, alive); };
  if (b.ohlc?.reason === "pending") {
    // 不等它：图已经在了（「重新拉取」的灰色只跟期权链那次请求走）。下面两块也要打 Yahoo，排在开高低后面发：换票只断得开浏览器这头，
    // 服务端照跑——每只票少挂两个，连翻一串票时不至于把服务端的线程和 Yahoo 的名额都占满
    fill(rsBox, h("p", { class: "note" }, "相对 SPY 强弱、成交分布：等开高低取完再取…"));
    loadFull().then(() => { if (here()) rest(); });
  } else rest();
  async function loadFull() {
    let full;
    try { full = await api(url, { signal }); } catch (e) { full = { ...b, ohlc: { ...b.ohlc, reason: e?.message || "请求失败" } }; }
    if (!here()) return;
    b = full.available ? full : { ...b, ohlc: { ...b.ohlc, reason: full.reason || "原因不明" } };
    show();
    loadEvents();                    // 过去的除息日随这一次的日线回来，再问一次（只读本机，不多打外站）
  }
}

// 日线图上方与下方的说明：两个来源、有几根是完整 K 线、开高低为什么没有
function barsNote(b) {
  const bars = b.bars || [], o = b.ohlc || {};
  const nFull = bars.filter((r) => isNum(r.open) && isNum(r.high) && isNum(r.low)).length;
  const src = o.source && o.source !== b.source ? `收盘与成交量 ${b.source || ""}，开高低 ${o.source}` : (b.source || "");
  const kind = nFull === bars.length ? "日 K 线：实体 = 开盘 → 收盘，影线 = 最低 ~ 最高，收高于开为绿、低于开为红"
    : nFull > 0 ? `${nFull} 根是日 K 线（实体 = 开盘 → 收盘，带影线），其余 ${bars.length - nFull} 根没有开高低、画成前收 → 收盘的无影线柱`
      : "每根 = 前一日收盘 → 当日收盘，涨绿跌红，没有影线（不是完整 K 线）";
  const notes = [];
  if (!nFull && o.reason === "pending") {
    notes.push(h("p", { class: "note" }, "开盘 / 最高 / 最低还在取（要排 Yahoo 的限速），先画收盘对前收的涨跌柱，取到了自动换成 K 线。"));
  } else if (!nFull) {
    const why = o.reason === "rate_limited" ? `Yahoo 限流${isNum(o.retry_after_sec) ? `，约 ${num(o.retry_after_sec, 0)} 秒后重开本页再试` : ""}`
      : o.reason === "queue_timeout" ? "排队超过 60 秒：本机自己给 Yahoo 限了速、一次要的太多，不是被拒绝；重开本页再试"
        : o.reason === "index_not_supported" ? "指数票暂不取开高低"
          : o.reason === "no_bar_matched" ? "取到了，但没有一根的收盘与日线对得上" : (o.reason || "原因不明");
    notes.push(h("p", { class: "callout warn" }, `开盘 / 最高 / 最低没取到（${why}），本图退回收盘对前收的涨跌柱。`));
  } else if (o.close_mismatch || o.missing) {
    notes.push(h("p", { class: "note" }, `${(o.close_mismatch || 0) + (o.missing || 0)} 根没拼上开高低：`
      + `${o.missing || 0} 根 ${o.source} 没有这一天，${o.close_mismatch || 0} 根两个源的收盘相差超过 ${num((o.close_tol || 0) * 100, 1)}%（口径不同，不硬拼）。`));
  }
  const sub = `最近 ${bars.length} 个交易日（${src}）；${kind}；滚轮可缩放。水平与 ±1σ 带只是今天的，历史水平叠其后价格的图在检验冻结前不提供（见口径页）`;
  return { sub, notes };
}

// 价格页事件标记的图下说明：图例、接下来、判不了的原因、没画上的事件、怎么读。文字由服务端给，这里只排版
function eventNotes(ev) {
  const K = ev.kinds || {};
  const md = (s) => String(s || "").slice(5);
  const chipOf = (it) => h("span", { class: "chip", title: it.detail }, `${md(it.date)} ${it.letter} ${it.name}`);
  const out = [h("p", { class: "note" }, "K 线底下的小方块是排了期的事件（同一天几件合成一块，财报那块是强调色）：",
    Object.values(K).map((k) => `${k.letter} ${k.name}`).join(" · "), "。鼠标移到那一根看详情。")];
  const up = ev.upcoming || [];
  out.push(h("p", { class: "note" }, `接下来（到 ${ev.horizon}）：`, ...(up.length ? up.map(chipOf) : ["这几类事件都没有排期"])));
  const st = ev.status || {};
  const warns = [];
  for (const k of ["earnings", "exdiv", "macro"]) {
    const s = st[k] || {};
    if (s.ok === false) warns.push(`${k === "macro" ? "宏观发布" : K[k]?.name}：${s.reason_zh || s.reason}`);
    for (const n of [s.gap_note, s.stale_note, s.horizon_note]) if (n) warns.push(n);
  }
  if (st.earnings?.ok === false && st.exdiv?.ok === false && st.earnings.reason === st.exdiv.reason) warns.splice(0, 2, `财报 / 除息：${st.earnings.reason_zh || st.earnings.reason}`);
  const un = ev.unplaced || [];
  if (un.length) warns.push(`${un.length} 件事落在图的日期范围里、但那天没有 K 线（休市或日线缺这一根），没画：${un.map((it) => `${it.date} ${it.name}`).join("、")}`);
  const bad = Object.keys(ev.unreadable || {});
  if (bad.length) warns.push(`${bad.length} 份扫描结果读不了（${bad.join("、")}），那几天的财报 / 除息记录跳过了`);
  if (warns.length) out.push(h("ul", { class: "note" }, warns.map((w) => h("li", {}, w))));
  const notes = Object.values(ev.notes || {});
  if (notes.length) out.push(h("details", { class: "note" }, h("summary", {}, "这些标记怎么读"), h("ul", {}, notes.map((n) => h("li", {}, n)))));
  return out;
}
