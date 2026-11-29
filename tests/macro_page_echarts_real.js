// 宏观策略页的宏观图表脚本 × 真实 ECharts: 用页面自带的 server/static/js/echarts.min.js(服务端渲染, 不需要浏览器)
// 跑真实的页面脚本并渲染出 SVG。macro_page_behavior.js 用的是手写的桩 — 它不校验传进去的配置,
// 「真实 ECharts 会抛错 / 画错」的问题只有这里能抓到。
// 起因(用户反馈): 巴菲特指标图「只能显示到 11-23」— 类目轴上最后一个刻度文字落在下标 4000, 线其实到 11-27。
// 这里直接量真实渲染出来的横轴范围和 SVG 里的文字。
// 由 tests/test_macro_page.py 调用; 断言失败退出码 1。
'use strict';
const assert = require('assert');
const S = require('./macro_page_sandbox');

const PANELS = {
  pe_all: ['pe_all'], pb_all: ['pb_all'], pe300: ['pe300'], erp: ['erp'],
  cn_gov: ['cn10y', 'cn2y', 'cn30y'], us_gov: ['us10y', 'us2y'], spread: ['spread10y'],
  rates: ['shibor_3m', 'shibor_1y', 'lpr_1y', 'lpr_5y'], on: ['shibor_on'], fx: ['usdcnh'],
  money: ['m1_yoy', 'm2_yoy'], m1m2: ['m1_m2'], sf: ['sf_inc'], sfyoy: ['sf_stock_yoy'],
  pmi: ['pmi', 'pmi_nm', 'pmi_all'], pmi_sub: ['pmi_prod', 'pmi_order'], price: ['cpi_yoy', 'ppi_yoy'], gdp: ['gdp_yoy'],
  global: ['spx', 'hsi', 'n225'], us_term: ['us_term'], gold: ['gold'], crude: ['crude'],
};
const OV = S.overview(), B = S.buffett();
const ts = s => new Date(s + 'T00:00:00').getTime();
const pad = x => String(x).padStart(2, '0');
const ymd = t => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
const W = 1000, H = 300;                               // 服务端渲染的画布尺寸

let n = 0, bad = 0;
const pending = [];
function test(name, fn) {
  pending.push((async () => {
    try { await fn(); n++; return 'ok   ' + name; }
    catch (e) { n++; bad++; return 'FAIL ' + name + '\n     ' + String(e && e.stack || e).split('\n').slice(0, 6).join('\n     '); }
  })());
}
const loaded = async o => { const P = S.open(Object.assign({real: true, width: W, height: H}, o)); await P.world.flush(150); return P; };
const chart = (P, id) => { assert(P.world.charts[id], '没有建图: ' + id); return P.world.charts[id]; };
const render = c => c.renderToSVGString();             // 渲染一帧(服务端渲染要显式触发), 返回 SVG
const xExtent = c => Array.from(c.getModel().getComponent('xAxis').axis.scale.getExtent());
const yExtent = c => Array.from(c.getModel().getComponent('yAxis').axis.scale.getExtent());
const firstXs = c => {                               // 第一条序列全部点的横坐标(时间戳)
  const d = c.getModel().getSeriesByIndex(0).getData();
  return Array.from({length: d.count()}, (_, i) => d.get('x', i));
};
const px = (c, point) => Array.from(c.convertToPixel({xAxisIndex: 0, yAxisIndex: 0}, point));

