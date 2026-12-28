"""标的页在 node 里真跑一遍（v0.45.883）：假 DOM、假 ECharts、可控的接口返回，跑的是仓库里的真页面代码。

为什么要有：页面此前只有静态断言（「源码里有没有这个字符串」）和 `node --check`，两样都看不出「变量还没初始化就用了」
「按钮的高亮不跟着走」这类只有跑起来才露馅的错——写这一版时盘中图就因为变量撞名整张画不出来，语法检查是绿的。

假 ECharts 的 `setOption` 照真的来：series 按下标合并。原先整个换掉，`charts.js` 画完再补一次标签时把数据冲没了，
「链到了之后 K 线变空」这种错就看不见（v0.45.883 复查查出）。

每组回答一句「谁会红」：
  · 期权链卡着 / 拿不到时，价格、资金、账户三个子页照常画，子页导航一直在（`TestChainlessTabs`）；
  · 期权链晚到：今日水平补画上去，用户已经缩放的范围不丢（同上）；
  · 靠期权链的子页失败时能换到别的子页；「重新拉取」期间旧内容留着（`TestChainTabs`）；
  · 等链的时候乱点：按钮保持灰色、同一只票只发一个请求、换票取消上一只的、过期的重画不盖掉新页面（`TestWhileWaiting`）；
  · 资金页切走再切回：高亮与图都跟着变（`TestFlowTierButtons`）；
  · 盘中图：没有期权链也画，链到了补水平（`TestMinuteChart`）；
  · 卖权子页的财报那一格（`TestSellEarnings`）；
  · 期指页写明合约是推的、成交榜估不出来写「—」、接货页写明是盘中文件（`TestOtherPages`）；
  · 本机存着认不出的旧选项时，页面照常打开（`TestStoredChoices`）。

node 缺失 ⇒ **红**（不 skip：skip 会把「这条没验」渲染成「这条没问题」）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "alphabot" / "static"

# 页面从 app.js 只借这几样；真 app.js 一 import 就开始路由，所以换成桩
_APP_STUB = """
export const state = { meta: { settings: { favorites: [] }, session: { date_et: "2026-12-24" },
  watchlist: { watchlist: ["NVDA", "XOM"], favorites: [], indices: ["_SPX"], tickers: ["NVDA", "XOM"], index_labels: { _SPX: "SPX" } } } };
export function tickers() { return state.meta.watchlist.tickers; }
export async function refreshMeta() {}
export function canonTicker(x) { return x; }
export function go() {}
"""

_DOM = r"""
class Node { constructor() { this.parentNode = null; }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === document.body; } }
class Text extends Node { constructor(s) { super(); this.data = s; } get textContent() { return this.data; } }
class El extends Node {
  constructor(tag) { super(); this.tagName = String(tag).toUpperCase(); this.childNodes = []; this.attrs = {}; this.on = {}; this.style = {}; this.dataset = {}; this.className = ""; this.clientWidth = 900; this.disabled = false; }
  get children() { return this.childNodes.filter((n) => n instanceof El); }
  get classList() { const me = this; const list = () => me.className.split(/\s+/).filter(Boolean);
    return { add: (c) => { if (!list().includes(c)) me.className = [...list(), c].join(" "); }, remove: (c) => { me.className = list().filter((x) => x !== c).join(" "); }, contains: (c) => list().includes(c) }; }
  append(...ns) { for (let n of ns) { if (!(n instanceof Node)) n = new Text(String(n)); if (n.parentNode) n.parentNode.childNodes = n.parentNode.childNodes.filter((x) => x !== n); n.parentNode = this; this.childNodes.push(n); } }
  replaceChildren(...ns) { this.childNodes.forEach((n) => { n.parentNode = null; }); this.childNodes = []; this.append(...ns); }
  setAttribute(k, v) { this.attrs[k] = String(v); } getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; } removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(t, f) { (this.on[t] ||= []).push(f); }
  click() { if (this.disabled || "disabled" in this.attrs) return; (this.on.click || []).forEach((f) => f({ target: this, preventDefault() {} })); }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(s) { this.replaceChildren(new Text(String(s))); }
  querySelectorAll() { return []; } querySelector() { return null; } focus() {}
  walk(f) { const out = []; const go = (n) => { if (n instanceof El) { if (f(n)) out.push(n); n.childNodes.forEach(go); } }; go(this); return out; }
}
globalThis.Node = Node;
globalThis.document = { body: new El("body"), documentElement: new El("html"), createElement: (t) => new El(t), createTextNode: (s) => new Text(s) };
const store = new Map();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) } });
globalThis.window = globalThis;
globalThis.getComputedStyle = () => ({ getPropertyValue: (n) => n });
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.requestAnimationFrame = (f) => setImmediate(f);
globalThis.addEventListener = () => {};
// 假 ECharts：记下每次画了什么；缩放由测试经 `zoomTo` 改，getOption 如实回
const charts = [];
globalThis.echarts = { registerTheme() {}, init(el) {
  const ch = { el, opt: {}, disposed: false, zoom: null,
    setOption(o) { const old = this.opt.series || [], add = o.series;
      this.opt = { ...this.opt, ...o, ...(add ? { series: Array.from({ length: Math.max(old.length, add.length) }, (_, i) => ({ ...old[i], ...add[i] })) } : {}) };
      const z = o.dataZoom && [].concat(o.dataZoom)[0]; if (z && z.start !== undefined) this.zoom = { start: z.start, end: z.end }; },
    getOption() { if (this.disposed) throw new Error("disposed"); return { ...this.opt, dataZoom: [this.zoom || { start: 0, end: 100 }] }; },
    convertToPixel: () => 0, dispose() { this.disposed = true; }, on() {}, resize() {}, isDisposed() { return this.disposed; } };
  charts.push(ch); return ch; } };
