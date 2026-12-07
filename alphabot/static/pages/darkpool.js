// 暗池（v0.45.857）：个股的场外成交（FINRA Reg SHO 每日）、卖空成交比例、每周真暗池（ATS）与其他场外、成交最多的几家暗池。
// 数都由 /api/darkpool/{代码} 算好（口径见帮助页 #/help/darkpool 与 alphabot/darkpool.py），这里只排版。
// 不自动刷新：日数据当晚才出、周数据一周一更；「刷新」按钮的请求量上限在服务端（取到不足一分钟不重取、失败冷却期内不发）。
import { api, h, num, isNum, panel, fill, loading, timeAgo, helpLink, table, setPref } from "../lib.js";
import { lines, release } from "../charts.js";

export const PREF_KEY = "darkpool.symbol";
const pct = (v, dp = 1) => (isNum(v) ? `${num(v, dp)}%` : "—");
// 股数：万 / 亿（FINRA 的量带小数——零股按比例记，这里取整显示）
function shares(v) {
  if (!isNum(v)) return "—";
  const a = Math.abs(v);
  if (a >= 1e8) return `${num(v / 1e8, 2)} 亿股`;
  if (a >= 1e4) return `${num(v / 1e4, a >= 1e6 ? 0 : 1)} 万股`;
  return `${num(v, 0)} 股`;
}
function kpi(k, v, sub) {
  return h("div", { class: "kpi" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v), sub ? h("div", { class: "small muted" }, sub) : null);
}
// 纵轴把参考线也包进来（自动缩放只看数据）
function span(vals) {
  const v = vals.filter(isNum);
  if (!v.length) return {};
  const lo = Math.min(...v), hi = Math.max(...v), pad = Math.max((hi - lo) * 0.1, 2);
  return { yMin: Math.max(0, Math.floor(lo - pad)), yMax: Math.min(100, Math.ceil(hi + pad)) };
}

