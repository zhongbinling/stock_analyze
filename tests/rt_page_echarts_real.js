// 实时行情页的页面脚本 × 页面自带的真 ECharts(server/static/js/echarts.min.js, 服务端渲染, 不需要浏览器):
// rt_page_behavior.js 用的是手写的桩 — 它不校验传进去的配置, 「真实 ECharts 画出来是什么样」只有这里量得到。
// 这里量的是用户会直接看到的东西: 柱子画了几根、标注文字是不是落在画布之内(改版前「昨收 3664.02」被右缘裁掉)、
// 没数据的图写没写原因、深色主题下画不画得出来。由 tests/test_rt_page.py 调用; 断言失败退出码 1。不碰任何库。
'use strict';
const assert = require('assert');
const S = require('./rt_page_sandbox.js');

const {V, hm, MINUTES, PAL, CSS} = S;
const W = 1000, H_MAIN = 660, H_SMALL = 240;                 // 服务端渲染的画布尺寸(和页面上的容器一样)
const paths = (svg, fill) => [...svg.matchAll(new RegExp(`<path[^>]*fill="#${fill}"[^>]*>`, 'g'))].map(m => m[0]);
const textX = (svg, text) => {                              // 某段文字(完整内容)在画布上的横坐标: 认不出 → null
  const i = svg.indexOf('>' + text + '</text>');
  if (i < 0) return null;
  const tag = svg.slice(svg.lastIndexOf('<text', i), i);
  const m = /transform="translate\(([-\d.]+) /.exec(tag);
  return m ? +m[1] : null;
};
const axisLabels = svg => [...svg.matchAll(/<text([^>]*)>(\d\d:\d\d)<\/text>/g)].map(m => {   // 时间轴上的刻度文字: 画布上的(x, 行的纵坐标)
  const t = /transform="translate\(([-\d.]+) ([-\d.]+)\)"/.exec(m[1]), dy = / y="([-\d.]+)"/.exec(m[1]);   // 多行的时候每一行有自己的 y(相对这一块文字的顶)
  return {text: m[2], x: +t[1], y: +t[2] + (dy ? +dy[1] : 0)};
});

let n = 0, bad = 0;
const pending = [];
function test(name, fn) {
  pending.push((async () => {
    try { await fn(); n++; return 'ok   ' + name; }
    catch (e) { n++; bad++; return 'FAIL ' + name + '\n     ' + String(e && e.stack || e).split('\n').slice(0, 6).join('\n     '); }
  })());
}
const loaded = async (o, h = H_MAIN) => { const P = S.open(Object.assign({real: true, width: W, height: h}, o)); await P.world.settle(); return P; };
const chart = (P, id) => { assert(P.world.charts[id], '没有建图: ' + id); return P.world.charts[id]; };
const render = c => c.renderToSVGString();                   // 渲染一帧(服务端渲染要显式触发), 返回 SVG

test('盘中: 七张图都画得出来, 没有 console.error', async () => {
  const P = await loaded();
  assert(Object.keys(P.world.charts).sort().join() === 'breadth,etf,ladder,main,pool,score,zoom', Object.keys(P.world.charts).join());
  for (const c of Object.values(P.world.charts)) assert(render(c).includes('<svg'), '渲染不出 SVG');
  assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
});

test('分时主图: 分钟量柱真的画出来了(原先 15 秒一档的存档日一根都不画), 红绿按涨跌, 都落在下面那一格里', async () => {
  const P = await loaded(), svg = render(chart(P, 'main'));
  const red = paths(svg, 'e34948').length, aqua = paths(svg, '1baf7a').length;
  const closes = S.live()._s.close, up = closes.slice(1).filter((c, i) => c >= closes[i]).length;
  assert(red === up && aqua === (closes.length - 1 - up) && red + aqua === closes.length - 1, `${red} 红 + ${aqua} 绿, 应为 ${up} + ${closes.length - 1 - up}`);
  const grid = chart(P, 'main').getModel().getComponent('grid', 2).coordinateSystem.getRect();     // 第三格: 分钟量
  for (const p of [...paths(svg, 'e34948'), ...paths(svg, '1baf7a')]) {
    const ys = [...p.matchAll(/[ML]([\d.]+) ([\d.]+)/g)].map(m => +m[2]);
    assert(ys.length && ys.every(y => y >= grid.y - 0.5 && y <= grid.y + grid.height + 0.5), '柱子伸出了它那一格: ' + p.slice(0, 80));
  }
});