const shown = () => charts.filter((c) => !c.disposed && c.el.isConnected);
const marks = (ch) => (ch.opt.series || []).flatMap((s) => (s.markLine?.data || [])).map((d) => (Array.isArray(d) ? "" : d.label?.formatter)).filter((x) => typeof x === "string");
// 接口：`routes[前缀]` 是函数，返回对象（立刻）或 Promise（由测试决定什么时候好）
const routes = {}, calls = [];
const aborted = [];
globalThis.fetch = async (path, init) => { calls.push(String(path));
  const k = Object.keys(routes).filter((p) => String(path).startsWith(p)).sort((a, b) => b.length - a.length)[0];
  let open = true;                                    // 已经回来的请求再取消没有作用（与浏览器一致）
  const cut = new Promise((_, no) => init?.signal?.addEventListener("abort", () => { if (open) { aborted.push(String(path)); no(new Error("aborted")); } }));
  let body;
  try { body = k ? await Promise.race([routes[k](String(path)), cut]) : { available: false, reason: "test_stub" }; } finally { open = false; }
  const status = body?.__status || 200;               // `{ __status: 500, error }` = 服务端出错；路由函数抛错 = 连不上
  return { ok: status === 200, status, json: async () => body }; };
const points = (ch) => Object.fromEntries((ch.opt.series || []).map((s) => [s.name, (s.data || []).filter((x) => x !== "-" && x !== null).length]));   // 画得出来的点数
const later = () => { let done; const p = new Promise((r) => { done = r; }); return { p, done }; };
const settle = async (n = 40) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };
const root = document.createElement("main"); document.body.append(root);
const byText = (tag, t) => root.walk((e) => e.tagName === tag && e.textContent === t);
const starts = (tag, t) => root.walk((e) => e.tagName === tag && e.textContent.startsWith(t));
const tabNames = () => root.walk((e) => e.className === "tabs").flatMap((n) => n.children.map((a) => a.textContent));
const LIVE = { data_available: true, ticker: "NVDA", underlying_price: 100, underlying_price_source: "cboe_close", payload_last_trade_time: "2026-12-24T12:59:59",
  iv30: 40, cache_age_sec: 1, band_pct: 0.2, expected_move: { monthly: { lo: 90, hi: 110, expiry: "2027-01-22" } },
  views: { le_45dte: { strikes: [], zero_gamma: { nearest: 96.5, sign_at_spot: "positive", crossings: [] }, majors: { net_major_pos_strike: 105, net_major_neg_strike: 95 } } } };
const FAIL = { data_available: false, reason: "stale_vintage", ticker: "NVDA" };
const BARS = { available: true, source: "twelve_data", ohlc: { available: true, source: "yfinance" },
  bars: ["2026-12-21", "2026-12-22", "2026-12-23"].map((date, i) => ({ date, open: 99 + i, high: 102 + i, low: 98 + i, close: 100 + i, volume: 1000 })) };
const EVENTS = { available: true, on_chart: [{ date: "2026-12-22", items: [{ kind: "exdiv", name: "除息", letter: "D", date: "2026-12-22", detail: "x" }] }],
  upcoming: [], status: {}, kinds: { exdiv: { name: "除息", letter: "D" } }, notes: {}, horizon: "2027-02-07" };
const say = (o) => { console.log("OUT " + JSON.stringify(o)); process.exit(0); };
"""


def _run(tmp_path: Path, scenario: str) -> dict:
    node = shutil.which("node")
    assert node, "需要 node 来真跑标的页；本机 / CI 都应有 node"
    site = tmp_path / "static"
    (site / "pages").mkdir(parents=True)
    # 逐个读写（不用 copytree）：选测登记表靠审计钩子量「谁读了谁」
    for p in [*STATIC.glob("*.js"), *(STATIC / "pages").glob("*.js")]:
        (site / p.relative_to(STATIC)).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    (site / "app.js").write_text(_APP_STUB, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    run = tmp_path / "run.mjs"
    run.write_text(_DOM + '\nconst { renderTicker } = await import("./static/pages/ticker.js");\n' + scenario, encoding="utf-8")
    r = subprocess.run([node, str(run)], capture_output=True, text=True, timeout=60)
    lines = [x for x in r.stdout.splitlines() if x.startswith("OUT ")]
    assert r.returncode == 0 and lines, (r.stderr or r.stdout)[-1500:]
    return json.loads(lines[-1][4:])


NINE = ["水平", "希腊值", "期限", "卖权", "溢价", "成交", "资金", "账户", "价格"]


class TestChainlessTabs:
    def test_price_draws_before_the_chain_and_survives_its_failure(self, tmp_path):
        """开盘头二十分钟：期权链要等半分钟、然后失败。此前整页先等它，K 线与子页导航都不出来。"""
        o = _run(tmp_path, """
const live = later(); routes["/api/live/"] = () => live.p; routes["/api/bars/"] = () => BARS;
renderTicker(root, "NVDA", "price", () => true);
await settle();
const waiting = { charts: shown().length, head: starts("DIV", "NVDA期权链读取中").length > 0, tabs: tabNames(), marks: marks(shown()[0]) };
live.done(FAIL); await settle();
say({ waiting, charts: shown().length, text: root.textContent, tabs: tabNames() });
""")
        w = o["waiting"]
        assert w["charts"] == 1 and w["head"] and w["tabs"] == NINE, "期权链还没回来，K 线与导航就该在了"
        assert not any(str(m).startswith(("ZG", "Major")) for m in w["marks"])
        assert o["charts"] == 1 and o["tabs"] == NINE
        assert "期权链现在拿不到" in o["text"] and "CBOE 的文件还停在上一个交易日" in o["text"] and "补不上此刻的水平" in o["text"]

    def test_levels_are_added_when_the_chain_arrives_and_zoom_is_kept(self, tmp_path):
        o = _run(tmp_path, """
