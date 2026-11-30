// 数据管理页「宏观新闻抓取」那张卡的行为测试: 把模板里那段脚本(标记行 // D1-28 N1: 宏观新闻抓取卡 到 </script> 之前)
// 放进 vm 沙箱实跑。页面里的 api / $ / esc / poll 在这里是替身: 接口按次给结果, 等待立即到期。
//
// 起因(2026-11-30 用户反馈): 点了「增量拉取」, 卡片上的日期还停在 11-27。原先的写法是点击后固定第 20 秒刷新一次卡片,
// 而任务要 20 ~ 30 秒(三路快讯最后才写库), 刷新时数据还没进库, 之后也不再刷新。所以这里重点验:
// 任务没结束之前卡片不动、结束后才刷新并给出结论。
// 由 tests/test_news_incremental.py 调用; 断言失败退出码 1。
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const TEMPLATE = path.join(__dirname, '..', 'server', 'templates', 'admin', 'data.html');
const html = fs.readFileSync(TEMPLATE, 'utf8');
const MARK = '// D1-28 N1: 宏观新闻抓取卡';
const i0 = html.indexOf(MARK);
assert(i0 >= 0 && html.indexOf(MARK, i0 + 1) < 0, '新闻卡那段脚本的起始标记应恰好出现一次');
const js = html.slice(i0, html.indexOf('</script>', i0));
if (/\{\{/.test(js)) throw new Error('这段脚本里有 Jinja 占位符');

// ── 夹具: 11-29 23:39 那次点击前后的接口返回(数字照库里的实际情况写, 断言里好认)。sources 是列表, 顺序就是卡片上的顺序 ──
const SRC = [
  {code: 'major_news', rows: 66348, days: 111, first: '2018-06-01', last: '2026-11-28', name: '官方宏观'},
  {code: 'em_flash', rows: 7907, days: 28, first: '2026-10-31', last: '2026-11-29', name: '东财快讯'},
  {code: 'sina_flash', rows: 989, days: 24, first: '2026-11-03', last: '2026-11-29', name: '新浪快讯'},
  {code: 'ths_flash', rows: 592, days: 24, first: '2026-11-03', last: '2026-11-28', name: '同花顺快讯'},
];
const total = s => s.reduce((a, v) => a + v.rows, 0);
const clone = o => JSON.parse(JSON.stringify(o));
const shown = s => s.map(v => `${v.name}: <b>${v.rows}</b>条/${v.days}日(${v.first}~${v.last})`).join(' · ');
const PREV_RUN = {id: 569, status: 'done', rc: 0, at: '2026-11-29 02:15', duration: 27.9, detail: [
  '官方宏观: 近 3 日 +0 行 · 渐进回补 10 日 +0 行 · 至 2026-11-28',
  '东财快讯: +14 行 · 至 2026-11-29 02:10:20', '新浪快讯: +19 行 · 至 2026-11-29 02:13:55',
  '同花顺快讯: +2 行 · 至 2026-11-28 22:37:40', '增量拉取完成: 共新增 35 行']};
const RUN_DONE = {id: 572, status: 'done', rc: 0, at: '2026-11-29 23:39', duration: 21.2, detail: [
  '官方宏观: 近 3 日 +1 行 · 渐进回补 3 日 +0 行 · 至 2026-11-29',
  '东财快讯: +168 行 · 至 2026-11-29 23:26:38', '新浪快讯: +17 行 · 至 2026-11-29 23:39:14',
  '同花顺快讯: +12 行 · 至 2026-11-29 22:27:50', '增量拉取完成: 共新增 198 行']};
const RUN_FAIL = {id: 573, status: 'fail', rc: 1, at: '2026-11-30 02:26', duration: 28.3, detail: [
  '官方宏观: 近 3 日 +4 行 · 至 2026-11-30', '✗ 同花顺快讯: 没取到 — RuntimeError: 连接超时',
  '增量拉取完成, 但有来源没取到: 同花顺快讯(见上)']};
const BEFORE = () => ({total: total(SRC), last_fetch: '2026-11-29 02:15:28', sources: clone(SRC), last_run: clone(PREV_RUN)});
const RUNNING = () => Object.assign(BEFORE(), {last_run: {id: 572, status: 'running', rc: null, at: '2026-11-29 23:39', duration: null, detail: []}});
const AFTER = () => {
  const s = clone(SRC);
  Object.assign(s[1], {rows: 8075, days: 28}); Object.assign(s[0], {rows: 66349, days: 112, last: '2026-11-29'});
  Object.assign(s[2], {rows: 1006}); Object.assign(s[3], {rows: 604, days: 25, last: '2026-11-29'});
  return {total: total(s), last_fetch: '2026-11-29 23:39:24', sources: s, last_run: clone(RUN_DONE)};
};
const OK = {ok: true, msg: '已加入队列 — 进度与结果见任务中心'};

const sleep = ms => new Promise(r => setTimeout(r, ms));
async function until(cond, what, ms) {              // 等条件成立(最多 ms 毫秒), 不成立就带着说明失败
  const t0 = Date.now();
  while (!cond()) {
    if (Date.now() - t0 > (ms || 5000)) throw new Error('等待超时: ' + what);
    await sleep(2);
  }
}

/** 打开页面: stats 依次是每次 /news/stats 返回的结果(对象, 或返回对象的函数, 或 Error; 最后一个一直重复);
 *  post 是 POST /news/fetch 的返回(对象或 Error)。→ {els, calls, nStats, click, waitIdle} */
function open(o) {
  o = Object.assign({stats: [], post: OK}, o);
  const els = {}, calls = [];
  let n = 0, pending = 0;
  const $ = id => els[id] || (els[id] = {id, textContent: '', _html: '', disabled: false, onclick: null,
                                        get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); }});
  const api = async (url, opts) => {
    calls.push({url, method: (opts && opts.method) || 'GET', body: opts && opts.body});
    if (url === '/admin/api/macro/news/stats') {
      pending++;
      try {
        const s = o.stats[Math.min(n++, o.stats.length - 1)];
        if (s instanceof Error) throw s;
        return clone(typeof s === 'function' ? s() : s);
      } finally { pending--; }
    }
    if (url === '/admin/api/macro/news/fetch') {
      if (o.post instanceof Error) throw o.post;
      return clone(o.post);
    }
    throw new Error('测试没准备的接口: ' + url);
  };
  const ctx = vm.createContext({
    $, api,
    esc: s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c])),
    setTimeout: (fn, ms) => setTimeout(fn, 0),        // 页面里的 2 秒等待在测试里立即到期
    console, confirm: () => false,
    poll: () => calls.push({url: 'poll'}),
  });
  vm.runInContext(js, ctx);
  const nStats = () => calls.filter(c => c.url.endsWith('/news/stats')).length;
  const idle = () => until(() => pending === 0, '接口调用都结束');
  const settle = async () => { for (let i = 0; i < 20; i++) await sleep(2); await idle(); };
  return {els, calls, nStats, settle, click: () => els.btnNewsInc.onclick()};
}

