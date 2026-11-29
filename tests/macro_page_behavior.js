// 宏观策略页的宏观图表脚本 × 手写的 ECharts 桩: 把脚本放进 tests/macro_page_sandbox.js 的沙箱里实跑,
// 断言交给 ECharts 的配置、各处文字、时间范围 / 主题 / 表格的交互和出错时的样子。
// 桩不校验配置(真实 ECharts 会不会抛错、画不画得出来由 macro_page_echarts_real.js 管)。
// 文字里的期望值(变化多少、比值多少)都由夹具数据算出来, 不手写。
// 由 tests/test_macro_page.py 调用; 断言失败退出码 1。
'use strict';
const assert = require('assert');
const S = require('./macro_page_sandbox');

// 页面上每张图画哪些序列(与模板里各 tile 的顺序一致; 这里独立写一份, 页面少画一条线时能发现)
const PANELS = {
  pe_all: ['pe_all'], pb_all: ['pb_all'], pe300: ['pe300'], erp: ['erp'],
  cn_gov: ['cn10y', 'cn2y', 'cn30y'], us_gov: ['us10y', 'us2y'], spread: ['spread10y'],
  rates: ['shibor_3m', 'shibor_1y', 'lpr_1y', 'lpr_5y'], on: ['shibor_on'], fx: ['usdcnh'],
  money: ['m1_yoy', 'm2_yoy'], m1m2: ['m1_m2'], sf: ['sf_inc'], sfyoy: ['sf_stock_yoy'],
  pmi: ['pmi', 'pmi_nm', 'pmi_all'], pmi_sub: ['pmi_prod', 'pmi_order'], price: ['cpi_yoy', 'ppi_yoy'], gdp: ['gdp_yoy'],
  global: ['spx', 'hsi', 'n225'], us_term: ['us_term'], gold: ['gold'], crude: ['crude'],
};
const J = x => JSON.stringify(x);                       // 跨上下文的数组按 JSON 比
const pad = x => String(x).padStart(2, '0');
const ymd = t => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
const ts = s => new Date(s + 'T00:00:00').getTime();
const signed = (v, n) => (v > 0 ? '+' : '') + v.toFixed(n);
const OV = S.overview(), B = S.buffett(), FL = S.floatData();
// 夹具里一条序列「较上期」的几种说法(与页面各用各的写法, 这里按定义直接算)
const last2 = code => { const p = OV.series[code].points; return [p[p.length - 2][1], p[p.length - 1][1]]; };
const bp = code => { const [a, b] = last2(code); return signed((b - a) * 100, 1) + 'bp'; };
const pp = code => { const [a, b] = last2(code); return signed(b - a, OV.series[code].decimals) + 'pp'; };
const pct = code => { const [a, b] = last2(code); return signed((b / a - 1) * 100, 2) + '%'; };
const plain = code => { const [a, b] = last2(code); return signed(b - a, OV.series[code].decimals); };
const dir = code => { const [a, b] = last2(code); return b >= a ? 'mk-up' : 'mk-down'; };
const span = (x, cls) => `<span class="${cls}">${x}</span>`;
const sub = x => span(x, 'mk-delta');          // 图上方说明里的「较上期」

let n = 0, bad = 0;
const pending = [];                                     // 用例是异步的(要等页面取数): 都跑完再按顺序输出、退出
function test(name, fn) {
  const i = pending.push((async () => {
    try { await fn(); n++; return 'ok   ' + name; }
    catch (e) { n++; bad++; return 'FAIL ' + name + '\n     ' + String(e && e.stack || e).split('\n').slice(0, 6).join('\n     '); }
  })()) - 1;
  return pending[i];
}
const loaded = async o => { const P = S.open(o); await P.world.flush(); return P; };
const opt = (P, id) => { assert(P.world.charts[id], '没有建图: ' + id); return P.world.charts[id].raw; };
const lastOf = arr => arr[arr.length - 1];
const tiles = html => html.split('<a class="mkpi"').slice(1).map(h => ({
  href: /href="([^"]+)"/.exec(h)[1], label: /class="mkpi-l">([^<]*)</.exec(h)[1],
  value: /class="mkpi-v">(.*?)<\/div>/.exec(h)[1], delta: /class="mkpi-d">(.*?)<\/div>/.exec(h)[1],
  date: /class="mkpi-e">(.*?)<\/div>/.exec(h)[1]}));
const withOverview = change => () => { const d = S.overview(); change(d); return d; };
const withBuffett = change => () => { const d = S.buffett(); change(d); return d; };