export async function renderDarkpool(app, sym, routeAlive) {
  const host = h("div", {});
  fill(app, host);
  const alive = () => routeAlive() && host.isConnected;
  const charts = [];
  let busy = false, last = null;

  function go(v) {
    const s = String(v || "").trim().toUpperCase().replace(/[-/]/g, ".");
    if (s && s !== sym) location.hash = `#/darkpool/${encodeURIComponent(s)}`;
  }

  function head() {
    const input = h("input", { class: "sel", placeholder: "代码", value: sym, "aria-label": "股票代码", style: { width: "96px", textTransform: "uppercase" } });
    return h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "暗池", h("span", { class: "sub" }, `${sym} · FINRA 场外 / 暗池成交`)), helpLink("darkpool")),
      h("form", { class: "controls", onsubmit: (e) => { e.preventDefault(); go(input.value); } },
        input, h("button", { class: "btn", type: "submit" }, "查看"),
        h("button", { class: "btn", type: "button", disabled: busy, onclick: () => load(true) }, busy ? "刷新中…" : "刷新")));
  }

  async function load(refresh) {
    busy = true;
    if (last) draw(last);
    let r;
    try {
      r = await api(`/api/darkpool/${encodeURIComponent(sym)}${refresh ? "?refresh=1" : ""}`);
    } catch (e) {
      if (!alive()) return;
      busy = false;
      fill(host, head(), h("div", { class: "empty err" }, `暗池数据取不到：${e.message}`));
      return;
    }
    if (!alive()) return;
    busy = false;
    last = r;
    if (r.available) setPref(PREF_KEY, r.symbol);     // 查不到的代码不记：否则下次点「暗池」又回到那张空页
    draw(r);
  }

  const failNote = (f, what) => (f ? h("p", { class: "callout warn" },
    `${what}${f.reason_zh || f.reason || "取不到"}${f.detail ? `（${f.detail}）` : ""}${isNum(f.retry_after_sec) && f.retry_after_sec > 0 ? `，约 ${num(f.retry_after_sec, 0)} 秒后可再试` : ""}`) : null);

  function draw(r) {
    charts.splice(0).forEach(release);
    if (!r.available) {
      fill(host, head(), panel(null, {}, h("div", { class: "empty" }, `${r.symbol} 没有可显示的暗池数据。`),
        r.reason_zh ? h("p", { class: "callout warn" }, `原因：${r.reason_zh}`) : null,
        failNote(r.daily?.failed, "每日数据："), failNote(r.weekly?.failed, "每周数据：")));
      return;
    }
    const scrollY = window.scrollY;
    const d = r.daily || {}, w = r.weekly || {}, cov = r.coverage, rs = r.reasons || {};
    const ld = d.latest, lo = d.latest_offex, lw = w.latest;
    const avgNote = (v, n) => `近 ${r.rules.avg_days} 日均 ${pct(v)}${isNum(n) && n < r.rules.avg_days ? `（其中 ${n} 天有数）` : ""}`;

    const kpis = h("div", { class: "kpis" },
      kpi("场外成交占比（Reg SHO 口径）", pct(lo?.offex_pct), lo ? `${lo.date} · ${avgNote(d.avg_offex_pct, d.avg_offex_n)}` : "没有能算占比的日子"),
      kpi("卖空成交比例", pct(ld?.short_pct), ld ? `${ld.date} · ${avgNote(d.avg_short_pct, d.avg_short_n)}` : null),
      kpi("真暗池（ATS）占比", pct(lw?.ats_pct), lw ? `${lw.week} 那周 · ${lw.published} 公布` : "还没有已公布的周数据"),
      kpi("全部场外占比（周）", pct(isNum(lw?.ats_pct) && isNum(lw?.otc_pct) ? lw.ats_pct + lw.otc_pct : null),
        lw ? `暗池 ${pct(lw.ats_pct)} + 其他场外 ${pct(lw.otc_pct)}` : null));

    const covNote = cov ? h("p", { class: "small muted" },
      `日数据只是场外的一部分：${cov.week} 那周日数据五天合计 ${shares(cov.daily_sum)}，周数据的全部场外是 ${shares(cov.weekly_offex)}，`
      + `日数据只覆盖了 ${pct(cov.pct, 0)}（这只票自己现算）。所以每日的占比看趋势，别当成全部场外的比例。`) : null;

    // 每日走势
    const rows = d.rows || [];
    let dailyPanel;
    if (!rows.length) {
      dailyPanel = panel("每日：场外成交占比与卖空成交比例", {}, h("div", { class: "empty" }, "没有每日数据。"), failNote(d.failed, ""));
    } else {
      const el = h("div", { class: "chart", role: "img", "aria-label": `${r.symbol} 近 ${rows.length} 个交易日的场外成交占比与卖空成交比例` });
      const bad = rows.filter((x) => !isNum(x.offex_pct));
      const why = {};
      bad.forEach((x) => { const k = x.pct_reason || "?"; why[k] = (why[k] || 0) + 1; });
      dailyPanel = panel("每日：场外成交占比与卖空成交比例", {
        sub: `FINRA Reg SHO 日数据，最近 ${rows.length} 个交易日 · 取于 ${timeAgo(d.age_sec) || "刚刚"}`,
      }, el,
      bad.length ? h("p", { class: "small muted" }, `有 ${bad.length} 天场外占比没画：`
        + Object.entries(why).map(([k, n]) => `${rs[k] || k}（${n} 天）`).join("；")) : null,
      failNote(d.failed, "这次刷新失败、显示的是之前取到的："),
      failNote(r.volume?.failed, "全市场成交量（Yahoo）："),
      covNote);
      requestAnimationFrame(() => {
        if (!el.isConnected) return;
        const a = rows.map((x) => x.offex_pct), b = rows.map((x) => x.short_pct);
        charts.push(lines(el, { x: rows.map((x) => x.date.slice(5)),
          series: [{ name: "场外成交占比", data: a }, { name: "卖空成交比例（占 Reg SHO 量）", data: b, dash: true }],
          yFmt: (v) => `${num(v, 0)}%`, ...span([...a, ...b]) }));
      });
    }

    // 每周三分
    const wr = w.rows || [];
    let weeklyPanel;
    if (!wr.length) {
      weeklyPanel = panel("每周：真暗池 / 其他场外 / 交易所", {}, h("div", { class: "empty" }, "没有每周数据。"), failNote(w.failed, ""));
    } else {
      const el = h("div", { class: "chart", role: "img", "aria-label": `${r.symbol} 每周真暗池与其他场外成交占全市场的比例` });
      const tbl = table([
        { label: "那周（周一）", render: (x) => h("span", {}, x.week, h("span", { class: "sub" }, x.published ? ` · ${x.published} 公布` : "")) },
        { label: "真暗池（ATS）", cls: "r", render: (x) => h("span", {}, h("b", {}, pct(x.ats_pct)), h("span", { class: "sub" }, ` ${shares(x.ats)}`)) },
        { label: "其他场外", cls: "r", render: (x) => h("span", {}, pct(x.otc_pct), h("span", { class: "sub" }, ` ${shares(x.otc)}`)) },
        { label: "交易所", cls: "r", render: (x) => pct(x.exch_pct) },
        { label: "全市场", cls: "r", render: (x) => (isNum(x.cons) ? shares(x.cons) : h("span", { class: "muted", title: rs[x.pct_reason] || "" }, rs[x.pct_reason] || "—")) },
        { label: "暗池平均每笔", cls: "r", render: (x) => (isNum(x.ats) && x.ats_trades ? `${num(x.ats / x.ats_trades, 0)} 股` : "—") },
      ], wr.slice(-8).reverse());
      weeklyPanel = panel("每周：真暗池 / 其他场外 / 交易所", {
        sub: `FINRA OTC Transparency · 最新一周 ${lw?.week || "—"}（${lw?.tier || ""}，${lw?.published || "—"} 公布）· 晚 3~5 周 · 取于 ${timeAgo(w.age_sec) || "刚刚"}`,
      }, el, tbl, failNote(w.failed, "这次刷新失败、显示的是之前取到的："));
      requestAnimationFrame(() => {
        if (!el.isConnected) return;
        const a = wr.map((x) => x.ats_pct), b = wr.map((x) => (isNum(x.ats_pct) && isNum(x.otc_pct) ? x.ats_pct + x.otc_pct : null));
        charts.push(lines(el, { x: wr.map((x) => x.week.slice(5)),
          series: [{ name: "真暗池（ATS）", data: a }, { name: "全部场外（暗池 + 其他）", data: b, dash: true }],
          yFmt: (v) => `${num(v, 0)}%`, ...span([...a, ...b]) }));
      });
    }

    // 逐家暗池
    const v = w.venues;
    let venuePanel = null;
    if (v) {
      venuePanel = !v.available
        ? panel("成交最多的几家暗池", {}, h("div", { class: "empty" }, `${v.week} 那周的逐家数据没有：${v.reason_zh || v.failed?.reason_zh || "取不到"}`))
        : panel("成交最多的几家暗池", { sub: `${v.week} 那周 · 共 ${v.count} 家 · 各家相加 = 暗池合计 ${shares(v.total)}（已核对）` },
          table([
            { label: "暗池", render: (x) => h("span", {}, h("b", {}, x.name), h("span", { class: "sub" }, ` ${x.mpid || ""}`)) },
            { label: "占这只票暗池量", cls: "r", render: (x) => pct(x.pct) },
            { label: "股数", cls: "r", render: (x) => shares(x.shares) },
            { label: "笔数", cls: "r", render: (x) => (isNum(x.trades) ? num(x.trades, 0) : "—") },
            { label: "平均每笔", cls: "r", render: (x) => (isNum(x.avg_size) ? `${num(x.avg_size, 0)} 股` : "—") },
          ], v.top),
          v.rest_shares > 0 ? h("p", { class: "small muted" }, `其余 ${v.count - v.top.length} 家合计 ${shares(v.rest_shares)}。`) : null);
    }

    fill(host, head(), kpis, dailyPanel, weeklyPanel, venuePanel,
      panel("怎么读", {}, h("ul", { class: "small" }, ...(r.caveats || []).map((c) => h("li", {}, c)))),
      h("p", { class: "note small muted" }, r.disclaimer));
    window.scrollTo(0, scrollY);
  }

  fill(host, head(), loading());
  await load(false);
}
