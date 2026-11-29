// 宏观策略页第二段脚本(宏观图表)的测试环境: 把脚本放进 vm 沙箱, 给它一个最小的 DOM、一个 fetch 桩, 以及
// —— 手写的 ECharts 桩(macro_page_behavior.js 用)或仓库自带的真 ECharts(macro_page_echarts_real.js 用)。
// 两个测试文件共用这里的夹具数据(与 tests/test_macro_page.py 的说明对照着看)。
'use strict';
// 页面按本地日历算日期(不用 UTC): 测试进程固定在一个时区上, 用例在哪台机器上跑结果都一样
// (否则「北京时间 0 ~ 8 点 UTC 还是前一天」这类断言在别的时区上会空过)
process.env.TZ = 'Asia/Shanghai';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.resolve(__dirname, '..');
const TEMPLATE = path.join(REPO, 'server', 'templates', 'admin', 'macro.html');
const ECHARTS = path.join(REPO, 'server', 'static', 'js', 'echarts.min.js');

// ── 页面的主题变量(app.css 里的值): 沙箱里的 getComputedStyle 按当前主题返回 ──
// 其中几个故意与页面脚本里的兜底值差一点(浅色 --axis、深色 --surface / --ink2 / --grid): 页面要是没去读主题变量、
// 一直用兜底值, 测试看得出来
const CSS = {
  light: {'--ink': '#0b0b0b', '--ink2': '#52514e', '--muted': '#898781', '--grid': '#e1e0d9', '--axis': '#c4c3b8',
          '--surface': '#fcfcfb', '--red': '#e34948', '--aqua': '#1baf7a'},
  dark: {'--ink': '#f0efec', '--ink2': '#c4c3ba', '--muted': '#898781', '--grid': '#2d2d2c', '--axis': '#383835',
         '--surface': '#1b1b1a', '--red': '#e66767', '--aqua': '#199e70'},
};
// 序列配色: 固定顺序 蓝 / 红 / 紫 / 琥珀 / 青
const PAL = {light: ['#2a78d6', '#e34948', '#6250d6', '#eda100', '#1baf7a'],
             dark: ['#3987e5', '#e66767', '#6250d6', '#bf880f', '#199e70']};

// ── 夹具数据 ──
const DAYS = ['2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13', '2026-11-16', '2026-11-17', '2026-11-18',
              '2026-11-19', '2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27'];
const MONTHS = ['2026-05-31', '2026-06-30', '2026-07-31', '2026-08-31', '2026-09-30', '2026-10-31'];
const LPR_DAYS = ['2026-05-20', '2026-06-22', '2026-07-20', '2026-08-20', '2026-09-22', '2026-10-20', '2026-11-20'];
const QUARTERS = ['2025-03-31', '2025-06-30', '2025-09-30', '2025-12-31', '2026-03-31', '2026-06-30', '2026-09-30'];
const lin = (a, b, n) => Array.from({length: n}, (_, i) => +(a + (b - a) * i / (n - 1)).toFixed(4));

function series(code, name, short, unit, decimals, freq, dates, vals) {
  const pts = dates.map((d, i) => [d, vals[i]]);
  return {code, name, short, unit, decimals, freq, source: '夹具', n: pts.length, points: pts,
          latest: {date: dates[dates.length - 1], value: vals[vals.length - 1], prev: vals[vals.length - 2],
                   prev_date: dates[dates.length - 2], pct_all: 50, pct_5y: 50}};
}
const D = (code, name, short, unit, decimals, vals) => series(code, name, short, unit, decimals, 'D', DAYS, vals);
const Mo = (code, name, short, unit, decimals, vals) => series(code, name, short, unit, decimals, 'M', MONTHS, vals);
const Q = (code, name, short, unit, decimals, vals) => series(code, name, short, unit, decimals, 'Q', QUARTERS, vals);
const LPR = (code, name, short, vals) => series(code, name, short, '%', 2, 'D', LPR_DAYS, vals);
const n = DAYS.length;