const live = later(); routes["/api/live/"] = () => live.p; routes["/api/bars/"] = () => BARS;
routes["/api/price-events/"] = () => EVENTS;
renderTicker(root, "NVDA", "price", () => true);
await settle();
const before = points(shown()[0]);
shown()[0].zoom = { start: 40, end: 90 };
live.done(LIVE); await settle();
say({ n: shown().length, marks: marks(shown()[0]), zoom: shown()[0].zoom, before, after: points(shown()[0]), head: root.textContent.includes("正 gamma"), lives: calls.filter((c) => c.startsWith("/api/live/")).length });
""")
        assert o["n"] == 1, "重画要先释放旧图"
        assert o["before"] == o["after"] == {"日线": 3, "事件": 1, "成交量": 3}, "补水平那次重画不能把 K 线或事件标记弄丢"
        assert {"ZG 96.50", "Major+ 105", "Major− 95"} <= set(o["marks"])
        assert o["zoom"] == {"start": 40, "end": 90}, "补画水平不能把用户缩放过的范围弹回去"
        assert o["head"] and o["lives"] == 1

    PENDING = """
const CLOSES = { ...BARS, ohlc: { available: false, source: "yfinance", reason: "pending" }, bars: BARS.bars.map(({ date, close, volume }) => ({ date, close, volume })) };
const full = later(); routes["/api/bars/"] = (p) => (p.includes("ohlc=cached") ? CLOSES : full.p);
"""

    def test_closes_are_drawn_first_and_become_candles_when_ohlc_arrives(self, tmp_path):
        """开高低是一次 Yahoo 请求，开盘头二十分钟和备用期权链排同一道限流闸：等它的话，第二只票要约 20 秒才出图。"""
        o = _run(tmp_path, self.PENDING + """
let evs = 0; const first = later(); routes["/api/live/"] = () => LIVE;
routes["/api/price-events/"] = () => (++evs === 1 ? first.p : EVENTS);
renderTicker(root, "NVDA", "price", () => true); await settle();
const now = { n: shown().length, pts: points(shown()[0]), k: shown()[0].opt.series[0].data[1], said: root.textContent.includes("还在取"), grey: byText("BUTTON", "重新拉取")[0]?.disabled };
shown()[0].zoom = { start: 40, end: 90 };
const early = calls.filter((c) => c.includes("relative-strength") || c.includes("volume-profile")).length;
full.done(BARS); await settle();
const later2 = calls.filter((c) => c.includes("relative-strength") || c.includes("volume-profile")).length;
first.done({ available: true, on_chart: [], upcoming: [], status: {}, kinds: {}, notes: {}, horizon: "x" }); await settle();
say({ now, evs, early, later2, pts: points(shown()[0]), k: shown()[0].opt.series[0].data[1], zoom: shown()[0].zoom, marks: marks(shown()[0]), left: root.textContent.includes("还在取"), kind: root.textContent.includes("日 K 线：实体") });
""")
        now = o["now"]
        assert now["n"] == 1 and now["pts"]["日线"] == 3 and now["said"], "收盘价到了就该有图"
        assert now["grey"] is False, "开高低还没到，不该把「重新拉取」一直占着"
        assert now["k"] != o["k"] and o["kind"] and not o["left"] and o["zoom"] == {"start": 40, "end": 90} and "ZG 96.50" in o["marks"]
        assert (o["early"], o["later2"]) == (0, 2), "另外两块也要打 Yahoo：排在开高低后面"
        assert o["evs"] == 2 and o["pts"]["事件"] == 1, "过去的除息日随完整日线回来：要再问一次，而且先问的那次晚到不许盖掉它"

    @pytest.mark.parametrize("answer,said", [
        ('full.done({ ...CLOSES, ohlc: { available: false, source: "yfinance", reason: "queue_timeout" } })', "不是被拒绝"),
        ('full.done({ ...CLOSES, ohlc: { available: false, source: "yfinance", reason: "rate_limited", retry_after_sec: 90 } })', "Yahoo 限流，约 90 秒后"),
        ('full.done({ __status: 500, error: "接口出错" })', "没取到（接口出错）")])
    def test_when_ohlc_never_comes_the_closes_stay_with_the_reason(self, tmp_path, answer, said):
        o = _run(tmp_path, self.PENDING + f"""
routes["/api/live/"] = () => LIVE;
renderTicker(root, "NVDA", "price", () => true); await settle();
{answer}; await settle();
say({{ n: shown().length, pts: points(shown()[0])["日线"], text: root.textContent }});
""")
        assert o["n"] == 1 and o["pts"] == 3 and said in o["text"] and "还在取" not in o["text"]

    def test_events_that_arrive_after_the_chain_are_still_added(self, tmp_path):
        o = _run(tmp_path, """
const ev = later(); routes["/api/live/"] = () => LIVE; routes["/api/bars/"] = () => BARS; routes["/api/price-events/"] = () => ev.p;
renderTicker(root, "NVDA", "price", () => true); await settle();
const mid = points(shown()[0]); ev.done(EVENTS); await settle();
say({ mid, after: points(shown()[0]), marks: marks(shown()[0]) });
""")
        assert o["mid"] == {"日线": 3, "成交量": 3} and o["after"] == {"日线": 3, "事件": 1, "成交量": 3} and "ZG 96.50" in o["marks"]

    def test_switching_daily_and_minute_back_and_forth(self, tmp_path):
        o = _run(tmp_path, """
