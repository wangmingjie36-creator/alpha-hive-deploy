// 标的「价格」页 · 价格档成交分布（volume profile；v0.45.835 第一期 1 分钟线，v0.45.837 第二期加 5 / 60 分钟线）。
//
// 口径全在服务端 `alphabot/volume_profile.py`（坏 K 线判据、逐日对账、分档、POC / 价值区 / HVN / LVN 阈值），
// 常量随返回值的 `rules` 来，这里只排版、不写死数字。原因码只翻译服务端给的 `reason_labels` / `day_reason_labels`。
// 不自动刷新、没有定时器：被限流就写明，等用户点「重新拉取」（服务端另有限频，过去的日子取到一次就不再取）。
import { api, tickerSignal, h, num, isNum, panel, seg, fill, table, pref, setPref } from "../lib.js";
import { strikeBars, C } from "../charts.js";

const WINDOW_KEY = "price.profile.window";
const volFmt = (v) => (!isNum(v) ? "—" : v >= 1e8 ? `${num(v / 1e8, 2)} 亿` : v >= 1e4 ? `${num(v / 1e4, v >= 1e6 ? 0 : 1)} 万` : num(v, 0));
const WHERE = { in_va: "在价值区内", above_va: "在价值区上方", below_va: "在价值区下方" };
// 窗口键与 `volume_profile.WINDOWS` 一致（测试核对）；按钮要在数据回来前就画，所以这里列一份
const WINDOW_OPTS = [["5d", "近 5 日"], ["20d", "近 20 日"], ["2mo", "近 2 个月"], ["100d", "近 100 日"]];
const IV_NAME = { "1m": "1 分钟", "5m": "5 分钟", "60m": "60 分钟" };
const LOADING = { "5d": "约几秒", "20d": "分几段取，约十几秒", "2mo": "两段 5 分钟线，约十几秒", "100d": "一段 60 分钟线，约几秒" };

export async function profilePanel(host, t, routeAlive) {
  const alive = () => routeAlive() && host.isConnected;
  let win = pref(WINDOW_KEY, "5d");
  if (!WINDOW_OPTS.some(([k]) => k === win)) win = "5d";
  const draw = async () => {
    const sw = seg(WINDOW_OPTS, win, (v) => { win = v; setPref(WINDOW_KEY, v); draw(); }, "分布窗口");
    fill(host, panel("价格档成交分布", { right: sw, sub: `加载中（第一次打开要从 Yahoo 取，${LOADING[win] || "约十几秒"}）…` }));
    let p;
    try { p = await api(`/api/volume-profile/${encodeURIComponent(t)}?window=${encodeURIComponent(win)}`, { signal: tickerSignal(t) }); } catch (e) { p = { available: false, reason: e?.message || "请求失败" }; }
    if (!alive()) return;
    fill(host, render(p, sw, draw));
  };
  draw();
}

