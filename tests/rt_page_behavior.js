// 实时行情页的页面脚本 × 手写的 ECharts 桩: 交给 ECharts 的配置、各处文字(指标卡 / 指数概览 / 外围 / 分量 / 数据表 / 状态行)、
// 交互(回看某一天 / 回到当日 / 数据表 / 切主题)、出错时的样子。期望值都从 rt_page_sandbox.js 的夹具数据算, 不另手写。
// 「真实 ECharts 画出来是什么样」在 rt_page_echarts_real.js。由 tests/test_rt_page.py 调用; 断言失败退出码 1。不碰任何库。
'use strict';
const assert = require('assert');
const S = require('./rt_page_sandbox.js');

const {V, hm, MINUTES, COMPS, WEIGHTS, LABEL, RAW, PREV_CLOSE, ydayCum, ydayPx, PAL, CSS, strip} = S;
const J = x => JSON.stringify(x);
const f = (v, d = 2) => Number(v).toFixed(d);                       // 和页面一样的写法(同一个 JS 引擎, 四舍五入不差); 缺省两位
const sgn = (v, d = 2) => { if (v == null) return '--'; const s = f(v, d); return Number(s) === 0 ? f(0, d) : (v > 0 ? '+' : '') + s; };   // 和页面同一个写法
const yi = v => (Math.abs(v) >= 10000 ? f(v / 10000, 2) + ' 万亿' : Math.round(v).toLocaleString('en-US') + ' 亿');
const stage = s => S.LABELS[S.TH.filter(t => s > t).length];
// 回看某一天时接口给什么(用例里改过的夹具走这里, 不去动沙箱里共用的那一份 — 各条用例是同时跑的)
const replay = payload => ({'api/rt/day?date=': url => (url.endsWith('date=' + payload.date) ? payload : {status: 404, msg: '无存档'})});

let n = 0, bad = 0;
const pending = [];
function test(name, fn) {
  pending.push((async () => {
    try { await fn(); n++; return 'ok   ' + name; }
    catch (e) { n++; bad++; return 'FAIL ' + name + '\n     ' + String(e && e.stack || e).split('\n').slice(0, 6).join('\n     '); }
  })());
}
const open = async opts => { const P = S.open(opts); await P.world.settle(); return P; };
const series = (o, name) => { const s = (o.series || []).find(x => x.name === name); assert(s, '没有这条序列: ' + name); return s; };
const tiles = html => html.split('<div class="rtk">').slice(1).map(strip);   // 五张指标卡各自的文字
const names = o => (o.series || []).map(x => x.name);

// ── 改版前就有的两个缺陷(15 秒一档的原始存档日: 昨日两条线是空的、分钟量柱一根不画) ──

test('15 秒一档的存档: 分钟量柱按分钟槽对齐(原先一根都不画), 每分钟的量 = 累计量之差', async () => {
  const data = S.live(60), P = await open({responses: {'api/rt/latest': () => data}});
  const bars = series(P.world.opt('main'), '分钟量(万手)').data.map(b => b.value), raw = series(P.world.opt('main'), '分钟量(万手)').data;
  const vol = i => (data._s.cumvol[i] - data._s.cumvol[i - 1]) / 1e4;            // 累计量之差(页面就是这么算的)
  assert(bars[0][0] === '09:30' && bars[0][1] === null, '第一分钟没有差分: 不编一个开盘累计的假尖峰');
  assert([1, 2, 3, 59].every(i => bars[i][0] === hm(i) && Math.abs(bars[i][1] - vol(i)) < 1e-6 && Math.abs(vol(i) - V.vol(i) / 1e4) < 1e-6), J(bars.slice(0, 4)));
  assert(bars.length === MINUTES && bars.slice(60).every(b => b[1] === null), '10:30 之后还没有');
  const closes = data._s.close, red = CSS.light['--red'], aqua = CSS.light['--aqua'];
  const expect = closes.slice(1).map((c, i) => (c >= closes[i] ? red : aqua));
  assert(J(raw.slice(1, 60).map(b => b.itemStyle.color)) === J(expect), '这一分钟比上一分钟高(或持平)是红的, 否则是绿的');
  const down = closes.findIndex((c, i) => i && c < closes[i - 1]);
  assert(down > 0 && raw[down].itemStyle.color === aqua, '夹具里有跌的分钟, 它是绿的(不然上面那条断言只验了红色)');
});

test('15 秒一档的存档: 昨日累计额、昨日同时刻、昨日 ETF 三条对照线都画出来了(原先整条是空的)', async () => {
  const P = await open();
  const m = P.world.opt('main'), e = P.world.opt('etf');
  const yd = series(m, '昨日累计额(亿)').data, px = series(m, '昨日同时刻').data, ye = series(e, '昨日累计').data;
  assert(J(yd.slice(0, 3)) === J([ydayCum(0), ydayCum(1), ydayCum(2)]) && yd.length === MINUTES && yd.every(v => v != null));
  assert(J(px.slice(0, 2)) === J([ydayPx(0), ydayPx(1)]) && f(px[MINUTES - 1], 2) === f(PREV_CLOSE, 2), '昨日 15:00 收在今天的昨收上');
  assert(J(ye.slice(0, 2)) === J([+f(308.3 / MINUTES, 1), +f(308.3 * 2 / MINUTES, 1)]) && ye.length === MINUTES && ye.every(v => v != null), '昨日的线全天都有');
  assert(series(m, '上证').lineStyle.color === PAL.light[0] && series(m, '上证').lineStyle.width === 2);
  assert(series(m, '昨日同时刻').lineStyle.type === 'dashed' && series(m, '昨日累计额(亿)').lineStyle.color === CSS.light['--muted']);
  assert(series(m, '今日累计额(亿)').lineStyle.color === PAL.light[3]);
  assert(J(names(m)) === J(['上证', '昨日同时刻', '今日累计额(亿)', '昨日累计额(亿)', '分钟量(万手)']));
  assert(m.series[4].xAxisIndex === 2 && m.series[4].yAxisIndex === 2 && m.xAxis.length === 3 && m.grid.length === 3);   // 三 grid, 各自一个轴
  assert(m.xAxis[2].axisLabel.color === CSS.light['--muted'] && m.yAxis[0].splitLine.lineStyle.color === CSS.light['--grid'], '读的是主题变量');
  assert(m.markLine === undefined && m.series[0].markLine.data[0].yAxis === PREV_CLOSE && m.series[0].markLine.label.position === 'insideEndTop');
});

test('重建过的分钟档(时刻不带秒)和以前一样', async () => {
  const P = await open({responses: {'api/rt/latest': () => S.oldDay()}});
  const bars = series(P.world.opt('main'), '分钟量(万手)').data;
  assert(bars[1].value[0] === '09:31' && bars[1].value[1] !== null && bars.length === MINUTES);
  assert(series(P.world.opt('main'), '昨日累计额(亿)').data.slice(0, 2).every(v => v !== null) && series(P.world.opt('main'), '昨日累计额(亿)').data[2] === null);
});

// ── 指标卡 ──

test('盘中: 五张指标卡 — 上证(开高低收取自实时概览)、两市成交额(较昨日同时刻 / 预计全天)、情绪、涨停结构、涨跌家数', async () => {
  const data = S.live(60), q = S.quotes(), s = data._s, i = 59, P = await open({responses: {'api/rt/latest': () => data, 'api/rt/quotes': () => q}});
  const t = tiles(P.world.el('rtKpis').innerHTML);
  assert(t.length === 5, t.length);
  const c = s.close[i], chg = c - PREV_CLOSE, pct = (c / PREV_CLOSE - 1) * 100;
  const [o, h, l] = [q.idx[0].open, q.idx[0].high, q.idx[0].low];
  assert(t[0] === `上证指数 ${f(c)} ${sgn(chg)} (${sgn(pct)}%) 开 ${f(o)} · 高 ${f(h)} · 低 ${f(l)} 振幅 ${f((h - l) / PREV_CLOSE * 100)}% · 昨收 ${f(PREV_CLOSE)}`, t[0]);
  const total = s.cumamt[i] + s.amt2[i], scale = 1 + S.META.prev_amt2 / S.META.prev_amt, base = ydayCum(i) * scale, prevTotal = S.META.prev_amt * scale;
  assert(t[1] === `两市成交额 ${yi(total)} 较昨日同时刻 ${sgn((total / base - 1) * 100)}% 沪 ${yi(s.cumamt[i])} · 深 ${yi(s.amt2[i])} `
    + `昨日全天 ${yi(prevTotal)} · 预计全天 ${yi(total / base * prevTotal)}`, t[1]);
  const sc = V.score(i), all = Array.from({length: 60}, (_, k) => V.score(k));
  assert(t[2] === `实时情绪 ${sgn(sc, 1)} ${stage(sc)} 开盘 ${sgn(all[0], 1)} · 日内 ${sgn(Math.min(...all), 1)} ~ ${sgn(Math.max(...all), 1)} V1 对照 ${sgn(sc + 3, 1)}`, t[2]);
  assert(t[3] === `涨停 / 跌停 ${V.zt(i)} / ${V.dt(i)} 炸板率 ${f(V.zb(i), 1)}% 最高 ${V.lb(i)} 板 · 接力率 ${f(V.jl(i), 1)}%`, t[3]);
  const share = V.up(i) / (V.up(i) + V.down(i) + V.flat(i)) * 100;
  assert(t[4] === `上涨 / 下跌家数 ${V.up(i)} / ${V.down(i)} 上涨占比 ${f(share, 1)}% 平盘 ${V.flat(i)} · 涨跌比 ${f(V.up(i) / V.down(i), 2)}`, t[4]);
  const html = P.world.el('rtKpis').innerHTML;
  assert(html.includes(`<div class="rtk-d mk-up">${sgn(chg)} <span`), '比昨收高: 红');
  assert(html.includes(`<div class="rtk-d mk-down">较昨日同时刻 ${sgn((total / base - 1) * 100)}%</div>`), '比昨日同时刻少: 绿');
  assert(!/rtk-v[^>]*mk-(up|down)/.test(html), '大数本身不染色');
});

test('走完的一天: 开高低收取自行情库(更新链跑完才有), 成交额比的是昨日全天、不再「预计」', async () => {
  const d = S.closed(), s = d._s, i = MINUTES - 1, P = await open({responses: {'api/rt/latest': () => d}});
  const t = tiles(P.world.el('rtKpis').innerHTML);
  const day = d.meta.day, c = s.close[i];
  assert(t[0] === `上证指数 ${f(c)} ${sgn(c - PREV_CLOSE)} (${sgn((c / PREV_CLOSE - 1) * 100)}%) 开 ${f(day.open)} · 高 ${f(day.high)} · 低 ${f(day.low)} `
    + `振幅 ${f((day.high - day.low) / PREV_CLOSE * 100)}% · 昨收 ${f(PREV_CLOSE)}`, t[0]);
  const scale = 1 + S.META.prev_amt2 / S.META.prev_amt, total = s.cumamt[i] + s.amt2[i], prevTotal = S.META.prev_amt * scale;
  assert(t[1] === `两市成交额 ${yi(total)} 较昨日全天 ${sgn((total / prevTotal - 1) * 100)}% 沪 ${yi(s.cumamt[i])} · 深 ${yi(s.amt2[i])} 昨日全天 ${yi(prevTotal)}`, t[1]);
  const all = Array.from({length: MINUTES}, (_, k) => V.score(k));
  assert(t[2] === `实时情绪 ${sgn(V.score(i), 1)} ${stage(V.score(i))} 开盘 ${sgn(all[0], 1)} · 日内 ${sgn(Math.min(...all), 1)} ~ ${sgn(Math.max(...all), 1)} `
    + `V1 对照 ${sgn(V.score(i) + 3, 1)} 当日收盘评分 ${sgn(d.comps.stored, 1)}`, t[2]);
  assert(P.world.el('rtSummary').innerText === `○ 盘后/休市 2026-12-04 更新 2026-12-04 15:05:45 · 采样 ${MINUTES} 点 · 采集线程运行中`, P.world.el('rtSummary').innerText);
});