test('分时主图: 「昨收」的标注落在图里(右缘之内) — 改版前它被画布右缘裁掉', async () => {
  const P = await loaded(), svg = render(chart(P, 'main'));
  const x = textX(svg, '昨收 3664.02');
  const right = chart(P, 'main').getModel().getComponent('grid', 0).coordinateSystem.getRect();
  assert(x !== null, 'SVG 里没有「昨收」标注');
  assert(x <= right.x + right.width + 0.5 && x > right.x + right.width - 120, `标注的右端 x=${x}, 网格右缘=${right.x + right.width}`);
});

test('分时主图: 昨日同时刻那条虚线全天都有点, 收在今天的昨收上', async () => {
  const P = await loaded(), c = chart(P, 'main');
  render(c);
  const d = c.getModel().getSeriesByIndex(1).getData();
  assert(d.count() === MINUTES && Array.from({length: MINUTES}, (_, i) => d.get('y', i)).every(v => v != null));
  assert(Math.abs(d.get('y', MINUTES - 1) - S.PREV_CLOSE) < 1e-6);
});

test('情绪图: 分档线的字(狂热区 / 冰点区)落在图里; ±30 那两道不写字', async () => {
  const P = await loaded({}, H_SMALL), svg = render(chart(P, 'score'));
  for (const t of ['≥ 60 狂热区', '≤ -60 冰点区']) {
    const x = textX(svg, t);
    assert(x !== null && x <= W - 4, `${t}: x=${x}`);
  }
  const texts = [...svg.matchAll(/<text[^>]*>([^<]*)<\/text>/g)].map(m => m[1].trim());
  const bandLabels = texts.filter(t => /^[≥≤]=? ?-?\d/.test(t));                    // 分档线上的字(横轴刻度「10:30」里也有 30, 不算)
  assert(bandLabels.sort().join() === ['≥ 60 狂热区', '≤ -60 冰点区'].sort().join(), '只有 ±60 写字, ±30 不写: ' + bandLabels.join(','));
});

test('情绪图: 近几日的路径、V1 对照、今天这条都画了, 今天这条排在最后(压在最上面)', async () => {
  const d = S.live(60), pts = k => Array.from({length: MINUTES}, (_, i) => (i % 7 === 3 ? null : +(k + Math.sin(i / 9) * 5).toFixed(1)));
  d.meta = {...d.meta, prior: [{date: '2026-12-03', pts: pts(-20)}]};
  const P = await loaded({responses: {'api/rt/latest': () => d}}, H_SMALL), svg = render(chart(P, 'score'));
  const first = color => svg.search(new RegExp(`<path d="M[^>]*stroke="#${color}"`));   // 这条线第一次出现的位置(越靠后越在上面)
  const at = {prior: first('898781'), v1: first(PAL.light[5].slice(1)), today: first(PAL.light[2].slice(1))};
  assert(Object.values(at).every(v => v >= 0), JSON.stringify(at));
  assert(at.prior < at.v1 && at.v1 < at.today, '画得越晚越在上面: ' + JSON.stringify(at));
});

test('ETF 图: 「昨日总量」的标注落在图里 — 改版前它也被右缘裁掉', async () => {
  const P = await loaded({}, H_SMALL), svg = render(chart(P, 'etf'));
  const x = textX(svg, '昨日总量 308亿');
  assert(x !== null && x <= W - 4, `x=${x}`);
});