routes["/api/live/"] = () => LIVE; routes["/api/bars/"] = () => BARS; routes["/api/intraday-dates/"] = () => ({ dates: [] });
routes["/api/minute-bars/"] = () => ({ available: false, reason: "no_bars", bars: [], level_path: [], reason_labels: { no_bars: "没有分钟线" } });
renderTicker(root, "NVDA", "price", () => true); await settle();
const names = () => shown().map((c) => (c.opt.series[0] || {}).name);
const out = [names()];
byText("BUTTON", "盘中")[0].click(); await settle(); out.push(root.textContent.includes("没有分钟线"));
byText("BUTTON", "日线")[0].click(); await settle(); out.push(names(), marks(shown()[0]).includes("ZG 96.50"));
say(out);
""")
        assert o == [["日线"], True, ["日线"], True]

    @pytest.mark.parametrize("tab,api", [("flow", "/api/money-flow/"), ("occ", "/api/occ-volume/")])
    def test_flow_and_account_ask_their_own_data_without_waiting(self, tmp_path, tab, api):
        o = _run(tmp_path, f"""
const live = later(); routes["/api/live/"] = () => live.p;
renderTicker(root, "NVDA", {json.dumps(tab)}, () => true);
await settle();
say({{ asked: calls.some((c) => c.startsWith({json.dumps(api)})), tabs: tabNames().length }});
""")
        assert o["asked"] and o["tabs"] == 9

    def test_rate_limited_chain_retries_without_redrawing_the_page(self, tmp_path):
        """限流后的自动重试只补页头与水平，不把正在看的子页整个重画一遍。"""
        o = _run(tmp_path, """
let n = 0; const timers = [];
globalThis.setTimeout = (f, ms) => { timers.push([f, ms]); return timers.length; };
routes["/api/live/"] = () => (n++ ? LIVE : { data_available: false, reason: "yf_rate_limited", retry_after_sec: 5 });
routes["/api/bars/"] = () => BARS;
renderTicker(root, "NVDA", "price", () => true);
await settle();
const before = { text: root.textContent, bars: calls.filter((c) => c.startsWith("/api/bars/")).length, timers: timers.filter(([, ms]) => ms === 8000).length };
timers.find(([, ms]) => ms === 8000)[0](); await settle();
say({ before, marks: marks(shown()[0]), bars: calls.filter((c) => c.startsWith("/api/bars/")).length, forced: calls.some((c) => c === "/api/live/NVDA?force=1") });
""")
        assert "Yahoo 正在限流" in o["before"]["text"] and "自动重试一次" in o["before"]["text"] and o["before"]["timers"] == 1
        assert "ZG 96.50" in o["marks"] and o["forced"]
        assert o["bars"] == o["before"]["bars"] == 1, "重试不该重取日线"


class TestChainTabs:
    def test_failure_keeps_the_tab_bar_and_points_to_the_other_tabs(self, tmp_path):
        o = _run(tmp_path, """
const live = later(); routes["/api/live/"] = () => live.p;
renderTicker(root, "NVDA", "levels", () => true);
await settle();
const waiting = { tabs: tabNames(), loading: root.textContent.includes("拉取期权链") };
live.done(FAIL); await settle();
say({ waiting, tabs: tabNames(), text: root.textContent, links: root.walk((e) => e.tagName === "A" && e.className === "chip").map((a) => a.attrs.href) });
""")
        assert o["waiting"] == {"tabs": NINE, "loading": True}, "等的时候也能换子页"
        assert o["tabs"] == NINE and "这只标的现在拿不到期权链" in o["text"]
        assert sorted(o["links"]) == ["#/t/NVDA/flow", "#/t/NVDA/occ", "#/t/NVDA/price"]

    def test_old_content_stays_while_refetching(self, tmp_path):
        o = _run(tmp_path, """
let live = later(); routes["/api/live/"] = () => live.p;
renderTicker(root, "NVDA", "term", () => true); live.done({ ...LIVE, expiries: [] }); await settle();
const first = root.textContent.includes("三个期限视图");
live = later(); byText("BUTTON", "重新拉取")[0].click(); await settle();
const during = { old: root.textContent.includes("三个期限视图"), busy: byText("BUTTON", "拉取中…").length };
live.done(FAIL); await settle();
say({ first, during, after: root.textContent.includes("拿不到期权链") });
""")
        assert o["first"] and o["during"] == {"old": True, "busy": 1} and o["after"]


class TestWhileWaiting:
    """开盘头二十分钟期权链要等半分钟：这段时间里人会乱点。"""

    @pytest.mark.parametrize("tab", ["price", "flow", "occ", "levels"])
    def test_refetch_button_stays_grey_until_it_is_done(self, tmp_path, tab):
        """服务端对强制重拉不合并：按钮马上又能点 ⇒ 连点几次就一次次整套重取，页头要等最后一次才有结论。"""
        o = _run(tmp_path, f"""
let live = later(); routes["/api/live/"] = () => live.p; routes["/api/bars/"] = () => BARS;
renderTicker(root, "NVDA", {json.dumps(tab)}, () => true); live.done(LIVE); await settle();
live = later(); byText("BUTTON", "重新拉取")[0].click(); await settle();
const grey = byText("BUTTON", "拉取中…").map((b) => b.disabled);
byText("BUTTON", "拉取中…").forEach((b) => b.click()); await settle();
const forced = calls.filter((c) => c === "/api/live/NVDA?force=1").length;
live.done(FAIL); await settle();
say({{ grey, forced, back: byText("BUTTON", "重新拉取")[0].disabled }});
""")
        assert o == {"grey": [True], "forced": 1, "back": False}

    @pytest.mark.parametrize("tab", ["price", "levels"])
    def test_button_is_grey_during_the_first_load_too(self, tmp_path, tab):
        o = _run(tmp_path, f"""