let n = 0, bad = 0;
const out = [];
function test(name, fn) { out.push((async () => {
  try { await fn(); n++; return 'ok   ' + name; }
  catch (e) { n++; bad++; return 'FAIL ' + name + '\n     ' + String(e && e.stack || e).split('\n').slice(0, 6).join('\n     '); }
})()); }

(async () => {
  test('页面加载: 各来源显示中文名、行数、起止日期, 总数对得上; 下面是最近抓取时间和上次增量的结果', async () => {
    const P = open({stats: [BEFORE()]});
    await P.settle();
    assert(P.els.newsStat.textContent === `共 ${total(SRC)} 条`, P.els.newsStat.textContent);
    const d = P.els.newsDetail.innerHTML;
    assert(d === shown(SRC), d);
    assert(d.startsWith('官方宏观: <b>66348</b>条/111日(2018-06-01~2026-11-28) · 东财快讯: <b>7907</b>条/28日(2026-10-31~2026-11-29) · '),
      d);
    assert(!d.includes('em_flash') && !d.includes('ths_flash'), '不该显示来源代码');
    assert(P.els.newsLast.textContent === '最近抓取: 11-29 02:15\n上次增量 11-29 02:15 · 成功(28 秒)\n' + PREV_RUN.detail.join('\n'),
      JSON.stringify(P.els.newsLast.textContent));
    assert(P.nStats() === 1 && P.els.btnNewsInc.disabled === false, '加载时只读一次, 不轮询');
  });

  test('还没拉取过: 显示「还没抓取过」, 来源是 --', async () => {
    const P = open({stats: [{sources: [], total: 0, last_fetch: null, last_run: null}]});
    await P.settle();
    assert(P.els.newsStat.textContent === '暂无数据' && P.els.newsDetail.innerHTML === '--');
    assert(P.els.newsLast.textContent === '还没抓取过');
    const Q = open({stats: [{sources: [{code: 'x_flash', rows: 3, days: 2, first: null, last: null}], total: 3,   // 没有中文名 / 日期
                              last_fetch: null, last_run: null}]});
    await Q.settle();
    assert(Q.els.newsDetail.innerHTML === 'x_flash: <b>3</b>条/2日(--~--)', Q.els.newsDetail.innerHTML);
  });

  test('点「增量拉取」: 发出入队请求; 任务没结束之前卡片上的数字一个都不变', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), () => (flag.done ? AFTER() : RUNNING())]});
    await P.settle();
    const before = P.els.newsDetail.innerHTML;
    await P.click();
    await until(() => P.nStats() >= 5, '查询过几次状态');       // 已经查了 4 次, 任务都还在跑
    assert(P.els.newsDetail.innerHTML === before, '任务没结束就刷新了卡片');
    assert(P.els.newsStat.textContent === `共 ${total(SRC)} 条` && P.els.btnNewsInc.disabled === true);
    assert(P.els.newsMsg.textContent.includes('已入队') && P.els.newsMsg.textContent.includes('结束后'), P.els.newsMsg.textContent);
    const post = P.calls.find(c => c.url.endsWith('/news/fetch'));
    assert(post.method === 'POST' && JSON.parse(post.body).mode === 'incremental', '入队请求的参数');
    assert(P.calls.some(c => c.url === 'poll'), '任务中心要立刻刷新一次');
    assert(P.nStats() < 20, '等的时候不该空转');
  });

  test('任务结束: 这时才刷新卡片, 数字换成接口给的, 按钮旁写「✓ 拉取完成」', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), () => (flag.done ? AFTER() : RUNNING())]});
    await P.settle();
    const before = P.els.newsDetail.innerHTML;
    await P.click();
    await until(() => P.nStats() >= 4, '查询过几次状态');
    const seen = P.nStats();
    flag.done = true;
    await until(() => P.els.newsMsg.textContent.includes('拉取完成'), '任务结束后的结论', 8000);
    assert(P.nStats() > seen && P.els.newsDetail.innerHTML !== before);
    const s = AFTER().sources;
    assert(P.els.newsDetail.innerHTML === shown(s), P.els.newsDetail.innerHTML);
    assert(P.els.newsStat.textContent === `共 ${total(s)} 条`);
    assert(P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新' && P.els.btnNewsInc.disabled === false);
    assert(P.els.newsLast.textContent.startsWith('最近抓取: 11-29 23:39\n上次增量 11-29 23:39 · 成功(21 秒)\n'), P.els.newsLast.textContent);
    const n1 = P.nStats();
    await sleep(30);
    assert(P.nStats() === n1, '结束后不再查询');
  });

  test('任务失败: 按钮旁写「✗」, 上次增量的那一块照常显示失败的原因', async () => {
    const P = open({stats: [BEFORE(), RUNNING(), RUNNING(), Object.assign(AFTER(), {last_run: RUN_FAIL})]});
    await P.settle();
    await P.click();
    await until(() => P.els.newsMsg.textContent.startsWith('✗'), '失败的结论', 8000);
    assert(P.els.newsMsg.textContent === '✗ 这次拉取没有全部成功, 原因见下面' && P.els.btnNewsInc.disabled === false);
    assert(P.els.newsLast.textContent.endsWith('\n' + RUN_FAIL.detail.join('\n')), P.els.newsLast.textContent);
  });

  test('同一个任务正在跑时再点(服务端拒收入队): 留下服务端的话, 并等它跑完再刷新', async () => {
    const flag = {done: false};
    const P = open({post: new Error('同任务正在运行中, 已忽略重复入队'),
                    stats: [BEFORE(), () => (flag.done ? AFTER() : RUNNING())]});
    await P.settle();
    const before = P.els.newsDetail.innerHTML;
    await P.click();
    await until(() => P.nStats() >= 4, '查询过几次状态');
    assert(P.els.newsDetail.innerHTML === before && P.els.btnNewsInc.disabled === true, '还在跑: 不刷新、按钮不放开');
    flag.done = true;
    await until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '跑完后的结论', 8000);
    assert(P.els.newsDetail.innerHTML !== before && P.els.btnNewsInc.disabled === false);
  });

  test('入队被拒、也没有正在跑的: 查几轮就停, 把原因留在按钮旁, 不一直等', async () => {
    const P = open({post: new Error('任务队列已满(20), 请稍后再试'), stats: [BEFORE()]});
    await P.settle();
    await P.click();
    await until(() => P.els.btnNewsInc.disabled === false, '等待结束', 8000);
    assert(P.els.newsMsg.textContent === '任务队列已满(20), 请稍后再试', P.els.newsMsg.textContent);
    assert(P.nStats() === 4, `等三轮(确认没有正在跑的任务)就停: 连页面加载那一次共 4 次查询, 实际 ${P.nStats()} 次`);
  });

  test('等了很久也没结束(上限 15 分钟): 提示还在排队或运行, 按钮放开', async () => {
    const P = open({stats: [BEFORE(), RUNNING()]});
    await P.settle();
    await P.click();
    await until(() => P.els.btnNewsInc.disabled === false, '等待结束', 30000);
    assert(P.els.newsMsg.textContent === '⏳ 还在排队或运行; 结束后点页面上的「刷新」', P.els.newsMsg.textContent);
    assert(P.nStats() === 451, `每 2 秒一次、最多 450 次, 实际 ${P.nStats() - 1} 次`);
  });

  test('等的时候接口出错几次: 不中断, 接着等', async () => {
    const P = open({stats: [BEFORE(), new Error('HTTP 502'), new Error('HTTP 502'), new Error('HTTP 502'), AFTER()]});
    await P.settle();
    await P.click();
    await until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '任务结束后的结论', 8000);
    assert(P.els.newsStat.textContent === `共 ${total(AFTER().sources)} 条`);
  });

  test('跑完的还是点击之前那个旧任务(比如服务重启把任务弄丢了): 不当成这次的结果', async () => {
    const P = open({stats: [BEFORE(), BEFORE()]});
    await P.settle();
    await P.click();
    await until(() => P.els.btnNewsInc.disabled === false, '等待结束', 30000);
    assert(P.els.newsMsg.textContent.startsWith('⏳ 还在排队或运行'), P.els.newsMsg.textContent);
  });

  test('来源名、任务日志里的标签只当文字显示, 不会被当成 HTML', async () => {
    const s = clone(SRC);
    s[1].name = '<img src=x onerror=alert(1)>';
    const run = Object.assign({}, RUN_DONE, {detail: ['<b>伪粗体</b> & <script>alert(1)</script>']});
    const P = open({stats: [Object.assign(BEFORE(), {sources: s, last_run: run})]});
    await P.settle();
    assert(P.els.newsDetail.innerHTML.includes('&lt;img src=x onerror=alert(1)&gt;: <b>7907</b>条'));
    assert(!P.els.newsDetail.innerHTML.includes('<img'), P.els.newsDetail.innerHTML);
    assert(P.els.newsLast.textContent.endsWith('\n<b>伪粗体</b> & <script>alert(1)</script>'));
    assert(/\$\('newsLast'\)\.textContent = last;/.test(js), '上次的任务日志要用 textContent 写');
  });

  test('页面是在任务运行中打开的: 记下的「已结束的任务」不能是这一个(否则之后永远等不到结果); 这时点按钮被拒, 也要等它跑完再刷新', async () => {
    const flag = {done: false};
    const P = open({post: new Error('同任务正在运行中, 已忽略重复入队'),
                    stats: [RUNNING(), () => (flag.done ? AFTER() : RUNNING())]});
    await P.settle();
    assert(P.els.newsLast.textContent.includes('上次增量 11-29 23:39 · 运行中'), P.els.newsLast.textContent);
    const before = P.els.newsDetail.innerHTML;
    await P.click();
    await until(() => P.nStats() >= 4, '查询过几次状态');
    assert(P.els.newsDetail.innerHTML === before && P.els.btnNewsInc.disabled === true);
    flag.done = true;
    await until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '跑完后的结论', 8000);
    assert(P.els.newsDetail.innerHTML === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('模板: 不再有「点击后第 20 秒刷新一次」; 任务中心看到任务结束时也刷新这张卡', async () => {
    assert(!/setTimeout\(loadNewsStat,\s*20000\)/.test(html), '固定 20 秒的刷新要去掉');
    assert(/if \(tcWasRunning\) \{\s+loadDatasets\(\);[^\n]*\n\s+loadNewsStat\(\);/.test(html), 'poll() 里任务结束时要刷新新闻卡');
    assert(/id="newsLast"/.test(html), '卡片里要有显示「最近抓取 / 上次增量」的元素');
    for (const id of ['newsStat', 'newsDetail', 'btnNewsInc', 'btnNewsBackfill', 'newsMsg']) assert(html.includes(`id="${id}"`), id);
  });

  (await Promise.all(out)).forEach(line => console.log(line));
  console.log((bad ? 'SOME FAILED' : 'ALL TESTS PASS') + ` passed ${n - bad} failed ${bad}`);
  process.exit(bad || n === 0 ? 1 : 0);
})();
