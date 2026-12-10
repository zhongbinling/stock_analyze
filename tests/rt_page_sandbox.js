// 实时行情页(server/templates/admin/realtime.html)的测试环境: 把页面脚本放进 vm 沙箱, 给它一个最小的 DOM、一个 fetch 桩, 以及
// —— 手写的 ECharts 桩(rt_page_behavior.js 用)或仓库自带的真 ECharts(rt_page_echarts_real.js 用, 服务端渲染)。
// 两个测试文件共用这里的夹具数据(与 tests/test_rt_page.py 的说明对照着看)。
'use strict';
process.env.TZ = 'Asia/Shanghai';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const REPO = path.resolve(__dirname, '..');
const TEMPLATE = path.join(REPO, 'server', 'templates', 'admin', 'realtime.html');
const ECHARTS = path.join(REPO, 'server', 'static', 'js', 'echarts.min.js');

// ── 页面的主题变量(app.css 里的值): 沙箱里的 getComputedStyle 按当前主题返回 ──
// 其中几个故意与页面脚本里的兜底值差一点(浅色 --axis、深色 --surface / --ink2 / --grid): 页面要是没去读主题变量、
// 一直用兜底值, 测试看得出来
const CSS = {
  light: {'--ink': '#0b0b0b', '--ink2': '#52514e', '--muted': '#898781', '--grid': '#e1e0d9', '--axis': '#c4c3b8',
          '--surface': '#fcfcfb', '--red': '#e34948', '--aqua': '#1baf7a'},
  dark: {'--ink': '#f0efec', '--ink2': '#c3c3ba', '--muted': '#898781', '--grid': '#2d2d2c', '--axis': '#383835',
         '--surface': '#1b1b1a', '--red': '#e66767', '--aqua': '#199e70'},
};
// 序列配色: 页面里写死的那一份(蓝 / 红 / 紫 / 琥珀 / 青 / 橙)
const PAL = {light: ['#2a78d6', '#e34948', '#6250d6', '#eda100', '#1baf7a', '#eb6834'],
             dark: ['#3987e5', '#e66767', '#6250d6', '#bf880f', '#199e70', '#d95926']};

// ── 夹具数据 ──
const MINUTES = 242;                                            // 09:30~11:30(121) + 13:00~15:00(121)
const pad = n => String(n).padStart(2, '0');
const hm = i => { const t = i <= 120 ? 9 * 60 + 30 + i : 13 * 60 + (i - 121); return `${pad(Math.floor(t / 60))}:${pad(t % 60)}`; };
const TH = [-80, -60, -30, -10, 10, 30, 60, 80];
const LABELS = ['极度冰点', '冰点/恐慌', '偏冷/退潮', '中性偏弱', '中性', '中性偏强', '偏热/发酵', '狂热/高潮', '极度狂热'];
const stage = s => LABELS[TH.filter(t => s > t).length];
const WEIGHTS = {zt_count: 0.04, dt_count: 0.04, zb_rate: 0.04, lb_max: 0.04, jl_rate: 0.04, vol_total: 0.12, vr: 0.08, rsi: 0.10,
                 chg: 0.08, gap: 0.05, kr: 0.05, bias20: 0.08, bias60: 0.05, close: 0.07, amp: 0.12};
const LABEL = {zt_count: '涨停家数', dt_count: '跌停家数', zb_rate: '炸板率', lb_max: '连板高度', jl_rate: '接力率', rsi: '14日RSI',
               chg: '当日涨跌幅', gap: '跳空缺口', kr: 'K线实体强度', bias20: '20日乖离', bias60: '60日乖离', vol_total: '两市成交量',
               vr: '量比趋势5/20', close: 'N日价格位置', amp: '振幅×方向'};
// 12-04 收盘那天的分量(库里 sentiment.components 的真数)
const COMPS = {zt_count: -93.2, dt_count: 45.7, zb_rate: -19.0, lb_max: -72.7, jl_rate: -75.2, rsi: -12.8, chg: -34.9, gap: 63.0,
               kr: -11.9, bias20: 21.5, bias60: -28.6, vol_total: -43.4, vr: -11.8, close: -62.9, amp: 7.1};