(async () => {
  test('页面在真实 ECharts 下出图: 24 张图都建了, 没有 console.error', async () => {
    const P = await loaded();
    assert(Object.keys(P.world.charts).length === 24, Object.keys(P.world.charts).length);
    assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
    for (const c of Object.values(P.world.charts)) assert(render(c).includes('<svg'), '渲染不出 SVG');
    assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
  });

  test('巴菲特指标: 横轴右端就是最新交易日(2026-11-27), 左端是往前 5 年 — 不是最后一个刻度文字所在的日期', async () => {
    const c = chart(await loaded(), 'chartBuffett');
    render(c);
    const x = xExtent(c);
    assert(ymd(x[1]) === '2026-11-27', ymd(x[1]));
    assert(ymd(x[0]) === '2021-11-27', ymd(x[0]));
    assert(ymd(Math.max(...firstXs(c))) === '2026-11-27', '最后一个点');
  });

  test('巴菲特指标: 线的末端落在网格的右缘上, 末端标注「11-27 78.8%」画了出来、在画布之内', async () => {
    const c = chart(await loaded(), 'chartBuffett');
    const svg = render(c);
    assert(svg.includes('11-27 78.8%'), 'SVG 里没有末端标注');
    const [x, y] = px(c, [ts('2026-11-27'), 78.8]);
    const grid = c.getModel().getComponent('grid').coordinateSystem.getRect();
    assert(Math.abs(x - (grid.x + grid.width)) < 1.5, `末点 x=${x}, 网格右缘=${grid.x + grid.width}`);
    assert(grid.y <= y && y <= grid.y + grid.height, `末点 y=${y} 不在网格里`);
    // 标注在末点右侧、网格之外、画布之内: 右缘留的 96px 够放「11-27 78.8%」
    assert(grid.x + grid.width + 96 < W + 0.5, '网格右缘到画布右缘的距离');
    const label = svg.match(/<text[^>]*dominant-baseline="central" text-anchor="start"[^>]*transform="translate\(([\d.]+) ([\d.]+)\)[^>]*>11-27 78.8%</);
    if (label)                                          // 能定位到标注的文字元素时量它; 版本不同写法可能变, 定位不到就不量
      assert(+label[1] > grid.x + grid.width && +label[1] + 70 < W, `标注 x=${label[1]}`);
  });

  test('巴菲特指标: 纵轴至少到 100%, 两条参考线的说明在左上角, 线按区间着色(蓝 / 琥珀 / 红)', async () => {
    const c = chart(await loaded(), 'chartBuffett');
    const svg = render(c), y = yExtent(c);
    assert(y[1] >= 100 && y[0] <= 60, y);
    assert(svg.includes('80% 关注阈值') && svg.includes('100% 严重高估'), '参考线的说明');
    const colors = new Set(Array.from(svg.matchAll(/(?:stroke|fill)="(#[0-9a-f]{6})"/g), m => m[1]));
    for (const col of [S.PAL.light[0], S.PAL.light[3], S.PAL.light[1]]) assert(colors.has(col), 'SVG 里没有 ' + col + ': ' + [...colors].join(' '));
  });

  test('时间范围切到 3 年 / 10 年 / 全部: 巴菲特图的横轴跟着变, 最新交易日始终在右缘', async () => {
    const P = await loaded(), Wd = P.world;
    const pick = years => Wd.yearBtns.find(b => b.dataset.years === String(years)).onclick();
    pick(3); await Wd.flush(150);
    let x = xExtent(chart(P, 'chartBuffett'));
    assert(render(P.world.charts.chartBuffett) && ymd(x[0]) === '2023-11-27' && ymd(x[1]) === '2026-11-27', x.map(ymd));
    assert(render(P.world.charts.chartBuffett).includes('11-27 78.8%'));
    pick(0); await Wd.flush(150);
    x = xExtent(chart(P, 'chartBuffett'));
    assert(ymd(x[0]) === '2021-11-10' && ymd(x[1]) === '2026-11-27', x.map(ymd));
    assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
  });

  test('各张图: 折线图的最后一个点落在网格的右缘上(线画到最新一期); 柱图第一根、最后一根都完整地在网格里', async () => {
    const P = await loaded();
    for (const [id, codes] of Object.entries(PANELS)) {
      const c = chart(P, 'ch-' + id);
      render(c);
      const x = xExtent(c), last = OV.series[codes[0]].latest.date;
      const data = c.getModel().getSeriesByIndex(0).getData();
      assert(Math.max(...firstXs(c)) === ts(last), id + ' 最后一个点');
      if (['m1m2', 'sf'].includes(id)) {                // 时间轴上的柱子: 不贴着网格的左右缘, 离边缘至少半个柱宽
        const grid = c.getModel().getComponent('grid').coordinateSystem.getRect();
        const a = data.getItemLayout(0), b = data.getItemLayout(data.count() - 1);
        assert(a.x - grid.x >= a.width / 2 && grid.x + grid.width - (b.x + b.width) >= b.width / 2,
          `${id}: 第一根 x=${a.x} 末根右缘=${b.x + b.width} 网格 ${grid.x}~${grid.x + grid.width}`);
        assert(ymd(x[0]) < OV.series[codes[0]].points[0][0] && ymd(x[1]) > last, id + ' 的横轴两端: ' + x.map(ymd));
      } else
        assert(ymd(x[1]) === last, id + ' 的右端: ' + ymd(x[1]) + ', 应为 ' + last);
    }
    assert(P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
  });

  test('单序列的折线图: SVG 里画出了线末端的最新值(和接口给的最新值逐张对得上)', async () => {
    const P = await loaded();
    for (const [id, codes] of Object.entries(PANELS)) {
      if (codes.length !== 1 || ['m1m2', 'sf'].includes(id)) continue;
      const s = OV.series[codes[0]];
      assert(render(chart(P, 'ch-' + id)).includes('>' + s.latest.value.toFixed(s.decimals) + '<'), id + ' 的末端标注');
    }
  });

  test('多条线的图: SVG 里有图例(每条线的名字)和各自的颜色; 同一个序列在所有图里是同一个颜色', async () => {
    const P = await loaded();
    for (const id of ['cn_gov', 'us_gov', 'rates', 'money', 'pmi', 'pmi_sub', 'price', 'global']) {
      const svg = render(chart(P, 'ch-' + id));
      PANELS[id].forEach((c, i) => {
        assert(svg.includes('>' + OV.series[c].short + '<'), id + ' 的图例缺 ' + c);
        assert(svg.includes(`"${S.PAL.light[i]}"`), id + ' 的第 ' + i + ' 条线的颜色 ' + S.PAL.light[i]);
      });
    }
    // 中国 10 年期在「中国国债收益率」里排第一(蓝), 在「中美利差」里不出现; 美国 10 年期在「美国国债收益率」里排第一
    assert(render(chart(P, 'ch-us_gov')).includes(`stroke="${S.PAL.light[0]}"`) && !render(chart(P, 'ch-us_gov')).includes('中国10年'));
  });

  test('柱图: 剪刀差是正负两色的柱子, 社融增量是单色的柱子', async () => {
    const P = await loaded();
    const m = render(chart(P, 'ch-m1m2')), f = render(chart(P, 'ch-sf'));
    assert(m.includes(`fill="${S.PAL.light[0]}"`) && m.includes(`fill="${S.CSS.light['--red']}"`), '剪刀差: 负蓝正红');
    assert(f.includes(`fill="${S.PAL.light[0]}"`) && (f.match(/<path[^>]*fill="#2a78d6"/g) || []).length >= 6, '社融增量 6 个月的柱子');
  });

  test('参考线: PMI 图在 50 处有一条琥珀色虚线(荣枯线), 含 0 的图在 0 处有基线', async () => {
    const P = await loaded();
    const pmi = render(chart(P, 'ch-pmi'));
    assert(/stroke="#eda100"[^>]*stroke-dasharray|stroke-dasharray[^>]*stroke="#eda100"/.test(pmi), 'PMI 的 50 线');
    const erp = render(chart(P, 'ch-erp'));
    const y = yExtent(chart(P, 'ch-erp'));
    assert(y[0] === 0, '股债利差的纵轴从 0 起: ' + y);
    assert(erp.includes(`stroke="${S.CSS.light['--axis']}"`), '基线');
  });

  test('深色主题: 所有图重建, SVG 里的线色、文字色换成深色主题的那一套, 不报错', async () => {
    const P = await loaded();
    P.world.setTheme('dark'); await P.world.flush(150);
    assert(Object.keys(P.world.charts).length === 24 && P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
    const svg = render(chart(P, 'ch-cn_gov'));
    assert(svg.includes(`stroke="${S.PAL.dark[0]}"`) && svg.includes(`stroke="${S.PAL.dark[1]}"`), '深色主题的线色');
    assert(svg.includes(`fill="${S.CSS.dark['--muted']}"`) && svg.includes(`stroke="${S.CSS.dark['--grid']}"`), '刻度文字、网格');
    assert(render(chart(P, 'chartBuffett')).includes('11-27 78.8%'), '深色下末端标注还在');
    P.world.setTheme('light'); await P.world.flush(150);
    assert(render(chart(P, 'ch-cn_gov')).includes(`stroke="${S.PAL.light[0]}"`));
  });

  test('月度解禁: 类目轴 8 个月, 当月的柱子分成已发生 / 预计两段, 末月标签完整', async () => {
    const c = chart(await loaded(), 'chartFloat'), svg = render(c);
    const cats = c.getOption().xAxis[0].data;
    assert(cats.join() === '2026-07,2026-08,2026-09,2026-10,2026-11,2026-12,2027-01,2027-02', cats.join());
    for (const t of ['▶26-11', '27-02', '已发生(前收价)', '预计(最新价)']) assert(svg.includes('>' + t + '<'), t);
    assert(svg.includes(`fill="${S.PAL.light[0]}"`) && svg.includes(`fill="#eda100" fill-opacity="0.55"`), '两段的颜色');
  });

  test('缺数据 / 接口失败时在真实 ECharts 下也不报错', async () => {
    let P = await loaded({responses: {'api/macro/overview': () => ({years: 5, today: '2026-11-29', series: {}})}});
    assert(Object.keys(P.world.charts).length === 2 && P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
    assert(P.world.els['sub-pe_all'].innerHTML === '暂无数据');
    P = await loaded({responses: {'api/macro/overview': {fail: 'x'}, 'api/macro/buffett': {fail: 'y'}, 'api/macro/float': {fail: 'z'}}});
    assert(Object.keys(P.world.charts).length === 0 && P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
    P = await loaded({responses: {'api/macro/buffett': () => ({series: [{date: '2026-11-27', mv_yi: 1, gdp_year: 2025, ratio: 78.8}], latest: null})}});
    const c = P.world.charts.chartBuffett;                 // 只有一个点、没有 latest: 画得出单个点
    assert(c && render(c).includes('<svg') && P.world.consoleErrors.length === 0, P.world.consoleErrors.join(' | '));
  });

  test('接口文字里带了标签: 真实 ECharts 写进 SVG 的图例文字是转义过的; 切时间范围失败时图原地不动, 照常渲染', async () => {
    let fail = false;
    const P = await loaded({responses: {'api/macro/overview': () => {
      if (fail) return {fail: '数据库被锁住了'};
      const d = S.overview();
      d.series.shibor_3m.short = 'Shibor <b>3M</b>&x';
      return d; }}});
    const Wd = P.world, rates = chart(P, 'ch-rates'), buffett = chart(P, 'chartBuffett');
    const legend = '>Shibor &lt;b&gt;3M&lt;/b&gt;&amp;x<';
    assert(render(rates).includes(legend) && !render(rates).includes('<b>3M</b>'), '图例文字没转义');
    fail = true;
    Wd.yearBtns.find(b => b.dataset.years === '3').onclick(); await Wd.flush(150);
    assert(Wd.els.mcState.textContent.includes('切换到3年失败'), Wd.els.mcState.textContent);
    assert(Wd.charts['ch-rates'] === rates && Wd.charts.chartBuffett === buffett, '数据没变: 图不该销毁重建');
    const x = xExtent(buffett);
    assert(ymd(x[0]) === '2021-11-27' && render(buffett).includes('11-27 78.8%'), x.map(ymd));
    assert(render(rates).includes(legend) && Object.keys(Wd.charts).length === 24);
    assert(Wd.consoleErrors.length === 0, Wd.consoleErrors.join(' | '));
  });

  (await Promise.all(pending)).forEach(line => console.log(line));
  console.log((bad ? 'SOME FAILED' : 'ALL TESTS PASS') + ` passed ${n - bad} failed ${bad}`);
  process.exit(bad || n === 0 ? 1 : 0);
})();