test('实时概览是别的日子的(开盘前接口还给着上一交易日): 不拿它当这一天的开高低收, 从采样点里推', async () => {
  const q = S.quotes(), data = S.live(60), s = data._s;
  q.idx[0].t = '20261203150003';                                                    // 行情日 = 12-03 ≠ 显示日
  const P = await open({responses: {'api/rt/latest': () => data, 'api/rt/quotes': () => q}});
  const close = s.close[59];
  const t = tiles(P.world.el('rtKpis').innerHTML)[0];
  const his = Array.from({length: 60}, (_, k) => V.close(k));
  assert(t === `上证指数 ${f(close)} ${sgn(close - PREV_CLOSE)} (${sgn((close / PREV_CLOSE - 1) * 100)}%) 开 ${f(his[0])} · 高 ${f(Math.max(...his))} · 低 ${f(Math.min(...his))} `
    + `振幅 ${f((Math.max(...his) - Math.min(...his)) / PREV_CLOSE * 100)}% · 昨收 ${f(PREV_CLOSE)}`, t);
});

test('回看改版前的存档日: 涨停结构、涨跌家数用行情库里的收盘值并注明; 成交额只说上证', async () => {
  const d = S.oldDay(), P = await open();
  P.world.clickDay('2026-12-02');
  await P.world.settle();
  const t = tiles(P.world.el('rtKpis').innerHTML), m = d.meta.mood, s = d._s, i = MINUTES - 1;
  assert(t[0].startsWith(`上证指数 ${f(s.close[i])} ${sgn(s.close[i] - PREV_CLOSE)}`), t[0]);
  assert(t[1] === `上证成交额 ${yi(s.cumamt[i])} 较昨日全天 ${sgn((s.cumamt[i] / S.META.prev_amt - 1) * 100)}% 这一天的存档里没有深市的数 昨日全天 ${yi(S.META.prev_amt)}`, t[1]);
  assert(t[3] === `涨停 / 跌停 ${m.zt_count} / ${m.dt_count} 炸板率 ${f(m.zb_rate, 1)}% 最高 ${m.lb_max} 板 · 接力率 ${f(m.jl_rate, 1)}% 收盘值(行情库)`, t[3]);
  // 收盘的平盘家数也在行情库那一份数据里(mood.flat_count, 服务端从个股日线库数的): 改版前的存档日采样里没有平盘, 占比照样把平盘算进分母
  assert(t[4] === `上涨 / 下跌家数 ${m.up_count} / ${m.down_count} 上涨占比 ${f(m.up_count / (m.up_count + m.down_count + m.flat_count) * 100, 1)}% 平盘 ${m.flat_count} · 涨跌比 ${f(m.up_count / m.down_count, 2)} 收盘值(行情库)`, t[4]);
  assert(t[2].endsWith(`当日收盘评分 ${sgn(d.comps.stored, 1)}`), t[2]);
});

test('什么都没有的日子: 各项写「--」和「这一天的存档里没有…」, 不编数', async () => {
  const d = S.oldDay();
  d.meta = {...d.meta, mood: null, yday: {...d.meta.yday, points: {}}};
  d.samples = d.samples.map(x => ({t: x.t, close: x.close, score: x.score}));
  const P = await open({responses: replay(d)});
  P.world.clickDay('2026-12-02');
  await P.world.settle();
  const t = tiles(P.world.el('rtKpis').innerHTML);
  assert(t[3] === '涨停 / 跌停 -- / -- 炸板率 --% 最高 -- 板 · 接力率 --% 这一天的存档里没有涨停结构', t[3]);
  assert(t[4] === '上涨 / 下跌家数 -- / -- 上涨占比 --% 平盘 -- · 涨跌比 -- 这一天的存档里没有涨跌家数', t[4]);
  assert(t[1] === `上证成交额 -- 较昨日全天 --% 这一天的存档里没有深市的数 昨日全天 ${yi(S.META.prev_amt)}`, t[1]);
});

// ── 指数概览 / 外围行情 ──

test('指数概览和外围行情: 一格一个(上行 名称 + 涨跌幅, 下行 点位 … 成交额或时间), 涨跌幅带方向色, 标题里是行情自己的时间', async () => {
  const q = S.quotes(), P = await open({responses: {'api/rt/quotes': () => q}});
  const w = P.world;
  assert(w.el('rtIdxWrap').style.display === '' && w.el('rtGlobalWrap').style.display === '');
  assert(w.el('rtIdxHead').innerText === '指数概览 · 行情时间 12-04 10:29', w.el('rtIdxHead').innerText);
  const cells = w.el('rtIdx').innerHTML.split('<div class="rtc">').slice(1);
  assert(cells.length === q.idx.length);
  assert(strip(cells[0]) === `上证指数 ${sgn(q.idx[0].pct)}% ${f(q.idx[0].price)} 3,727 亿`, cells[0]);
  // 点位和成交额是分开的两段(两头对齐): 第一版把它们和「 · 」排成一串, 真浏览器里窄格放不下, 被截成了「10701.06 · 1.09 …」
  assert(cells[0].includes(`<div class="rtc-s"><span>${f(q.idx[0].price)}</span><span>3,727 亿</span></div>`), cells[0]);
  assert(cells[0].includes('<span class="rtc-v mk-down">') && cells[1].includes('<span>1.09 万亿</span>'));
  const g = w.el('rtGlobal').innerHTML.split('<div class="rtc">').slice(1);
  assert(g.length === q.global.length);
  assert(strip(g[0]) === `恒生指数 -1.17% 22272.52 12-04 16:08` && strip(g[1]) === `道琼斯 -0.77% 50760.79 12-04 16:48`
    && strip(g[2]) === `A50期货 +0.36% 12780.06` && strip(g[3]) === `离岸人民币 +0.08% 6.6650`, g.map(strip).join(' | '));
  assert(g[1].includes('<div class="rtc-s"><span>50760.79</span><span>12-04 16:48</span></div>') && g[2].includes('<span>12780.06</span><span></span>'), '没有行情时间的留空');
  assert(g[3].includes('<span class="rtc-v mk-up">'), '方向色');
  assert(w.urls.includes('/admin/api/rt/quotes') && w.urls.indexOf('/admin/api/rt/quotes') > w.urls.indexOf('/admin/api/rt/latest'));
});

test('行情接口没取到: 那两块写「暂不可用」, 分时 / 情绪 / 指标卡照常(上证的开高低收改从采样点里推)', async () => {
  const P = await open({responses: {'api/rt/quotes': {fail: '行情接口超时'}}});
  const w = P.world;
  assert(w.el('rtIdx').innerText === '指数概览暂不可用(行情接口没取到)' && w.el('rtGlobal').innerText === '外围行情暂不可用(行情接口没取到)');
  assert(tiles(w.el('rtKpis').innerHTML)[0].includes(`开 ${f(V.close(0))} · 高 ${f(Math.max(...Array.from({length: 60}, (_, k) => V.close(k))))} ·`));
  assert(w.consoleErrors.length === 0);
});

test('指数概览晚一步才回来: 先画分时和情绪, 回来之后再补上(不被它挡着); 等着的时候写「取数中」, 不写成「暂不可用」', async () => {
  let release;                                                // 「指数概览」那个请求什么时候回由这条用例说了算
  const gate = new Promise(res => { release = res; });
  const P = await open({responses: {'api/rt/quotes': () => gate}});
  const w = P.world;
  assert(w.urls.includes('/admin/api/rt/quotes') && w.el('rtKpis').innerHTML.includes(`开 ${f(V.close(0))} ·`), '还没回来: 先用采样点里的');
  // 以前这一会儿写的是「暂不可用(行情接口没取到)」: 每回打开页面那两块都先闪一下「暂不可用」, 过一秒才换成数
  assert(w.el('rtIdx').innerText === '指数概览取数中…' && w.el('rtGlobal').innerText === '外围行情取数中…');
  release(S.quotes());
  await w.flush(120);
  assert(w.el('rtIdx').innerHTML.split('<div class="rtc">').length === 4, '三个指数');
  assert(w.el('rtGlobal').innerText.includes('恒生指数') && w.el('rtIdxHead').innerText === '指数概览 · 行情时间 12-04 10:29');
  assert(w.el('rtKpis').innerHTML.includes(`开 ${f(S.quotes().idx[0].open)} ·`), '回来之后上证的开高低收换成了行情里的');
});

test('进回看之前发出去的行情概览这时候才回来: 不画 — 指标卡和指数概览还是那一天的, 外围行情不显示', async () => {
  let release;
  const gate = new Promise(res => { release = res; });
  const P = await open({responses: {'api/rt/quotes': () => gate}}), w = P.world;
  const q = S.quotes(), d = S.closed();
  assert(q.idx[0].open !== d.meta.day.open, '夹具: 行情概览里的开盘价和行情库里的不是一个数');
  w.clickDay('2026-12-04');                                                   // 行情概览还没回来, 先进了回看
  await w.settle();
  release(q);
  await w.flush(120);
  const t = tiles(w.el('rtKpis').innerHTML);
  assert(t.length === 5 && t[0].includes(`开 ${f(d.meta.day.open)} · 高 ${f(d.meta.day.high)} · 低 ${f(d.meta.day.low)}`), t[0]);
  assert(w.el('rtGlobalWrap').style.display === 'none' && w.el('rtIdxHead').innerText.startsWith('指数概览 · 2026-12-04 收盘'), w.el('rtIdxHead').innerText);
  assert(w.el('rtIdx').innerHTML.split('<div class="rtc">').length === 3, '还是行情库里那两个指数');
  w.el('btnToday').onclick();                                                 // 回到当日: 这一份行情概览已经回来了, 不用再等
  await w.settle();
  assert(w.el('rtKpis').innerHTML.includes(`开 ${f(q.idx[0].open)} ·`) && w.el('rtGlobalWrap').style.display === '');
});

test('回看某一天: 指数概览换成行情库里那一天的收盘, 外围行情不显示; 回到当日后恢复', async () => {
  const P = await open(), w = P.world, before = w.urls.length;
  w.clickDay('2026-12-04');
  await w.settle();
  assert(w.urls.slice(before).join(',') === '/admin/api/rt/day?date=2026-12-04', w.urls.slice(before).join(','));
  assert(w.el('rtState').innerText === '回看 2026-12-04' && w.el('bannerReplay').style.display === '');
  assert(w.el('rtGlobalWrap').style.display === 'none' && w.el('rtIdxWrap').style.display === '');
  const d = S.closed();
  assert(w.el('rtIdxHead').innerText === '指数概览 · 2026-12-04 收盘(行情库里有的那几个; 深证成指 / 创业板指的成交额是成分股口径, 和实时概览的口径不同)');
  const cells = w.el('rtIdx').innerHTML.split('<div class="rtc">').slice(1);
  assert(strip(cells[0]) === `上证指数 ${sgn(d.meta.idxs[0].pct)}% ${f(d.meta.idxs[0].close)} 9,342 亿` && cells.length === 2, cells.map(strip).join(' | '));
  w.el('btnToday').onclick();
  await w.settle();
  assert(w.el('rtState').innerText === '● 盘中实时' && w.el('bannerReplay').style.display === 'none');
  assert(w.el('rtGlobalWrap').style.display === '' && w.el('rtIdxHead').innerText === '指数概览 · 行情时间 12-04 10:29');
  w.clickDay('2026-12-03');                                     // 没有存档的一天
  await w.settle();
  assert(w.el('rtSummary').innerText === '2026-12-03 无存档(当日未采集或非交易日)', w.el('rtSummary').innerText);
  assert(w.el('rtKpis').innerHTML === '' && w.el('rtState').innerText === '回看 2026-12-03');
  assert(series(w.opt('main'), '上证').data.every(v => v === null), '上一天的图不留下来冒充');
  assert(w.el('rtIdxWrap').style.display === 'none' && w.el('rtGlobalWrap').style.display === 'none');
});