const RAW = (() => {                                             // 「今日合成」= 可用分量按权重归一
  const ks = Object.keys(COMPS), w = ks.reduce((a, k) => a + WEIGHTS[k], 0);
  return +((ks.reduce((a, k) => a + COMPS[k] * WEIGHTS[k], 0) / w).toFixed(1));
})();
const PREV_CLOSE = 3664.02;
// 每分钟的各个数(都是第 i 分钟的函数, 用例里的期望值从这儿算, 不另手写)
const V = {
  close: i => +(3664 + 28 * Math.sin(i / 31) - 0.15 * i).toFixed(2),
  vol: i => 1.8e6 + 0.6e6 * ((i * 7) % 5) / 4,                   // 每分钟 180 万 ~ 240 万手
  score: i => +(-12 + 6 * Math.sin(i / 40)).toFixed(1),
  zt: i => 60 + Math.floor(i / 20), dt: i => 8 + Math.floor(i / 30), zb: i => 25 + (i % 7), lb: i => 3 + Math.floor(i / 80),
  jl: i => 15 + (i % 5),
  up: i => 1500 + 10 * i, down: i => 3300 - 10 * i, flat: i => 40 + (i % 3),
  etf: i => +((i + 1) / MINUTES * 580.9).toFixed(1),
};
const cum = (f, upto) => { let s = 0; return Array.from({length: upto}, (_, i) => (s += f(i))); };

/**
 * 一个「原始采样」日(15 秒一档的实时存档, 时刻带秒): 前 upto 分钟, 每分钟一档(第 37 秒), 外加渲染窗之外的两档(盘前 09:15、收盘后 15:05)。
 * → {samples, s: {close[], vol[], cumvol[], cumamt[], amt2[], score[], …}(按分钟下标; 期望值从这儿来)}
 */
function rawDay(upto = MINUTES) {
  const close = Array.from({length: upto}, (_, i) => V.close(i));
  const vol = Array.from({length: upto}, (_, i) => V.vol(i));
  const cumvol = cum(V.vol, upto);
  const cumamt = cumvol.map(v => +(v * 1.2e-5).toFixed(1));           // 亿
  const amt2 = cumamt.map(v => +(v * 1.17).toFixed(1));                // 深市 ≈ 上证的 1.17 倍
  const score = Array.from({length: upto}, (_, i) => V.score(i));
  const samples = Array.from({length: upto}, (_, i) => ({
    t: `${hm(i)}:37`, close: close[i], cumvol: cumvol[i], cumamt: cumamt[i], amt2: amt2[i],
    score: score[i], v1: +(score[i] + 3).toFixed(1), stage: stage(score[i]),
    zt: V.zt(i), jl: V.jl(i), dt: V.dt(i), zb: V.zb(i), lb: V.lb(i), lbd: {'1': V.zt(i) - 13, '2': 8, '3': 3, '4': 1 + Math.floor(i / 121)},
    hi: Math.max(...close.slice(0, i + 1)), lo: Math.min(...close.slice(0, i + 1)),
    up: V.up(i), down: V.down(i), flat: V.flat(i), etf: V.etf(i), c: {...COMPS},
  }));
  samples.unshift({t: '09:15:03', close: PREV_CLOSE, cumvol: 0, cumamt: 0, amt2: 0, score: -3.6, v1: -1.2, stage: '中性',
                   zt: null, jl: null, etf: 0, dt: null, zb: null, lb: 0, lbd: null, hi: PREV_CLOSE, lo: PREV_CLOSE, up: null, down: null, flat: null, c: null});
  if (upto === MINUTES) samples.push({...samples[samples.length - 1], t: '15:05:45', score: -11.0, stage: '中性偏弱'});
  return {samples, s: {close, vol, cumvol, cumamt, amt2, score}};
}

// 昨日(12-03): 累计额曲线(亿)、同一时刻的点位、ETF 昨日累计
const ydayCum = i => +(7287 * (1 - Math.exp(-(i + 1) / 60)) / (1 - Math.exp(-MINUTES / 60))).toFixed(1);
const ydayPx = i => +(3640 + 24.02 * i / (MINUTES - 1)).toFixed(2);     // 15:00 收在 3664.02 = 今天的昨收
const META = {
  prev_date: '2026-12-03', prev_close: PREV_CLOSE, prev_amt: 7287.2, prev_amt2: 8995.5, prev_etf_yi: 308, prev_etf_date: '2026-12-03',
  thresholds: TH, labels: LABELS, day: null, mood: null, idxs: [], prior: [],
  yday: {date: '2026-12-03', total_yi: 7287,
         points: Object.fromEntries(Array.from({length: MINUTES}, (_, i) => [hm(i), ydayCum(i)])),
         px: Object.fromEntries(Array.from({length: MINUTES}, (_, i) => [hm(i), ydayPx(i)]))},
  yday_etf: {date: '2026-12-03', total_yi: 308.3,
             points: Object.fromEntries(Array.from({length: MINUTES}, (_, i) => [hm(i), +(308.3 * (i + 1) / MINUTES).toFixed(1)]))},
};
const compsOf = (source, stored = null) => ({source, values: {...COMPS}, weights: {...WEIGHTS}, labels: {...LABEL}, raw: RAW, stored});

