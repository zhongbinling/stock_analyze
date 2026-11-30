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
const BEFORE = () => ({total: total(SRC), last_pull: '2026-11-29 02:15:45', last_fetch: '2026-11-29 02:15:28',
                      sources: clone(SRC), last_run: clone(PREV_RUN)});
const RUNNING = () => Object.assign(BEFORE(), {last_run: {id: 572, status: 'running', rc: null, at: '2026-11-29 23:39', duration: null, detail: []}});
const AFTER = () => {
  const s = clone(SRC);
  Object.assign(s[1], {rows: 8075, days: 28}); Object.assign(s[0], {rows: 66349, days: 112, last: '2026-11-29'});
  Object.assign(s[2], {rows: 1006}); Object.assign(s[3], {rows: 604, days: 25, last: '2026-11-29'});
  return {total: total(s), last_pull: '2026-11-29 23:39:52', last_fetch: '2026-11-29 23:39:24', sources: s, last_run: clone(RUN_DONE)};
};
const OK = {ok: true, msg: '已加入队列 — 进度与结果见任务中心'};

const sleep = ms => new Promise(r => setTimeout(r, ms));          // 测试自己的真实等待(页面脚本看到的是手动定时器, 见 open)
async function until(cond, what, ms, tick) {                      // 等条件成立(最多 ms 毫秒), 不成立就带着说明失败;
  const t0 = Date.now();                                           // tick: 每一轮检查之前要做的事(拨动沙箱里的定时器)
  while (!cond()) {
    if (Date.now() - t0 > (ms || 5000)) throw new Error('等待超时: ' + what);
    if (tick) tick();
    await sleep(2);
  }
}

/** 打开页面: stats 依次是每次 /news/stats 返回的结果(对象, 或返回对象的函数, 或 Error; 最后一个一直重复);
 *  post 是 POST /news/fetch 的返回(对象或 Error); poll 是每次 /admin/api/jobpoll 的返回(同上, 最后一个一直重复)。
 * 沙箱里的定时器是手动的: 页面脚本 setTimeout(fn, ms) 只是把 fn 排进队列(并记下它要求的毫秒数), P.fire() 才执行 —
 * 所以等待的节奏(每次要求等几毫秒)和「最多等多少次」都是可以数的, 不会因为定时器立即到期而空转。
 * withPoll: 把页面里真实的 poll()(任务中心的轮询)也装进沙箱: 它依赖的常量和函数在这里是替身, loadDatasets 被调到会记进 hooks。
 * → {els, calls, nStats, settle, fire, delays, hooks, until, click, G}
 *  click(): 按钮禁用的时候点不动(和真实页面一样), 这时返回 'disabled'; G(表达式): 在沙箱里求值 */