// ── 分时小图: 涨停 / 跌停、上涨 / 下跌、连板梯队 ──

test('涨停 / 跌停家数和上涨 / 下跌家数的分时小图: 各两条线(涨红跌绿), 10:30 之后还没有', async () => {
  const P = await open(), pool = P.world.opt('pool'), br = P.world.opt('breadth');
  assert(J(names(pool)) === J(['涨停', '跌停']) && J(names(br)) === J(['上涨', '下跌']));
  const cut = arr => J(arr.slice(0, 3)) + '|' + arr.slice(60).every(v => v === null) + '|' + arr.length;
  assert(cut(series(pool, '涨停').data) === J([V.zt(0), V.zt(1), V.zt(2)]) + '|true|' + MINUTES);
  assert(cut(series(pool, '跌停').data) === J([V.dt(0), V.dt(1), V.dt(2)]) + '|true|' + MINUTES);
  assert(cut(series(br, '上涨').data) === J([V.up(0), V.up(1), V.up(2)]) + '|true|' + MINUTES);
  assert(cut(series(br, '下跌').data) === J([V.down(0), V.down(1), V.down(2)]) + '|true|' + MINUTES);
  assert(series(pool, '涨停').lineStyle.color === CSS.light['--red'] && series(pool, '跌停').lineStyle.color === CSS.light['--aqua']);
  assert(br.yAxis.min === 0 && pool.yAxis.min === 0);
});

test('连板梯队: 最新采样点的「几板几家」, 几板从低到高, 柱顶写家数', async () => {
  const P = await open(), o = P.world.opt('ladder'), i = 59;
  assert(o.title.text === `连板梯队 · ${V.lb(i)} 板封顶`);
  assert(J(o.xAxis.data) === J(['1 板', '2 板', '3 板', '4 板']));
  assert(J(o.series[0].data) === J([['1 板', V.zt(i) - 13], ['2 板', 8], ['3 板', 3], ['4 板', 1 + Math.floor(i / 121)]]));
  assert(o.series[0].type === 'bar' && o.series[0].itemStyle.color === CSS.light['--red'] && o.series[0].label.show === true);
  assert(o.tooltip.formatter({data: o.series[0].data[1]}) === `<b>8</b> <span style="color:${CSS.light['--muted']}">家 2 板</span>`);
});

test('回看老存档日: 没有涨跌家数和连板梯度的两张小图写明「这一天的存档里没有」, 涨停那条只画前 72 分钟', async () => {
  const P = await open();
  P.world.clickDay('2026-12-02');
  await P.world.settle();
  const w = P.world, br = w.opt('breadth'), la = w.opt('ladder'), pool = w.opt('pool');
  assert(br.title.subtext.startsWith('这一天的存档里没有涨跌家数') && (br.series || []).length === 0, J(br.title));
  assert(la.title.subtext.startsWith('这一天的存档里没有连板梯队'));
  assert(series(pool, '涨停').data.slice(0, 3).every(v => v !== null) && series(pool, '涨停').data.slice(72, MINUTES - 1).every(v => v === null));
  assert(series(pool, '跌停').data.every(v => v === null));
  assert(J(pool.legend.data) === J(['涨停']), '图例里只列这一天有的那条');
});

// ── 情绪图: V1 对照、近几日的路径、分档线 ──

test('情绪图: 实时情绪之外还有 V1 对照和分档线(±30 不写字, ±60 写「狂热区 / 冰点区」)', async () => {
  const P = await open(), o = P.world.opt('score');
  assert(J(names(o)) === J(['V1对照', '实时情绪']) && J(o.legend.data) === J(['实时情绪', 'V1对照']), '没有近几日就不列这一项');
  assert(series(o, '实时情绪').lineStyle.color === PAL.light[2] && series(o, '实时情绪').showSymbol === true);
  assert(series(o, 'V1对照').lineStyle.color === PAL.light[5] && series(o, 'V1对照').lineStyle.type === 'dashed');
  const ml = series(o, '实时情绪').markLine;
  assert(J(ml.data.map(x => x.yAxis)) === J([0, -60, -30, 30, 60]) && ml.label.formatter({value: 60}) === '≥ 60 狂热区'
    && ml.label.formatter({value: -60}) === '≤ -60 冰点区' && ml.label.formatter({value: 30}) === '' && ml.label.position === 'insideEndTop');
  assert(o.yAxis.min === -105 && o.yAxis.max === 105);
  const z = P.world.opt('zoom');
  assert(z.title.text === `波动放大(开盘${V.score(0) > 0 ? '+' : ''}${V.score(0)} ±20)` && z.yAxis.min === V.score(0) - 20 && z.yAxis.max === V.score(0) + 20);
});

test('情绪图: 近几日的路径是灰的细线、排在后面, 今天那条压在最上面', async () => {
  const d = S.live(60);
  const pts = k => Array.from({length: MINUTES}, (_, i) => (i <= 200 ? +(k + Math.sin(i / 9) * 5).toFixed(1) : null));
  d.meta = {...d.meta, prior: [{date: '2026-12-01', pts: pts(-30)}, {date: '2026-12-02', pts: pts(-40)}, {date: '2026-12-03', pts: pts(-20)}]};
  const P = await open({responses: {'api/rt/latest': () => d}}), o = P.world.opt('score');
  assert(J(names(o)) === J(['近3日', '近3日', '近3日', 'V1对照', '实时情绪']));
  assert(J(o.legend.data) === J(['实时情绪', 'V1对照', '近3日']));
  assert(J(o.series[2].data.slice(0, 2)) === J(pts(-20).slice(0, 2)) && o.series[2].lineStyle.color === CSS.light['--muted'] && o.series[2].silent === true);
  assert(o.series.indexOf(o.series.find(x => x.name === '实时情绪')) > o.series.length - 2, '今天那条排在最后 = 压在上面');
  const tip = o.tooltip.formatter([{dataIndex: 30}]);
  assert(tip.includes(`<b>${hm(30)}</b>`) && tip.includes(`<b>${sgn(V.score(30), 1)}</b>`) && tip.includes('2026-12-03'.slice(5)) && tip.includes(`<b>${sgn(-20 + Math.sin(30 / 9) * 5, 1)}</b>`), tip);
  d.meta.prior = [{date: '2026-12-03', pts: pts(-20)}];
  const P2 = await open({responses: {'api/rt/latest': () => d}});
  assert(J(names(P2.world.opt('score'))) === J(['前一日(12-03)', 'V1对照', '实时情绪']));
});

// ── 提示框 ──

test('分时主图的提示框: 时刻、上证和涨跌幅、昨日同时刻、今日累计额(和昨日同时刻比)、分钟量', async () => {
  const d = S.live(60), s = d._s, P = await open({responses: {'api/rt/latest': () => d}}), i = 30;
  const tip = P.world.opt('main').tooltip.formatter([{dataIndex: i}]);
  const c = s.close[i], yv = ydayCum(i), vol = f((s.cumvol[i] - s.cumvol[i - 1]) / 1e4, 1);
  assert(tip.startsWith(`<b>${hm(i)}</b>`), tip);
  assert(tip.includes(`<b>${f(c)}</b> <span style="color:${CSS.light['--muted']}">上证 (${sgn((c / PREV_CLOSE - 1) * 100)}%)</span></div>`), tip);
  assert(tip.includes(`<b>${f(ydayPx(i))}</b> <span style="color:${CSS.light['--muted']}">昨日同时刻</span>`), tip);
  assert(tip.includes(`<b>${f(s.cumamt[i], 0)} 亿</b> <span style="color:${CSS.light['--muted']}">今日累计额 · 昨日同时刻 ${sgn((s.cumamt[i] / yv - 1) * 100)}%</span>`), tip);
  assert(tip.includes(`<b>${vol} 万手</b> <span style="color:${CSS.light['--muted']}">分钟量</span>`), tip);
  const t0 = P.world.opt('main').tooltip.formatter([{dataIndex: 0}]);
  assert(t0.includes(`<b>--</b> <span style="color:${CSS.light['--muted']}">分钟量</span>`) && t0.includes(`<b>${f(s.cumamt[0], 0)} 亿</b>`), '第一分钟没有差分: 不编一个开盘累计的假尖峰');
  const flat = P.world.opt('main').tooltip.formatter([{dataIndex: 0}]);      // 夹具第 0 分钟几乎等于昨收: 不写「-0.00%」
  assert(flat.includes('上证 (0.00%)'), flat);
  const pt = P.world.opt('pool').tooltip.formatter([{dataIndex: i}]);
  assert(pt === `<b>${hm(i)}</b>` + [[CSS.light['--red'], `${V.zt(i)}`, '涨停'], [CSS.light['--aqua'], `${V.dt(i)}`, '跌停'],
    [CSS.light['--muted'], `${f(V.zb(i), 1)}%`, '炸板率'], [CSS.light['--muted'], `${V.lb(i)}`, '最高连板'], [CSS.light['--muted'], `${f(V.jl(i), 1)}%`, '接力率']]
    .map(([c2, v, nm]) => `<div style="white-space:nowrap"><i style="display:inline-block;width:14px;height:2px;background:${c2};vertical-align:middle;margin:0 6px 3px 0"></i><b>${v}</b> <span style="color:${CSS.light['--muted']}">${nm}</span></div>`).join(''), pt);
  const bt = P.world.opt('breadth').tooltip.formatter([{dataIndex: i}]);
  assert(bt.includes(`<b>${V.up(i)}</b>`) && bt.includes(`<b>${V.down(i)}</b>`) && bt.includes(`<b>${V.flat(i)}</b>`) && bt.includes(`<b>${f(V.up(i) / (V.up(i) + V.down(i) + V.flat(i)) * 100, 1)}%</b> <span style="color:${CSS.light['--muted']}">上涨占比(采样)</span>`), bt);   // 标明是采样里那一刻的: 走完的一天指标卡上的占比用的是收盘值, 和 15:00 这一格不是一个数(12-10: 83.7% 对 83.2%)
  const et = P.world.opt('etf').tooltip.formatter([{dataIndex: i}]);
  assert(et === `<b>${hm(i)}</b>` + [[PAL.light[4], `${f(V.etf(i), 1)} 亿`, '当日累计'], [CSS.light['--muted'], `${f(308.3 * (i + 1) / MINUTES, 1)} 亿`, '昨日累计']]
    .map(([c2, v, nm]) => `<div style="white-space:nowrap"><i style="display:inline-block;width:14px;height:2px;background:${c2};vertical-align:middle;margin:0 6px 3px 0"></i><b>${v}</b> <span style="color:${CSS.light['--muted']}">${nm}</span></div>`).join(''), et);
  assert(P.world.opt('etf').title.text === `宽基ETF累计成交(亿) vs 昨日 · 达成昨日 ${Math.round(V.etf(59) / S.META.prev_etf_yi * 100)}%`);
});

// ── 分量面板 ──