/** 盘中(到第 upto 分钟为止): 接口 /admin/api/rt/latest 的那一份 */
function live(upto = 60) {
  const d = rawDay(upto);
  return {date: '2026-12-04', updated_at: `${hm(upto - 1)}:37`, samples: d.samples, live: true, fallback: false, enabled: true,
          now: `${hm(upto - 1)}:45`, health: {age_s: 8, poller_alive: true}, comps: compsOf('tick'), meta: META, _s: d.s};
}
/** 走完的一天(12-04 收盘后; 更新链跑完, 行情库里有这一天的数): 非采集时段页面显示的就是它 */
function closed() {
  const d = rawDay();
  const close = d.s.close[MINUTES - 1];
  const mood = {zt_count: 37, dt_count: 57, zb_rate: 42.2, lb_max: 6, jl_rate: 18.4, up_count: 460, down_count: 5096, flat_count: 22};   // 收盘值; 平盘 22 取自个股日线库
  return {date: '2026-12-04', updated_at: '2026-12-04 15:05:45', samples: d.samples, live: false, fallback: true, enabled: true,
          now: '2026-12-05 10:00:00', health: {age_s: 64455, poller_alive: true}, comps: compsOf('tick', -10.1), _s: d.s,
          meta: {...META, mood, day: {open: d.s.close[0], high: Math.max(...d.s.close), low: Math.min(...d.s.close), close, pct: -1.24, amt: 9341.6},
                 idxs: [{code: 'sh000001', name: '上证指数', close, pct: -1.24, amt: 9341.6},
                        {code: 'sz399001', name: '深证成指', close: 10701.06, pct: -3.03, amt: 10891.0}]}};
}
/** 改版前的存档日(分钟档, 只有老字段: 涨停 / 接力只有前 72 分钟有, 外加收盘那一点 — 盘后重建时把收盘的值补在了末点上; 别的新字段都没有) */
function oldDay() {
  const d = rawDay();
  const samples = d.samples.filter(x => x.t.length === 8 && '09:30' <= x.t.slice(0, 5) && x.t.slice(0, 5) <= '15:00').map((x, i) => ({   // 只要分钟采样(盘前 09:15、收盘后 15:05 那两档不要): i = 分钟下标
    t: x.t.slice(0, 5), close: x.close, cumvol: x.cumvol, cumamt: x.cumamt, score: x.score, v1: x.score, stage: x.stage,
    zt: (i < 72 || i === MINUTES - 1) ? x.zt : null, jl: (i < 72 || i === MINUTES - 1) ? x.jl : null, etf: x.etf}));
  return {date: '2026-12-02', updated_at: '2026-12-02 15:05:45', samples, live: false, enabled: true, now: '2026-12-05 10:00:00',
          health: {age_s: 250000, poller_alive: true}, comps: compsOf('close', -1.6),
          meta: {...META, mood: {zt_count: 83, dt_count: 0, zb_rate: 25.9, lb_max: 9, jl_rate: 62.5, up_count: 3507, down_count: 1540, flat_count: 170},   // 12-02 收盘值; 这一天的上涨 / 下跌不含北交所, 平盘 170 是同一范围的(全部行是 174)
                 yday: {date: '2026-12-01', total_yi: 8000, points: {'09:30': 60.0, '09:31': 305.1}, px: {'09:30': 3600.5, '09:31': 3601.0}},
                 yday_etf: {date: '2026-12-01', total_yi: 400.0, points: {'09:30': 0.4, '09:31': 2.0}}}, _s: d.s};
}
/** 回看用: /admin/api/rt/day?date= */
const days = {'2026-12-02': oldDay(), '2026-12-04': closed()};
/** /admin/api/rt/quotes 的那一份(行情时间 = 盘中第 upto 分钟) */
function quotes(upto = 60) {
  const d = rawDay(upto);
  return {ts: '2026-12-04 10:30:40', missing: [],
          idx: [{code: 'sh000001', name: '上证指数', price: d.s.close[upto - 1], pct: -1.24, amt: 3727.0, open: 3685.62, high: 3685.62, low: 3607.62, t: `20261204${hm(upto - 1).replace(':', '')}37`},
                {code: 'sz399001', name: '深证成指', price: 10701.06, pct: -3.03, amt: 10891.0, open: 11090.49, high: 11147.61, low: 10701.06, t: '20261204103015'},
                {code: 'sz399006', name: '创业板指', price: 2354.09, pct: -4.48, amt: 5180.7, open: 2483.87, high: 2502.82, low: 2354.09, t: '20261204103030'}],
          global: [{code: 'hkHSI', name: '恒生指数', price: 22272.52, pct: -1.17, t: '2026/12/04 16:08:00'},
                   {code: 'usDJI', name: '道琼斯', price: 50760.79, pct: -0.77, t: '2026-12-04 16:48:34'},
                   {code: 'hf_CHA50CFD', name: 'A50期货', price: 12780.06, pct: 0.36},
                   {code: 'fx_susdcnh', name: '离岸人民币', price: 6.665, pct: 0.08}]};
}