const live = later(); routes["/api/live/"] = () => live.p; routes["/api/bars/"] = () => BARS;
renderTicker(root, "NVDA", {json.dumps(tab)}, () => true); await settle();
const b = byText("BUTTON", "拉取中…"); b.forEach((x) => x.click()); await settle();
const waiting = {{ n: b.length, calls: calls.filter((c) => c.startsWith("/api/live/")).length }};
live.done(FAIL); await settle();
say({{ waiting, after: byText("BUTTON", "重新拉取")[0].disabled }});
""")
        assert o == {"waiting": {"n": 1, "calls": 1}, "after": False}

    def test_watchlist_button_shows_the_current_state_after_a_refetch(self, tmp_path):
        """重拉还没回来时点了「加入自选」：数据回来换的那层壳是早先造的，字不能退回「加入自选」。"""
        o = _run(tmp_path, """
const { state } = await import("./static/app.js");
let live = later(); routes["/api/live/"] = () => live.p; routes["/api/settings"] = () => { state.meta.settings.favorites = ["AMD"]; return {}; };
renderTicker(root, "AMD", "term", () => true); live.done({ ...LIVE, expiries: [] }); await settle();
live = later(); byText("BUTTON", "重新拉取")[0].click(); await settle();
byText("BUTTON", "加入自选")[0].click(); await settle();
live.done({ ...LIVE, expiries: [] }); await settle();
say({ add: byText("BUTTON", "加入自选").length, remove: byText("BUTTON", "移出自选").length });
""")
        assert o == {"add": 0, "remove": 1}

    @pytest.mark.parametrize("ohlc,cut", [
        ('{ available: true, source: "yfinance" }', ["live", "price-events", "relative-strength", "volume-profile"]),
        # 开高低还在排队：另外两块排在它后面、还没发出去（换票只断得开浏览器这头，服务端照跑，少挂两个是两个）
        ('{ available: false, reason: "pending" }', ["bars", "live", "price-events"])])
    def test_changing_ticker_drops_every_request_of_the_old_one(self, tmp_path, ohlc, cut):
        """不只期权链：上一只的日线、相对 SPY、成交分布也占着连接，连翻几只票后面那只的 K 线照样发不出去。"""
        o = _run(tmp_path, f"const PENDING = {ohlc};\n" + """
const never = new Promise(() => {}); for (const p of ["/api/live/", "/api/bars/", "/api/relative-strength/", "/api/volume-profile/", "/api/price-events/"]) routes[p] = () => never;
let ohlc = PENDING; routes["/api/bars/NVDA?ohlc=cached"] = () => ({ ...BARS, ohlc });
let cur = 0; const open = (t) => { const me = ++cur; return renderTicker(root, t, "price", () => me === cur); };
let bad = null; console.error = (e) => { bad = String(e); };
open("NVDA"); await settle(); open("AMD"); await settle();
say({ cut: [...new Set(aborted.map((p) => p.split("?")[0]))].sort(), bad });
""")
        assert o == {"cut": [f"/api/{x}/NVDA" for x in cut], "bad": None}

    @pytest.mark.parametrize("fail,said", [("({ __status: 500, error: '内部错误' })", "内部错误"), ("{ throw new Error('连不上'); }", "连不上")])
    def test_a_failed_refetch_says_so_and_keeps_the_old_content(self, tmp_path, fail, said):
        """服务断了 / 回了 500：按钮变回来、数还是旧的、一个字不说 ⇒ 看着像刷新成功。"""
        o = _run(tmp_path, f"""
routes["/api/live/"] = () => ({{ ...LIVE, expiries: [] }});
renderTicker(root, "NVDA", "term", () => true); await settle();
console.error = () => {{}}; routes["/api/live/"] = () => {fail};
byText("BUTTON", "重新拉取")[0].click(); await settle();
const bad = {{ text: root.textContent, again: byText("BUTTON", "重新拉取")[0].disabled }};
routes["/api/live/"] = () => ({{ ...LIVE, expiries: [] }}); byText("BUTTON", "重新拉取")[0].click(); await settle();
say({{ bad, cleared: !root.textContent.includes("重新拉取失败") }});
""")
        assert f"重新拉取失败：{said}。下面还是上一次的内容" in o["bad"]["text"] and "三个期限视图" in o["bad"]["text"]
        assert o["bad"]["again"] is False and o["cleared"]

    @pytest.mark.parametrize("how", ["人点", "自动"])
    def test_a_retry_that_cannot_reach_the_service_takes_back_the_promise(self, tmp_path, how):
        """限流页写着「会自动重试一次」。一开始重拉，排着的那次就取消了；这时本机服务正好断开 ⇒ 那句不能还留着。
        自动重试自己碰上断开也一样要写没拉到——此前它没人接，页面一个字都不说。"""
        o = _run(tmp_path, f"const how = {json.dumps(how)};\n" + """
const timers = []; globalThis.setTimeout = (f, ms) => { timers.push([f, ms]); return timers.length; };
let loose = null; process.on("unhandledRejection", (e) => { loose = String(e); }); console.error = () => {};
routes["/api/live/"] = () => ({ data_available: false, reason: "yf_rate_limited", retry_after_sec: 5 });
renderTicker(root, "NVDA", "term", () => true); await settle();
const before = root.textContent.includes("就会自动重试一次");
const down = later(); routes["/api/live/"] = async () => { await down.p; throw new Error("连不上"); };
if (how === "人点") byText("BUTTON", "重新拉取")[0].click(); else timers.find(([, ms]) => ms === 8000)[0]();
await settle(); const grey = byText("BUTTON", "拉取中…").map((b) => b.disabled);
down.done(); await settle();
say({ before, grey, loose, text: root.textContent, stuck: byText("BUTTON", "重新拉取")[0]?.disabled });
""")
        assert o["before"] and o["grey"] == [True] and o["loose"] is None and o["stuck"] is False
        assert "重新拉取失败：连不上" in o["text"] and "过一会儿再点「重新拉取」" in o["text"] and "自动重试一次" not in o["text"]

    @pytest.mark.parametrize("tab,back", [("term", "三个期限视图"), ("price", "正 gamma")])
    def test_first_open_with_the_service_down_keeps_the_tabs_and_can_recover(self, tmp_path, tab, back):
        o = _run(tmp_path, f"const tab = {json.dumps(tab)}, back = {json.dumps(back)};\n" + """