function render(p, sw, again) {
  const R = p.rules || {};
  const labels = p.reason_labels || {};
  const retryBtn = h("button", { type: "button", class: "btn", onclick: again }, "重新拉取");
  const ivName = IV_NAME[p.interval] || p.interval || "—";
  const nDays = Array.isArray(p.wanted_days) ? p.wanted_days.length : "—";
  const sub = `${nDays} 个交易日的 ${ivName}线（${p.source === "demo" ? "演示数据" : "Yahoo"}${p.includes_today === false ? "，只用收完的日子、不含今天" : ""}），`
    + "每根 K 线的量在它的最低 ~ 最高之间均匀摊到各价位";
  if (!p.available) {
    const why = labels[p.reason] || p.reason || "原因不明";
    const wait = p.reason === "rate_limited" && isNum(p.retry_after_sec) ? `，约 ${num(p.retry_after_sec, 0)} 秒后再点「重新拉取」` : "";
    // 跳变后只剩一两天时会落到这里（K 线太少）：照样说出跳变，否则人只看到「K 线太少」不知道为什么
    const jump = p.jump ? [h("p", { class: "note" }, `${p.jump[0]} → ${p.jump[1]} 价位跳了一大截（拆股、数据错或特大跳空），只能用 ${p.jump[1]} 起的日子。`)] : [];
    return panel("价格档成交分布", { right: sw, sub },
      h("p", { class: "callout warn" }, `分布算不出：${why}${wait}。`), ...jump, retryBtn, ...(p.days ? [dayTable(p)] : []));
  }
  const c = C();
  const el = h("div", { class: "chart tall" });
  const levels = [
    { value: p.poc, label: `POC ${num(p.poc)}`, color: c.clay, type: "solid" },
    { value: p.vah, label: `VAH ${num(p.vah)}`, color: c.ink3 },
    { value: p.val, label: `VAL ${num(p.val)}`, color: c.ink3, pos: "insideEndBottom" },
    ...(p.hvn || []).map((x) => ({ value: x, label: `HVN ${num(x)}`, color: c.ink2, type: "dotted" })),
    ...(p.lvn || []).map((x) => ({ value: x, label: `LVN ${num(x)}`, color: c.neutral, type: "dotted" })),
  ];
  // 相距不到 1.5 档的几条线只留一个合并的标签（线照画）：VAL 149 与 HVN 148.5 这种挨着的，
  // 通用的避让会把一个标签挪到图左侧、压在横条上看不清（2026-11-30 NVDA 实测）
  levels.sort((a, b) => a.value - b.value);
  for (let i = 0; i < levels.length;) {
    let j = i + 1;
    while (j < levels.length && levels[j].value - levels[j - 1].value < 1.5 * p.step) j++;
    if (j - i > 1) {
      const all = levels.slice(i, j).map((x) => x.label).join(" · ");
      levels.slice(i, j).forEach((x, k) => { x.label = k === 0 ? all : ""; });
    }
    i = j;
  }
  const rows = (p.bins || []).map((b) => ({ ...b, strike: b.mid }));
  const notes = [];
  if (p.partial) {
    const why = labels[p.partial.reason] || p.partial.reason;
    notes.push(h("p", { class: "callout warn" }, `有几天没取到（${why}${isNum(p.partial.retry_after_sec) ? `，约 ${num(p.partial.retry_after_sec, 0)} 秒后可再拉` : ""}），`
      + `分布只用了 ${p.n_days_used} / ${p.n_days_wanted} 天。`, retryBtn));
  } else if (p.n_days_used < p.n_days_wanted) {
    notes.push(h("p", { class: "callout warn" }, `分布只用了 ${p.n_days_used} / ${p.n_days_wanted} 天，其余几天的原因见下表。`));
  }
  if (p.lookback_cut) notes.push(h("p", { class: "note" }, `Yahoo 的${ivName}线只能取到约 ${p.lookback_cal_days ?? R.lookback_cal_days} 个日历日以内，窗口被截短了。`));
  if (p.jump) notes.push(h("p", { class: "callout warn" }, `${p.jump[0]} → ${p.jump[1]} 价位跳了一大截（拆股、数据错或特大跳空），只用 ${p.jump[1]} 起的日子。`));
  if (p.calendar_note) notes.push(h("p", { class: "note" }, `交易日历读不了（${p.calendar_note}），按工作日判的哪几天开市。`));
  const summary = h("div", { class: "levels" },
    card("POC（成交最多的价位）", num(p.poc), `档宽 ${stepText(p.step)}`),
    card(`价值区 VAL ~ VAH（${num((R.value_area || 0) * 100, 0)}% 成交）`, `${num(p.val)} ~ ${num(p.vah)}`,
      // 含今天的窗口（1 分钟线）里它是今天盘中最后一根收完的 K 线，不是收盘价
      isNum(p.last_price) ? `${p.includes_today ? "最新价" : "最近收盘"} ${num(p.last_price)}，${WHERE[p.where] || "—"}` : "—"),
    card("上方最近", `HVN ${lv(p.nearest_hvn?.above)} · LVN ${lv(p.nearest_lvn?.above)}`, "HVN = 成交密集，LVN = 成交稀疏"),
    card("下方最近", `HVN ${lv(p.nearest_hvn?.below)} · LVN ${lv(p.nearest_lvn?.below)}`, `进分布的 K 线 ${num(p.n_bars, 0)} 根`));
  const out = panel("价格档成交分布", { right: sw, sub }, summary, glossary(p, R), el, ...notes, dayTable(p), readNotes(p));
  requestAnimationFrame(() => {
    if (!el.isConnected) return;
    const s = (name, color, pick) => ({ name, color, value: (r) => (pick(r) ? r.volume : null) });
    strikeBars(el, {
      rows, spot: p.last_price, levels, fmt: volFmt, yLabel: "价位",
      series: [
        s("POC", c.clay, (r) => r.kind === "poc"),
        s("价值区内", c.ink2, (r) => r.in_va && r.kind !== "poc"),
        s("价值区外", c.lineStrong, (r) => !r.in_va && r.kind !== "poc"),
      ],
    });
  });
  return out;
}