// ── 最小 DOM ──
const strip = html => String(html).replace(/<[^>]+>/g, ' ').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/\s+/g, ' ').trim();
const J0 = x => JSON.stringify(x);
class El {
  constructor(id) {
    this.id = id; this.style = {display: ''}; this.dataset = {}; this._html = ''; this._text = ''; this._cls = new Set();
    this.checked = false; this.value = ''; this.onclick = null; this.onchange = null;
  }
  get innerHTML() { return this._html; }
  set innerHTML(v) { this._html = String(v); this._text = ''; }
  get textContent() { return this._text || strip(this._html); }
  set textContent(v) { this._text = String(v); this._html = ''; }
  get innerText() { return this.textContent; }
  getBoundingClientRect() { return {width: 1000, height: 240, left: 0, top: 0, right: 1000, bottom: 240, x: 0, y: 0}; }
}

const IDS = ['rtState', 'rtEnabled', 'rtDate', 'btnDay', 'btnToday', 'rtDaysList', 'rtSummary', 'bannerReplay', 'rtKpis',
             'rtIdxWrap', 'rtIdxHead', 'rtIdx', 'rtGlobalWrap', 'rtGlobalHead', 'rtGlobal', 'chartMain', 'chartScore', 'chartScoreZoom',
             'chartEtf', 'chartPool', 'chartBreadth', 'chartLadder', 'rtComp', 'btnTable', 'rtTable'];
// 图的容器 id → 图在代码里的短名(页面的 CHART_IDS 反过来): 沙箱里按短名记每一张图
const NAME_OF = {chartMain: 'main', chartScore: 'score', chartScoreZoom: 'zoom', chartEtf: 'etf', chartPool: 'pool',
                 chartBreadth: 'breadth', chartLadder: 'ladder'};