routes["/api/live/"] = () => { throw new Error("连不上"); }; routes["/api/bars/"] = () => BARS;
let err = null; await renderTicker(root, "NVDA", tab, () => true).catch((e) => { err = String(e); }); await settle();
const bad = { err, tabs: tabNames().length, text: root.textContent };
routes["/api/live/"] = () => ({ ...LIVE, expiries: [] }); byText("BUTTON", "重新拉取")[0].click(); await settle();
say({ bad, ok: root.textContent.includes(back) && !root.textContent.includes("连不上") });
""")
        assert o["bad"]["err"] is None and o["bad"]["tabs"] == 9 and "连不上本机服务或它出错了（连不上）" in o["bad"]["text"] and o["ok"]

    def test_a_chainless_tab_whose_own_data_fails_keeps_the_tabs(self, tmp_path):
        o = _run(tmp_path, """
console.error = () => {}; routes["/api/live/"] = () => LIVE; routes["/api/bars/"] = () => ({ __status: 500, error: "日线接口出错" });
let err = null; await renderTicker(root, "NVDA", "price", () => true).catch((e) => { err = String(e); }); await settle();
say({ err, tabs: tabNames().length, text: root.textContent, grey: byText("BUTTON", "重新拉取")[0].disabled });
""")
        assert o["err"] is None and o["tabs"] == 9 and "这一页的数据没取到：日线接口出错" in o["text"] and o["grey"] is False

    def test_one_request_per_ticker_and_the_old_ticker_is_cancelled(self, tmp_path):
        """浏览器对本机只开 6 条连接：每切一次子页就多挂一个半分钟的请求 ⇒ 切到「价格」时 K 线自己的请求发不出去。"""
        o = _run(tmp_path, """
const nv = later(), amd = later();
routes["/api/live/NVDA"] = () => nv.p; routes["/api/live/AMD"] = () => amd.p; routes["/api/bars/"] = () => BARS;
let cur = 0; const open = (t, tab) => { const me = ++cur; return renderTicker(root, t, tab, () => me === cur); }; const cutLive = () => aborted.filter((p) => p.startsWith("/api/live/"));
for (const tab of ["levels", "greeks", "term", "sell", "price"]) { open("NVDA", tab); await settle(5); }
const same = calls.filter((c) => c.startsWith("/api/live/")).length, cut0 = cutLive().length;
open("AMD", "levels"); await settle();
const cut1 = cutLive(); amd.done({ ...LIVE, ticker: "AMD", underlying_price: 222 }); await settle();
say({ same, cut0, cut1, head: root.textContent.includes("$222.00"), errors: root.textContent.includes("出错") });
""")
        assert o == {"same": 1, "cut0": 0, "cut1": ["/api/live/NVDA"], "head": True, "errors": False}

    def test_shared_request_still_feeds_the_tab_that_is_open_now(self, tmp_path):
        o = _run(tmp_path, """
const nv = later(); routes["/api/live/"] = () => nv.p; routes["/api/bars/"] = () => BARS;
let cur = 0; const open = (t, tab) => { const me = ++cur; return renderTicker(root, t, tab, () => me === cur); };
open("NVDA", "levels"); await settle(5); open("NVDA", "price"); await settle();
nv.done(LIVE); await settle();
const first = marks(shown()[0]);
routes["/api/live/"] = () => ({ ...LIVE, views: {} }); open("NVDA", "price"); await settle();
say({ first, lives: calls.filter((c) => c.startsWith("/api/live/")).length, second: marks(shown()[0]) });
""")
        assert "ZG 96.50" in o["first"] and o["lives"] == 2, "回来之后就不再共用：下一次打开要重新问"
        assert not any(str(m).startswith("ZG") for m in o["second"])

    def test_a_stale_redraw_does_not_cover_the_new_page(self, tmp_path):
        """点「加入自选」要等保存设置和刷新名单；这期间切走了 ⇒ 回来那次重画已经过期，不许把新页面盖成旧票的空壳。"""
        o = _run(tmp_path, """
const saved = later(); routes["/api/live/"] = () => LIVE; routes["/api/bars/"] = () => BARS; routes["/api/settings"] = () => saved.p;
let on = true; renderTicker(root, "AMD", "price", () => on); await settle();
byText("BUTTON", "加入自选")[0].click(); await settle(5);
on = false; root.replaceChildren("对比页"); saved.done({}); await settle();
say(root.textContent);
""")
        assert o == "对比页"


class TestFlowTierButtons:
    def test_switching_away_and_back(self, tmp_path):
        """`seg` 只在建的时候记住当前档：不重建的话，切走之后高亮停在原处、点回来没反应（图仍是另一档，方向可能相反）。"""
        o = _run(tmp_path, """