// 各序列的值: 大多是 14 个交易日里一路走高的假数据; 末两个值照着 2026-11-26 / 11-27 的真实数写, 断言里好认
const VALS = {
  pe_all: lin(14, 15.6577, n).map((v, i) => i === n - 2 ? 15.0185 : v),
  pb_all: lin(1.3, 1.5755, n).map((v, i) => i === n - 2 ? 1.5112 : v),
  pe300: lin(11, 12.852, n),
  mv_total: lin(100, 115.0388, n).map((v, i) => i === n - 2 ? 110.0209 : v),
  erp: lin(3, 4.7894, n).map((v, i) => i === n - 2 ? 5.0673 : v),
  cn10y: lin(2, 1.5972, n).map((v, i) => i === n - 2 ? 1.5912 : v),
  cn2y: lin(1.6, 1.2094, n), cn5y: lin(1.8, 1.3322, n), cn30y: lin(2.6, 2.0732, n),
  us10y: lin(3.6, 4.94, n).map((v, i) => i === n - 2 ? 4.85 : v),      // 11-26 美国休市: 接口里本来没有这一天
  us2y: lin(3.4, 4.69, n),
  spread10y: lin(-1.6, -3.3428, n), us_term: lin(0.2, 0.25, n),
  shibor_3m: lin(1.5, 1.4, n), shibor_1y: lin(1.5, 1.44, n), shibor_on: lin(1.6, 1.28, n).map((v, i) => i === 3 ? 0.55 : v),
  usdcnh: lin(6.8, 6.6552, n).map((v, i) => i === n - 2 ? 6.6552 : v),   // 与上一日持平
  spx: lin(6900, 7297.4886, n), hsi: lin(21000, 22694.77, n), n225: lin(55000, 58711.11, n),
  gold: lin(700, 785.84, n), crude: lin(540, 602.4, n),
};
function overview() {
  const S = {};
  const add = x => { S[x.code] = x; };
  add(D('pe_all', '全A市盈率 PE(TTM)', '全A PE', '倍', 2, VALS.pe_all));
  add(D('pb_all', '全A市净率 PB', '全A PB', '倍', 2, VALS.pb_all));
  add(D('pe300', '沪深300市盈率 PE(TTM)', '沪深300 PE', '倍', 2, VALS.pe300));
  add(D('mv_total', '全A总市值', '全A总市值', '万亿元', 2, VALS.mv_total));
  add(D('erp', '股债利差', '股债利差', '%', 2, VALS.erp));
  add(D('cn10y', '中国国债收益率·10年期', '中国10年', '%', 2, VALS.cn10y));
  add(D('cn2y', '中国国债收益率·2年期', '中国2年', '%', 2, VALS.cn2y));
  add(D('cn5y', '中国国债收益率·5年期', '中国5年', '%', 2, VALS.cn5y));
  add(D('cn30y', '中国国债收益率·30年期', '中国30年', '%', 2, VALS.cn30y));
  add(D('us10y', '美国国债收益率·10年期', '美国10年', '%', 2, VALS.us10y));
  add(D('us2y', '美国国债收益率·2年期', '美国2年', '%', 2, VALS.us2y));
  add(D('spread10y', '中美10年期国债利差(中国 − 美国)', '中美利差', '%', 2, VALS.spread10y));
  add(D('us_term', '美国国债期限利差(10年 − 2年)', '美债10Y−2Y', '%', 2, VALS.us_term));
  add(D('shibor_3m', 'Shibor·3个月', 'Shibor 3M', '%', 2, VALS.shibor_3m));
  add(D('shibor_1y', 'Shibor·1年', 'Shibor 1Y', '%', 2, VALS.shibor_1y));
  add(D('shibor_on', 'Shibor·隔夜', 'Shibor 隔夜', '%', 2, VALS.shibor_on));
  add(LPR('lpr_1y', 'LPR·1年期', 'LPR 1年', [3.0, 3.0, 3.0, 3.0, 3.0, 3.0, 3.0]));
  add(LPR('lpr_5y', 'LPR·5年期以上', 'LPR 5年', [3.5, 3.5, 3.5, 3.5, 3.5, 3.5, 3.5]));
  add(D('usdcnh', '美元兑离岸人民币', '美元兑离岸人民币', '', 4, VALS.usdcnh));
  add(Mo('m1_yoy', 'M1·同比', 'M1同比', '%', 1, [3.0, 3.1, 3.4, 2.5, 3.2, 4.4]));
  add(Mo('m2_yoy', 'M2·同比', 'M2同比', '%', 1, [8.0, 2.3, 8.0, 7.8, 7.2, 7.1]));
  add(Mo('m1_m2', 'M1 − M2 同比剪刀差', 'M1−M2', 'pp', 1, [-5.0, 0.8, -4.6, -5.3, -4.0, -2.7]));   // = M1同比 − M2同比; 有一根是正的
  add(Mo('sf_inc', '社会融资规模增量·当月值', '社融增量', '亿元', 0, [2000, 35000, 800, 25000, 35476, 11429]));
  add(Mo('sf_stock', '社会融资规模存量', '社融存量', '万亿元', 2, [460, 463, 466, 467.5, 468.17, 469.16]));
  add(Mo('sf_stock_yoy', '社融存量同比', '社融存量同比', '%', 1, [8.0, 8.2, 8.1, 7.5, 7.11, 7.19]));
  add(Mo('pmi', '制造业PMI', '制造业PMI', '', 1, [49.5, 49.6, 49.3, 49.8, 50.1, 49.3]));
  add(Mo('pmi_prod', '制造业PMI·生产指数', '生产', '', 1, [50.0, 50.2, 49.9, 50.5, 51.7, 49.8]));
  add(Mo('pmi_order', '制造业PMI·新订单指数', '新订单', '', 1, [49.0, 49.1, 48.8, 49.9, 50.5, 49.4]));
  add(Mo('pmi_nm', '非制造业PMI·商务活动', '非制造业', '', 1, [50.0, 50.4, 49.9, 50.2, 50.2, 49.7]));
  add(Mo('pmi_all', '综合PMI·产出指数', '综合PMI', '', 1, [50.2, 50.6, 50.1, 50.4, 50.7, 49.7]));
  add(Mo('cpi_yoy', 'CPI·同比', 'CPI同比', '%', 1, [0.1, 0.2, 0.3, 0.4, 0.9, 0.7]));
  add(Mo('ppi_yoy', 'PPI·同比', 'PPI同比', '%', 1, [3.0, 3.4, 3.6, 4.0, 5.0, 5.7]));
  add(Q('gdp_yoy', 'GDP·累计同比(官方)', 'GDP累计同比', '%', 1, [5.4, 5.3, 5.2, 5.0, 5.0, 4.7, 4.6]));
  add(Q('gdp_q', 'GDP·单季(现价)', '单季GDP', '万亿元', 2, [32.0, 34.0, 35.0, 42.0, 33.4, 36.2, 37.5]));
  add(Q('gdp_ttm', 'GDP·滚动4季(现价)', '滚动4季GDP', '万亿元', 2, [138.75, 138.75, 140.19, 143.0, 143.77, 145.2, 145.9]));
  add(D('spx', '标普500指数', '标普500', '', 0, VALS.spx));
  add(D('hsi', '恒生指数', '恒生指数', '', 0, VALS.hsi));
  add(D('n225', '日经225指数', '日经225', '', 0, VALS.n225));
  add(D('gold', '沪金主力连续(元/克)', '沪金主力', '', 2, VALS.gold));
  add(D('crude', 'INE原油主力连续(元/桶)', 'INE原油主力', '', 2, VALS.crude));
  return {years: 5, today: '2026-11-29', series: S};
}