function open(o) {
  o = Object.assign({stats: [], post: OK, poll: [], withPoll: false}, o);
  const els = {}, calls = [], hooks = [], delays = [], timers = new Map();
  let n = 0, np = 0, pending = 0, tid = 0;
  const $ = id => els[id] || (els[id] = {id, textContent: '', _html: '', disabled: false, onclick: null,
                                        style: {}, scrollTop: 0, scrollHeight: 0,
                                        get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); }});
  const api = async (url, opts) => {
    calls.push({url, method: (opts && opts.method) || 'GET', body: opts && opts.body});
    if (url === '/admin/api/jobpoll') {
      const j = o.poll[Math.min(np++, o.poll.length - 1)];
      return clone(typeof j === 'function' ? j() : j);
    }
    if (url === '/admin/api/macro/news/stats') {
      pending++;
      try {
        const s = o.stats[Math.min(n++, o.stats.length - 1)];
        const v = typeof s === 'function' ? s() : s;      // 替身可以每次现算
        if (v instanceof Error) throw v;                  // 这次查询出错(直接给 Error, 或者函数返回 Error)
        return clone(v);                                   // 先判 Error 再拷贝: JSON 拷贝会把 Error 变成空对象
      } finally { pending--; }
    }
    if (url === '/admin/api/macro/news/fetch') {
      if (o.post instanceof Error) throw o.post;
      return clone(o.post);
    }
    throw new Error('测试没准备的接口: ' + url);
  };
  const ctx = vm.createContext({
    $, api, __hooks: hooks,
    esc: s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c])),
    setTimeout: (fn, ms) => { timers.set(++tid, {fn, ms}); return tid; },
    clearTimeout: id => { timers.delete(id); },
    console, confirm: () => false,
    document: {querySelectorAll: () => []},
    poll: () => calls.push({url: 'poll'}),            // withPoll 时会被页面里真实的 poll() 覆盖
  });
  if (o.withPoll) {
    const i0 = html.indexOf('async function poll(quick) {'), i1 = html.indexOf('async function toggleJobLog(');
    assert(i0 > 0 && i1 > i0, '模板里找不到 poll()');
    vm.runInContext(`
      let pollTimer = null, tcWasRunning = false, bfRunning = false, pendingRecheck = false;
      const KIND_CN = {news_inc: '宏观新闻·增量'}, JOB_TARGET_CN = {};
      function tcFlash() {}
      function loadDatasets() { __hooks.push('loadDatasets'); }
      function toggleJobLog() {}
    `, ctx);
    vm.runInContext(html.slice(i0, i1), ctx);
  }
  vm.runInContext(js, ctx);
  const fire = () => {                                 // 执行排队的定时器(一轮), 记下它们各自要求等多少毫秒
    const due = [...timers.values()];
    timers.clear();
    delays.push(...due.map(t => t.ms));
    due.forEach(t => t.fn());
  };
  const nStats = () => calls.filter(c => c.url.endsWith('/news/stats')).length;
  const idle = () => until(() => pending === 0, '接口调用都结束');
  const settle = async () => { for (let i = 0; i < 20; i++) await sleep(2); await idle(); };
  return {els, calls, nStats, settle, fire, hooks, delays: () => delays.slice(),
          until: (cond, what, ms) => until(cond, what, ms, fire),
          click: () => (els.btnNewsInc.disabled ? 'disabled' : els.btnNewsInc.onclick()),
          G: e => vm.runInContext(e, ctx)};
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
    assert(P.els.newsLast.textContent === '最近拉取: 11-29 02:15 · 最近入库: 11-29 02:15\n上次增量 11-29 02:15 · 成功(28 秒)\n'
                                         + PREV_RUN.detail.join('\n'), JSON.stringify(P.els.newsLast.textContent));
    assert(P.nStats() === 1 && P.els.btnNewsInc.disabled === false, '加载时只读一次, 不轮询');
  });

  test('「最近拉取」和「最近入库」是两件事: 拉取成功但一行都没新增时, 前者走、后者不动(原来只显示后者, 看起来像没拉)', async () => {
    const Q = open({stats: [{total: 5, last_pull: '2026-12-01 10:30:00', last_fetch: '2026-11-29 23:39:24', sources: [],
                            last_run: {id: 580, status: 'done', rc: 0, at: '2026-12-01 10:30', duration: 9.1,
                                       detail: ['东财快讯: +0 行 · 至 2026-12-01 01:52:21', '增量拉取完成: 共新增 0 行']}}]});
    await Q.settle();
    assert(Q.els.newsLast.textContent === '最近拉取: 12-01 10:30 · 最近入库: 11-29 23:39\n上次增量 12-01 10:30 · 成功(9 秒)\n'
           + '东财快讯: +0 行 · 至 2026-12-01 01:52:21\n增量拉取完成: 共新增 0 行', JSON.stringify(Q.els.newsLast.textContent));
    // 老库(还没记过拉取时间) / 从来没有新行入库过: 有哪个显示哪个
    const R = open({stats: [{sources: [], total: 0, last_pull: '2026-12-01 10:30:00', last_fetch: null, last_run: null}]});
    await R.settle();
    assert(R.els.newsLast.textContent === '最近拉取: 12-01 10:30', JSON.stringify(R.els.newsLast.textContent));
    const T = open({stats: [{sources: [], total: 0, last_pull: null, last_fetch: '2026-11-29 23:39:24', last_run: null}]});
    await T.settle();
    assert(T.els.newsLast.textContent === '最近入库: 11-29 23:39', JSON.stringify(T.els.newsLast.textContent));
  });

  test('还没拉取过: 显示「还没抓取过」, 来源是 --', async () => {
    const P = open({stats: [{sources: [], total: 0, last_pull: null, last_fetch: null, last_run: null}]});
    await P.settle();
    assert(P.els.newsStat.textContent === '暂无数据' && P.els.newsDetail.innerHTML === '--');
    assert(P.els.newsLast.textContent === '还没抓取过');
    const Q = open({stats: [{sources: [{code: 'x_flash', rows: 3, days: 2, first: null, last: null}], total: 3,   // 没有中文名 / 日期
                              last_pull: null, last_fetch: null, last_run: null}]});
    await Q.settle();
    assert(Q.els.newsDetail.innerHTML === 'x_flash: <b>3</b>条/2日(--~--)', Q.els.newsDetail.innerHTML);
  });

  test('点「增量拉取」: 发出入队请求; 任务没结束之前卡片上的数字一个都不变', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), () => (flag.done ? AFTER() : RUNNING())]});
    await P.settle();
    const before = P.els.newsDetail.innerHTML;
    await P.click();
    await P.until(() => P.nStats() >= 5, '查询过几次状态');       // 已经查了 4 次, 任务都还在跑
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
    await P.until(() => P.nStats() >= 4, '查询过几次状态');
    const seen = P.nStats();
    flag.done = true;
    await P.until(() => P.els.newsMsg.textContent.includes('拉取完成'), '任务结束后的结论', 8000);
    assert(P.nStats() > seen && P.els.newsDetail.innerHTML !== before);
    const s = AFTER().sources;
    assert(P.els.newsDetail.innerHTML === shown(s), P.els.newsDetail.innerHTML);
    assert(P.els.newsStat.textContent === `共 ${total(s)} 条`);
    assert(P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新' && P.els.btnNewsInc.disabled === false);
    assert(P.els.newsLast.textContent.startsWith('最近拉取: 11-29 23:39 · 最近入库: 11-29 23:39\n上次增量 11-29 23:39 · 成功(21 秒)\n'),
      P.els.newsLast.textContent);
    const n1 = P.nStats();
    await sleep(30);
    assert(P.nStats() === n1, '结束后不再查询');
  });

  test('任务失败: 按钮旁写「✗」, 上次增量的那一块照常显示失败的原因', async () => {
    const P = open({stats: [BEFORE(), RUNNING(), RUNNING(), Object.assign(AFTER(), {last_run: RUN_FAIL})]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.newsMsg.textContent.startsWith('✗'), '失败的结论', 8000);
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
    assert(P.els.newsMsg.textContent === '同任务正在运行中, 已忽略重复入队', '先留下服务端的话: ' + P.els.newsMsg.textContent);
    await P.until(() => P.nStats() >= 3, '查询过几次状态');
    assert(P.els.newsMsg.textContent === '⏳ 同一个任务正在运行; 结束后这里的数字会自动刷新', P.els.newsMsg.textContent);
    assert(P.els.newsDetail.innerHTML === before && P.els.btnNewsInc.disabled === true, '还在跑: 不刷新、按钮不放开');
    flag.done = true;
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '跑完后的结论', 8000);
    assert(P.els.newsDetail.innerHTML !== before && P.els.btnNewsInc.disabled === false);
  });

  test('任务中心的轮询(页面里真实的 poll 函数): 看到任务从「运行中」变成空闲时刷新这张卡 — 走一遍真实路径, 不只是查模板里有没有那一行', async () => {
    let running = true;
    const poll = () => ({scheduler: '运行中', queued: 0, recent: [],
                         running: running ? {kind: 'news_inc', target: '宏观新闻·增量', at: '12-01 10:30:05', log: '[t] 开始', progress: null}
                                          : null});
    const P = open({withPoll: true, poll: [poll], stats: [BEFORE(), AFTER()]});
    await P.settle();
    assert(P.nStats() === 1, '页面加载完: 只读一次');
    await P.G('poll(true)'); await P.settle();          // 第一轮: 任务在跑
    assert(P.els.tcState.innerHTML.includes('运行中') && P.els.tcTask.textContent.includes('宏观新闻·增量'));
    await P.fire(); await P.settle();                    // 2.5 秒后的下一轮: 还在跑
    assert(P.nStats() === 1 && P.hooks.length === 0, '任务还在跑: 不刷新');
    running = false;
    await P.fire(); await P.settle();                    // 再一轮: 空闲了
    assert(P.nStats() === 2 && P.hooks.join() === 'loadDatasets', '任务结束: 资产表和新闻卡都刷新');
    assert(P.els.newsStat.textContent === `共 ${total(AFTER().sources)} 条` && P.els.tcState.textContent === '空闲');
    await P.fire(); await P.settle();                    // 一直是空闲: 不再刷新(再轮询两轮)
    await P.fire(); await P.settle();
    assert(P.nStats() === 2 && P.hooks.length === 1);
    // 轮询节奏: 第 2、3 轮(任务在跑 / 刚结束那一轮)之后隔 2.5 秒, 空闲之后隔 15 秒
    assert(P.delays().join() === '2500,2500,15000,15000', P.delays().join());
  });

  test('入队被拒、也没有正在跑的同类任务: 读一次状态确认, 把原因留在按钮旁, 不一直等', async () => {
    const P = open({post: new Error('任务队列已满(20), 请稍后再试'), stats: [BEFORE()]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.btnNewsInc.disabled === false, '等待结束', 8000);
    await P.settle();
    assert(P.els.newsMsg.textContent === '任务队列已满(20), 请稍后再试', P.els.newsMsg.textContent);
    assert(P.nStats() === 2, `页面加载一次 + 入队之后读一次: 共 2 次查询, 实际 ${P.nStats()} 次`);
  });

  test('入队被拒、入队之后状态又读不到(三次都出错): 留下原因, 不一直等', async () => {
    const P = open({post: new Error('任务队列已满(20), 请稍后再试'),
                    stats: [BEFORE(), new Error('HTTP 502'), new Error('HTTP 502'), new Error('HTTP 502')]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.btnNewsInc.disabled === false, '等待结束', 8000);
    await P.settle();
    assert(P.els.newsMsg.textContent === '任务队列已满(20), 请稍后再试', P.els.newsMsg.textContent);
    assert(P.nStats() === 4, `读到为止(最多三次): 实际 ${P.nStats()} 次`);
  });

  test('等了很久也没结束(上限 15 分钟): 提示还在排队或运行, 按钮放开', async () => {
    const P = open({stats: [BEFORE(), RUNNING()]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.btnNewsInc.disabled === false, '等待结束', 30000);
    assert(P.els.newsMsg.textContent === '⏳ 还在排队或运行; 结束后点页面上的「刷新」', P.els.newsMsg.textContent);
    assert(P.nStats() === 452, `页面加载 1 次 + 入队之后读基线 1 次 + 每 2 秒一次最多 450 次, 实际 ${P.nStats()} 次`);
    assert(P.delays().length === 450 && P.delays().every(ms => ms === 2000), '每次都要求等 2 秒, 一共 450 次(= 15 分钟)');
  });

  test('入队之后基线读不到: 隔 1 秒再读, 最多读三次; 之后的节奏不变', async () => {
    const P = open({stats: [BEFORE(), new Error('HTTP 502'), new Error('HTTP 502'), new Error('HTTP 502'), RUNNING()]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.btnNewsInc.disabled === false, '等待结束', 30000);
    assert(P.nStats() === 454, `加载 1 + 读基线 3(都失败) + 查询 450 = 454, 实际 ${P.nStats()} 次`);
    assert(P.delays().slice(0, 2).join() === '1000,1000' && P.delays().length === 452, P.delays().slice(0, 4).join());
  });

  test('入队被拒: 原因立刻显示在按钮旁(不先说「已入队」)', async () => {
    const P = open({post: new Error('任务队列已满(20), 请稍后再试'), stats: [BEFORE()]});
    await P.settle();
    assert(await P.click() !== 'disabled');
    assert(P.els.newsMsg.textContent === '任务队列已满(20), 请稍后再试', '入队一失败就显示原因: ' + P.els.newsMsg.textContent);
    await P.settle();
    assert(P.els.newsMsg.textContent === '任务队列已满(20), 请稍后再试' && P.els.btnNewsInc.disabled === false);
  });

  test('等的时候接口出错几次: 不中断, 接着等', async () => {
    let k = 0;
    const P = open({stats: [BEFORE(), () => { k++; return k === 1 ? RUNNING() : k <= 3 ? new Error('HTTP 502') : AFTER(); }]});
    await P.settle();
    await P.click();                                   // 第 1 次查询(入队之后读基线): 运行中; 第 2、3 次: 出错; 第 4 次: 成功
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '任务结束后的结论', 8000);
    assert(P.els.newsStat.textContent === `共 ${total(AFTER().sources)} 条`);
  });

  test('跑完的还是点击之前那个旧任务(比如服务重启把任务弄丢了): 不当成这次的结果', async () => {
    const P = open({stats: [BEFORE(), BEFORE()]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.btnNewsInc.disabled === false, '等待结束', 30000);
    assert(P.els.newsMsg.textContent.startsWith('⏳ 还在排队或运行'), P.els.newsMsg.textContent);
  });

  const pad2 = x => String(x).padStart(2, '0');
  const nowMinute = () => { const t = new Date(); return `${t.getFullYear()}-${pad2(t.getMonth() + 1)}-${pad2(t.getDate())} ${pad2(t.getHours())}:${pad2(t.getMinutes())}`; };

  test('页面是在任务运行中打开的, 那个任务结束后别的任务还在跑(卡片没被刷新过): 这时点「增量拉取」, 不能把刚才那个已结束的任务当成这次的结果', async () => {
    const flag = {phase: 'running'};                   // running: 572 在跑 → queued: 572 结束了, 这次的 573 排在别的任务后面 → done
    const run = () => (flag.phase === 'running' ? RUNNING().last_run
                     : Object.assign(clone(RUN_DONE), {id: flag.phase === 'done' ? 573 : 572}));
    const P = open({stats: [() => Object.assign(flag.phase === 'done' ? AFTER() : BEFORE(), {last_run: run()})]});
    await P.settle();
    flag.phase = 'queued';
    const before = P.els.newsDetail.innerHTML;
    await P.click();
    await P.until(() => P.nStats() >= 4 || !P.els.newsMsg.textContent.startsWith('⏳'), '查询过几次状态, 或者提前结束了');
    assert(P.els.newsMsg.textContent.startsWith('⏳'), '上一个任务(572)已经结束, 但不是这次的结果: ' + P.els.newsMsg.textContent);
    assert(P.els.newsDetail.innerHTML === before && P.els.btnNewsInc.disabled === true);
    flag.phase = 'done';
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '这次的结果', 8000);
    assert(P.els.newsDetail.innerHTML === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('页面加载时接口出错(卡片上没有任务编号): 之后点「增量拉取」, 也不能把以前的任务当成这次的结果', async () => {
    const flag = {done: false};
    const P = open({stats: [new Error('HTTP 502'), () => Object.assign(flag.done ? AFTER() : BEFORE(), {
      last_run: Object.assign(clone(RUN_DONE), {id: flag.done ? 573 : 572})})]});   // done 之后是新的那一个(573)
    await P.settle();
    assert(P.els.newsStat.textContent === 'HTTP 502' && P.els.btnNewsInc.disabled === false);
    await P.click();
    await P.until(() => P.nStats() >= 3 || !P.els.newsMsg.textContent.startsWith('⏳'), '查询过几次状态, 或者提前结束了');
    assert(P.els.newsMsg.textContent.startsWith('⏳'), '页面加载失败过, 也不能把以前的任务当成这次的结果: ' + P.els.newsMsg.textContent);
    flag.done = true;
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '这次的结果', 8000);
    assert(P.els.newsDetail.innerHTML === shown(AFTER().sources));
  });

  test('入队之后状态读不到(三次都出错): 用页面上见过的任务编号当基线, 以前的任务仍不算数', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), new Error('HTTP 502'), new Error('HTTP 502'), new Error('HTTP 502'),
                            () => (flag.done ? AFTER() : BEFORE())]});     // 新任务还没起跑: 读到的仍是上一个(569)
    await P.settle();
    await P.click();
    await P.until(() => P.nStats() >= 6, '查询过几次状态');
    assert(P.els.newsMsg.textContent.startsWith('⏳'), P.els.newsMsg.textContent);
    flag.done = true;
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '这次的结果', 8000);
    assert(P.els.newsDetail.innerHTML === shown(AFTER().sources));
  });

  test('基线一个都没有(页面加载失败、入队之后状态也读不到): 只认点击之后才开始的任务', async () => {
    const oldRun = Object.assign(clone(PREV_RUN), {id: 900});                     // 编号很大, 但是点击之前的老任务
    const newRun = Object.assign(clone(RUN_DONE), {id: 901, at: nowMinute()});
    const flag = {phase: 'old'};                    // old: 以前的某个任务(已结束) → done: 这次的任务
    const P = open({stats: [new Error('HTTP 502'), new Error('HTTP 502'), new Error('HTTP 502'), new Error('HTTP 502'),
                            () => Object.assign(flag.phase === 'done' ? AFTER() : BEFORE(),
                                                {last_run: flag.phase === 'done' ? newRun : oldRun})]});
    await P.settle();
    await P.click();
    await P.until(() => P.nStats() >= 6 || !P.els.newsMsg.textContent.startsWith('⏳'), '查询过几次状态, 或者提前结束了');
    assert(P.els.newsMsg.textContent.startsWith('⏳'), '没有基线的时候不能认老任务: ' + P.els.newsMsg.textContent);
    flag.phase = 'done';
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '这次的结果', 8000);
    assert(P.els.newsDetail.innerHTML === shown(AFTER().sources));
  });

  test('连点两下: 按钮在入队之前就禁用, 只入队一次、只有一轮等待', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), () => (flag.done ? AFTER() : RUNNING())]});
    await P.settle();
    const first = P.click();                           // 不等第一下入队完就点第二下
    const second = P.click();
    await first;
    assert(second === 'disabled', '第一次还没入队完, 第二下点不动');
    assert(P.calls.filter(c => c.url.endsWith('/news/fetch')).length === 1, '只该入队一次');
    await P.until(() => P.nStats() >= 4, '查询过几次状态');
    flag.done = true;
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '任务结束后的结论', 8000);
    assert(P.els.btnNewsInc.disabled === false);
    assert(await P.click() !== 'disabled', '结束后按钮恢复');
    await P.until(() => P.els.btnNewsInc.disabled === false, '第二轮等待结束', 30000);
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
    await P.until(() => P.nStats() >= 4, '查询过几次状态');
    assert(P.els.newsDetail.innerHTML === before && P.els.btnNewsInc.disabled === true);
    flag.done = true;
    await P.until(() => P.els.newsMsg.textContent === '✓ 拉取完成, 数字已刷新', '跑完后的结论', 8000);
    assert(P.els.newsDetail.innerHTML === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('模板: 不再有「点击后第 20 秒刷新一次」; 任务中心看到任务结束时、以及点页面上的「刷新」时, 都刷新这张卡', async () => {
    assert(!/setTimeout\(loadNewsStat,\s*20000\)/.test(html), '固定 20 秒的刷新要去掉');
    assert(/if \(tcWasRunning\) \{\s+loadDatasets\(\);[^\n]*\n\s+loadNewsStat\(\);/.test(html), 'poll() 里任务结束时要刷新新闻卡');
    assert(/\$\('btnRefresh'\)\.onclick = \(\) => \{[^}]*\bloadNewsStat\(\);[^}]*\};/.test(html),
      '页面上的「刷新」按钮也要刷新新闻卡: 等不到结果时提示的就是点它');
    assert(/id="newsLast"/.test(html), '卡片里要有显示「最近抓取 / 上次增量」的元素');
    for (const id of ['newsStat', 'newsDetail', 'btnNewsInc', 'btnNewsBackfill', 'newsMsg']) assert(html.includes(`id="${id}"`), id);
  });

  (await Promise.all(out)).forEach(line => console.log(line));
  console.log((bad ? 'SOME FAILED' : 'ALL TESTS PASS') + ` passed ${n - bad} failed ${bad}`);
  process.exit(bad || n === 0 ? 1 : 0);
})();
