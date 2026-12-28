// 相对 SPY 强弱线（v0.45.839）：价格页日线下面一块。（个股 ÷ 起点）÷（SPY ÷ 起点）× 100，复权日线、按日期交集对齐。
// 另一个请求：取不到只在这一块写原因，不影响 K 线。文字（怎么读 / 没扣 β / 复权口径）由服务端给。
import { api, tickerSignal, h, num, isNum, panel, table, fill } from "../lib.js";
import { lines, C } from "../charts.js";

const signed = (v, unit = "%") => (isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}${num(Math.abs(v), 2)}${unit}` : "—");

export async function rsPanel(box, t, alive) {
  fill(box, panel("相对 SPY 强弱", {}, h("div", { class: "empty" }, "正在取复权日线（个股与 SPY）…")));
  let r;
  try { r = await api(`/api/relative-strength/${encodeURIComponent(t)}`, { signal: tickerSignal(t) }); } catch (e) { r = { available: false, reason: `exception:${e.message}` }; }
  if (!alive() || !box.isConnected) return;
  const reasons = r.reasons || {};
  if (!r.available) {
    let why = r.reason === "demo" ? "演示模式不取。" : (reasons[r.reason] || `取不到（${r.reason || "原因不明"}）`);
    // 服务端那句已带「稍后再打开这页」：有秒数时整句换掉，别接在后面说两遍
    if (r.reason === "rate_limited" && isNum(r.retry_after_sec)) why = `Yahoo 限流，约 ${num(r.retry_after_sec, 0)} 秒后再打开这页。`;
    if (r.fetch_reason) why += `（${r.fetch_reason}）`;
    if (r.reason === "too_short" && isNum(r.n)) why += `（现在 ${r.n} 天）`;
    const quiet = r.reason === "is_bench" || r.reason === "index_not_supported" || r.reason === "demo";
    fill(box, panel("相对 SPY 强弱", {}, h("p", { class: quiet ? "note" : "callout warn" }, why)));
    return;
  }
  const c = C();
  const pts = r.points || [];
  const el = h("div", { class: "chart short", role: "img", "aria-label": `${t} 对 SPY 的比值线，起点为 100` });
  const per = r.periods || [];
  const cols = [
    { label: "区间", render: (p) => (p.whole ? `整个窗口（${p.days} 个交易日）` : `近 ${p.days} 个交易日`) },
    { label: "起点", render: (p) => p.start, cls: "num" },
    { label: t, render: (p) => signed(p.stock_pct), cls: "num" },
    { label: "SPY", render: (p) => signed(p.bench_pct), cls: "num" },
    { label: "差（百分点）", render: (p) => h("b", {}, signed(p.diff_pp, "")), cls: "num" },
  ];
  const cnt = r.counts || {};
  const notes = [];
  const gaps = (cnt.stock_only || []).length + (cnt.bench_only || []).length;
  if (gaps) {
    notes.push(h("p", { class: "note" }, `窗口里有 ${gaps} 天只有一边有收盘（${t} 独有 ${(cnt.stock_only || []).length} 天、SPY 独有 ${(cnt.bench_only || []).length} 天），这些天不画、不补。`));
  }
  if ((cnt.forming_dropped || []).length) {
    notes.push(h("p", { class: "note" }, `${cnt.forming_dropped.join("、")} 还没收盘，不算进来（最近一个已收盘的交易日 ${r.last_completed}）。`));
  }
  if (r.completed_note) notes.push(h("p", { class: "callout warn" }, r.completed_note));
  const n = r.notes || {};
  fill(box, panel("相对 SPY 强弱", {
    sub: `${r.start} 到 ${r.end}，${r.n} 个交易日；起点 = 100。${n.read || ""}`,
  }, el,
  table(cols, per),
  ...notes,
  h("p", { class: "note" }, n.beta || ""),
  h("p", { class: "note" }, n.adjusted || "")));
  lines(el, {
    x: pts.map((p) => p.date),
    series: [{ name: `${t} ÷ SPY`, data: pts.map((p) => p.rs), color: c.ink }],
    hmarks: [{ value: 100, label: "起点 100", color: c.ink3 }],
    yFmt: (v) => num(v, 1),
  });
}