(async () => {
  test('夹具齐全: 40 条序列都有数据, 巴菲特指标是五年以上的日线', () => {
    assert(Object.keys(OV.series).length === 40, Object.keys(OV.series).length);
    assert(B.series.length > 1200 && B.series[0].date === '2021-11-10' && lastOf(B.series).date === '2026-11-27');
    for (const codes of Object.values(PANELS)) codes.forEach(c => assert(OV.series[c] && OV.series[c].points.length, c));
  });

  test('页面加载: 三个接口各取一次, 22 张宏观图 + 巴菲特指标 + 解禁图都建了实例', async () => {
    const P = await loaded(), W = P.world;
    assert(J([...W.urls].sort()) === J(['/admin/api/macro/buffett', '/admin/api/macro/float?hist=36&future=3',
                                        '/admin/api/macro/overview?years=5']), W.urls);
    for (const id of Object.keys(PANELS)) assert(W.charts['ch-' + id], id);
    assert(W.charts.chartBuffett && W.charts.chartFloat);
    assert(Object.keys(W.charts).length === 24, Object.keys(W.charts).length);
    assert(W.consoleErrors.length === 0, W.consoleErrors);
    assert(W.els.mcKpi.innerHTML.includes('mkpi'), '指标卡没渲染');
    assert(W.els.chartBuffett.style.display === '' && W.els.chartFloat.style.display === '');
  });

  test('巴菲特指标: 横轴是时间轴, 线画到最新一个交易日, 末端标出「最新日期 数值」(文字用文字色)', async () => {
    const P = await loaded(), o = opt(P, 'chartBuffett'), s0 = o.series[0];
    assert(o.xAxis.type === 'time');
    const data = Array.from(s0.data), last = lastOf(data);
    assert(ymd(last[0]) === '2026-11-27' && last[1] === 78.8, last);
    assert(data.length === B.series.length);
    assert(s0.endLabel.show === true && s0.endLabel.color === S.CSS.light['--ink2']);
    assert(s0.endLabel.formatter({value: last}) === '11-27 78.8%', s0.endLabel.formatter({value: last}));
    assert(o.grid.right >= 80, '右缘要给末端标注留位置: ' + o.grid.right);
  });

  test('巴菲特指标: 80% / 100% 两条参考线(线上不叠字, 说明在图的左上角), 线按区间着色', async () => {
    const P = await loaded(), o = opt(P, 'chartBuffett');
    const marks = Array.from(o.series[0].markLine.data, m => [m.yAxis, m.label.show]);
    assert(J(marks) === J([[80, false], [100, false]]), marks);
    const kids = Array.from(o.graphic[0].children);
    assert(J(kids.filter(c => c.type === 'text').map(c => c.style.text)) === J(['80% 关注阈值', '100% 严重高估']));
    assert(J(kids.filter(c => c.type === 'line').map(c => c.style.stroke)) === J([S.PAL.light[3], S.PAL.light[1]]));
    const pieces = Array.from(o.visualMap.pieces, p => [p.lte, p.gt, p.color]);
    assert(J(pieces) === J([[80, undefined, S.PAL.light[0]], [100, 80, S.PAL.light[3]], [undefined, 100, S.PAL.light[1]]]), pieces);
    assert(o.visualMap.show === false && o.visualMap.dimension === 1 && o.visualMap.seriesIndex === 0);
  });

  test('巴菲特指标: 默认窗口跟着时间范围(默认 5 年), 缩放条的两端就是窗口的两端; 纵轴至少到 100%', async () => {
    const P = await loaded(), o = opt(P, 'chartBuffett');
    const dz = Array.from(o.dataZoom);
    assert(dz.length === 2 && dz[0].type === 'slider' && dz[1].type === 'inside', dz.map(d => d.type));
    for (const d of dz) {
      assert(d.endValue === ts('2026-11-27'), d.type);
      assert(ymd(d.startValue) === '2021-11-27', ymd(d.startValue));       // 末点往前 5 年, 不是从头开始
    }
    assert(o.yAxis.max({max: 82}) === 100 && o.yAxis.min({min: 82}) === 70);
    assert(o.yAxis.max({max: 108.5}) === 110 && o.yAxis.min({min: 58}) === 50);
  });

  test('巴菲特指标的标题: 最新日期、一位小数的比值、分母是哪一季的滚动 GDP、总市值、两个分位; 数据新鲜时不提示滞后', async () => {
    const P = await loaded(), h = P.world.els.bfState.innerHTML;
    for (const part of ['最新 <b>2026-11-27</b>', '<b>78.8%</b>', '2026Q3', '145.9 万亿', '总市值 115.0 万亿',
                        '全史分位 <b>77.5%</b>', '近5年 <b>68.0%</b>'])
      assert(h.includes(part), part + ' | ' + h);
    assert(!h.includes('滞后') && !h.includes(' 80%'), h);
  });

  test('巴菲特指标的标题: 数据超过 4 天没更新时提示「数据至 …(滞后)」; 分母回落手填年度值时写明年份', async () => {
    const cut = withBuffett(d => { d.series = d.series.filter(p => p.date <= '2026-11-20'); });
    const h = (await loaded({responses: {'api/macro/buffett': cut}})).world.els.bfState.innerHTML;
    assert(h.includes('数据至 2026-11-20') && h.includes('滞后'), h);
    const fresh = withBuffett(d => { d.series = d.series.filter(p => p.date <= '2026-11-25'); });     // 4 天: 刚好不提示
    assert(!(await loaded({responses: {'api/macro/buffett': fresh}})).world.els.bfState.innerHTML.includes('滞后'));
    const annual = withBuffett(d => { d.latest = Object.assign({}, d.latest, {gdp_ttm: null, gdp_quarter: null}); });
    const h2 = (await loaded({responses: {'api/macro/buffett': annual}})).world.els.bfState.innerHTML;
    assert(h2.includes('对比2025年 GDP(手填值)') && !h2.includes('滚动四季'), h2);
  });

  test('顶部八张指标卡: 小数位与单位、「较上期」的说法按序列类型各不相同、涨跌只标方向色、点了跳到对应的图', async () => {
    const P = await loaded(), T = tiles(P.world.els.mcKpi.innerHTML);
    assert(T.length === 8, T.length);
    assert(J(T.map(t => [t.label, t.href])) === J([
      ['总市值/GDP', '#tile-buffett'], ['全A PE(TTM)', '#tile-pe_all'], ['股债利差', '#tile-erp'],
      ['中国10年期国债', '#tile-cn_gov'], ['美元/人民币', '#tile-fx'], ['制造业PMI', '#tile-pmi'],
      ['CPI / PPI 同比', '#tile-price'], ['M1−M2 剪刀差', '#tile-m1m2']]));
    const u = x => `<span class="mkpi-u">${x}</span>`;
    const up = (code, text) => `${span(text, dir(code))} 较上期`;
    const want = [
      ['78.8' + u('%'), '全史分位 77.5%', '2026-11-27'],
      ['15.66' + u('倍'), up('pe_all', '+0.64'), '2026-11-27'],                 // 倍数: 差值
      ['4.79' + u('%'), up('erp', bp('erp')), '2026-11-27'],                    // 日频的利率: 基点
      ['1.60' + u('%'), up('cn10y', '+0.6bp'), '2026-11-27'],
      ['6.6552', up('usdcnh', '0.00%'), '2026-11-27'],                          // 价格: 涨跌幅(与上一日持平)
      ['49.3', up('pmi', '-0.8'), '2026-10-31'],                                // 扩散指数: 点
      ['0.7<span class="mkpi-x">/</span>5.7' + u('%'), up('cpi_yoy', '-0.2pp'), '2026-10-31'],
      ['-2.7', up('m1_m2', '+1.3'), '2026-10-31'],                              // 数值后不带单位, 变化不重复 pp
    ];
    T.forEach((t, i) => assert(J([t.value, t.delta, t.date]) === J(want[i]), t.label + ' | ' + J([t.value, t.delta, t.date])));
    assert(bp('erp') === '-27.8bp' && dir('m1_m2') === 'mk-up' && dir('usdcnh') === 'mk-up' && dir('pmi') === 'mk-down');
  });

  test('顶部指标卡的分位配色: ≥ 80 红、≤ 20 蓝、中间不着色(巴菲特指标卡)', async () => {
    const delta = async p => {
      const by = withBuffett(d => { d.latest = Object.assign({}, d.latest, {pct_all: p}); });
      return tiles((await loaded({responses: {'api/macro/buffett': by}})).world.els.mcKpi.innerHTML)[0].delta;
    };
    assert(await delta(85) === '全史分位 <span style="color:var(--red)">85.0%</span>');
    assert(await delta(80) === '全史分位 <span style="color:var(--red)">80.0%</span>');
    assert(await delta(15) === '全史分位 <span style="color:var(--blue)">15.0%</span>');
    assert(await delta(50) === '全史分位 50.0%');
  });

  test('各张图: 序列的名字与颜色按固定顺序(蓝 / 红 / 紫 / 琥珀 / 青), 每条线的末点就是最新一期, 两条线以上有图例', async () => {
    const P = await loaded();
    for (const [id, codes] of Object.entries(PANELS)) {
      const o = opt(P, 'ch-' + id), ss = Array.from(o.series);
      assert(J(ss.map(s => s.name)) === J(codes.map(c => OV.series[c].short)), id + ' 的序列');
      codes.forEach((c, i) => {
        const s = ss[i], last = lastOf(Array.from(s.data)), L = OV.series[c].latest;
        assert(last[0] === ts(L.date), id + ' ' + c + ' 的末点日期: ' + J(last));
        if (id !== 'global') assert(last[1] === L.value, id + ' ' + c + ' 的末点: ' + J(last));   // 归一化的图另有一条用例
        if (s.type === 'line') assert(s.lineStyle.color === S.PAL.light[i], id + ' ' + c + ' 的颜色');
      });
      assert(o.legend.show === (codes.length > 1), id + ' 的图例');
      if (codes.length === 1 && ss[0].type === 'line') {                    // 单序列的折线图: 末端标最新值
        const d = OV.series[codes[0]].decimals;
        assert(ss[0].endLabel && ss[0].endLabel.show === true, id + ' 的末端标注');
        assert(ss[0].endLabel.formatter({value: lastOf(Array.from(ss[0].data))}) === OV.series[codes[0]].latest.value.toFixed(d), id);
      } else
        assert(ss.every(s => s.endLabel === undefined), id);
      assert(o.xAxis.type === 'time' && o.tooltip.trigger === 'axis' && o.animation === false, id);
    }
  });

  test('各张图的说明文字: 最新值、较上期怎么变(不标涨跌色)、单序列的带全史分位; 几条线的最新日期不一样时逐条标日期', async () => {
    const P = await loaded(), e = P.world.els, v = code => `<b>${OV.series[code].latest.value.toFixed(OV.series[code].decimals)}</b>`;
    assert(e['sub-pe_all'].innerHTML === `最新 2026-11-27 · ${v('pe_all')}倍 ${sub('+0.64')} · 全史分位 50.0%`, e['sub-pe_all'].innerHTML);
    assert(e['sub-cn_gov'].innerHTML === `最新 2026-11-27 · 中国10年 ${v('cn10y')}% ${sub(bp('cn10y'))}`
      + ` · 中国2年 ${v('cn2y')}% ${sub(bp('cn2y'))} · 中国30年 ${v('cn30y')}% ${sub(bp('cn30y'))}`, e['sub-cn_gov'].innerHTML);
    assert(e['sub-cn_gov'].innerHTML.includes(`中国2年 ${v('cn2y')}% ${sub('-3.0bp')}`), '夹具里中国 2 年期在下行');
    assert(e['sub-money'].innerHTML === `最新 2026-10-31 · M1同比 ${v('m1_yoy')}% ${sub('+1.2pp')} · M2同比 ${v('m2_yoy')}% ${sub('-0.1pp')}`,
      e['sub-money'].innerHTML);
    assert(e['sub-m1m2'].innerHTML === `最新 2026-10-31 · ${v('m1_m2')}pp ${sub('+1.3')} · 全史分位 50.0%`, e['sub-m1m2'].innerHTML);
    assert(e['sub-sf'].innerHTML === `最新 2026-10-31 · ${v('sf_inc')}亿元 ${sub('-24047')} · 全史分位 50.0%`, e['sub-sf'].innerHTML);
    assert(e['sub-gold'].innerHTML === `最新 2026-11-27 · ${v('gold')} ${sub(pct('gold'))} · 全史分位 50.0%`, e['sub-gold'].innerHTML);
    assert(e['sub-global'].innerHTML.startsWith(`最新 2026-11-27 · 标普500 ${v('spx')} ${sub(pct('spx'))} · 恒生指数`), e['sub-global'].innerHTML);
    assert(!e['sub-global'].innerHTML.includes('全史分位'), '多条线的图不写分位');
    const date = code => `<span class="mk-date">(${OV.series[code].latest.date.slice(5)})</span>`;
    assert(e['sub-rates'].innerHTML === `最新 · Shibor 3M ${v('shibor_3m')}%${date('shibor_3m')} ${sub(bp('shibor_3m'))}`
      + ` · Shibor 1Y ${v('shibor_1y')}%${date('shibor_1y')} ${sub(bp('shibor_1y'))}`
      + ` · LPR 1年 ${v('lpr_1y')}%${date('lpr_1y')} ${sub('0.0bp')} · LPR 5年 ${v('lpr_5y')}%${date('lpr_5y')} ${sub('0.0bp')}`,
      e['sub-rates'].innerHTML);
    assert(e['sub-rates'].innerHTML.includes(`Shibor 3M ${v('shibor_3m')}%${date('shibor_3m')} ${sub('-0.8bp')} · Shibor 1Y ${v('shibor_1y')}%${date('shibor_1y')} ${sub(bp('shibor_1y'))}`)
      && bp('shibor_1y') === '-0.5bp' && e['sub-rates'].innerHTML.includes(`LPR 1年 ${v('lpr_1y')}%${date('lpr_1y')}`), e['sub-rates'].innerHTML);
    assert(e['sub-gdp'].innerHTML === `最新 2026-09-30 · ${v('gdp_yoy')}% ${sub('-0.1pp')} · 全史分位 50.0%`, e['sub-gdp'].innerHTML);
    assert(e['sub-pmi'].innerHTML === `最新 2026-10-31 · 制造业PMI ${v('pmi')} ${sub('-0.8')} · 非制造业 ${v('pmi_nm')} ${sub('-0.5')} · 综合PMI ${v('pmi_all')} ${sub('-1.0')}`,
      e['sub-pmi'].innerHTML);
  });

  test('总览下方的一行: 各频率的数据到哪一期、共几条序列、月频季频按所属期落在时间轴上', async () => {
    const P = await loaded();
    assert(P.world.els.mcState.textContent === '日频数据至 2026-11-27 · 月频至 2026-10 · 季度至 2026-09 · 共 40 条序列'
      + ' · 月频 / 季频数据按所属期落在时间轴上, 不是发布日', P.world.els.mcState.textContent);
  });

  test('含 0 的图(同比、利差、剪刀差): 纵轴从 0 起并画基线; PMI 画 50 荣枯线、说明在图的左上角', async () => {
    const P = await loaded();
    for (const id of ['erp', 'spread', 'money', 'm1m2', 'sf', 'sfyoy', 'price', 'gdp', 'us_term']) {
      const o = opt(P, 'ch-' + id);
      assert(o.yAxis.scale === false, id + ' 的纵轴要含 0');
      const m = Array.from(o.series[0].markLine.data);
      assert(m[0].yAxis === 0 && m[0].label.show === false, id + ' 的基线');
    }
    assert(opt(P, 'ch-pe_all').yAxis.scale === true && opt(P, 'ch-pe_all').series[0].markLine === undefined);
    for (const id of ['pmi', 'pmi_sub']) {
      const o = opt(P, 'ch-' + id), m = Array.from(o.series[0].markLine.data);
      assert(m.length === 1 && m[0].yAxis === 50 && m[0].label.show === false, id);
      assert(o.graphic[0].children[1].style.text === '50 荣枯线' && o.grid.top >= 26, id);
    }
  });

  test('LPR 与 GDP 画成阶梯线(每个月 / 每个季度才发布一次), Shibor 是普通折线', async () => {
    const P = await loaded(), r = Array.from(opt(P, 'ch-rates').series);
    assert(J(r.map(s => s.step)) === J([false, false, 'end', 'end']), r.map(s => s.step));
    assert(opt(P, 'ch-gdp').series[0].step === 'end' && opt(P, 'ch-pmi').series[0].step === false);
  });

  test('柱图: 剪刀差正负两色(正红负蓝), 社融增量单色; 横轴两端各留半个月、柱子有一圈底色的边把它们隔开', async () => {
    // 留白在真实 ECharts 里够不够(第一根、最后一根柱子不贴边缘), 在 tests/macro_page_echarts_real.js 里量
    const P = await loaded(), m = opt(P, 'ch-m1m2').series[0], f = opt(P, 'ch-sf').series[0], o = opt(P, 'ch-m1m2');
    assert(m.type === 'bar' && f.type === 'bar');
    assert(m.itemStyle.color({value: [1, 1.5]}) === S.CSS.light['--red'] && m.itemStyle.color({value: [1, 0]}) === S.CSS.light['--red']);
    assert(m.itemStyle.color({value: [1, -1.5]}) === S.PAL.light[0]);
    assert(f.itemStyle.color === S.PAL.light[0] && m.itemStyle.borderColor === S.CSS.light['--surface'] && m.itemStyle.borderWidth === 1);
    assert(o.xAxis.min({min: 100}) === 100 - 15 * 864e5 && o.xAxis.max({max: 200}) === 200 + 15 * 864e5);
    assert(opt(P, 'ch-pe_all').xAxis.min === undefined && opt(P, 'ch-pe_all').xAxis.max === undefined);
    assert(f.barMaxWidth <= 24 && m.barMaxWidth <= 24, '柱子不占满一个格子');
  });

  test('全球指数归一化: 每条线以窗口起点为 0%, 纵轴是涨跌幅; 悬浮框、表格按这个口径显示', async () => {
    const P = await loaded(), o = opt(P, 'ch-global');
    const byShort = Object.fromEntries(Object.values(OV.series).map(s => [s.short, s]));
    for (const s of Array.from(o.series)) {
      const raw = byShort[s.name].points, d = Array.from(s.data);
      assert(d.length === raw.length && d[0][1] === 0, s.name);
      raw.forEach((p, i) => assert(Math.abs(d[i][1] - +((p[1] / raw[0][1] - 1) * 100).toFixed(3)) < 1e-9, s.name + ' ' + p[0]));
    }
    const tip = o.tooltip.formatter([{marker: '', seriesName: '标普500', value: o.series[0].data[0]}]);
    assert(tip.includes('<b>0.00%</b>'), tip);
    assert(o.series[0].endLabel === undefined && o.legend.show === true);
  });

  test('悬浮框: 日期、各条线的值(按序列的小数位和单位), 某条线那天不是这个日期时标出它自己的日期', async () => {
    const P = await loaded(), f = opt(P, 'ch-us_gov').tooltip.formatter;
    const same = f([{marker: '<i></i>', seriesName: '美国10年', value: [ts('2026-11-27'), 4.94]},
                    {marker: '<i></i>', seriesName: '美国2年', value: [ts('2026-11-27'), 4.69]}]);
    assert(same.includes('2026-11-27') && same.includes('<b>4.94%</b>') && same.includes('<b>4.69%</b>'), same);
    const mixed = f([{marker: '', seriesName: '美国10年', value: [ts('2026-11-27'), 4.94]},
                     {marker: '', seriesName: '美国2年', value: [ts('2026-11-26'), 4.6]}]);
    assert(mixed.includes('美国2年 <span style="color:#898781">11-26</span>') && !mixed.includes('<b>4.94%</b><span'), mixed);
    assert(!/NaN|undefined|null/.test(mixed), mixed);
  });

  test('横轴刻度: 三年以上只在年头标年份(时区偏移把年头挪到年末的也认), 几个星期、几个月的窗口标月份或日', async () => {
    const P = await loaded(), d = (y, m, day) => new Date(y, m - 1, day).getTime();
    const f = opt(P, 'chartBuffett').xAxis.axisLabel.formatter;           // 巴菲特指标的窗口是 5 年
    assert(f(d(2024, 1, 1)) === '2024' && f(d(2023, 12, 30)) === '2024' && f(d(2024, 1, 3)) === '');
    assert(f(d(2024, 7, 1)) === '' && f(d(2024, 3, 15)) === '', '年中、月中不标');
    const g = opt(P, 'ch-pe_all').xAxis.axisLabel.formatter;              // 夹具里的日频序列只有两个星期
    assert(g(d(2026, 11, 1)) === '11月' && g(d(2026, 11, 15)) === '11/15' && g(d(2027, 1, 1)) === '2027' && g(d(2026, 11, 10)) === '11/10',
      [g(d(2026, 11, 1)), g(d(2026, 11, 15)), g(d(2027, 1, 1)), g(d(2026, 11, 10))]);
  });

  test('纵轴刻度: 整千的数写成「x万」, 其余照原数', async () => {
    const P = await loaded(), f = opt(P, 'ch-sf').yAxis.axisLabel.formatter;
    assert(f(11429) === '11429' && f(15000) === '1.5万' && f(250000) === '25万' && f(-20000) === '-2万' && f(-1500) === '-1500');
    assert(f(1.5972) === '1.5972' && f(12) === '12' && f(70) === '70');
  });

  test('缺数据: 缺的序列不画, 整张图没有数据的图收起来并写「暂无数据」, 总览那行列出缺的是哪些', async () => {
    const P = await loaded({responses: {'api/macro/overview': withOverview(o2 => {
      delete o2.series.lpr_5y; delete o2.series.shibor_1y; delete o2.series.crude;
      Object.assign(o2.series.us2y, {points: [], latest: null});          // 接口回了这条序列但一个点都没有
    })}});
    const W = P.world;
    assert(J(Array.from(opt(P, 'ch-rates').series, s => s.name)) === J(['Shibor 3M', 'LPR 1年']));
    assert(J(Array.from(opt(P, 'ch-us_gov').series, s => s.name)) === J(['美国10年']));
    assert(opt(P, 'ch-us_gov').legend.show === false && W.els['sub-us_gov'].innerHTML.includes('全史分位'), W.els['sub-us_gov'].innerHTML);
    assert(!W.charts['ch-crude'] && W.els['ch-crude'].style.display === 'none' && W.els['sub-crude'].innerHTML === '暂无数据');
    assert(W.els.mcState.textContent.includes('共 37 条序列(暂无数据: 美国2年)'), W.els.mcState.textContent);
    assert(Object.keys(W.charts).length === 23, Object.keys(W.charts).length);
  });

  test('时间范围: 点「3年」重新取数(带 years=3)、按钮高亮换位、巴菲特指标的窗口跟着变; 点已选中的不发请求', async () => {
    const P = await loaded(), W = P.world, b3 = W.yearBtns.find(b => b.dataset.years === '3');
    const before = W.urls.length, active = () => J(W.yearBtns.filter(b => b._cls.has('active')).map(b => b.dataset.years));
    b3.onclick(); await W.flush();
    assert(W.urls.length === before + 1 && W.urls[before] === '/admin/api/macro/overview?years=3', W.urls);
    assert(active() === J(['3']) && ymd(opt(P, 'chartBuffett').dataZoom[0].startValue) === '2023-11-27');
    b3.onclick(); await W.flush();
    assert(W.urls.length === before + 1, '已选中的范围不该再取数');
    const all = W.yearBtns.find(b => b.dataset.years === '0');
    all.onclick(); await W.flush();
    assert(W.urls[before + 1] === '/admin/api/macro/overview?years=0' && active() === J(['0']));
    assert(opt(P, 'chartBuffett').dataZoom[0].startValue === ts('2021-11-10'), '全部 = 从头开始');
    W.yearBtns.find(b => b.dataset.years === '10').onclick(); await W.flush();
    assert(W.urls[before + 2] === '/admin/api/macro/overview?years=10' && active() === J(['10']));
    assert(ymd(opt(P, 'chartBuffett').dataZoom[0].startValue) === '2021-11-10', '十年比夹具的全史还长: 也是从头开始');
  });

  test('切换昼夜主题: 所有图重建(旧的销毁), 序列、文字、网格、悬浮框都换成深色主题的那一套', async () => {
    const P = await loaded(), W = P.world;
    const old = W.charts['ch-cn_gov'], oldB = W.charts.chartBuffett;
    W.setTheme('dark'); await W.flush();
    assert(old.disposed === true && oldB.disposed === true);
    assert(W.charts['ch-cn_gov'] !== old && Object.keys(W.charts).length === 24);
    const o = opt(P, 'ch-cn_gov'), C = S.CSS.dark;
    assert(J(Array.from(o.series, s => s.lineStyle.color)) === J([S.PAL.dark[0], S.PAL.dark[1], S.PAL.dark[2]]));
    assert(o.tooltip.backgroundColor === C['--surface'] && o.tooltip.borderColor === C['--axis'] && o.tooltip.textStyle.color === C['--ink']);
    assert(o.xAxis.axisLabel.color === C['--muted'] && o.yAxis.splitLine.lineStyle.color === C['--grid']);
    const b = opt(P, 'chartBuffett');
    assert(b.series[0].endLabel.color === C['--ink2']);
    assert(J(Array.from(b.visualMap.pieces, p => p.color)) === J([S.PAL.dark[0], S.PAL.dark[3], S.PAL.dark[1]]));
    assert(J(Array.from(b.graphic[0].children).filter(c => c.type === 'line').map(c => c.style.stroke)) === J([S.PAL.dark[3], S.PAL.dark[1]]));
    W.setTheme('light'); await W.flush();
    assert(opt(P, 'ch-cn_gov').series[0].lineStyle.color === S.PAL.light[0]);
  });

  test('「表」: 点一下列出这张图各序列最近 10 期的数值(那天没有的留空), 再点一下收起', async () => {
    const P = await loaded(), W = P.world, btn = id => W.tblBtns.find(b => b.dataset.tbl === id);
    assert(W.tblBtns.length === 23 && W.el('tbl-buffett').style.display === 'none', W.tblBtns.length);
    btn('buffett').onclick();
    const t = W.el('tbl-buffett'), rows = t.innerHTML.split('<tr>');
    assert(t.style.display === '' && rows.length === 12, rows.length);            // 表头 + 最近 10 期
    assert(rows[1].startsWith('<th>日期</th><th>总市值/GDP</th><th>总市值(万亿)</th>'), rows[1]);
    assert(rows[2] === `<td class="hint">${lastOf(B.series).date}</td><td>78.8%</td><td>${(lastOf(B.series).mv_yi / 1e4).toFixed(2)}</td></tr>`, rows[2]);
    const prev = B.series[B.series.length - 2];
    assert(rows[3] === `<td class="hint">${prev.date}</td><td>${prev.ratio.toFixed(1)}%</td><td>${(prev.mv_yi / 1e4).toFixed(2)}</td></tr>`, rows[3]);
    btn('buffett').onclick();
    assert(W.el('tbl-buffett').style.display === 'none');
    btn('rates').onclick();
    const r = W.el('tbl-rates').innerHTML, f2 = x => x.toFixed(2);
    assert(r.includes('<tr><th>日期</th><th>Shibor 3M</th><th>Shibor 1Y</th><th>LPR 1年</th><th>LPR 5年</th></tr>'), r.slice(0, 200));
    assert(r.includes('<td class="hint">2026-11-27</td><td>1.40</td><td>1.44</td><td></td><td></td></tr>'), r.slice(0, 400));
    assert(r.includes(`<td class="hint">2026-11-20</td><td>${f2(S.VALS.shibor_3m[8])}</td><td>${f2(S.VALS.shibor_1y[8])}</td><td>3.00</td><td>3.50</td>`), r.slice(0, 700));
    assert(r.split('<tr>').length === 12, '表头 + 最近 10 期');
    btn('gdp').onclick();
    assert(W.el('tbl-gdp').innerHTML.includes('<th>GDP累计同比</th><th>单季GDP</th><th>滚动4季GDP</th>'), W.el('tbl-gdp').innerHTML.slice(0, 200));
    btn('global').onclick();
    assert(W.el('tbl-global').innerHTML.includes('<td class="hint">2026-11-27</td><td>7297</td><td>22695</td><td>58711</td>'), '归一化的图, 表格里是点位');
    btn('pe_all').onclick();
    assert(W.el('tbl-pe_all').innerHTML.includes('<td class="hint">2026-11-27</td><td>15.66</td>'), W.el('tbl-pe_all').innerHTML.slice(0, 300));
  });

  test('出错: 总览取不到 → 说明文字写「加载失败」、图收起来、指标卡写「加载失败」; 巴菲特指标与解禁照常', async () => {
    const P = await loaded({responses: {'api/macro/overview': {fail: '数据库被锁住了'}}}), W = P.world;
    assert(W.els.mcState.textContent === '总览加载失败: 数据库被锁住了(点时间范围重试)', W.els.mcState.textContent);
    assert(W.els['sub-pe_all'].innerHTML === '加载失败: 数据库被锁住了' && !W.charts['ch-pe_all']);
    assert(W.els['ch-pe_all'].style.display === 'none' && Object.keys(W.charts).length === 2);
    const T = tiles(W.els.mcKpi.innerHTML);
    assert(T.length === 8 && T[1].delta === '加载失败' && T[0].value.includes('78.8'), JSON.stringify(T.slice(0, 2)));
    assert(W.charts.chartBuffett && W.charts.chartFloat);
    assert(W.consoleErrors.length === 0);
    // 重试: 高亮还停在默认的「5年」上, 点它也要重新取数(不是「已经在这个范围上」就不理)
    assert(W.yearBtns.find(b => b.dataset.years === '5')._cls.has('active'));
    W.yearBtns.find(b => b.dataset.years === '5').onclick(); await W.flush();
    assert(W.urls.filter(u => u.includes('/overview?')).length === 2, W.urls);
  });

  test('出错: 巴菲特指标的接口失败 / 没有数据 → 标题写原因、图收起来, 其余不受影响', async () => {
    let P = await loaded({responses: {'api/macro/buffett': {fail: '库不存在'}}});
    assert(P.world.els.bfState.innerHTML === '加载失败: 库不存在' && !P.world.charts.chartBuffett);
    assert(P.world.els.chartBuffett.style.display === 'none');
    assert(tiles(P.world.els.mcKpi.innerHTML)[0].delta === '加载失败');
    assert(P.world.charts['ch-pe_all'] && P.world.charts.chartFloat);
    P = await loaded({responses: {'api/macro/buffett': () => ({series: [], latest: null})}});
    assert(P.world.els.bfState.innerHTML === '暂无总市值数据(mv_total回补中)' && !P.world.charts.chartBuffett);
    const T = tiles(P.world.els.mcKpi.innerHTML);
    assert(J([T[0].value, T[0].delta, T[0].date]) === J(['--<span class="mkpi-u">%</span>', '暂无数据', '']), JSON.stringify(T[0]));
    assert(P.world.els['ch-pe_all'].style.display === '' && Object.keys(P.world.charts).length === 23, '其余的图照常');
    P = await loaded({responses: {'api/macro/float': {fail: '解禁表没建'}}});
    assert(P.world.els.flState.innerHTML === '加载失败: 解禁表没建' && !P.world.charts.chartFloat && Object.keys(P.world.charts).length === 23);
  });

  test('三个接口并行: 解禁的接口迟迟不回, 总览和巴菲特指标照常出图; 总览没回来时另两个也照常', async () => {
    let P = await loaded({responses: {'api/macro/float': {pending: true}}});
    assert(Object.keys(P.world.charts).length === 23 && !P.world.charts.chartFloat && P.world.charts['ch-pe_all']);
    assert(P.world.el('flState').innerHTML === '', '解禁的接口没回来: 标题还是模板里那句「加载中…」, 没被改写');
    P = await loaded({responses: {'api/macro/overview': {pending: true}}});
    assert(P.world.charts.chartBuffett && P.world.charts.chartFloat && !P.world.charts['ch-pe_all']);
    assert(P.world.els['sub-pe_all'].textContent === '加载中…' && P.world.els.mcState.textContent === '宏观序列加载中…',
      [P.world.els['sub-pe_all'].textContent, P.world.els.mcState.textContent]);
    const T = tiles(P.world.els.mcKpi.innerHTML);
    assert(T[0].value.includes('78.8') && T[1].value === '--' && T[1].delta === '加载中…', JSON.stringify(T.slice(0, 2)));
  });

  test('切时间范围时总览取数失败: 明确提示失败, 高亮的按钮和所有的图(含巴菲特图)留在上一次的范围; 再切成功后恢复(独立评审 Z2)', async () => {
    let fail = false;
    const P = await loaded({responses: {'api/macro/overview': () => (fail ? {fail: '数据库被锁住了'} : S.overview())}});
    const W = P.world, btn = y => W.yearBtns.find(b => b.dataset.years === String(y));
    const active = () => J(W.yearBtns.filter(b => b._cls.has('active')).map(b => b.dataset.years));
    const bfStart = () => ymd(opt(P, 'chartBuffett').dataZoom[0].startValue);
    const pe = W.charts['ch-pe_all'], bf = W.charts.chartBuffett;
    assert(active() === J(['5']) && bfStart() === '2021-11-27');
    fail = true;
    btn(3).onclick(); await W.flush();
    const state = W.els.mcState.textContent;
    assert(state.includes('失败') && state.includes('数据库被锁住了') && state.includes('5年'), state);     // 说清楚: 失败了、还显示着上一次(5 年)的数据
    assert(!state.includes('加载中'), state);
    assert(active() === J(['5']), '高亮不该跟着走到没取到数据的范围上');
    assert(bfStart() === '2021-11-27', '巴菲特图的窗口不该切到没有对应数据的时间范围');
    assert(W.charts['ch-pe_all'] === pe && W.charts.chartBuffett === bf, '数据没变: 图不该销毁重建(用户拖过的缩放会丢、还会闪一下)');
    assert(W.els['sub-pe_all'].innerHTML.includes('<b>15.66</b>') && W.els.mcKpi.innerHTML.includes('15.66'));   // 上一次的数据还在
    assert(Object.keys(W.charts).length === 24 && W.consoleErrors.length === 0, W.consoleErrors);
    assert(W.els['ch-pe_all'].style.opacity === '', '失败之后不该一直停在「取数中」的半透明状态');
    fail = false;
    btn(3).onclick(); await W.flush();
    assert(active() === J(['3']) && bfStart() === '2023-11-27' && !W.els.mcState.textContent.includes('失败'), W.els.mcState.textContent);
  });

  test('时间范围连点两次: 先发后到的响应作废, 数据与高亮的按钮始终一致(独立评审 D2)', async () => {
    const resolvers = {};
    const P = S.open({responses: {'api/macro/overview': url => new Promise(res => { resolvers[/years=(\d+)/.exec(url)[1]] = res; })}});
    const W = P.world, btn = y => W.yearBtns.find(b => b.dataset.years === String(y));
    const active = () => J(W.yearBtns.filter(b => b._cls.has('active')).map(b => b.dataset.years));
    const shown = () => /<b>([\d.]+)<\/b>/.exec(W.els['sub-pe_all'].innerHTML)[1];          // 全A PE 那张图此刻显示的最新值
    await W.flush();
    resolvers['5'](S.overview()); await W.flush();                                             // 首次加载
    const three = S.overview(), all = S.overview();
    three.series.pe_all.latest.value = 333;
    all.series.pe_all.latest.value = 111;
    btn(0).onclick(); btn(3).onclick(); await W.flush();                                      // 「全部」(2.4MB)还没回来就点了「3 年」
    assert(shown() === '15.66' && active() === J(['5']), '两次都还没回来: 保持原样');
    resolvers['3'](three); await W.flush();
    assert(shown() === '333.00' && active() === J(['3']), '「3 年」先回来: 生效');
    resolvers['0'](all); await W.flush();                                                     // 「全部」后到: 作废
    assert(shown() === '333.00' && active() === J(['3']), '先发后到的响应不该覆盖后发的');
    assert(ymd(opt(P, 'chartBuffett').dataZoom[0].startValue) === '2023-11-27');
    btn(3).onclick(); await W.flush();                                                         // 已经在这个范围上: 不发请求
    assert(J(Object.keys(resolvers).sort()) === J(['0', '3', '5']), Object.keys(resolvers));
  });

  test('接口给的文字和数字插进页面前都转义 / 转成数字: 标签只会当文字显示, 不会被当成 HTML(独立评审 Z3)', async () => {
    const TAG = '<img src=x onerror=alert(1)>', TXT = '&lt;img src=x onerror=alert(1)&gt;', TAG2 = 'Shibor <b>3M</b>';
    const noTag = (where, html) => assert(!html.includes(TAG) && !html.includes(TAG2), '标签没转义: ' + where + ' | ' + html.slice(0, 200));
    const poison = () => { const d = S.overview(), X = d.series;
      X.pe_all.unit = TAG; X.pe_all.latest.date = TAG; X.pe_all.latest.prev = TAG; X.pe_all.latest.pct_all = TAG;
      X.cn10y.short = TAG; X.pe300.points[0][0] = TAG; X.shibor_3m.short = TAG2; return d; };
    const B = S.buffett();                                             // 分母回落到手填年度值的写法
    Object.assign(B.latest, {gdp_quarter: null, gdp_year: TAG, date: TAG});
    B.series[B.series.length - 1].date = TAG;
    const F = S.floatData();
    Object.assign(F.cur, {month: TAG, done_yi: TAG, plan_yi: TAG});
    F.future[1].plan_yi = TAG; F.hist[0].amount_yi = TAG;
    let P = await loaded({responses: {'api/macro/overview': poison, 'api/macro/buffett': () => B, 'api/macro/float': () => F}});
    const W = P.world, html = id => W.els[id].innerHTML;
    assert(html('sub-pe_all').includes('最新 ' + TXT + ' · <b>15.66</b>' + TXT + ' <span class="mk-delta">--</span> · 全史分位 --%'), html('sub-pe_all'));
    assert(html('sub-cn_gov').includes(TXT + ' <b>'), html('sub-cn_gov').slice(0, 200));           // 几条线的图: 短名写在数值前面
    assert(html('sub-rates').includes('Shibor &lt;b&gt;3M&lt;/b&gt; <b>1.40</b>'));
    assert(html('bfState').startsWith('最新 <b>' + TXT + '</b> · <b>78.8%</b> · 对比--年 GDP(手填值)'), html('bfState'));
    assert(html('flState') === '当月 ' + TXT + ': 已落地 <b>--</b>亿 + 预计 <b>--</b>亿 · 未来3月预计 2571.3/--/1252.6亿', html('flState'));
    assert(html('mcKpi').includes(TXT) && tiles(html('mcKpi'))[1].value.includes(TXT) && tiles(html('mcKpi'))[1].date === TXT, html('mcKpi').slice(0, 400));
    const tip = id => opt(P, id).tooltip.formatter([{marker: '', axisValue: TAG, seriesName: TAG2, value: [ts('2026-11-27'), 1.4]}]);
    assert(tip('ch-rates') === '<div style="color:#898781;font-size:11px;margin-bottom:2px">2026-11-27</div>'
      + '<div style="display:flex;justify-content:space-between;gap:14px;min-width:150px"><span>Shibor &lt;b&gt;3M&lt;/b&gt;</span><b>1.40%</b></div>', tip('ch-rates'));
    const ft = opt(P, 'chartFloat').tooltip.formatter([{marker: '', axisValue: TAG, seriesName: '已发生', value: TAG},
                                                       {marker: '', axisValue: TAG, seriesName: '预计', value: 2571.3}]);
    assert(ft === TXT + '<br/>已发生: <b>--</b>亿<br/>预计: <b>2571.3</b>亿', ft);
    for (const id of ['buffett', 'pe300', 'rates']) W.tblBtns.find(b => b.dataset.tbl === id).onclick();
    assert(html('tbl-buffett').includes('<tr><td class="hint">' + TXT + '</td><td>78.8%</td>'), html('tbl-buffett'));
    assert(html('tbl-pe300').includes('<td class="hint">' + TXT + '</td>'), html('tbl-pe300'));
    assert(html('tbl-rates').includes('<th>Shibor &lt;b&gt;3M&lt;/b&gt;</th>'));
    for (const id of Object.keys(W.els)) noTag(id, html(id));                                       // 整个页面: 一处原始标签都没有
    for (const [key, id] of [['api/macro/overview', 'sub-pe_all'], ['api/macro/buffett', 'bfState'], ['api/macro/float', 'flState']]) {
      P = await loaded({responses: {[key]: {fail: TAG}}});                                          // 服务端原样回的失败信息
      assert(html2(P, id).includes('加载失败: ' + TXT), id + ' | ' + html2(P, id));
      for (const el of ['mcKpi', 'sub-pe_all', 'bfState', 'flState']) noTag(el, html2(P, el));
    }
    function html2(P, id) { return P.world.els[id].innerHTML; }
  });

  test('巴菲特指标的「(滞后)」按本地日历算阈值: 北京时间 0 ~ 8 点 UTC 还是前一天, 不能因此差一天(独立评审 D3)', async () => {
    const run = async (last, clock) => {
      const B = S.buffett();
      B.series = B.series.filter(x => x.date <= last);
      B.latest = Object.assign({}, B.latest, {date: last, ratio: lastOf(B.series).ratio});
      const P = await loaded({responses: {'api/macro/buffett': () => B}});
      if (clock != null) { P.world.setClock(clock); P.world.setTheme('dark'); await P.world.flush(); }   // 挪完时钟重画一遍
      return P.world.els.bfState.innerHTML.includes('(滞后)');
    };
    // 「现在」是 11-29: 最新日期在 5 天前算滞后, 4 天前不算
    assert(await run('2026-11-24') && !await run('2026-11-25'));
    // 把时钟挪到北京时间 11-29 凌晨 3 点(UTC 还是 11-28): 按本地日期阈值是 11-25, 最新 11-24 算滞后;
    // 按 UTC 日期算阈值就成了 11-24, 最新 11-24 不算 — 差一天(沙箱的时区固定在上海, 见 macro_page_sandbox.js 开头)
    const dawn = new Date(2026, 10, 29, 3, 0).getTime();
    assert(new Date(dawn).toISOString().slice(0, 10) === '2026-11-28', '时钟没挪对: ' + new Date(dawn).toISOString());
    assert(await run('2026-11-24', dawn) && !await run('2026-11-25', dawn), '凌晨 3 点的判断要和白天一样');
  });

  test('月度解禁: 已发生 / 预计两段堆叠, 当月标 ▶, 首尾月份的文字向图内对齐(不被边缘裁掉)', async () => {
    const P = await loaded(), o = opt(P, 'chartFloat');
    assert(o.xAxis.type === 'category');
    assert(J(Array.from(o.xAxis.data)) === J(['2026-07', '2026-08', '2026-09', '2026-10', '2026-11', '2026-12', '2027-01', '2027-02']));
    assert(J(Array.from(o.series[0].data)) === J([3920.5, 3945.2, 3905.0, 3960.1, 1652.4, null, null, null]));
    assert(J(Array.from(o.series[1].data)) === J([null, null, null, null, 166.7, 2571.3, 1836.9, 1252.6]));
    assert(o.series[0].name === '已发生(前收价)' && o.series[1].name === '预计(最新价)' && o.series[0].stack === o.series[1].stack);
    assert(o.series[0].itemStyle.color === S.PAL.light[0] && o.series[1].itemStyle.color === S.PAL.light[3]);
    assert(o.series[0].itemStyle.borderColor === S.CSS.light['--surface']);
    assert(o.xAxis.axisLabel.alignMaxLabel === 'right' && o.xAxis.axisLabel.alignMinLabel === 'left');
    assert(o.xAxis.axisLabel.formatter('2026-11', 4) === '▶26-11' && o.xAxis.axisLabel.formatter('2026-12', 5) === '26-12');
    assert(P.world.els.flState.innerHTML === '当月 2026-11: 已落地 <b>1652.4</b>亿 + 预计 <b>166.7</b>亿 · 未来3月预计 2571.3/1836.9/1252.6亿',
      P.world.els.flState.innerHTML);
    assert(J(Array.from(o.legend.data)) === J(['已发生(前收价)', '预计(最新价)']) && o.legend.show !== false);
  });

  (await Promise.all(pending)).forEach(line => console.log(line));
  console.log((bad ? 'SOME FAILED' : 'ALL TESTS PASS') + ` passed ${n - bad} failed ${bad}`);
  process.exit(bad || n === 0 ? 1 : 0);
})();