const pageScript = () => {
  const html = fs.readFileSync(TEMPLATE, 'utf8');
  const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).find(b => b.includes('实时行情页改版'));
  if (!js) throw new Error('模板里找不到页面脚本');
  if (/\{\{/.test(js)) throw new Error('页面脚本里有 Jinja 占位符');
  return {html, js};
};

/**
 * 打开页面: real = false 用手写的 ECharts 桩, true 用仓库自带的 ECharts(服务端渲染, 尺寸 width × height)。
 * responses: {接口地址片段: 数据 | {fail: '原因'} | {status, msg} | 函数(按次给结果) | Promise}; 缺省用夹具数据。
 * → {G(表达式), world: {els, charts, urls, consoleErrors, setTheme, clickDay, opt, flush, html, js}}
 */
function open(opts) {
  const o = Object.assign({real: false, theme: 'light', width: 1000, height: 660, responses: {}}, opts);
  const {html, js} = pageScript();
  const els = {}, byId = id => (els[id] || (els[id] = new El(id)));
  const templateIds = [...html.matchAll(/\sid="([^"]+)"/g)].map(m => m[1]);
  assert(J0(IDS) === J0(templateIds), '沙箱的元素清单和模板对不上: ' + J0(templateIds));   // 模板里加 / 减了容器, 这里先发现
  for (const m of html.matchAll(/<div id="([^"]+)" style="display:none"/g)) byId(m[1]).style.display = 'none';
  const documentElement = {
    _theme: o.theme,
    getAttribute: k => (k === 'data-theme' ? documentElement._theme : null),
    setAttribute: (k, v) => { if (k === 'data-theme') setTheme(v); },
  };
  const observers = [];
  class MutationObserver { constructor(cb) { this.cb = cb; } observe() { observers.push(this.cb); } }
  function setTheme(t) { documentElement._theme = t; observers.forEach(cb => cb()); }
  const anchors = new Map();                                 // 日 chips: 从 rtDaysList.innerHTML 里解析出来的
  const anchorsOf = () => {
    for (const m of (els.rtDaysList ? els.rtDaysList.innerHTML : '').matchAll(/data-day="([^"]+)"/g))
      if (!anchors.has(m[1])) { const a = new El(''); a.dataset.day = m[1]; anchors.set(m[1], a); }
    return [...anchors.values()];
  };
  // 真 ECharts 量文字宽度要用 canvas: 给它一个能量宽的假 canvas(按 7px / 字估), 其余绘图方法都是空操作
  const canvasCtx = new Proxy({}, {get: (t, k) => (k === 'measureText' ? s => ({width: String(s).length * 7}) : () => {}),
                                   set: () => true});
  const createElement = tag => (String(tag).toLowerCase() === 'canvas'
    ? {style: {}, width: 0, height: 0, getContext: () => canvasCtx} : new El(''));
  const document = {
    get hidden() { return document0.hidden; }, title: '', documentElement, createElement,
    querySelector: sel => (sel === 'meta[name="csrf-token"]' ? {content: 'csrf-token'} : null),
    // 只认模板里真有的 id: 页面脚本要是去找一个模板里没有的元素(图名和容器 id 混用之类), 真浏览器里拿到的是 null —
    // 这里直接报错, 不悄悄造一个假元素(改版第一版 echarts.init 拿着 null 就是这么漏过去的)
    getElementById: id => { assert(templateIds.includes(id), `页面上没有 id=${id}`); return byId(id); },
    querySelectorAll(sel) { return sel === '#rtDaysList [data-day]' ? anchorsOf() : []; },
    addEventListener() {},
  };
  const defaultResponses = {
    'api/rt/days': () => ({days: ['2026-12-04', '2026-12-02'], recent: ['2026-12-04', '2026-12-03', '2026-12-02']}),
    'api/rt/latest': () => live(),
    'api/rt/day?date=': url => days[url.split('date=')[1]] || {status: 404, msg: '2026-12-03 无存档(当日未采集或非交易日)'},
    'api/rt/quotes': () => quotes(),
  };
  const urls = [], inflight = {n: 0};            // inflight: 还没回的请求数(settle 靠它等这一轮请求都回来)
  const fetch = async (url, init) => {
    inflight.n++;
    try {
      url = String(url);
      urls.push(init && init.method === 'POST' ? `POST ${url} ${init.body}` : url);
      const key = Object.keys(o.responses).find(k => url.includes(k)) || Object.keys(defaultResponses).find(k => url.includes(k));
      const r = key ? (o.responses[key] || defaultResponses[key]) : null;
      if (!r) return {ok: false, status: 404, json: async () => ({})};
      // 替身可以是函数: 按次给出不同的结果(过一会儿才开始失败…), 也可以返回一个 Promise(由用例决定它什么时候回)。
      // {fail: '原因'} = 接口 500; {status: 404, msg: '…'} = 别的状态码(和页面 api() 的约定一致)
      const v = typeof r === 'function' ? await r(url) : await r;
      if (v && v.fail) return {ok: false, status: v.status || 500, json: async () => ({msg: v.fail})};
      if (v && v.status && v.msg) return {ok: false, status: v.status, json: async () => ({msg: v.msg})};
      return {ok: true, status: 200, json: async () => v};
    } finally {
      inflight.n--;
    }
  };
  const getComputedStyle = () => ({getPropertyValue: name => CSS[documentElement._theme][name] || ''});
  const consoleErrors = [];
  const quietConsole = Object.assign({}, console, {log() {}, warn() {}, info() {}, error: (...a) => consoleErrors.push(a.map(String).join(' '))});
  const charts = {};                                         // 图的容器 id → 实例(桩或真 ECharts)
  const timers = new Set(), timerFns = new Map(), delays = [];       // delays: 页面每次排下一轮刷新隔多少毫秒; timerFns: 排着的刷新(用例可以提前触发)
  const document0 = {hidden: !!o.hidden};                  // o.hidden: 页面开着但切到了后台(刷新放慢)
  const ctx = vm.createContext({
    document, fetch, MutationObserver, getComputedStyle, console: quietConsole, URLSearchParams,
    window: {addEventListener() {}}, alert() {}, __charts: charts,
    setTimeout: (fn, ms) => { delays.push(ms); const t = setTimeout(() => { timers.delete(t); timerFns.delete(t);
        Promise.resolve().then(fn).catch(e => consoleErrors.push('刷新里没接住的异常: ' + (e && e.message || e))); }, ms);
      timers.add(t); timerFns.set(t, fn); return t; },
    clearTimeout: t => { clearTimeout(t); timers.delete(t); timerFns.delete(t); }, setInterval, clearInterval, process,
  });
  if (o.real) {
    vm.runInContext(fs.readFileSync(ECHARTS, 'utf8'), ctx);
    // 服务端渲染: 没有容器可量, 尺寸固定; 按图名记下每个实例, dispose 时移除(页面切主题时先 dispose 再重建)
    vm.runInContext(`
      (function () {
        const NAME_OF = ${JSON.stringify(NAME_OF)};
        const init = echarts.init;
        echarts.init = function (el) {
          const c = init(null, null, {renderer: 'svg', ssr: true, width: ${o.width}, height: ${o.height}});
          __charts[NAME_OF[el.id]] = c;
          const dispose = c.dispose.bind(c);
          c.dispose = function () { dispose(); delete __charts[NAME_OF[el.id]]; };
          return c;
        };
      })();`, ctx);
  } else {
    vm.runInContext(`
      const NAME_OF = ${JSON.stringify(NAME_OF)};
      const echarts = {init(el) {
        const c = {el, raw: null, calls: 0, disposed: false,
                   setOption(o) { this.raw = o; this.calls++; },
                   clear() { this.raw = null; },                  // 真 ECharts 有 clear(): 页面清图失败时会退到它
                   dispose() { this.disposed = true; delete __charts[NAME_OF[el.id]]; },
                   resize() {}};
        __charts[NAME_OF[el.id]] = c;
        return c;
      }};`, ctx);
  }
  vm.runInContext(js, ctx);
  const opt = id => { const c = charts[id]; if (!c) throw new Error('没有建图: ' + id); return o.real ? c.getOption() : c.raw; };
  const world = {
    els, charts, urls, consoleErrors, setTheme, opt, html, js, delays,
    set hidden(v) { document0.hidden = v; },           // 页面隐藏时刷新放慢(用例里拨得动)
    el: byId,
    clickDay: d => { const a = anchorsOf().find(x => x.dataset.day === d); if (!a || !a.onclick) throw new Error('没有这一天的 chip: ' + d); a.onclick(); },
    async flush(ms) { await new Promise(r => setTimeout(r, ms || 60)); },
    fireTimer() { for (const [t, fn] of [...timerFns]) { clearTimeout(t); timers.delete(t); timerFns.delete(t); Promise.resolve().then(fn); } },   // 把排着的刷新提前到现在
    async settle() {                     // 等这一轮的请求都回来、分时主图也建了(「指数概览」那一个请求是分时画完之后才发的)。
      for (let i = 0; i < 60 && (!('main' in charts) || inflight.n > 0); i++)   // 图在沙箱里按短名记(chartMain → main)。
        await new Promise(r => setTimeout(r, 10));                            // 接口被用例攥着不回的那种, 最多等 0.6 秒
      await new Promise(r => setTimeout(r, 20));                              // 最后一个请求回来之后的收尾(重画指标卡)是异步的
    },
    stop() { for (const t of timers) clearTimeout(t); timers.clear(); },
  };
  return {G: e => vm.runInContext(e, ctx), world};
}

module.exports = {open, live, closed, oldDay, quotes, days, rawDay, hm, MINUTES, TH, LABELS, WEIGHTS, LABEL, COMPS, RAW, PREV_CLOSE, V,
                  META, ydayCum, ydayPx, PAL, CSS, pageScript, REPO, strip};