test('ETF 图: 昨日总量那条参考线一定落在图里(盘中今天的累计还小的时候也在), 它的字不和上一行的图例叠在一起', async () => {
  // 回看 12-02 实测: 线贴着图顶, 字写在线的上面, 正好压在「当日累计 / 昨日累计」两个图例上
  const textXY = (svg, text) => {                              // 某段文字在画布上的方框(沙箱里量文字宽按 7px / 字; 对齐方式看 text-anchor)
    const i = svg.indexOf('>' + text + '</text>');
    if (i < 0) return null;
    const tag = svg.slice(svg.lastIndexOf('<text', i), i);
    const m = /transform="translate\(([-\d.]+) ([-\d.]+)\)/.exec(tag), anchor = (/text-anchor="(\w+)"/.exec(tag) || [0, 'start'])[1];
    if (!m) return null;
    const x = +m[1], w = text.length * 7, l = anchor === 'end' ? x - w : anchor === 'middle' ? x - w / 2 : x;
    return {x: l, y: +m[2], w};
  };
  const box = t => ({l: t.x, r: t.x + t.w, t: t.y - 11, b: t.y + 3});
  const hit = (a, b) => a.l < b.r && b.l < a.r && a.t < b.b && b.t < a.b;
  for (const [name, data, where] of [['盘中(今天的还没到昨日总量)', S.live(60), 'start'], ['收盘后(今天的比昨日总量多得多)', S.closed(), 'end']]) {
    const P = await loaded({responses: {'api/rt/latest': () => data}}, H_SMALL), c = chart(P, 'etf'), svg = render(c);
    const grid = c.getModel().getComponent('grid', 0).coordinateSystem.getRect();
    const lineY = c.convertToPixel({yAxisIndex: 0}, S.META.prev_etf_yi);      // 参考线在画布上的纵坐标(像素)
    assert(lineY >= grid.y - 0.5 && lineY <= grid.y + grid.height + 0.5, `${name}: 参考线 y=${lineY} 在格子(y=${grid.y}~${grid.y + grid.height})之外`);
    const lab = textXY(svg, '昨日总量 308亿');
    assert(lab, name + ': 没有标注');
    assert(lab.x >= grid.x && lab.x + lab.w <= grid.x + grid.width + 0.5, `${name}: 字出了格子(x=${lab.x} 宽 ${lab.w}, 格子 ${grid.x}~${grid.x + grid.width})`);
    for (const lg of ['当日累计', '昨日累计']) {
      const b = textXY(svg, lg);
      assert(b && !hit(box(lab), box(b)), `${name}: 「昨日总量」的字(${JSON.stringify(box(lab))})压在图例「${lg}」(${JSON.stringify(b && box(b))})上`);
    }
    if (where === 'start') assert(lab.x < grid.x + grid.width * 0.5 && lab.y > lineY, `${name}: 线贴着图顶, 字写在左头、线的下面`);
    else assert(lab.x + lab.w > grid.x + grid.width - 8 && lab.y < lineY, `${name}: 线在图的中段, 字写在右头、线的上面`);
  }
});