routes["/api/live/"] = () => LIVE;
routes["/api/money-flow/"] = () => ({ rules: { tiers: { main: "主力", small: "小单" }, caveats: [] }, disclaimer: "", etf: { available: false, reason: "x" },
  stock: { available: true, age_sec: 1, range: { start: "2026-11-18", end: "2026-11-19", n_days: 2 }, totals: {}, weeks: [],
    days: [{ date: "2026-11-19", main: -923, small: 15800 }, { date: "2026-11-18", main: 11580, small: 2798 }] } });
renderTicker(root, "NVDA", "flow", () => true); await settle();
const btn = (t) => root.walk((e) => e.tagName === "BUTTON" && e.textContent === t)[0];
const now = () => ({ on: root.walk((e) => e.tagName === "BUTTON" && e.attrs["aria-pressed"] === "true").map((b) => b.textContent), last: shown().at(-1).opt.series[0].data.at(-1) });
const out = [now()];
for (const t of ["小单", "主力", "小单"]) { btn(t).click(); await settle(5); out.push(now()); }
say(out);
""")
        assert o == [{"on": ["主力"], "last": -923}, {"on": ["小单"], "last": 15800},
                     {"on": ["主力"], "last": -923}, {"on": ["小单"], "last": 15800}]


class TestMinuteChart:
    MIN = """
localStorage.setItem("alphabot.price.mode", "minute");
const live = later(); routes["/api/live/"] = () => live.p; routes["/api/intraday-dates/"] = () => ({ dates: ["2026-12-24"] });
routes["/api/minute-bars/"] = () => ({ available: true, date: "2026-12-24", is_today: true, session_live: false, source: "yfinance", level_path: PATH, reason_labels: {},
  bars: [0, 1, 2].map((i) => ({ t: `09:3${i}`, open: 100, high: 101, low: 95, close: 100 + i / 10, volume: 10 })) });
renderTicker(root, "NVDA", "price", () => true); await settle();
const before = { n: shown().length, marks: marks(shown()[0]), text: root.textContent };
live.done(LIVE); await settle();
say({ before, n: shown().length, marks: marks(shown()[0]), drawn: charts.length });
"""

    def test_draws_without_the_chain_then_adds_todays_levels(self, tmp_path):
        o = _run(tmp_path, "const PATH = [];\n" + self.MIN)
        assert o["before"]["n"] == 1 and "要靠期权链（还没拿到" in o["before"]["text"]
        assert not any(str(m).startswith("ZG") for m in o["before"]["marks"])
        assert o["n"] == 1 and "ZG 96.50" in o["marks"]

    def test_snapshot_levels_do_not_need_the_chain(self, tmp_path):
        """有盘中快照的票，水平来自快照：期权链到了也不必重画。"""
        o = _run(tmp_path, 'const PATH = [{ t: "09:31", zero_gamma: 96, major_pos: 105, major_neg: 95, source: "cboe" }];\n' + self.MIN)
        assert o["before"]["n"] == 1 and o["drawn"] == 1


class TestSellEarnings:
    SELL = """
const ROW = { status: "recorded", expiry: "2027-01-22", dte: 29, route: { put: "base", call: "base", reasons: [] }, ladder: {}, structures: {}, ...R };
routes["/api/live/"] = () => ({ ...LIVE, earnings: E, tenors: { monthly: ROW }, assess: {}, payoff: {}, howto: { available: false, reason: "x" } });
renderTicker(root, "NVDA", "sell", () => true); await settle();
const cell = root.walk((e) => e.tagName === "SPAN" && e.textContent.startsWith("财报 "))[0];
say({ text: cell.textContent, warn: cell.walk((e) => e.className === "chip warn").length });
"""

    @pytest.mark.parametrize("row,earn,text,warn", [
        ({"earnings_status": "before_expiry", "earnings_date": "2027-01-21"}, {"status": "known", "date": "2027-01-21", "scan_date": "2026-12-24"},
         "财报 到期前 ⚠（2027-01-21，取自 2026-12-24 的扫描，预估、未确认）", 1),
        ({"earnings_status": "after_expiry", "earnings_date": "2027-02-24"}, {"status": "known", "date": "2027-02-24", "scan_date": "2026-12-24"},
         "财报 到期后（2027-02-24，取自 2026-12-24 的扫描，预估、未确认）", 0),
        # 单只股票的杠杆 ETF：写明看的是谁的
        ({"earnings_status": "before_expiry", "earnings_date": "2027-02-24"}, {"status": "known", "date": "2027-02-24", "scan_date": "2026-12-24", "of": "NVDA"},
         "财报 到期前 ⚠（看正股 NVDA：2027-02-24，取自 2026-12-24 的扫描，预估、未确认）", 1),
        ({"earnings_status": "unknown"}, {"status": "unknown", "reason_zh": "最近的扫描里没有这只票"}, "财报 未知（最近的扫描里没有这只票）", 1),
        # 「无」的两种：记下的那次已经过了（别把过去的日期写成预估日期）；那次扫描里没有下一次
        ({"earnings_status": "none", "earnings_date": "2026-12-10"}, {"status": "none", "date": "2026-12-10", "scan_date": "2026-12-10"},
         "财报 无（上次财报 2026-12-10 已过，取自 2026-12-10 的扫描）", 0),
        ({"earnings_status": "none", "earnings_date": None}, {"status": "none", "date": None, "scan_date": "2026-11-27"},
         "财报 无（扫描视野内没有财报，取自 2026-11-27 的扫描）", 0),
        ({"earnings_status": "none"}, {"status": "not_applicable", "reason_zh": "ETF 没有财报"}, "财报 不适用（ETF 没有财报）", 0),
    ])
    def test_cell(self, tmp_path, row, earn, text, warn):
        o = _run(tmp_path, f"const R = {json.dumps(row)}, E = {json.dumps(earn)};\n" + self.SELL)
        assert o == {"text": text, "warn": warn}


class TestOtherPages:
    """用真服务端的输出喂真页面。"""

    @pytest.mark.parametrize("expiry,seen_first,want,never", [
        ("2026-12-18T00:00:00Z", False, "按到期日推的", "沿用上次那张"),
        (None, True, "沿用上次那张", "按到期日推的"),
        (None, False, "取不了分钟线", "没取到分钟线")])
    def test_futures_page_says_where_the_contract_came_from(self, tmp_path, expiry, seen_first, want, never):
        from alphabot import futures as FU
        from tests.test_alphabot_futures import Harness, TestService as FutTest
        hz = Harness(tmp_path, "2026-12-04 00:40")
        svc = hz.svc()
        if seen_first:
            svc.futures("ES")
            hz.t += FU.RULES["quote_ttl_live_sec"] + 1
        svc.futures_quotes_fn = FutTest._undated(hz, expiry)
        r = svc.futures("ES") | {"rules": FU.public_rules()}
        o = _run(tmp_path, f"""