test('分量面板: 15 个分量按组分栏, 条从中间往两边(正红负绿), 写明来源、今日合成和当日评分', async () => {
  const d = S.closed(), P = await open({responses: {'api/rt/latest': () => d}}), html = P.world.el('rtComp').innerHTML;
  assert((html.match(/class="rtr"/g) || []).length === Object.keys(COMPS).length);
  assert(P.world.el('rtComp').innerText.startsWith(`情绪分分量 · 盘中最新采样点 · 今日合成(平滑前) ${sgn(RAW, 1)} → 当日评分 ${sgn(d.comps.stored, 1)}`));
  assert(J([...html.matchAll(/class="rtc-gt">([^<]+)</g)].map(m => m[1])) === J(['涨停结构', '量能', '动量', '位置', '波动']));
  const row = k => {                                          // 某一个分量那一行: [说明(title), 标签, 条的样式, 数值]
    const m = new RegExp(`<div class="rtr" title="([^"]*${LABEL[k]}: [^"]*)">([\\s\\S]*?)</div>`).exec(html);
    assert(m, k);
    return [m[1], /rtr-l">([^<]*)</.exec(m[2])[1], /<i style="([^"]*)">/.exec(m[2])[1], /rtr-v">([^<]*)</.exec(m[2])[1]];
  };
  const wsum = Object.keys(COMPS).reduce((a, k) => a + WEIGHTS[k], 0);
  const barOf = v => `${v >= 0 ? 'left' : 'right'}:50%;background:${v >= 0 ? CSS.light['--red'] : CSS.light['--aqua']};width:${Math.min(50, Math.abs(v) / 2)}%`;
  const v = COMPS.zt_count, [title, label, style, val] = row('zt_count');        // −93.2: 负的分量, 条往左伸, 绿的
  assert(label === '涨停家数' && val === sgn(v, 1) && style === barOf(v), J([label, style, val]));
  assert(title === `涨停家数: 分位分 ${sgn(v, 1)} · 权重 ${f(WEIGHTS.zt_count * 100, 0)}% · 对今日合成的贡献 ${sgn(v * WEIGHTS.zt_count / wsum, 1)}`, title);
  assert(style === `right:50%;background:${CSS.light['--aqua']};width:${Math.min(50, Math.abs(v) / 2)}%`, '负的往左、绿的');
  const pos = row('dt_count'), w = COMPS.dt_count;                               // +45.7: 正的分量, 条往右伸, 红的
  assert(pos[2] === `left:50%;background:${CSS.light['--red']};width:${Math.min(50, Math.abs(w) / 2)}%` && pos[3] === `+${f(w, 1)}`, J(pos.slice(2)));
  assert(row('amp')[2] === barOf(COMPS.amp) && row('lb_max')[2] === barOf(COMPS.lb_max));
  const contrib = Object.keys(COMPS).map(k => COMPS[k] * WEIGHTS[k] / wsum).reduce((a, b) => a + b, 0);
  assert(f(contrib, 1) === f(RAW, 1), '各分量的贡献加起来 = 今日合成');
});

test('分量面板: 只有几个分量在场的时候, 「对今日合成的贡献」按在场的分量的权重归一(全部 15 个都在的时候权重之和正好是 1, 除数写错了分不出来)', async () => {
  const d = S.closed(), vals = {zt_count: -80, rsi: -40};            // 只有两个在场: 权重之和离 1 很远
  const wsum = WEIGHTS.zt_count + WEIGHTS.rsi;
  assert(wsum < 0.5, wsum);
  const raw = (vals.zt_count * WEIGHTS.zt_count + vals.rsi * WEIGHTS.rsi) / wsum;
  d.comps = {source: 'tick', values: vals, weights: {...WEIGHTS}, labels: {...LABEL}, raw: +raw.toFixed(1), stored: null};
  const html = (await open({responses: {'api/rt/latest': () => d}})).world.el('rtComp').innerHTML;
  assert((html.match(/class="rtr"/g) || []).length === 2, '只列在场的两个');
  const of = k => ({zt_count: '涨停家数', rsi: '14日RSI'})[k] + `: 分位分 ${sgn(vals[k], 1)} · 权重 ${f(WEIGHTS[k] * 100, 0)}% · 对今日合成的贡献 ${sgn(vals[k] * WEIGHTS[k] / wsum, 1)}`;
  assert(sgn(raw, 1) !== sgn(vals.zt_count * WEIGHTS.zt_count + vals.rsi * WEIGHTS.rsi, 1), '夹具: 归不归一结果不一样');
  assert(html.includes(`title="${of('zt_count')}">`) && html.includes(`title="${of('rsi')}">`), html.match(/title="[^"]*"/g).join(' | '));
  assert(html.includes(`今日合成(平滑前) <b>${sgn(raw, 1)}</b>`), '表头里的今日合成是服务端给的');
});

test('分量面板: 回看老存档日用当日收盘的分量; 没有分量就写明', async () => {
  const P = await open();
  P.world.clickDay('2026-12-02');
  await P.world.settle();
  assert(P.world.el('rtComp').innerText.includes('情绪分分量 · 当日收盘(行情库) · 今日合成(平滑前)'));
  const Q = await open({responses: replay({...S.oldDay(), comps: null})});
  Q.world.clickDay('2026-12-02');
  await Q.world.settle();
  assert(Q.world.el('rtComp').innerText === '情绪分分量 这一天没有分量数据', Q.world.el('rtComp').innerText);
});

// ── 数据表 ──

test('数据表: 默认收起, 点一下按分钟列出全部序列(10:30 之后还没有的 minute 不列), 再点收起', async () => {
  const d = S.live(60), s = d._s, P = await open({responses: {'api/rt/latest': () => d}}), w = P.world;
  assert(w.el('rtTable').style.display === 'none');
  w.el('btnTable').onclick();
  assert(w.el('rtTable').style.display === '');
  const rows = w.el('rtTable').innerHTML.split('<tr><td>').slice(1);
  assert(rows.length === 60, rows.length);
  const stripRow = r => strip('<div>' + r.replace(/<\/tr>$/, '') + '</div>');
  const i = 30;
  assert(stripRow(rows[i]) === `${hm(i)} ${f(s.close[i])} ${sgn((s.close[i] / PREV_CLOSE - 1) * 100)} ${f((s.cumvol[i] - s.cumvol[i - 1]) / 1e4, 1)} `
    + `${f(s.cumamt[i], 1)} ${f(s.amt2[i], 1)} ${sgn(V.score(i), 1)} ${sgn(V.score(i) + 3, 1)} ${V.zt(i)} ${V.dt(i)} ${V.up(i)} ${V.down(i)}`, stripRow(rows[i]));
  assert(w.el('rtTable').innerHTML.startsWith('<table class="table"><thead><tr><th>时间</th><th>上证</th><th>涨跌幅%</th><th>分钟量(万手)</th>'));
  w.el('btnTable').onclick();
  assert(w.el('rtTable').style.display === 'none');
});

// ── 状态行、刷新节奏、主题 ──

test('状态行和刷新节奏: 盘中 10 秒一回(写着几秒前、采集线程在不在), 平时 30 秒, 页面隐藏 60 秒', async () => {
  const d = S.live(60), P = await open({responses: {'api/rt/latest': () => d}}), w = P.world;
  assert(w.el('rtSummary').innerText === '● 盘中实时 2026-12-04 更新 10:29:37(8 秒前) · 采样 60 点 · 采集线程运行中');
  assert(w.el('rtState').innerText === '● 盘中实时' && w.delays[w.delays.length - 1] === 10000);
  const c = S.closed();
  const P2 = await open({responses: {'api/rt/latest': () => c}}), w2 = P2.world;
  assert(w2.el('rtSummary').innerText === '○ 盘后/休市 2026-12-04 更新 2026-12-04 15:05:45 · 采样 242 点 · 采集线程运行中');
  assert(w2.el('rtState').innerText === '已就绪' && w2.el('bannerReplay').style.display === ''
    && w2.el('rtSummary').innerText.startsWith('○ 盘后/休市 2026-12-04 更新 '), '显示日写在下面一行和横幅里, 角标不重复');
  assert(w2.delays[w2.delays.length - 1] === 30000);
  c.health = {age_s: null, poller_alive: false};
  w2.setTheme('dark');                                          // 切主题只重画, 不出网
  assert(w2.el('rtSummary').innerText.endsWith('采集线程没在跑'));
  c.live = true; c.fallback = false; c.health = {age_s: -3, poller_alive: true};
  const P3 = await open({hidden: true, responses: {'api/rt/latest': () => c, 'api/rt/quotes': () => S.quotes()}});
  assert(P3.world.delays[P3.world.delays.length - 1] === 60000);
  const d2 = S.live(120); d2.health = {age_s: -5, poller_alive: true};
  const P4 = await open({responses: {'api/rt/latest': () => d2}});
  assert(P4.world.el('rtSummary').innerText.includes('(0 秒前)'), '时钟略有过头的负数不说出去');
});

test('切主题: 七张图全部重建, 序列色和文字色换成深色那一套, 不再出网', async () => {
  const P = await open(), w = P.world, before = w.urls.length, old = w.charts.main;
  const light = w.opt('main');
  w.setTheme('dark');
  assert(w.charts.main !== old && old.disposed === true && Object.keys(w.charts).length === 7, Object.keys(w.charts).join(','));
  const dark = w.opt('main');
  assert(series(dark, '上证').lineStyle.color === PAL.dark[0] && series(light, '上证').lineStyle.color === PAL.light[0]);
  assert(dark.xAxis[2].axisLabel.color === CSS.dark['--muted'] && dark.yAxis[0].splitLine.lineStyle.color === CSS.dark['--grid'], '读的是主题变量');
  assert(series(w.opt('pool'), '涨停').lineStyle.color === CSS.dark['--red'] && series(w.opt('breadth'), '下跌').lineStyle.color === CSS.dark['--aqua']);
  assert(J(series(dark, '上证').data) === J(series(light, '上证').data), '数据没变');
  assert(w.el('rtComp').innerHTML.includes(`background:${CSS.dark['--red']}`));
  assert(w.urls.length === before && w.consoleErrors.length === 0);
});

test('接口出错: 写一句原因, 指标卡清空, 图清空, 不抛异常', async () => {
  const P = await open({responses: {'api/rt/latest': () => S.live()}}), w = P.world;
  const next = await open({responses: {'api/rt/latest': {fail: '数据库被占着'}}});
  assert(next.world.el('rtSummary').innerText === '数据库被占着' && next.world.el('rtKpis').innerHTML === '');
  assert(series(next.world.opt('main'), '上证').data.every(v => v === null) && next.world.el('rtIdxWrap').style.display === 'none');
  assert(next.world.consoleErrors.length === 0);
});

test('回看某一天: 横幅写的是回看的说明 — 先处在「非采集时段」(横幅写着那一句)再来回看, 不留上一句', async () => {
  const P = await open({responses: {'api/rt/latest': () => S.closed()}}), w = P.world;
  assert(w.el('bannerReplay').style.display === '' && w.el('bannerReplay').innerText.startsWith('非采集时段'));
  w.clickDay('2026-12-02');                                      // 以前: 横幅只是「显示出来」, 里面还是上一句「非采集时段 — 显示最近交易日 12-04」
  await w.settle();
  assert(w.el('bannerReplay').innerText === '回看 2026-12-02 — 不是实时行情', w.el('bannerReplay').innerText);
  w.el('btnToday').onclick();
  await w.settle();
  assert(w.el('bannerReplay').innerText.startsWith('非采集时段 — 显示最近交易日 2026-12-04') && w.el('rtState').innerText === '已就绪');
});

test('拿不到昨日曲线的日子: 成交额改比「昨日全天」, 不写「较昨日同时刻」也不「预计全天」; 分时主图上没有昨日那两条线', async () => {
  for (const yday of [null, {...S.META.yday, points: {'09:30': 100.0}, px: {}}]) {      // 没有曲线 / 曲线里没有现在这一分钟
    const d = S.live(60), s = d._s, i = 59;
    d.meta = {...d.meta, yday};
    const P = await open({responses: {'api/rt/latest': () => d}}), w = P.world;
    const scale = 1 + S.META.prev_amt2 / S.META.prev_amt, total = s.cumamt[i] + s.amt2[i], prevTotal = S.META.prev_amt * scale;
    assert(tiles(w.el('rtKpis').innerHTML)[1] === `两市成交额 ${yi(total)} 较昨日全天 ${sgn((total / prevTotal - 1) * 100)}% `
      + `沪 ${yi(s.cumamt[i])} · 深 ${yi(s.amt2[i])} 昨日全天 ${yi(prevTotal)}`, tiles(w.el('rtKpis').innerHTML)[1]);
    assert(!w.opt('main').tooltip.formatter([{dataIndex: 30}]).includes('昨日同时刻'), '没有昨日同时刻的点位: 提示框里不写这一行');
    const ydLine = series(w.opt('main'), '昨日累计额(亿)').data;
    assert(yday && yday.points ? ydLine[0] === 100 && ydLine.slice(1).every(v => v === null) : ydLine.every(v => v === null),
      '曲线里有的那些点照画(只有 09:30 一个), 没有的不编');
  }
});

test('这一天采的 ETF 是改版前那一组(服务端标了 anchor = sampled): 昨日那条写明是前一天采的同一组, 参考线和「达成昨日」也按它', async () => {
  const d = S.live(60), i = 59;
  d.meta = {...d.meta, prev_etf_yi: 236.5, yday_etf: {date: '2026-12-03', total_yi: 236.5, anchor: 'sampled', points: {'09:30': 1.0}}};
  const P = await open({responses: {'api/rt/latest': () => d}}), e = P.world.opt('etf');
  assert(e.series[0].markLine.label.formatter === '昨日(同一组 ETF) {c}亿' && e.series[0].markLine.data[0].yAxis === 236.5);
  assert(P.world.opt('etf').tooltip.formatter([{dataIndex: 0}]).includes('<b>1.0 亿</b> <span style="color:' + CSS.light['--muted'] + '">昨日累计(前一天采的同一组 ETF)</span>'));
  assert(e.title.text === `宽基ETF累计成交(亿) vs 昨日 · 达成昨日 ${Math.round(V.etf(i) / 236.5 * 100)}%`, e.title.text);
  const Q = await open();                                        // 没标: 照旧是官方口径的说法
  assert(Q.world.opt('etf').series[0].markLine.label.formatter === '昨日总量 {c}亿');
});

test('ETF 图的参考线: 一定落在图里(纵轴上限不小于昨日总量); 贴着图顶时字写在左头、线的下面(那儿是空的), 今天明显超过昨天了才写到右头、线的上面', async () => {
  const P = await open(), e = P.world.opt('etf'), now = V.etf(59);
  assert(now < S.META.prev_etf_yi, '夹具: 盘中 10:30, 今天的还没到昨日总量');
  assert(e.series[0].markLine.label.position === 'insideStartBottom');
  assert(e.yAxis.max({min: 0, max: now}) === S.META.prev_etf_yi && e.yAxis.max({min: 0, max: 900}) === 900, '纵轴上限 = max(今天的, 昨日总量)');
  const Q = await open({responses: {'api/rt/latest': () => S.closed()}}), e2 = Q.world.opt('etf');
  assert(V.etf(MINUTES - 1) > S.META.prev_etf_yi * 1.12 && e2.series[0].markLine.label.position === 'insideEndTop');
  const just = S.live(60);
  just.meta = {...just.meta, prev_etf_yi: now / 1.05};          // 刚过昨日总量 5%: 线还贴着图顶
  const R = await open({responses: {'api/rt/latest': () => just}});
  assert(R.world.opt('etf').series[0].markLine.label.position === 'insideStartBottom' && R.world.opt('etf').yAxis.max({min: 0, max: now}) === now);
});

// ── 第一轮评审(2026-12-06)之后补的 ──

test('两次刷新撞在一起: 慢的那一个后回来, 不拿它盖掉现在正看着的(角标写着回看某一天、图却是别的日子)', async () => {
  for (const [name, slowDay, fast] of [['先点某一天(慢)、再回到当日', '2026-12-02', () => S.live()],
                                       ['先回到当日(慢)、再点某一天', null, () => S.oldDay()]]) {
    let release;                                                // 慢的那一个请求什么时候回, 由这条用例说了算
    const gate = new Promise(res => { release = res; });
    const P = await open({responses: {
      'api/rt/day?date=': url => (url.endsWith('2026-12-02') ? (slowDay ? gate.then(() => S.oldDay()) : S.oldDay()) : {status: 404, msg: '无存档'}),
      'api/rt/latest': () => (slowDay ? S.live() : gate.then(() => S.live()))}});
    const w = P.world;
    if (slowDay) w.clickDay('2026-12-02'); else w.el('btnToday').onclick();
    await w.flush(30);                                          // 慢的那个已经发出去了
    if (slowDay) w.el('btnToday').onclick(); else w.clickDay('2026-12-02');
    await w.flush(60);                                          // 快的那个回来了
    release();
    await w.flush(80);                                          // 慢的那个这才回来
    const now = fast();
    assert(w.el('rtState').innerText === (slowDay ? '● 盘中实时' : '回看 2026-12-02'), name + ': ' + w.el('rtState').innerText);
    assert(series(w.opt('main'), '上证').data[59] === now._s.close[59] && w.el('rtSummary').innerText.includes(now.date), name);
    assert(w.el('bannerReplay').style.display === (slowDay ? 'none' : ''), name);
  }
  let release;
  const gate = new Promise(res => { release = res; });
  const Q = await open({responses: {'api/rt/day?date=': url => (url.endsWith('2026-12-02') ? gate.then(() => ({status: 404, msg: '2026-12-02 无存档'})) : S.days['2026-12-04'])}});
  Q.world.clickDay('2026-12-02');
  await Q.world.flush(30);
  Q.world.el('btnToday').onclick();
  await Q.world.flush(60);
  release();                                                    // 慢的那个回来的是「没有存档」: 也不能把当日的图清掉
  await Q.world.flush(80);
  assert(Q.world.el('rtState').innerText === '● 盘中实时' && Q.world.el('rtKpis').innerHTML !== '' && Q.world.el('rtSummary').innerText.startsWith('● 盘中实时'));
});

test('回看一个没有存档的日子: 横幅先就写成回看的说明(接口回「无存档」也不留上一句; 横幅里不写「的存档」— 这一天可能没有)', async () => {
  const P = await open({responses: {'api/rt/latest': () => S.closed(), 'api/rt/day?date=': url => ({status: 404, msg: url.split('date=')[1] + ' 无存档(当日未采集或非交易日)'})}});
  const w = P.world;
  assert(w.el('bannerReplay').innerText.startsWith('非采集时段'));
  w.el('rtDate').value = '2026-11-14';
  w.el('btnDay').onclick();                                     // 接口还没回: 横幅已经不是上一句了
  assert(w.el('bannerReplay').innerText === '回看 2026-11-14 — 不是实时行情' && w.el('rtState').innerText === '回看 2026-11-14');
  await w.settle();
  assert(w.el('rtSummary').innerText.startsWith('2026-11-14 无存档') && w.el('bannerReplay').innerText === '回看 2026-11-14 — 不是实时行情');
});

test('走完的一天: 涨停结构、涨跌家数用行情库里的收盘值(盘中采的接力率系统性偏低); 盘中、或者收盘值还没有, 才用采样点里的', async () => {
  const d = S.closed(), m = d.meta.mood, i = MINUTES - 1;        // closed(): 采样点到收盘都有, 行情库里也有收盘值, 两边不一样
  assert(V.jl(i) !== m.jl_rate && V.zt(i) !== m.zt_count, '夹具: 采样点里的和收盘值不是一个数');
  const t = tiles((await open({responses: {'api/rt/latest': () => d}})).world.el('rtKpis').innerHTML);
  assert(t[3] === `涨停 / 跌停 ${m.zt_count} / ${m.dt_count} 炸板率 ${f(m.zb_rate, 1)}% 最高 ${m.lb_max} 板 · 接力率 ${f(m.jl_rate, 1)}% 收盘值(行情库)`, t[3]);
  // 「上涨占比」的分母里要有平盘: 行情库的收盘值只记上涨 / 下跌(按 pct_chg > 0 / < 0 数的, 平盘两边都不算), 收盘的平盘家数服务端从个股日线库
  // 数出来给页面(mood.flat_count)。三个数都是收盘值 → 占比是全天全体股票的(12-10 生产库: 4671 / 786 / 123 → 83.7%);
  // 不算平盘是 85.6%(12-03: 3368 / 1690, 同一范围的平盘 160 家 → 64.6%, 不算平盘 66.6%)— 2026-12-11 有一版这么改过, 当天撤掉
  assert(m.flat_count > 0 && m.flat_count !== V.flat(i), '夹具: 收盘的平盘家数和采样里的不是一个数');
  assert(t[4] === `上涨 / 下跌家数 ${m.up_count} / ${m.down_count} 上涨占比 ${f(m.up_count / (m.up_count + m.down_count + m.flat_count) * 100, 1)}% `
    + `平盘 ${m.flat_count} · 涨跌比 ${f(m.up_count / m.down_count, 2)} 收盘值(行情库)`, t[4]);
  const noFlat = S.closed();
  noFlat.meta = {...noFlat.meta, mood: {...m, flat_count: undefined}};   // 服务端没给收盘的平盘(个股日线库里还没有这一天 / 老服务): 平盘用采样里的, 注明「含」
  const t6 = tiles((await open({responses: {'api/rt/latest': () => noFlat}})).world.el('rtKpis').innerHTML)[4];
  assert(t6 === `上涨 / 下跌家数 ${m.up_count} / ${m.down_count} 上涨占比 ${f(m.up_count / (m.up_count + m.down_count + V.flat(i)) * 100, 1)}% `
    + `平盘 ${V.flat(i)} · 涨跌比 ${f(m.up_count / m.down_count, 2)} 含收盘值(行情库)`, t6);
  const mixed = S.closed();
  mixed.meta = {...mixed.meta, mood: {...m, down_count: null, flat_count: undefined}};   // 收盘值里只有上涨家数: 上涨 / 下跌要成对(同一个范围、同一个时刻), 不拿采样里的来配 → 三个都用采样里的
  const t4 = tiles((await open({responses: {'api/rt/latest': () => mixed}})).world.el('rtKpis').innerHTML)[4];
  assert(t4 === `上涨 / 下跌家数 ${V.up(i)} / ${V.down(i)} 上涨占比 ${f(V.up(i) / (V.up(i) + V.down(i) + V.flat(i)) * 100, 1)}% `
    + `平盘 ${V.flat(i)} · 涨跌比 ${f(V.up(i) / V.down(i), 2)}`, t4);                  // 一个都不是收盘值: 不注明
  const half = S.closed();
  half.meta = {...half.meta, mood: {...m, down_count: null}};                           // 收盘的平盘有、下跌没有: 平盘也不单拿收盘的来配采样里的那一对
  const t8 = tiles((await open({responses: {'api/rt/latest': () => half}})).world.el('rtKpis').innerHTML)[4];
  assert(t8 === `上涨 / 下跌家数 ${V.up(i)} / ${V.down(i)} 上涨占比 ${f(V.up(i) / (V.up(i) + V.down(i) + V.flat(i)) * 100, 1)}% `
    + `平盘 ${V.flat(i)} · 涨跌比 ${f(V.up(i) / V.down(i), 2)}`, t8);
  const noUd = S.closed();
  noUd.meta = {...noUd.meta, mood: {...m, up_count: null, down_count: null}};           // 收盘的上涨 / 下跌都没有、平盘有: 三个数都是采样里的, 不拿收盘的平盘来配
  const t9 = tiles((await open({responses: {'api/rt/latest': () => noUd}})).world.el('rtKpis').innerHTML)[4];
  assert(t9 === `上涨 / 下跌家数 ${V.up(i)} / ${V.down(i)} 上涨占比 ${f(V.up(i) / (V.up(i) + V.down(i) + V.flat(i)) * 100, 1)}% `
    + `平盘 ${V.flat(i)} · 涨跌比 ${f(V.up(i) / V.down(i), 2)}`, t9);
  // 平盘一个数都没有(改版前的存档日、个股日线库里也没有这一天): 分母里只能不算它(占比偏高一两个点), 平盘写「--」
  const old = S.closed();
  old.meta = {...old.meta, mood: {...m, flat_count: undefined}};
  old.samples = old.samples.map(x => ({...x, flat: undefined}));
  const t7 = tiles((await open({responses: {'api/rt/latest': () => old}})).world.el('rtKpis').innerHTML)[4];
  assert(t7 === `上涨 / 下跌家数 ${m.up_count} / ${m.down_count} 上涨占比 ${f(m.up_count / (m.up_count + m.down_count) * 100, 1)}% `
    + `平盘 -- · 涨跌比 ${f(m.up_count / m.down_count, 2)} 收盘值(行情库)`, t7);
  // 2026-12-10 的生产数据: 收盘值 4671 / 786, 个股日线库里平盘 123 → 83.7%; 采样里采到的平盘是 129 → 83.6%
  const real = S.closed();
  real.meta = {...real.meta, mood: {...m, up_count: 4671, down_count: 786, flat_count: 123}};
  const kpi = tiles((await open({responses: {'api/rt/latest': () => real}})).world.el('rtKpis').innerHTML)[4];
  assert(kpi.startsWith('上涨 / 下跌家数 4671 / 786 上涨占比 83.7% 平盘 123 · 涨跌比 5.94 收盘值(行情库)'), kpi);
  const all = S.closed();
  all.meta = {...all.meta, mood: null};                             // 收盘值一个都没有: 上涨 / 下跌 / 平盘都是采样里的(同一个口径), 平盘照旧算进去
  const t5 = tiles((await open({responses: {'api/rt/latest': () => all}})).world.el('rtKpis').innerHTML)[4];
  assert(t5 === `上涨 / 下跌家数 ${V.up(i)} / ${V.down(i)} 上涨占比 ${f(V.up(i) / (V.up(i) + V.down(i) + V.flat(i)) * 100, 1)}% `
    + `平盘 ${V.flat(i)} · 涨跌比 ${f(V.up(i) / V.down(i), 2)}`, t5);
  const live = S.live(60), P = await open({responses: {'api/rt/latest': () => live}});       // 盘中: 还没有收盘值, 用采样点里的
  assert(tiles(P.world.el('rtKpis').innerHTML)[3] === `涨停 / 跌停 ${V.zt(59)} / ${V.dt(59)} 炸板率 ${f(V.zb(59), 1)}% 最高 ${V.lb(59)} 板 · 接力率 ${f(V.jl(59), 1)}%`);
  const wait = S.closed();
  wait.meta = {...wait.meta, mood: {...m, jl_rate: null}};      // 收盘值里只有接力率还没有: 别的用收盘值, 它用采样点的, 注明「含」
  const t2 = tiles((await open({responses: {'api/rt/latest': () => wait}})).world.el('rtKpis').innerHTML);
  assert(t2[3] === `涨停 / 跌停 ${m.zt_count} / ${m.dt_count} 炸板率 ${f(m.zb_rate, 1)}% 最高 ${m.lb_max} 板 · 接力率 ${f(V.jl(i), 1)}% 含收盘值(行情库)`, t2[3]);
  const none = S.closed();
  none.meta = {...none.meta, mood: null};                        // 收盘后、更新链还没跑: 收盘值还没有, 用采样点里的, 不注明
  assert(tiles((await open({responses: {'api/rt/latest': () => none}})).world.el('rtKpis').innerHTML)[3]
    === `涨停 / 跌停 ${V.zt(i)} / ${V.dt(i)} 炸板率 ${f(V.zb(i), 1)}% 最高 ${V.lb(i)} 板 · 接力率 ${f(V.jl(i), 1)}%`);
});

test('行情库里还没有昨日深市的成交额: 不拿两市的今数去比上证的昨数(会差出一倍) — 卡片改比上证的, 深市的数照给', async () => {
  const d = S.live(60), s = d._s, i = 59;
  d.meta = {...d.meta, prev_amt2: undefined};
  const t = tiles((await open({responses: {'api/rt/latest': () => d}})).world.el('rtKpis').innerHTML)[1];
  assert(t === `上证成交额 ${yi(s.cumamt[i])} 较昨日同时刻 ${sgn((s.cumamt[i] / ydayCum(i) - 1) * 100)}% 沪 ${yi(s.cumamt[i])} · 深 ${yi(s.amt2[i])} · 昨日深市的数行情库里还没有 `
    + `昨日全天 ${yi(S.META.prev_amt)} · 预计全天 ${yi(s.cumamt[i] / ydayCum(i) * S.META.prev_amt)}`, t);
});

test('页面已经是新的、服务还没重启(接口还是旧的, 没有健康 / 分量 / 行情这几样): 如实说「服务还没重启」, 不说「采集线程没在跑」', async () => {
  const old = S.live(60);
  delete old.health; delete old.comps;                           // 旧接口的 /rt/latest 没有这两个
  const P = await open({responses: {'api/rt/latest': () => old, 'api/rt/quotes': {status: 404, msg: 'x'}}}), w = P.world;   // 旧的服务没有 /rt/quotes 这个接口
  assert(w.el('rtSummary').innerText.endsWith('· 采集线程状态: 接口没给(服务还没重启)'), w.el('rtSummary').innerText);
  assert(w.el('rtIdx').innerText === '指数概览: 服务还没重启, 没有这个接口' && w.el('rtGlobal').innerText === '外围行情: 服务还没重启, 没有这个接口');
  assert(w.el('rtComp').innerText === '情绪分分量 服务还没重启, 接口还不给分量');
  assert(tiles(w.el('rtKpis').innerHTML)[0].includes(`开 ${f(V.close(0))} ·`), '分时和指标卡照常(上证的开高低收从采样点里推)');
  const Q = await open({responses: {'api/rt/quotes': {fail: '行情接口超时'}}});                // 重启过了、只是接口没取到: 还是原来那句话
  assert(Q.world.el('rtIdx').innerText === '指数概览暂不可用(行情接口没取到)' && Q.world.el('rtSummary').innerText.endsWith('采集线程运行中'));
});

test('回看时的指数概览: 深证成指 / 创业板指的成交额是成分股口径(实时概览里是全市场 / 全板块的), 写明', async () => {
  const d = S.closed();
  d.meta.idxs.push({code: 'sz399006', name: '创业板指', close: 2354.09, pct: -4.48, amt: 2247.9});   // 行情库里创业板指是它自己成分股的成交额
  const Q = await open({responses: replay(d)});
  Q.world.clickDay('2026-12-04');
  await Q.world.settle();
  const head = '指数概览 · 2026-12-04 收盘(行情库里有的那几个; 深证成指 / 创业板指的成交额是成分股口径, 和实时概览的口径不同)';
  assert(Q.world.el('rtIdxHead').innerText === head, Q.world.el('rtIdxHead').innerText + ' | ' + Q.world.el('rtState').innerText + ' | ' + J(Q.world.urls) + ' | ' + Q.world.el('rtSummary').innerText);
  const cells = Q.world.el('rtIdx').innerHTML.split('<div class="rtc">').slice(1), x = d.meta.idxs;
  assert(cells.length === 3);
  assert(strip(cells[0]) === `上证指数 ${sgn(x[0].pct)}% ${f(x[0].close)} ${yi(x[0].amt)}`, cells[0]);
  assert(strip(cells[1]) === `深证成指 ${sgn(x[1].pct)}% ${f(x[1].close)} ${yi(x[1].amt)} 成分股`, cells[1]);
  assert(strip(cells[2]) === `创业板指 ${sgn(x[2].pct)}% ${f(x[2].close)} ${yi(x[2].amt)} 成分股`, cells[2]);
  const L = await open({responses: {'api/rt/quotes': () => S.quotes()}});                        // 实时概览: 不加这个标注
  assert(strip(L.world.el('rtIdx').innerHTML.split('<div class="rtc">').slice(1)[1]) === '深证成指 -3.03% 10701.06 1.09 万亿');
});

test('盘后重建的日子: 盘中字段只带到某一刻、收盘那一点是单独补上的 — 那个孤立的点要画出来(指标卡上的数在图上找得到)', async () => {
  const P = await open(), w = P.world;
  w.clickDay('2026-12-02');                                     // 老存档日: 涨停只有前 72 分钟 + 收盘那一点
  await w.settle();
  const zt = series(w.opt('pool'), '涨停').data;
  assert(zt.slice(0, 72).every(v => v !== null) && zt.slice(72, MINUTES - 1).every(v => v === null) && zt[MINUTES - 1] !== null);
  assert(series(w.opt('pool'), '涨停').showSymbol === true && series(w.opt('pool'), '涨停').symbolSize === 3, '线画不到 15:00 那个点: 得把点画出来');
  assert(series(w.opt('pool'), '跌停').showSymbol === false, '整天都没有的那条: 不画点');
  const q = (await open()).world.opt('pool');                   // 连着的日子不画点(242 个点画成串珠就不好看了)
  assert(series(q, '涨停').showSymbol === false && series(q, '跌停').showSymbol === false);
});

test('这一天的 ETF 没有同组的「昨日」可比(服务端 total_yi 是空的): 不画参考线、不写「达成昨日」、图例和提示框里没有「昨日累计」', async () => {
  const d = S.live(60);
  d.meta = {...d.meta, prev_etf_yi: null, yday_etf: {date: '2026-12-03', total_yi: null, anchor: null, src: null, points: {}}};
  const P = await open({responses: {'api/rt/latest': () => d}}), e = P.world.opt('etf');
  assert(e.series[0].markLine === undefined && e.title.text === '宽基ETF累计成交(亿) vs 昨日' && J(e.legend.data) === J(['当日累计']));
  assert(e.tooltip.formatter([{dataIndex: 30}]).includes('当日累计') && !e.tooltip.formatter([{dataIndex: 30}]).includes('昨日累计'));
  assert(series(e, '昨日累计').data.every(v => v === null));
  const only = S.live(60);                                       // 只有参考线、没有昨日那条线(前一天采到的只有收盘数)
  only.meta = {...only.meta, prev_etf_yi: 236.5, yday_etf: {date: '2026-12-03', total_yi: 236.5, anchor: 'sampled', src: null, points: {}}};
  const Q = await open({responses: {'api/rt/latest': () => only}}), e2 = Q.world.opt('etf');
  assert(e2.series[0].markLine.data[0].yAxis === 236.5 && e2.title.text.endsWith('达成昨日 61%') && J(e2.legend.data) === J(['当日累计']));
});

test('行情概览回来的时候只重画用到它的地方(指标卡、指数概览、外围), 七张图不重画', async () => {
  let release;
  const gate = new Promise(res => { release = res; });
  const P = await open({responses: {'api/rt/quotes': () => gate}}), w = P.world;
  const calls = () => Object.fromEntries(Object.entries(w.charts).map(([k, c]) => [k, c.calls]));
  const before = calls();
  release(S.quotes());
  await w.flush(60);
  const after = calls();
  assert(J(before) === J(after), '图没有重画: ' + J([before, after]));
  assert(w.el('rtIdx').innerHTML.split('<div class="rtc">').length === 4 && w.el('rtKpis').innerHTML.includes(`开 ${f(S.quotes().idx[0].open)} ·`), '指标卡和概览换了');
  const main = w.charts.main;
  w.setTheme('dark');
  assert(w.charts.main !== main && main.disposed === true && w.charts.main.calls === 1, '切主题才整页重画(图全部重建)');
});

test('指数 / 外围的名称过接口回传的文字时照样转义(名字是服务端清单里的, 这一条是守着以后有人把接口的名字直接写进来)', async () => {
  const q = S.quotes();
  q.idx[0].name = '<img src=x onerror=alert(1)>';
  const P = await open({responses: {'api/rt/quotes': () => q}});
  const html = P.world.el('rtIdx').innerHTML;
  assert(html.includes('<span class="rtc-n">&lt;img src=x onerror=alert(1)&gt;</span>') && !html.includes('<img'), html.slice(0, 200));
});

test('休市时显示存档的那一句横幅, 刷新的时候不闪: 页面每 30 秒刷一回, 不先把它藏起来再显示', async () => {
  const P = await open({responses: {'api/rt/latest': () => S.closed()}}), w = P.world;
  const banner = w.el('bannerReplay');
  assert(banner.style.display === '' && banner.innerText.startsWith('非采集时段'));
  let shown = banner.style.display, hidden = 0;                  // 这一轮刷新里横幅有没有被藏过
  Object.defineProperty(banner.style, 'display', {get: () => shown, set: v => { if (v === 'none') hidden++; shown = v; }, configurable: true});
  assert(w.delays[w.delays.length - 1] === 30000, '排了下一次刷新');
  w.fireTimer();                                                  // 把排着的下一次刷新提前到现在
  await w.settle();
  assert(hidden === 0 && banner.style.display === '' && banner.innerText.startsWith('非采集时段'), `藏了 ${hidden} 回, 现在 ${banner.style.display}`);
  w.clickDay('2026-12-02');                                       // 进了回看再回到当日: 这时才要先藏(回看的那句不能留着)
  await w.settle();
  hidden = 0;
  w.el('btnToday').onclick();
  assert(hidden === 1 && banner.style.display === 'none', '回到当日: 先把回看的横幅藏起来, 不等接口');
  await w.settle();
  assert(banner.style.display === '' && banner.innerText.startsWith('非采集时段'));
});

test('所有情形下页面脚本都不往控制台报错, 日期 chips 照旧(有档可点、无档变灰)', async () => {
  const P = await open(), w = P.world, html = w.el('rtDaysList').innerHTML;
  assert(html.includes('data-day="2026-12-04"') && html.includes('data-day="2026-12-02"') && html.includes('data-day="2026-12-03"'));
  assert(html.includes('title="该日无存档(功能上线前或未采集)">12-03</a>') && html.includes('opacity:.4'));
  for (const [name, responses] of [
    ['live', {}], ['closed', {'api/rt/latest': () => S.closed()}],
    ['no-quotes', {'api/rt/quotes': {fail: 'x'}}], ['no-yday', {'api/rt/latest': () => ({...S.live(), meta: {...S.META, yday: null, yday_etf: null, thresholds: [], prior: []}})}],
    ['empty', {'api/rt/latest': () => ({date: null, samples: [], meta: {}, health: {}, comps: null})}]]) {
    const Q = await open({responses});
    assert(Q.world.consoleErrors.length === 0, name + ': ' + Q.world.consoleErrors.join(' | '));
    Q.world.stop();
  }
});

// ── 第二轮评审(2026-12-07)之后补的 ──

test('休市转盘中(服务在非采集时段重启过、或者页面开着过了 09:30): 开始采今天的了, 「非采集时段」那一句横幅跟着藏起来', async () => {
  let now = S.closed();                                          // 先是休市: 显示最近交易日的存档, 横幅写着那一句
  const P = await open({responses: {'api/rt/latest': () => now}}), w = P.world;
  assert(w.el('bannerReplay').style.display === '' && w.el('bannerReplay').innerText.startsWith('非采集时段'));
  now = {...S.live(60), date: '2026-12-07'};                     // 下一回刷新: 盘中了, 采的是今天的
  w.fireTimer();
  await w.settle();
  assert(w.el('bannerReplay').style.display === 'none', '那一句留下来了: ' + w.el('bannerReplay').innerText);   // 以前: 不是 fallback 的时候不动横幅, 它留一整天
  assert(w.el('rtSummary').innerText.startsWith('● 盘中实时 2026-12-07') && w.el('rtKpis').innerHTML.includes('上证指数'));
});

test('接口出错之后: 清图用的占位数据不留在页面的「当前数据」里 — 晚到的行情概览、切主题都不拿它重画', async () => {
  let release, n = 0;
  const gate = new Promise(res => { release = res; });
  const P = S.open({responses: {'api/rt/latest': () => (++n === 1 ? S.closed() : {fail: '数据库被占着'}),   // 先是休市: 横幅写着「非采集时段 — 显示最近交易日 … 存档」
                                'api/rt/quotes': () => gate.then(() => S.quotes())}}), w = P.world;
  await w.flush(80);                                             // 行情概览那一个请求被攥着: 不用 settle(它要等请求都回来)
  assert(w.el('rtKpis').innerHTML !== '' && w.el('bannerReplay').style.display === '', '先是有数据的');
  w.fireTimer();                                                 // 第二回: 分时那一路出错
  await w.flush(60);
  assert(w.el('rtSummary').innerText === '数据库被占着' && w.el('rtKpis').innerHTML === '', w.el('rtSummary').innerText);
  assert(w.el('bannerReplay').style.display === 'none', '图都清空了, 横幅还写着「显示最近交易日的存档」: ' + w.el('bannerReplay').innerText);
  release();                                                     // 行情概览这时候才回来
  await w.flush(80);
  assert(w.el('rtKpis').innerHTML === '' && w.el('rtSummary').innerText === '数据库被占着',
    '以前: 拿占位数据重画出一排「--」的指标卡 — ' + tiles(w.el('rtKpis').innerHTML)[0]);
  w.setTheme('dark');                                            // 切主题只拿「当前数据」重画
  assert(w.el('rtKpis').innerHTML === '' && w.el('rtSummary').innerText === '数据库被占着',
    '以前: 切主题把原因那一行盖成「存档 -- 更新 -- …」 — ' + w.el('rtSummary').innerText);
  assert(w.consoleErrors.length === 0, w.consoleErrors.join(' | '));
  w.stop();
});

test('接口出错、清图那一步自己也出错(图库坏了): 原因照样写、指标卡照样清、下一次刷新照样排 — 刷新不停在这儿', async () => {
  let broken = false;
  const P = await open({responses: {'api/rt/latest': () => (broken ? {fail: '数据库被占着'} : S.live(60))}}), w = P.world;
  const main = w.charts.main, real = main.setOption;
  main.setOption = () => { throw new Error('图库坏了'); };
  w.fireTimer();                                                 // 接口是好的, 画图那一步抛了异常
  await w.flush(60);
  assert(w.el('rtSummary').innerText === '图库坏了' && w.el('rtKpis').innerHTML === '' && w.consoleErrors.length === 0,
    J([w.el('rtSummary').innerText, w.consoleErrors]));
  assert(w.delays[w.delays.length - 1] === 10000, '下一次刷新照常排上了(照上一回的盘中节奏; 以前异常穿出去, 排刷新那一行没执行, 页面从此不再刷新)');
  broken = true;
  w.fireTimer();                                                 // 接口出错 + 清图也出错
  await w.flush(60);
  assert(w.el('rtSummary').innerText === '数据库被占着' && w.el('rtKpis').innerHTML === '' && w.consoleErrors.length === 0,
    J([w.el('rtSummary').innerText, w.consoleErrors]));
  assert(w.delays[w.delays.length - 1] === 10000, J(w.delays));
  broken = false;
  main.setOption = real;                                         // 都好了: 下一回刷新页面回来
  w.fireTimer();
  await w.settle();
  assert(w.el('rtSummary').innerText.startsWith('● 盘中实时') && w.el('rtKpis').innerHTML.includes('上证指数'), w.el('rtSummary').innerText);
});

test('分时主图提示框里「分钟量」的色块和柱子同色(和上一分钟比, 不是和昨收比)', async () => {
  const data = S.live(60), s = data._s;
  for (const k of [40, 41, 42]) {                                  // 这三分钟在昨收之下、一分钟比一分钟高: 柱子是红的(以前提示框里的色块是绿的)
    const v = PREV_CLOSE - 9 + (k - 40);
    data.samples[k + 1].close = v; s.close[k] = v;                // samples[0] 是盘前 09:15 那一档: 第 k 分钟 = samples[k + 1]
  }
  const P = await open({responses: {'api/rt/latest': () => data}}), w = P.world;
  const bars = series(w.opt('main'), '分钟量(万手)').data, tip = i => w.opt('main').tooltip.formatter([{dataIndex: i}]);
  const swatch = i => { const m = /background:(#[0-9a-f]{6});vertical-align:middle;margin:0 6px 3px 0"><\/i><b>([^<]*)<\/b> <span[^>]*>分钟量/.exec(tip(i));
    assert(m, '提示框里没有「分钟量」这一行: ' + tip(i)); return [m[1], m[2]]; };
  const down = s.close.findIndex((c, i) => i > 42 && c < s.close[i - 1]);
  assert(down > 42 && s.close[down] > PREV_CLOSE && s.close[41] > s.close[40] && s.close[41] < PREV_CLOSE, '夹具: 一分钟比上一分钟低、还在昨收之上(绿柱); 一分钟比上一分钟高、还在昨收之下(红柱)');
  assert(bars[down].itemStyle.color === CSS.light['--aqua'] && bars[41].itemStyle.color === CSS.light['--red'], J([bars[down], bars[41]]));
  for (const i of [41, down, 30, 59]) {
    assert(J(swatch(i)) === J([bars[i].itemStyle.color, f(V.vol(i) / 1e4, 1) + ' 万手']), `${i}: ${J([swatch(i), bars[i].itemStyle.color])}`);
  }
  assert(tip(0).includes(`background:${CSS.light['--muted']};vertical-align:middle;margin:0 6px 3px 0"></i><b>--</b> <span`) && bars[0].value[1] === null,
    '第一分钟没有差分: 色块是灰的、值是「--」');
});

test('参考线(昨收 / 分档线 / 开盘 / 昨日总量)用 ink2 不用 axis: 深色主题里 axis 对底色只有 1.5 : 1, 虚线看不见', async () => {
  for (const theme of ['light', 'dark']) {
    const P = await open({theme}), w = P.world;
    const lines = [series(w.opt('main'), '上证').markLine, w.opt('score').series[w.opt('score').series.length - 1].markLine,
                   w.opt('zoom').series[0].markLine, series(w.opt('etf'), '当日累计').markLine];
    assert(lines.length === 4 && lines.every(Boolean), '四张图的参考线都在');
    for (const m of lines) assert(m.lineStyle.color === CSS[theme]['--ink2'] && m.lineStyle.type === 'dashed', `${theme}: ${m.lineStyle.color}`);
    assert(CSS[theme]['--ink2'] !== CSS[theme]['--axis'], '夹具: 两个主题变量不是同一个色');
  }
});

test('分档线上「狂热区 / 冰点区」的字样按位置落在最外那一对上(阈值改了, 字样跟着落到新的最外那一对)', async () => {
  const labels = async th => {                                   // 阈值改成 th: [画了哪几道(y 值), 每一道写的字]
    const d = S.live(60);
    d.meta = {...d.meta, thresholds: th};
    const m = (await open({responses: {'api/rt/latest': () => d}})).world.opt('score').series.slice(-1)[0].markLine;
    return [m.data.map(x => x.yAxis), Object.fromEntries(m.data.map(x => [x.yAxis, m.label.formatter({value: x.yAxis})]))];
  };
  const [ys, said] = await labels([-80, -50, -20, -5, 5, 20, 50, 80]);
  assert(J(ys) === J([0, -50, -20, 20, 50]), J(ys));                                             // 0 + 中间四道
  assert(said[-50] === '≤ -50 冰点区' && said[50] === '≥ 50 狂热区' && [0, -20, 20].every(y => said[y] === ''), J(said));   // 以前写死「绝对值 ≥ 60」: 一道都不标
  const [ys0, said0] = await labels(S.TH);
  assert(J(ys0) === J([0, -60, -30, 30, 60]) && said0[-60] === '≤ -60 冰点区' && said0[60] === '≥ 60 狂热区'
    && said0[-30] === '' && said0[30] === '' && said0[0] === '', J(said0));
});

test('指标卡上的高 / 低: 采样点里的和行情概览里的, 取更外面的那一个(行情概览在服务端缓存 30 秒, 只认它的话「高」会比主图上的最高点还低)', async () => {
  const his = Array.from({length: 60}, (_, k) => V.close(k)), byClose = [Math.max(...his), Math.min(...his)];   // 按各分钟的收盘推出来的
  const spike = S.live(60);                                       // 采样点里的高 / 低比任何一个分钟的收盘都更外面(15 秒一档, 分钟之间还有高点)
  assert(byClose[0] < 3690.5 && byClose[1] > 3655.5, '夹具: 分钟收盘推出来的没有采样点记的那么外面');
  spike.samples = spike.samples.map(x => ({...x, hi: x.hi != null ? Math.max(x.hi, 3690.5) : x.hi, lo: x.lo != null ? Math.min(x.lo, 3655.5) : x.lo}));
  const tile0 = async (quotes, data = spike) => tiles((await open({responses: {'api/rt/latest': () => data, 'api/rt/quotes': () => quotes}})).world.el('rtKpis').innerHTML)[0];
  const out = S.quotes();                                         // 行情概览的更外面: 用它的
  out.idx[0].high = 3695.0;
  out.idx[0].low = 3640.0;
  assert((await tile0(out)).includes(`高 ${f(3695)} · 低 ${f(3640)}`), '行情概览的更外面: 用它的');
  const stale = S.quotes();                                       // 行情概览旧了一拍(它的最高 / 最低还是 30 分钟前的), 采样点里的更外面
  stale.idx[0].high = Math.max(...his.slice(0, 30));
  stale.idx[0].low = Math.min(...his.slice(0, 30));
  const t = await tile0(stale);
  assert(t.includes(`高 ${f(3690.5)} · 低 ${f(3655.5)}`), t);     // 以前: 写着行情概览的旧数(比主图上的最高点还低)
  const bare = S.live(60);                                        // 采样点里没有高 / 低(新页面配还没重启的旧服务): 用行情概览的
  bare.samples = bare.samples.map(x => { const y = {...x}; delete y.hi; delete y.lo; return y; });
  assert((await tile0(out, bare)).includes(`高 ${f(3695)} · 低 ${f(3640)}`), '采样点里没有高 / 低: 用行情概览的');
  bare.samples = bare.samples.map(x => ({t: x.t, close: x.close}));   // 两处都没有: 按各分钟的收盘推
  assert((await tile0({...stale, idx: []}, bare)).includes(`高 ${f(byClose[0])} · 低 ${f(byClose[1])}`));
});

test('行情库里昨日上证的成交额缺了(只有深市的): 算不出昨日两市对上证的比例 — 卡片改比上证的, 不拿两市的今数去比上证的昨数', async () => {
  const d = S.live(60), s = d._s, i = 59;
  d.meta = {...d.meta, prev_amt: undefined};
  const t = tiles((await open({responses: {'api/rt/latest': () => d}})).world.el('rtKpis').innerHTML)[1];
  assert(t === `上证成交额 ${yi(s.cumamt[i])} 较昨日同时刻 ${sgn((s.cumamt[i] / ydayCum(i) - 1) * 100)}% `
    + `沪 ${yi(s.cumamt[i])} · 深 ${yi(s.amt2[i])} · 昨日两市的数行情库里不齐`, t);
});

test('时间轴: 午休两头的 11:30 和 13:00 是挨着的两个类目 — 13:00 写到第二行(以前两句叠成「1130:00」); 刻度和竖虚线照旧十个', async () => {
  const P = await open(), TICKS = ['09:30', '10:00', '10:30', '11:00', '11:30', '13:00', '13:30', '14:00', '14:30', '15:00'];
  for (const [id, idx] of [['main', 2], ['score', 0], ['zoom', 0], ['etf', 0], ['pool', 0], ['breadth', 0]]) {
    const ax = P.world.opt(id).xAxis, x = Array.isArray(ax) ? ax[idx] : ax;   // 主图三个横轴是一个数组, 小图的横轴是一个对象
    const shown = x.data.filter((v, i) => x.axisLabel.interval(i, v));
    assert(J(shown) === J(TICKS) && J(x.data.filter((v, i) => x.splitLine.interval(i, v))) === J(TICKS), id + ': ' + J(shown));
    assert(J(shown.map(x.axisLabel.formatter)) === J(TICKS.map(t => (t === '13:00' ? '\n13:00' : t))), id);
    assert(x.axisTick.interval(2, x.data[2]) === false && x.axisLabel.interval(120, x.data[120]) === true, id);
  }
  assert(P.world.opt('main').xAxis.slice(0, 2).every(x => x.axisLabel === undefined && x.show === false), '主图上面两格不出时间轴');
  const ladder = P.world.opt('ladder').xAxis;                                     // 连板梯队横轴是「几板」, 不是时间
  assert((Array.isArray(ladder) ? ladder[0] : ladder).data.every(v => / 板$/.test(v)));
});

test('盘中而某一张分时小图没有数(连板梯队要 tushare 的涨停名单, 来源降级时没有): 写「今天还没有…」和原因, 不写成「这一天的存档里没有」', async () => {
  const d = S.live(60);                                       // 12-11 拿真实数据源演练: tushare 解析不了域名、走了东财降级源, 采样点里 lbd 是空的
  d.samples = d.samples.map(x => { const y = {...x}; delete y.lbd; return y; });
  const w = (await open({responses: {'api/rt/latest': () => d}})).world;
  assert(w.opt('ladder').title.subtext === '今天还没有连板梯队(涨停名单的来源没给逐股连板数)', w.opt('ladder').title.subtext);
  const d2 = S.live(60);
  d2.samples = d2.samples.map(x => ({...x, up: null, down: null, flat: null}));
  const w2 = (await open({responses: {'api/rt/latest': () => d2}})).world;
  assert(w2.opt('breadth').title.subtext === '今天还没有涨跌家数(接口没取到; 盘中每 15 秒采一次)', w2.opt('breadth').title.subtext);
  const R = await open();                                     // 回看改版前的存档日: 还是「这一天的存档里没有」
  R.world.clickDay('2026-12-02');
  await R.world.settle();
  assert(R.world.opt('ladder').title.subtext === '这一天的存档里没有连板梯队');
  assert(R.world.opt('breadth').title.subtext === '这一天的存档里没有涨跌家数(收盘值见指标卡)');
  // 午休里(11:35 ~ 12:55 不是交易时段, live 是假的)显示的还是今天这一份: 来源一上午不可用时, 连板梯队照样写「今天还没有…」—
  // 以前按 live 判, 午休里写回「这一天的存档里没有…」、12:55 再换过来。收盘后的今天也一样; 指标卡上的说明同理
  const lunch = {...S.live(60), live: false, now: '2026-12-04 11:45:00'};
  lunch.samples = lunch.samples.map(x => { const y = {...x}; delete y.lbd; delete y.zt; delete y.dt; delete y.zb; delete y.lb; delete y.jl; return y; });
  const L = (await open({responses: {'api/rt/latest': () => lunch}})).world;
  assert(L.opt('ladder').title.subtext === '今天还没有连板梯队(涨停名单的来源没给逐股连板数)', L.opt('ladder').title.subtext);
  assert(tiles(L.el('rtKpis').innerHTML)[3] === '涨停 / 跌停 -- / -- 炸板率 --% 最高 -- 板 · 接力率 --% 今天还没有涨停结构', tiles(L.el('rtKpis').innerHTML)[3]);
  const after = {...lunch, now: '2026-12-04 18:00:00'};                       // 收盘后的今天
  const A = (await open({responses: {'api/rt/latest': () => after}})).world;
  assert(A.opt('ladder').title.subtext.startsWith('今天还没有连板梯队') && tiles(A.el('rtKpis').innerHTML)[3].endsWith('今天还没有涨停结构'));
  const past = {...lunch, now: '2026-12-05 11:45:00'};                        // 同样不是交易时段, 但显示的是以前的那一天: 照旧
  const P = (await open({responses: {'api/rt/latest': () => past}})).world;
  assert(P.opt('ladder').title.subtext === '这一天的存档里没有连板梯队' && tiles(P.el('rtKpis').innerHTML)[3].endsWith('这一天的存档里没有涨停结构'));
  // 开盘前(09:15 ~ 09:30, 采样还没落进任何一分钟): 三张图上写中性的那一句, 不写原因 — 接口是取到了的(09:25 之后采样点里已经有涨停家数),
  // 只是还没有分钟; 以前写「今天还没有涨停结构(快照接口没取到)」, 原因是错的
  const pre = {...S.live(60), now: '2026-12-04 09:22:00', updated_at: '2026-12-04 09:21:48'};   // 像真的开盘前报文: 服务端的时刻、更新时刻都在 09:30 之前
  pre.samples = pre.samples.filter(x => x.t < '09:30');
  const O = (await open({responses: {'api/rt/latest': () => pre}})).world;
  for (const id of ['pool', 'breadth', 'ladder']) assert(O.opt(id).title.subtext === '09:30 起有分时', id + ': ' + O.opt(id).title.subtext);
  const preKpis = tiles(O.el('rtKpis').innerHTML);                                     // 指标卡上的说明也是这一句(以前卡上写「今天还没有…」、图上写「09:30 起有分时」)
  const NOTE = '09:30 起有分时';
  assert(preKpis.slice(3).map(t => t.slice(-NOTE.length)).join('|') === [NOTE, NOTE].join('|'), preKpis.slice(3).join(' | '));
  // 来源给了名单、那一刻一只涨停的都没有(lbd 是空对象; 来源没给的是空值): 不写成「来源没给」
  const empty = S.live(60);
  empty.samples = empty.samples.map(x => ({...x, lbd: {}}));
  const E = (await open({responses: {'api/rt/latest': () => empty}})).world;
  assert(E.opt('ladder').title.subtext === '今天还没有涨停的(名单里一只都没有)', E.opt('ladder').title.subtext);
  // 成交额卡上「这一天的存档里没有深市的数」也按「是不是今天」判(同一条规则的另一个入口, 改版前就有这句): 开盘前写「09:30 起有分时」;
  // 今天有了分钟、采样点里却没有深市的数 → 写「今天还没有深市的数」和原因; 以前的日子照旧
  assert(preKpis[1] === `上证成交额 -- 较昨日全天 --% 09:30 起有分时 昨日全天 ${yi(S.META.prev_amt)}`, preKpis[1]);
  const noSz = S.live(60);
  noSz.samples = noSz.samples.map(x => ({...x, amt2: undefined}));
  const t1 = tiles((await open({responses: {'api/rt/latest': () => noSz}})).world.el('rtKpis').innerHTML)[1];
  assert(t1.startsWith(`上证成交额 ${yi(noSz._s.cumamt[59])} 较昨日同时刻 `) && t1.includes(' 今天还没有深市的数(快照接口没给) 昨日全天 '), t1);
});

(async () => {
  (await Promise.all(pending)).forEach(line => console.log(line));
  console.log((bad ? 'SOME FAILED' : 'ALL TESTS PASS') + ` passed ${n - bad} failed ${bad}`);
  process.exit(bad || n === 0 ? 1 : 0);
})();