// 巴菲特指标: 夹具里是 2021-11-10 起的日线(够看出「默认窗口 5 年」), 末点 2026-11-27 = 78.8
const NOW = new Date(2026, 10, 29, 10, 0, 0).getTime();            // 沙箱里的「现在」= 2026-11-29 10:00(夹具日期的后两天)
function bdays(a, b) {                                              // [a, b] 之间的工作日(ISO 日期), 含两端
  const out = [], pad = x => String(x).padStart(2, '0');
  for (let d = new Date(a + 'T00:00:00'), end = new Date(b + 'T00:00:00'); d <= end; d.setDate(d.getDate() + 1))
    if (d.getDay() !== 0 && d.getDay() !== 6) out.push(`${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`);
  return out;
}
function buffett() {
  const dates = bdays('2021-11-10', '2026-11-27'), N = dates.length;
  const ratio = dates.map((d, i) => +(66 + 14 * i / (N - 1) + 9 * Math.sin(i / 41)).toFixed(1));
  ratio[N - 3] = 75.3; ratio[N - 2] = 75.4; ratio[N - 1] = 78.8;
  return {series: dates.map((d, i) => ({date: d, mv_yi: Math.round(ratio[i] * 14590), gdp_year: +d.slice(0, 4) - 1, ratio: ratio[i]})),
          latest: {date: '2026-11-27', mv_yi: 1150388, gdp_year: 2025, ratio: 78.8, pct_all: 77.5, pct_5y: 68.0,
                   gdp_ttm: 145.9, gdp_quarter: '2026Q3'}};
}
function floatData() {
  return {hist: [{month: '2026-07', amount_yi: 3920.5, n_events: 60}, {month: '2026-08', amount_yi: 3945.2, n_events: 70},
                 {month: '2026-09', amount_yi: 3905.0, n_events: 66}, {month: '2026-10', amount_yi: 3960.1, n_events: 71}],
          cur: {month: '2026-11', done_yi: 1652.4, plan_yi: 166.7, n_done: 20, n_plan: 8},
          future: [{month: '2026-12', plan_yi: 2571.3, done_yi: 0, n_done: 0, n_plan: 90},
                   {month: '2027-01', plan_yi: 1836.9, done_yi: 0, n_done: 0, n_plan: 80},
                   {month: '2027-02', plan_yi: 1252.6, done_yi: 0, n_done: 0, n_plan: 70}],
          latest_day: '2026-11-27'};
}