const lv = (x) => (isNum(x) ? num(x) : "—");
// 读数卡下面常显的名词说明（用户 2026-12-01 要的：图上 POC / VAH / VAL / HVN / LVN 一眼看懂，不必翻到底下「怎么读」）。
// 「支撑 / 阻力」「一穿而过」是业内说法，本系统没检验过——照写出来，不当结论
function glossary(p, R) {
  const li = (k, v) => h("li", {}, h("b", {}, k), `：${v}`);
  return h("div", { class: "note" }, h("ul", {},
    li("POC", "这段时间成交最多的那一档价位（图上黄色那条）。"),
    li("价值区（VAL ~ VAH）", `从 POC 往上下两边扩、直到覆盖 ${num((R.value_area || 0) * 100, 0)}% 成交量的价格区间。`),
    li(`VAH（价值区上沿，现在 ${num(p.vah)}）`, "Value Area High，图上的虚线。价格在它上面 = 比这段时间大部分成交发生的价位都高。"),
    li(`VAL（价值区下沿，现在 ${num(p.val)}）`, "Value Area Low，图上的虚线。价格在它下面 = 比这段时间大部分成交发生的价位都低。"),
    li("HVN（成交密集区）", "成交特别多的价位，业内常把它当支撑或阻力看。"),
    li("LVN（成交稀疏区）", "两个密集区之间成交很少的价位，业内常说价格走到这里容易一穿而过。")),
    h("p", {}, "「支撑 / 阻力」「一穿而过」是业内说法，本系统没检验过价格到了这些位置会怎么走。"));
}
// 档宽是 {1, 2, 2.5, 5} × 10^k：按它自己的小数位写（固定 0 / 2 位会把 2.5 写成 3、0.025 写成 0.03）
const stepText = (s) => (isNum(s) ? num(s, Math.min(4, (String(s).split(".")[1] || "").length)) : "—");
// 与「水平」子页的读数卡同一套样式（.levels / .level）
function card(label, value, sub) {
  return h("div", { class: "level" }, h("div", { class: "k" }, label), h("div", { class: "v" }, value),
    sub ? h("div", { class: "d" }, sub) : null);
}

function dayTable(p) {
  const dl = p.day_reason_labels || {};
  const rows = p.days || [];
  return h("details", { class: "note" }, h("summary", {}, `逐日明细（${rows.filter((d) => d.used).length} / ${rows.length} 天进了分布）`),
    table([
      { label: "日期", render: (d) => d.date },
      { label: "进分布", render: (d) => (d.used ? "是" : "否") },
      { label: "剔掉的累计值 K 线", cls: "r", render: (d) => (isNum(d.cumulative) ? num(d.cumulative, 0) : "—") },
      { label: "缺量 K 线", cls: "r", render: (d) => (isNum(d.no_volume) ? num(d.no_volume, 0) : "—") },
      { label: p.open_excluded === false ? "开盘那根（已计入）" : "开盘那根（未计入）", cls: "r", render: (d) => volFmt(d.open_volume) },
      { label: "合计 ÷ 日线", cls: "r", render: (d) => (isNum(d.ratio) ? num(d.ratio, 2) : d.used ? "未对账" : "—") },
      { label: "说明", render: (d) => (d.reason ? dl[d.reason] || d.reason : d.used && !isNum(d.ratio) ? "今天还没收盘 / 日线没有这一天" : "") },
    ], rows));
}

function readNotes(p) {
  const R = p.rules || {};
  return h("details", { class: "note" }, h("summary", {}, "怎么读、哪些是估算"),
    h("p", {}, "横条越长，这段时间在那个价位成交的股数越多。POC 是量最大的一档；价值区是从 POC 往两边扩、直到覆盖 "
      + `${num((R.value_area || 0) * 100, 0)}% 成交量的那段；HVN 是平滑后的局部峰（≥ 中位数 × ${R.hvn_x}），LVN 是两个峰之间的低谷（≤ 中位数 × ${R.lvn_x}）。`
      + "区间两端本来就稀，不算 LVN。"),
    h("p", {}, "是估算：Yahoo 不给逐笔成交，只能把每根 K 线的量在它的最低 ~ 最高之间平均摊开。K 线越粗摊得越平："
      + "60 分钟线的分布比 1 分钟线钝，峰谷都会被抹平一些。"),
    h("p", {}, `坏数据：Yahoo 盘中线里个别 K 线记的是当天到那一刻的累计成交量。这一根 ≥ 此前累计量的 ${R.cum_ratio} 倍就剔掉；`
      + (p.interval === "60m" ? "60 分钟线一天只有 7 根、收盘前那根常常真的很大，所以只在整天合计对不上日线时才这样判；" : "")
      + `剔完后一天的合计 ÷ 日线成交量（${p.daily_source || "日线"}）不在 ${R.recon_lo} ~ ${R.recon_hi} 之间的那天整天不用`
      + "（下限放得低：收盘集合竞价不在盘中线里，有的票完整一天也只有日线的一半左右）。"
      + "开盘头几分钟真放量恰好顶得上累计量时可能被误删一根，表里照数列出。"),
    p.open_excluded === false
      ? h("p", {}, `09:30 开盘那根计入了分布（占 ${isNum(p.open_share) ? num(p.open_share * 100, 1) + "%" : "—"}）：60 分钟线的开盘那根是整整一小时，`
        + "扔了偏差更大；其中开盘集合竞价那一下可能混进了盘前的量（待验证）。")
      : h("p", {}, `09:30 开盘那根不进分布（这几天合计 ${volFmt(p.open_volume_excluded)}，占 ${isNum(p.open_share) ? num(p.open_share * 100, 1) + "%" : "—"}）：`
        + "它可能是开盘集合竞价，也可能混进了盘前的量，Yahoo 盘前分钟线的量全是 0，没法核对（待验证）。"),
    h("p", {}, "只展示：不进评分、不进账本。HVN / LVN 阈值是主观常数，价格到了 HVN / LVN 会不会停、会不会加速，没有检验过。"));
}