test('连板梯队: 四根柱子、柱顶写着家数、底下列着几板', async () => {
  const P = await loaded({}, H_SMALL), svg = render(chart(P, 'ladder'));
  assert(paths(svg, 'e34948').length === 4, paths(svg, 'e34948').length + ' 根柱子');
  const texts = [...svg.matchAll(/<text[^>]*>([^<]*)<\/text>/g)].map(m => m[1]);
  const i = 59, want = [V.zt(i) - 13, 8, 3, 1].map(String);
  assert(want.every(v => texts.includes(v)) && ['1 板', '2 板', '3 板', '4 板'].every(v => texts.includes(v)), texts.join(','));
  for (const v of want) {                                    // 柱顶的数字在柱子上头、没出了画布顶
    const j = svg.indexOf('>' + v + '</text>'), tag = svg.slice(svg.lastIndexOf('<text', j), j);
    const y = +(/transform="translate\([-\d.]+ ([-\d.]+)\)/.exec(tag) || [0, -1])[1];
    assert(y >= 10 && y < 200, `${v}: y=${y}`);
  }
});

test('盘后重建的日子: 涨停那条线 10:41 之后是空的、收盘那一点是单独补上的 — 那个点要真的画出来(以前线到不了、点也不画, 指标卡上的数在图上找不到)', async () => {
  const P = await loaded({}, H_SMALL);
  P.world.clickDay('2026-12-02');
  await P.world.settle();
  render(chart(P, 'pool'));
  const data = chart(P, 'pool').getModel().getSeriesByIndex(0).getData();
  const n = data.count(), marks = i => { const el = data.getItemGraphicEl(i); return el ? !el.ignore : null; };   // 这一个点上有没有画出点
  assert(n === MINUTES && marks(0) === true && marks(71) === true, `连着的那些段: ${[marks(0), marks(71)]}`);
  assert(marks(72) === null && marks(MINUTES - 2) === null, '中间没有值的地方没有点');
  assert(marks(MINUTES - 1) === true, '收盘那一点(单独一个)画了点');
  const grid = chart(P, 'pool').getModel().getComponent('grid', 0).coordinateSystem.getRect();
  const lone = data.getItemGraphicEl(MINUTES - 1);                // 那个点落在图里、贴着右缘(15:00), 高度对得上它的值
  assert(Math.abs(lone.position[0] - (grid.x + grid.width)) < 2 && grid.y < lone.position[1] < grid.y + grid.height, JSON.stringify(lone.position) + ' ' + JSON.stringify(grid));
  assert(Math.abs(lone.position[1] - chart(P, 'pool').convertToPixel({yAxisIndex: 0}, data.get('y', MINUTES - 1))) < 0.01);
  const red = (render(chart(P, 'pool')).match(/stroke="#e34948"/g) || []).length;   // 每个点一段路径 + 线 + 图例那一个
  assert(red >= 72 + 1 + 1, red + ' 处红色: 72 个连着的点 + 收盘那一个 + 线');
  const Q = await loaded({}, H_SMALL);                       // 连着的日子: 不画点(不变成一串珠子)
  const red2 = (render(chart(Q, 'pool')).match(/stroke="#e34948"/g) || []).length;
  assert(red2 < 20, red2 + ' 处红色: 只有那条线自己和图例那一个, 60 个数据点没有各画一个点');
});

test('回看老存档日: 没数据的那两张图在图上写明「这一天的存档里没有…」', async () => {
  const P = await loaded({}, H_SMALL);
  P.world.clickDay('2026-12-02');
  await P.world.settle();
  for (const id of ['breadth', 'ladder']) assert(render(chart(P, id)).includes('这一天的存档里没有'), id);
  assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
});

test('深色主题: 七张图重建后都画得出来, 轴上的字和网格线是深色那一套', async () => {
  const P = await loaded();
  P.world.setTheme('dark');
  const svg = render(chart(P, 'main'));
  assert(svg.includes(`stroke="#${CSS.dark['--grid'].slice(1)}"`) && svg.includes(`fill="#${CSS.dark['--muted'].slice(1)}"`), '还留着浅色那一套');
  assert(svg.includes(`stroke="#${PAL.dark[0].slice(1)}"`), '上证那条线换成深色主题的蓝');
  for (const c of Object.values(P.world.charts)) assert(render(c).includes('<svg'));
  assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
});

test('空白(没有存档 / 接口出错)的时候七张图也不报错', async () => {
  const P = await loaded({responses: {'api/rt/latest': {fail: '数据库被占着'}}});
  for (const c of Object.values(P.world.charts)) assert(render(c).includes('<svg'));
  assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
});

test('时间轴: 午休两头的 11:30 和 13:00 是挨着的两个类目 — 13:00 写在第二行, 同一行里的刻度两两不叠(以前七张图中间都是「1130:00」)', async () => {
  const TICKS = ['09:30', '10:00', '10:30', '11:00', '11:30', '13:00', '13:30', '14:00', '14:30', '15:00'];
  const check = (id, height, lab, narrow) => {                // narrow: 小图(1400 宽的页面上是 323 像素)
    const at = t => { const l = lab.find(x => x.text === t); assert(l, `${id}: 时间轴上没有「${t}」: ${lab.map(x => x.text).join(',')}`); return l; };
    assert(at('13:00').y - at('11:30').y >= 12, `${id}: 13:00 和 11:30 在同一行上(y=${at('11:30').y} / ${at('13:00').y}), 两句叠成一团`);
    assert(lab.every(l => TICKS.includes(l.text)), id + ': ' + lab.map(l => l.text).join(','));
    if (!narrow) assert(lab.map(l => l.text).join() === TICKS.join(), `${id}: 十个刻度都在: ${lab.map(l => l.text).join(',')}`);
    // 沙箱里量文字宽是按 7px / 字估的(比真字体宽): 窄图上按它量相邻刻度会误判, 只在够宽的图上量「两两不叠」
    const hit = (a, b) => Math.abs(a.y - b.y) < 6 && Math.abs(a.x - b.x) < (a.text.length + b.text.length) * 7 / 2 - 0.5;   // 同一行、两头伸到了一起
    const bad = narrow ? [] : lab.flatMap((a, i) => lab.slice(i + 1).filter(b => hit(a, b)).map(b => a.text + '×' + b.text));
    assert(bad.length === 0, `${id}: 刻度文字叠在一起: ${bad.join(',')}`);
    assert(lab.every(l => l.y + 8 <= height), `${id}: 第二行出了画布底(${lab.map(l => l.text + ':' + l.y).join(' ')}, 画布高 ${height})`);
  };
  check('main', H_MAIN, axisLabels(render(chart(await loaded(), 'main'))), false);
  for (const id of ['score', 'zoom', 'etf', 'pool', 'breadth']) check(id, H_SMALL, axisLabels(render(chart(await loaded({width: 400}, H_SMALL), id))), false);
  const tight = axisLabels(render(chart(await loaded({width: 323}, H_SMALL), 'score')));     // 1400 宽的页面上小图的宽度
  assert(tight.length === 8, '窄图上 09:30 / 15:00 和隔壁的刻度挤在一起, ECharts 自己把它们藏了: ' + tight.map(l => l.text).join(','));
  check('score', H_SMALL, tight, true);
});

test('波动放大: 纵轴两头的刻度文字不带浮点尾巴(开盘 −17.1 时上下限算出来是 2.8999999999999986, 顶上那行字长出了画布, 被裁成「999986」)', async () => {
  const yTexts = svg => [...svg.matchAll(/<text([^>]*)>([^<]*)<\/text>/g)].map(m => {   // 纵轴上的刻度文字(网格左边那一列里的纯数字)
    const t = /transform="translate\(([-\d.]+) ([-\d.]+)\)"/.exec(m[1]), text = m[2].trim();
    return {text, x: t ? +t[1] : null};
  }).filter(l => /^[-\d.]+$/.test(l.text) && l.x != null && l.x < 40).map(l => l.text);
  for (const sc of [-17.1, 12.3, -12.3, 0.1, 3.3, 58.6, -58.6, 0]) {
    const d = S.live();
    for (const x of d.samples) if (x.t >= '09:30') x.score = sc;            // 开盘分 = sc, 之后一直是它: 线是一条平线, 只看轴
    const P = await loaded({width: 400, responses: {'api/rt/latest': () => d}}, H_SMALL);
    const c = chart(P, 'zoom'), texts = yTexts(render(c));
    assert(texts.length >= 2 && texts.every(t => /^-?\d+(\.\d)?$/.test(t)), `${sc}: ${texts.join(',')}`);
    if (sc === -17.1) assert(texts.join() === '-37.1,-30,-20,-10,0,2.9', texts.join());   // 修之前最后一行就是那串 2.8999999999999986
    const axis = c.getModel().getComponent('yAxis', 0).axis.scale.getExtent();
    assert(Math.abs(axis[0] - (sc - 20)) < 1e-9 && Math.abs(axis[1] - (sc + 20)) < 1e-9, `${sc}: 上下限被改了: ${axis}`);   // 只去掉浮点的尾巴, 窗口还是开盘 ±20
  }
});

(async () => {
  (await Promise.all(pending)).forEach(line => console.log(line));
  console.log((bad ? 'SOME FAILED' : 'ALL TESTS PASS') + ` passed ${n - bad} failed ${bad}`);
  process.exit(bad || n === 0 ? 1 : 0);
})();