// ── 最小 DOM ──
class El {
  constructor(id) {
    this.id = id; this.style = {display: ''}; this.dataset = {}; this._html = ''; this.textContent = '';
    this.onclick = null; this._cls = new Set();
  }
  get innerHTML() { return this._html; }
  set innerHTML(v) { this._html = String(v); }
  get innerText() {
    return this._html.replace(/<[^>]+>/g, ' ').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
      .replace(/&quot;/g, '"').replace(/\s+/g, ' ').trim();
  }
  get classList() {
    const s = this._cls;
    return {toggle: (c, on) => { if (on) s.add(c); else s.delete(c); }, contains: c => s.has(c)};
  }
  get className() { return [...this._cls].join(' '); }
  set className(v) { this._cls = new Set(String(v).split(/\s+/).filter(Boolean)); }
  getBoundingClientRect() { return {width: 520, height: 210, left: 0, top: 0, right: 520, bottom: 210, x: 0, y: 0}; }
}

const pageScript = () => {
  const html = fs.readFileSync(TEMPLATE, 'utf8');
  const blocks = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
  const js = blocks.find(b => b.includes('宏观策略页改版'));
  if (!js) throw new Error('模板里找不到宏观图表那段脚本');
  if (/\{\{/.test(js)) throw new Error('宏观图表脚本里有 Jinja 占位符');
  return {html, js};
};

/**
 * 打开页面: real = false 用手写的 ECharts 桩, true 用仓库自带的 ECharts(服务端渲染, 尺寸 width × height)。
 * responses: {接口地址片段: 数据 | {fail: '原因'} | {pending: true}}; 缺省用夹具数据。
 * → {G(表达式), els, charts, urls, consoleErrors, setTheme, flush, world}
 */
function open(opts) {
  const o = Object.assign({real: false, theme: 'light', width: 520, height: 210, responses: {}} , opts);
  const {html, js} = pageScript();
  const els = {}, chartEls = [], tblBtns = [], yearBtns = [];
  const byId = id => els[id] || (els[id] = new El(id));
  for (const m of html.matchAll(/<(\w+)[^>]*\sid="([^"]+)"[^>]*>/g))     // 模板里一开始就藏着的元素(表格视图)
    if (/display:\s*none/.test(m[0])) byId(m[2]).style.display = 'none';
  for (const m of html.matchAll(/<div class="mchart[^"]*" id="([^"]+)"/g)) chartEls.push(byId(m[1]));
  for (const m of html.matchAll(/<button class="btn small" data-tbl="([^"]+)"/g)) {
    const b = new El(''); b.dataset.tbl = m[1]; tblBtns.push(b);
  }
  for (const m of html.matchAll(/<button class="btn small( active)?" data-years="(\d+)"/g)) {
    const b = new El(''); b.dataset.years = m[2]; b._text = m[2] === '0' ? '全部' : m[2] + '年';
    if (m[1]) b._cls.add('active'); yearBtns.push(b);
  }
  const documentElement = {
    _theme: o.theme,
    getAttribute: k => (k === 'data-theme' ? documentElement._theme : null),
    setAttribute: (k, v) => { if (k === 'data-theme') setTheme(v); },
  };
  const observers = [];
  class MutationObserver { constructor(cb) { this.cb = cb; } observe() { observers.push(this.cb); } }
  function setTheme(t) { documentElement._theme = t; observers.forEach(cb => cb()); }
  // 真 ECharts 量文字宽度要用 canvas: 给它一个能量宽的假 canvas(按 7px / 字估), 其余绘图方法都是空操作
  const canvasCtx = new Proxy({}, {get: (t, k) => (k === 'measureText' ? s => ({width: String(s).length * 7}) : () => {}),
                                   set: () => true});
  const createElement = tag => (String(tag).toLowerCase() === 'canvas'
    ? {style: {}, width: 0, height: 0, getContext: () => canvasCtx} : new El(''));
  const document = {
    title: '', documentElement, createElement,
    querySelector: sel => (sel === 'meta[name="csrf-token"]' ? {content: 'csrf-token'} : null),
    getElementById: byId,
    querySelectorAll(sel) {
      if (sel === '.mchart') return chartEls;
      if (sel === '[data-tbl]') return tblBtns;
      if (sel === '.mrange [data-years]') return yearBtns;
      if (sel === '.mrange .active') return yearBtns.filter(b => b._cls.has('active'));
      return [];
    },
    addEventListener() {},
  };
  const defaultResponses = {'api/macro/overview': () => overview(), 'api/macro/buffett': () => buffett(),
                            'api/macro/float': () => floatData()};
  const urls = [];
  const fetch = async url => {
    urls.push(String(url));
    const key = Object.keys(o.responses).find(k => String(url).includes(k))
      || Object.keys(defaultResponses).find(k => String(url).includes(k));
    const r = key ? (o.responses[key] || defaultResponses[key]) : undefined;
    if (!r) return {ok: false, status: 404, json: async () => ({})};
    // 替身可以是函数: 按次给出不同的结果(比如过一会儿才开始失败), 也可以返回一个 Promise(由用例决定它什么时候回)
    const v = typeof r === 'function' ? await r(String(url)) : r;
    if (v && v.pending) return new Promise(() => {});                  // 一直不回
    if (v && v.fail) return {ok: false, status: 500, json: async () => ({msg: v.fail})};
    return {ok: true, status: 200, json: async () => v};
  };
  const getComputedStyle = () => ({getPropertyValue: name => CSS[documentElement._theme][name] || ''});
  const consoleErrors = [];
  const quietConsole = Object.assign({}, console, {log() {}, warn() {}, info() {},
    error: (...a) => consoleErrors.push(a.map(String).join(' '))});
  const charts = {};                                       // 图的容器 id → 实例(桩或真 ECharts)
  // 时钟固定: 页面拿 Date.now() 判断数据是不是滞后, 夹具的日期写死在 2026-11, 不能跟着真实日期走
  let clock = NOW;
  class FakeDate extends Date {
    constructor(...a) { if (a.length === 0) super(clock); else super(...a); }
    static now() { return clock; }
  }
  const ctx = vm.createContext({
    document, fetch, MutationObserver, getComputedStyle, console: quietConsole, URLSearchParams, Date: FakeDate,
    window: {addEventListener() {}}, setTimeout, clearTimeout, setInterval, clearInterval, process, __charts: charts,
  });
  if (o.real) {
    vm.runInContext(fs.readFileSync(ECHARTS, 'utf8'), ctx);
    // 服务端渲染: 没有容器可量, 尺寸固定; 按容器 id 记下每个实例, dispose 时移除(页面切主题时先 dispose 再重建)
    vm.runInContext(`
      (function () {
        const init = echarts.init;
        echarts.init = function (el) {
          const c = init(null, null, {renderer: 'svg', ssr: true, width: ${o.width}, height: ${o.height}});
          __charts[el.id] = c;
          const dispose = c.dispose.bind(c);
          c.dispose = function () { dispose(); delete __charts[el.id]; };
          return c;
        };
      })();`, ctx);
  } else {
    vm.runInContext(`
      const echarts = {init(el) {
        const c = {el, raw: null, calls: 0, disposed: false,
                   setOption(o) { this.raw = o; this.calls++; },
                   dispose() { this.disposed = true; delete __charts[el.id]; },
                   resize() {}};
        __charts[el.id] = c;
        return c;
      }};`, ctx);
  }
  vm.runInContext(js, ctx);
  const world = {
    els, charts, urls, consoleErrors, observers, tblBtns, yearBtns, chartEls, setTheme, el: byId,
    setClock(t) { clock = t; },                       // 挪动页面眼里的「现在」(毫秒时间戳; 之后要触发一次重画才生效)
    async flush(ms) { await new Promise(r => setTimeout(r, ms || 40)); },
  };
  return {G: e => vm.runInContext(e, ctx), js, html, world};
}

module.exports = {open, overview, buffett, floatData, DAYS, MONTHS, LPR_DAYS, QUARTERS, VALS, PAL, CSS, lin, bdays, pageScript, REPO};