const {{ renderFutures }} = await import("./static/pages/futures.js");
routes["/api/futures"] = () => ({json.dumps(r, ensure_ascii=False)});
globalThis.setTimeout = () => 0; globalThis.setInterval = () => 0;
renderFutures(root, () => true); await settle();
say(root.textContent);
""")
        assert want in o and never not in o
        for bad in ("undefined", "null", "NaN"):
            assert bad not in o, bad

    def test_volume_board_writes_a_dash_when_nothing_can_be_estimated(self, tmp_path):
        from alphabot import volume_board as VB
        from tests.test_alphabot_volume_board import AS_OF, TestExpiredToday, _raw
        full = VB.build(_raw(TestExpiredToday.LEFT) | {"session_live": False, "expired_today": TestExpiredToday.GONE})
        board = {e: VB.select(full, VB.parse_params({"expiry": e} if e else {})) for e in ("", AS_OF)}
        o = _run(tmp_path, f"""
const B = {json.dumps(board, ensure_ascii=False)};
routes["/api/live/"] = () => LIVE; routes["/api/volume-board/"] = (p) => (p.includes("expiry={AS_OF}") ? B["{AS_OF}"] : B[""]);
renderTicker(root, "NVDA", "volume", () => true); await settle();
const kpi = () => root.walk((e) => e.className === "kpi" && e.textContent.startsWith("约时间价值额")).map((e) => e.children[1].textContent);
const all = kpi(); const sel = root.walk((e) => e.tagName === "SELECT").find((s) => s.textContent.includes("{AS_OF}"));
(sel.on.change || []).forEach((f) => f({{ target: {{ value: "{AS_OF}" }} }})); await settle();
say({{ all, only: kpi(), text: root.textContent.includes("已到期") }});
""")
        assert o["all"] == ["$20K / $10K"] and o["only"] == ["— / —"] and o["text"]

    @pytest.mark.parametrize("source,said", [("cboe_stale_intraday", True), ("cboe_close", False)])
    def test_wheel_status_line_names_a_midday_file(self, tmp_path, source, said):
        q = {"available": True, "session_live": False, "payload_last_trade_time": "2026-12-03T15:35:00", "underlying_price_source": source, "source": "cboe"}
        r = {"available": True, "session": {"live": False, "trading_day": True}, "refresh_sec": 120, "rows": [], "spreads": [], "missing": [],
             "nav": 1.0, "close_nav": 1.0, "starting_capital": 1.0, "quotes": {"AAA": q}, "reasons": {}, "quote_reasons": {},
             "fetched": {"AAA": {"fetched_at": "2026-12-03T17:30:00", "age_sec": 1, "source": "cboe"}}}
        o = _run(tmp_path, f"""
const {{ renderWheelLive }} = await import("./static/pages/wheel_live.js");
routes["/api/wheel/live"] = () => ({json.dumps(r, ensure_ascii=False)});
globalThis.setTimeout = () => 0;
renderWheelLive(root, () => true); await settle();
say(root.textContent);
""")
        assert "文件里最后成交 15:35" in o and ("这是盘中报价，不是收盘的" in o) is said and ("（下面写明的除外）" in o) is said


class TestStoredChoices:
    """窗口从 v0.45.883 起一直留着页面记的选择：某版改过、删过选项名之后，旧值不能让页面每次打开都报错（窗口里又没处清）。"""

    @pytest.mark.parametrize("key,tab", [("levelsView", "levels"), ("greekMetric", "greeks"), ("greekView", "greeks")])
    def test_unknown_stored_value_falls_back(self, tmp_path, key, tab):
        o = _run(tmp_path, f"""
localStorage.setItem("alphabot:{key}", JSON.stringify("renamed_away"));
routes["/api/live/"] = () => ({{ ...LIVE, expiries: [], tenors: {{}} }});
let err = null; await renderTicker(root, "NVDA", {json.dumps(tab)}, () => true).catch((e) => {{ err = String(e); }}); await settle();
say({{ err, buttons: root.walk((e) => e.tagName === "BUTTON" && e.attrs["aria-pressed"] === "true").length }});
""")
        assert o["err"] is None and o["buttons"] >= 2, "没回到缺省的选项"

    def test_the_other_two_pages_check_their_keys_too(self):
        from alphabot import futures as FU
        fut = (STATIC / "pages" / "futures.js").read_text(encoding="utf-8")
        keys = ", ".join(json.dumps(f["key"]) for f in FU.INDEX_FUTURES)
        assert f"pref(PREF_KEY, \"ES\", [{keys}])" in fut, "名单要与服务端的四只一致"
        assert 'pref("idView", "le_45dte", ID_VIEWS.map(([k]) => k))' in (STATIC / "pages" / "intraday.js").read_text(encoding="utf-8")
