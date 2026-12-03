// 数据管理页「宏观新闻抓取」那张卡的行为测试: 把模板里那段脚本(标记行 // D1-28 N1: 宏观新闻抓取卡 到 </script> 之前)
// 放进 vm 沙箱实跑。页面里的 api / $ / esc / poll / Date 在这里是替身: 接口按次给结果, 等待立即到期。
//
// 起因(2026-11-30 用户反馈): 点了「增量拉取」, 卡片上的日期还停在 11-27。原先的写法是点击后固定第 20 秒刷新一次卡片,
// 而任务要 20 ~ 30 秒(三路快讯最后才写库), 刷新时数据还没进库, 之后也不再刷新。所以这里重点验:
// 任务没结束之前卡片不动、结束后才刷新并给出结论 — 并且认得出「哪一个任务才是这一次点击的」:
//   · 入队接口回一个凭据 seq(服务进程的标识-入队序号, 页面原样带回); 之后每次查状态都带着它(?seq=),
//     接口回「这一个任务现在的状态」ticket:
//     queued 排队中 / running 在跑 / done、fail 跑完了 / null 这个序号既不在排队也没跑过(多半是服务重启过)。
//     任务很快就结束(断网时每一路都秒失败)也认得出; 状态里最新的那个任务是以前跑完的不会被认错;
//     服务重启把排队的任务弄丢了, 下一次查询就如实说; 排在别的任务后面时按钮旁也如实说;
//   · 页面不和任何钟打交道: 沙箱里的 Date 一碰就报错(见 open), 所以这里每一条用例都在验这一点;
//   · 接口没回序号(页面是新模板、服务进程还是旧代码): 认不出这一次的任务, 不等, 如实说;
//   · 入队被拒(同一个任务正在跑或排在队列里, 另一个标签页点的): 服务端把那一个任务的凭据放在 409 的响应里, 页面拿着它
//     走同一条路 — 等它跑完再刷新, 不拿任务表里的记录去推断哪一个是它; 别的拒绝原因(队列满了)留在按钮旁, 不一直等。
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
  '同花顺快讯: +12 行 · 至 2026-11-28 22:27:50', '增量拉取完成: 共新增 198 行']};
const RUN_FAIL = {id: 573, status: 'fail', rc: 1, at: '2026-11-30 02:26', duration: 28.3, detail: [
  '官方宏观: 近 3 日 +4 行 · 至 2026-11-30', '✗ 同花顺快讯: 没取到 — RuntimeError: 连接超时',
  '增量拉取完成, 但有来源没取到: 同花顺快讯(见上)']};
const BEFORE = () => ({total: total(SRC), last_pull: '2026-11-29 02:15:45', last_fetch: '2026-11-29 02:15:28',
                      sources: clone(SRC), last_run: clone(PREV_RUN)});
const RUNNING = () => Object.assign(BEFORE(), {last_run: {id: 572, status: 'running', rc: null, at: RUN_DONE.at,
                                                          duration: null, detail: []}});
const AFTER = () => {
  const s = clone(SRC);
  Object.assign(s[1], {rows: 8075, days: 28}); Object.assign(s[0], {rows: 66349, days: 112, last: '2026-11-29'});
  Object.assign(s[2], {rows: 1006}); Object.assign(s[3], {rows: 604, days: 25, last: '2026-11-29'});
  return {total: total(s), last_pull: '2026-11-29 23:39:52', last_fetch: '2026-11-29 23:39:24', sources: s, last_run: clone(RUN_DONE)};
};
const FAILED_RUN = () => Object.assign(AFTER(), {last_run: clone(RUN_FAIL)});
const OK = {ok: true, msg: '已加入队列 — 进度与结果见任务中心', seq: '3f9a1b0c-573'};   // 入队接口的返回: seq = 凭据(服务进程的标识-入队序号)
const OTHER = '3f9a1b0c-571';                            // 另一个标签页那一次入队拿到的凭据: 入队被拒时服务端在 409 的响应里带回来
/** 入队被拒: HTTP 409。因为同一个任务已经在排队 / 在跑而被拒时, 响应体里有那一个任务的凭据(没给 seq = 别的拒绝, 或者服务进程还是旧代码) */
const reject = (m, seq) => Object.assign(new Error(m), {body: seq === undefined ? {ok: false, msg: m} : {ok: false, msg: m, seq}});
const E = new Error('HTTP 502');                       // 一次出错的查询
/** 带上「这一次入队的任务现在的状态」(接口在 ?seq= 时多回的那一项) */
const withTicket = (o, state) => Object.assign(o, {ticket: state});

const sleep = ms => new Promise(r => setTimeout(r, ms));          // 测试自己的真实等待(页面脚本看到的是手动定时器, 见 open)
async function until(cond, what, ms, tick) {                      // 等条件成立(最多 ms 毫秒), 不成立就带着说明失败;
  const t0 = Date.now();                                           // tick: 每一轮检查之前要做的事(拨动沙箱里的定时器)
  while (!cond()) {
    if (Date.now() - t0 > (ms || 5000)) throw new Error('等待超时: ' + what);
    if (tick) tick();
    await sleep(2);
  }
}
// 沙箱里的时钟: 页面认任务只靠服务端给的入队序号, 不和任何钟打交道。原先拿浏览器的钟去比 — 和服务器的钟差几十秒、
// 正好跨过整分钟就会漏认这次的任务。所以这里让 Date 一碰就报错: 页面脚本只要再用到它, 用例立刻失败
function NoClock() { throw new Error('页面脚本不该看浏览器的钟(认任务只靠入队序号)'); }
NoClock.now = NoClock;

/** 打开页面: stats 依次是每次 /news/stats 返回的结果(对象, 或返回对象的函数, 或 Error; 最后一个一直重复);
 *  函数替身拿到这次查询带的入队序号(没带时是 null)。post 是 POST /news/fetch 的返回(对象或 Error);
 *  poll 是每次 /admin/api/jobpoll 的返回(对象、函数或 Error; 最后一个一直重复)。
 * 沙箱里的定时器是手动的: 页面脚本 setTimeout(fn, ms) 只是把 fn 排进队列(并记下它要求的毫秒数), P.fire() 才执行 —
 * 所以等待的节奏(每次要求等几毫秒)和「最多等多少次」都是可以数的, 不会因为定时器立即到期而空转。
 * withPoll: 把页面里真实的 poll()(任务中心的轮询)也装进沙箱: 它依赖的常量和函数在这里是替身, loadDatasets 被调到会记进 hooks。
 * → {els, calls, nStats, settle, fire, delays, hooks, until, click, G}
 *  click(): 按钮禁用的时候点不动(和真实页面一样), 这时返回 'disabled'; G(表达式): 在沙箱里求值 */
function open(o) {
  o = Object.assign({stats: [], post: OK, poll: [], withPoll: false}, o);
  const els = {}, calls = [], hooks = [], delays = [], timers = new Map();
  const STATS = '/admin/api/macro/news/stats';
  let n = 0, np = 0, pending = 0, tid = 0;
  const $ = id => els[id] || (els[id] = {id, textContent: '', _html: '', disabled: false, onclick: null,
                                        style: {}, scrollTop: 0, scrollHeight: 0,
                                        get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); }});
  const api = async (url, opts) => {
    url = String(url);
    const [base, query] = url.split('?');
    calls.push({url, base, seq: query ? decodeURIComponent(query.replace(/^seq=/, '')) : null,
                method: (opts && opts.method) || 'GET', body: opts && opts.body});
    if (url === '/admin/api/jobpoll') {
      const j = o.poll[Math.min(np++, o.poll.length - 1)];
      return clone(typeof j === 'function' ? j() : j);
    }
    if (base === STATS) {
      pending++;
      try {
        const s = o.stats[Math.min(n++, o.stats.length - 1)];
        const v = typeof s === 'function' ? s(calls[calls.length - 1].seq) : s;   // 替身可以每次现算, 能看到这次带的序号
        if (v instanceof Error) throw v;                  // 这次查询出错(直接给 Error, 或者函数返回 Error)
        return clone(v);                                   // 先判 Error 再拷贝: JSON 拷贝会把 Error 变成空对象
      } finally { pending--; }
    }
    if (url === '/admin/api/macro/news/fetch') {
      if (o.post instanceof Error) throw o.post;
      return clone(typeof o.post === 'function' ? o.post() : o.post);
    }
    throw new Error('测试没准备的接口: ' + url);
  };
  const ctx = vm.createContext({
    $, api, __hooks: hooks, Date: NoClock,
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
  const nStats = () => P.calls.filter(isStats).length;
  const idle = () => until(() => pending === 0, '接口调用都结束');
  const settle = async () => { for (let i = 0; i < 20; i++) await sleep(2); await idle(); };
  const P = {els, calls, nStats, settle, fire, hooks, delays: () => delays.slice(),
             until: (cond, what, ms) => until(cond, what, ms, fire),
             click: () => (els.btnNewsInc.disabled ? 'disabled' : els.btnNewsInc.onclick()),
             G: e => vm.runInContext(e, ctx)};
  return P;
}

const STATS = '/admin/api/macro/news/stats';
const isStats = c => c.base === STATS;
const isPost = c => c.url === '/admin/api/macro/news/fetch';
/** 入队请求在调用记录里的位置, 以及它前 / 后各有几次状态查询 */
function aroundPost(P) {
  const i = P.calls.findIndex(isPost);
  assert(i > 0, '没有发出入队请求');
  return {i, pre: P.calls.slice(0, i).filter(isStats).length, after: P.calls.slice(i + 1).filter(isStats)};
}
const card = P => P.els.newsDetail.innerHTML;
const msg = P => P.els.newsMsg.textContent;
const QUEUED = '⏳ 已入队, 一般 20 ~ 30 秒(要补缺口时几分钟); 结束后这里的数字会自动刷新';
const BEHIND = '⏳ 已入队, 排在其他任务后面; 轮到它时一般 20 ~ 30 秒(要补缺口时几分钟)';
const PULLING = '⏳ 正在拉取, 一般 20 ~ 30 秒(要补缺口时几分钟); 结束后这里的数字会自动刷新';
const WAITING = '⏳ 同一个任务正在运行; 结束后这里的数字会自动刷新';
const QUEUED_WAIT = '⏳ 同一个任务排在队列里; 轮到它跑完后这里的数字会自动刷新';
const GAVE_UP = '⏳ 还在排队或运行; 结束后点页面上的「刷新」';
const DONE = '✓ 拉取完成, 数字已刷新', FAILED = '✗ 这次拉取没有全部成功, 原因见下面';
const LOST = '✗ 这次入队的任务没有跑(多半是服务重启过) — 请再点一次「增量拉取」';
const LOST_OTHER = '✗ 那个任务没有跑(多半是服务重启过) — 请再点一次「增量拉取」';
const UNRECORDED = '⚠ 这次拉取跑完了, 但结果没能记进任务表(多半是当时库被占着); 上面的数字是库里的现状';
const NO_SEQ = '⏳ 已入队, 但认不出这一次的任务(接口没回序号); 结束后点页面上的「刷新」';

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
    const d = card(P);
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
    assert(P.els.newsStat.textContent === '暂无数据' && card(P) === '--');
    assert(P.els.newsLast.textContent === '还没抓取过');
    const Q = open({stats: [{sources: [{code: 'x_flash', rows: 3, days: 2, first: null, last: null}], total: 3,   // 没有中文名 / 日期
                              last_pull: null, last_fetch: null, last_run: null}]});
    await Q.settle();
    assert(card(Q) === 'x_flash: <b>3</b>条/2日(--~--)', card(Q));
  });

  test('点「增量拉取」: 立刻发出入队请求(不用先等任何查询); 之后每次查状态都带着入队凭据; 任务没结束之前卡片上的数字一个都不变', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), seq => withTicket(flag.done ? AFTER() : RUNNING(), flag.done ? 'done' : 'running')]});
    await P.settle();
    const before = card(P);
    await P.click();
    await P.until(() => P.nStats() >= 4, '查询过几次状态');       // 入队之后每 2 秒查了 3 次, 任务都还在跑
    assert(card(P) === before, '任务没结束就刷新了卡片');
    assert(P.els.newsStat.textContent === `共 ${total(SRC)} 条` && P.els.btnNewsInc.disabled === true);
    assert(msg(P) === PULLING, msg(P));
    const a = aroundPost(P);
    assert(P.calls[a.i].method === 'POST' && JSON.parse(P.calls[a.i].body).mode === 'incremental', '入队请求的参数');
    assert(a.pre === 1, `入队之前只有页面加载那 1 次查询(点击即入队), 实际 ${a.pre} 次`);
    assert(a.after.length === 3, `入队之后每 2 秒查一次, 这时查了 3 次, 实际 ${a.after.length} 次`);
    assert(a.after.every(c => c.url === `${STATS}?seq=${OK.seq}`), '查状态时原样带着入队凭据');
    assert(P.calls.slice(a.i + 1, a.i + 4).some(c => c.url === 'poll'), '任务中心要立刻刷新一次');
    assert(P.nStats() < 20, '等的时候不该空转');
  });

  test('排在别的任务后面 / 轮到它了: 按钮旁如实说(更新链要跑几十分钟的时候, 不该一直写着「一般 20 ~ 30 秒」)', async () => {
    const st = {t: 'queued'};
    const P = open({stats: [BEFORE(), () => withTicket(st.t === 'done' ? AFTER() : BEFORE(), st.t)]});
    await P.settle();
    const before = card(P);
    await P.click();
    assert(msg(P) === QUEUED, msg(P));
    await P.until(() => P.nStats() >= 3, '查询过几次状态');
    assert(msg(P) === BEHIND && card(P) === before && P.els.btnNewsInc.disabled === true, msg(P));
    st.t = 'running';
    await P.until(() => P.nStats() >= 4, '查询过几次状态');
    assert(msg(P) === PULLING && card(P) === before, msg(P));
    st.t = 'done';
    await P.until(() => msg(P) === DONE, '任务结束后的结论', 8000);
    assert(card(P) === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('任务结束: 这时才刷新卡片, 数字换成接口给的, 按钮旁写「✓ 拉取完成」', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), () => withTicket(flag.done ? AFTER() : RUNNING(), flag.done ? 'done' : 'running')]});
    await P.settle();
    const before = card(P);
    await P.click();
    await P.until(() => P.nStats() >= 3, '查询过几次状态');       // 入队之后查了 2 次
    const seen = P.nStats();
    flag.done = true;
    await P.until(() => msg(P).includes('拉取完成'), '任务结束后的结论', 8000);
    assert(P.nStats() === seen + 1, `结束后第一次查询就收尾: 之前 ${seen} 次, 现在 ${P.nStats()} 次`);
    assert(card(P) !== before);
    const s = AFTER().sources;
    assert(card(P) === shown(s), card(P));
    assert(P.els.newsStat.textContent === `共 ${total(s)} 条`);
    assert(msg(P) === DONE && P.els.btnNewsInc.disabled === false);
    assert(P.els.newsLast.textContent.startsWith('最近拉取: 11-29 23:39 · 最近入库: 11-29 23:39\n上次增量 11-29 23:39 · 成功(21 秒)\n'),
      P.els.newsLast.textContent);
    const n1 = P.nStats();
    await sleep(30);
    assert(P.nStats() === n1, '结束后不再查询');
  });

  test('任务失败(入队后 1 秒内就失败了也算): 第一次查询就显示「✗」, 上次增量的那一块照常显示失败的原因', async () => {
    const P = open({stats: [BEFORE(), withTicket(FAILED_RUN(), 'fail')]});
    await P.settle();
    await P.click();
    await P.until(() => msg(P).startsWith('✗') || P.els.btnNewsInc.disabled === false, '失败的结论', 8000);
    assert(msg(P) === FAILED && P.els.btnNewsInc.disabled === false, msg(P));
    assert(P.els.newsLast.textContent.endsWith('\n' + RUN_FAIL.detail.join('\n')), P.els.newsLast.textContent);
    assert(P.nStats() === 2, `加载 1 次 + 入队后第 1 次查询 = 2 次, 实际 ${P.nStats()} 次`);
  });

  // ── 入队被拒: 因为同一个任务已经在排队 / 在跑(另一个标签页点的)。服务端把这个任务的凭据放在 409 的响应里, 页面拿着它等那一个任务 ──
  test('同一个任务正在跑时再点(服务端拒收入队): 409 的响应里带着拒我的那一个任务的凭据, 拿着它等那一个任务跑完再刷新', async () => {
    const flag = {done: false};
    const P = open({post: reject('同任务正在运行中, 已忽略重复入队', OTHER),
                    stats: [BEFORE(), () => withTicket(flag.done ? AFTER() : RUNNING(), flag.done ? 'done' : 'running')]});
    await P.settle();
    const before = card(P);
    await P.click();
    await P.settle();
    assert(msg(P) === WAITING && P.nStats() === 2, `入队被拒后第一次查询不等 2 秒(页面加载 1 + 这次 1 = 2 次, 实际 ${P.nStats()} 次): ${msg(P)}`);
    assert(P.calls.filter(isStats)[1].url === `${STATS}?seq=${OTHER}`, '被拒后第一次查状态带着的是拒我的那一个任务的凭据: ' + P.calls.filter(isStats)[1].url);
    assert(P.delays().length === 0 && P.els.btnNewsInc.disabled === true, '第一次查完: 一个在等的定时器, 按钮没放开');
    await P.until(() => P.nStats() >= 4, '查询过几次状态');
    assert(msg(P) === WAITING && card(P) === before && P.els.btnNewsInc.disabled === true, '还在跑: 不刷新、按钮不放开');
    assert(P.calls.slice(1).filter(isStats).every(c => c.url === `${STATS}?seq=${OTHER}`), '每次查状态都带着它, 原样不动');
    assert(P.delays().join() === '2000,2000', `之后每 2 秒一次(到这里定时查询了 2 次, 第 3 次还在等): ${P.delays().join()}`);
    flag.done = true;
    await P.until(() => msg(P) === DONE, '跑完后的结论', 8000);
    assert(card(P) === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('被拒是因为同一个任务排在队列里(任务表里最新的一条还是以前正常跑完的): 不拿那条旧记录交差, 等排队的那一个; 提示按实况从「排在队列里」换成「正在运行」', async () => {
    const st = {t: 'queued'};
    const P = open({post: reject('同任务正在排队中, 已忽略重复入队', OTHER),
                    stats: [BEFORE(), () => withTicket(st.t === 'done' ? AFTER() : BEFORE(), st.t)]});   // 排队 / 在跑的时候, 状态里最新的一条仍是上一次正常跑完的 569
    await P.settle();
    const before = card(P);
    await P.click();
    await P.settle();
    assert(msg(P) === QUEUED_WAIT && card(P) === before && P.els.btnNewsInc.disabled === true, msg(P));
    await P.until(() => P.nStats() >= 4, '查询过几次状态');
    assert(msg(P) === QUEUED_WAIT && P.els.btnNewsInc.disabled === true, '排队的那一个还没轮到: 不能拿上一次的结果交差: ' + msg(P));
    assert(card(P) === before, '数字还是旧的, 不能显示成「已刷新」');
    st.t = 'running';
    await P.until(() => msg(P) === WAITING, '轮到它跑了', 8000);
    assert(card(P) === before && P.els.btnNewsInc.disabled === true, '轮到它跑了: 提示跟着换成「正在运行」, 数字还不动: ' + msg(P));
    st.t = 'done';
    await P.until(() => msg(P) === DONE, '排队的那一个跑完', 8000);
    assert(card(P) === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('被拒(同一个任务排在队列里), 而任务表里最新的一条是以前「跑完了却没收进任务表」的记录: 不拿它交差, 等排队的那一个', async () => {
    const stale = {id: 570, status: 'running', rc: null, at: PREV_RUN.at, duration: null, detail: [], unrecorded: true};
    const stuck = {id: 572, status: 'running', rc: null, at: RUN_DONE.at, duration: null, detail: [], unrecorded: true};   // 排队的那一个自己的那一行
    const st = {t: 'queued'};
    const base = () => Object.assign(BEFORE(), {last_run: stale});
    const P = open({post: reject('同任务正在排队中, 已忽略重复入队', OTHER),
                    stats: [base(), () => withTicket(st.t === 'unrecorded' ? Object.assign(AFTER(), {last_run: stuck}) : base(), st.t)]});
    await P.settle();
    assert(P.els.newsLast.textContent.endsWith('上次增量 11-29 02:15 · 已结束(结果没记进任务表)'), JSON.stringify(P.els.newsLast.textContent));   // 页面加载时: 那条旧记录如实写成「已结束」
    const last0 = P.els.newsLast.textContent;
    await P.click();
    await P.settle();
    assert(msg(P) === QUEUED_WAIT && P.els.btnNewsInc.disabled === true, msg(P));
    await P.until(() => P.nStats() >= 4, '查询过几次状态');
    assert(msg(P) === QUEUED_WAIT && P.els.newsLast.textContent === last0, '排队的那一个还没轮到: 不能拿以前那条没收尾的记录交差: ' + msg(P));
    st.t = 'unrecorded';                              // 轮到它了, 跑完了却也没收进任务表
    await P.until(() => msg(P) === UNRECORDED || P.els.btnNewsInc.disabled === false, '它的结论', 8000);
    assert(msg(P) === UNRECORDED && P.els.btnNewsInc.disabled === false, msg(P));
    assert(card(P) === shown(AFTER().sources), '卡片要是库里的现状');
    assert(P.els.newsLast.textContent.endsWith('上次增量 11-29 23:39 · 已结束(结果没记进任务表)'),
      JSON.stringify(P.els.newsLast.textContent));
  });

  test('任务表里一行都没有的时候被拒(第一个增量任务排在队列里): 也等它跑完', async () => {
    const st = {t: 'queued'};
    const none = {total: 0, last_pull: null, last_fetch: null, sources: [], last_run: null};
    const P = open({post: reject('同任务正在排队中, 已忽略重复入队', OTHER), stats: [none, () => withTicket(st.t === 'done' ? AFTER() : none, st.t)]});
    await P.settle();
    await P.click();
    await P.settle();
    assert(msg(P) === QUEUED_WAIT && P.els.btnNewsInc.disabled === true, msg(P));
    st.t = 'running';
    await P.until(() => msg(P) === WAITING, '轮到它跑了', 8000);
    st.t = 'done';
    await P.until(() => msg(P) === DONE, '排队的那一个跑完', 8000);
    assert(card(P) === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('被拒时等的那个任务以失败告终: 显示「✗」, 原因照常写在下面', async () => {
    const P = open({post: reject('同任务正在运行中, 已忽略重复入队', OTHER), stats: [BEFORE(), withTicket(FAILED_RUN(), 'fail')]});
    await P.settle();
    await P.click();
    await P.until(() => msg(P).startsWith('✗') || P.els.btnNewsInc.disabled === false, '它的结论', 8000);
    await P.settle();
    assert(msg(P) === FAILED && P.els.btnNewsInc.disabled === false, msg(P));
    assert(card(P) === shown(AFTER().sources) && P.els.newsLast.textContent.endsWith('\n' + RUN_FAIL.detail.join('\n')),
      P.els.newsLast.textContent);
    assert(P.nStats() === 2 && P.delays().length === 0, `加载 1 + 被拒后第 1 次查询(不等 2 秒)= 2 次, 实际 ${P.nStats()} 次; 定时器 ${P.delays().length} 个`);
  });

  test('入队被拒(同一个任务正在跑), 等到最后它「跑完了但没收进任务表」: 也如实说, 卡片写「已结束」', async () => {
    const stuck = {id: 572, status: 'running', rc: null, at: RUN_DONE.at, duration: null, detail: [], unrecorded: true};
    const flag = {done: false};
    const P = open({post: reject('同任务正在运行中, 已忽略重复入队', OTHER),
                    stats: [BEFORE(), () => withTicket(flag.done ? Object.assign(AFTER(), {last_run: stuck}) : RUNNING(), flag.done ? 'unrecorded' : 'running')]});
    await P.settle();
    await P.click();
    await P.settle();
    assert(msg(P) === WAITING, msg(P));
    await P.until(() => P.nStats() >= 3, '查询过几次状态');
    flag.done = true;
    await P.until(() => msg(P) === UNRECORDED || P.els.btnNewsInc.disabled === false, '它的结论', 8000);
    assert(msg(P) === UNRECORDED && P.els.btnNewsInc.disabled === false, msg(P));
    assert(card(P) === shown(AFTER().sources), '卡片要是库里的现状');
    assert(P.els.newsLast.textContent.endsWith('\n上次增量 11-29 23:39 · 已结束(结果没记进任务表)'),
      JSON.stringify(P.els.newsLast.textContent));
  });

  test('被拒(说是在跑), 可第一次查到的时候它已经跑完了(没收进任务表的也算): 第一次查询就给出结论, 不白等', async () => {
    const stuck = {id: 572, status: 'running', rc: null, at: RUN_DONE.at, duration: null, detail: [], unrecorded: true};
    for (const [d, m] of [[withTicket(AFTER(), 'done'), DONE], [withTicket(Object.assign(AFTER(), {last_run: stuck}), 'unrecorded'), UNRECORDED]]) {
      const P = open({post: reject('同任务正在运行中, 已忽略重复入队', OTHER), stats: [BEFORE(), d]});
      await P.settle();
      assert(card(P) === shown(SRC));
      await P.click();
      await P.until(() => msg(P) === m || P.els.btnNewsInc.disabled === false, '它的结论', 8000);
      await P.settle();
      assert(msg(P) === m && P.els.btnNewsInc.disabled === false, msg(P));
      assert(P.nStats() === 2 && P.delays().length === 0, `只查一次, 不排等待: 查询 ${P.nStats()} 次, 定时器 ${P.delays().length} 个`);
      assert(card(P) === shown(AFTER().sources) && P.els.newsStat.textContent === `共 ${total(AFTER().sources)} 条`, '卡片要是读到的这一份');
    }
  });

  test('被拒之后那个任务没有跑成(服务重启把排队的任务弄丢了 / 起跑了但任务表里的行没建成): 第一次查询就如实说, 请再点一次 — 不干等 15 分钟', async () => {
    const P = open({post: reject('同任务正在排队中, 已忽略重复入队', OTHER), stats: [BEFORE(), withTicket(BEFORE(), null)]});
    await P.settle();
    const before = card(P);
    await P.click();
    await P.until(() => msg(P).startsWith('✗') || P.els.btnNewsInc.disabled === false, '它的结论', 8000);
    assert(msg(P) === LOST_OTHER, msg(P));
    assert(P.els.btnNewsInc.disabled === false && card(P) === before, '按钮放开, 卡片不动');
    assert(P.nStats() === 2 && P.delays().length === 0, `只查了一次: 查询 ${P.nStats()} 次, 定时器 ${P.delays().length} 个`);
  });

  test('页面自己的 api()(这张卡以外的脚本, 上面的沙箱里是替身): 出错时除了服务端那句说明, 把响应体也带给调用方 — 入队被拒时那一个任务的凭据就在里面', async () => {
    const apiSource = text => {                              // 从模板里切出 api() 的源码: 到第一个顶格的右花括号为止(函数体里的都有缩进)
      const i1 = text.indexOf('async function api(url, opts = {}) {');
      const close = text.slice(i1).search(/\r?\n\}\r?\n/);
      assert(i1 > 0 && close > 0, '模板里找不到 api()');
      return text.slice(i1, i1 + close + 3);
    };
    let reply;
    const open = text => {                                   // 只把它依赖的两样东西换成替身: CSRF 令牌和 fetch
      const ctx = vm.createContext({CSRF: 'csrf-token', fetch: async () => ({ok: reply.status < 400, status: reply.status,
        json: async () => { if (reply.body instanceof Error) throw reply.body; return reply.body; }})});
      vm.runInContext(apiSource(text) + '\nglobalThis.__api = api;', ctx);
      return ctx.__api;
    };
    // 仓库开着 autocrlf: 新检出的工作区是 CRLF — 换行是哪一种都要切得出来、跑得一样
    for (const text of [html, html.replace(/\r?\n/g, '\r\n')]) {
      const api = open(text);
      reply = {status: 200, body: {ok: true, x: 1}};
      assert(JSON.stringify(await api('/x')) === '{"ok":true,"x":1}', '成功时原样返回响应体');
      reply = {status: 409, body: {ok: false, msg: '同任务正在排队中, 已忽略重复入队', seq: OTHER}};
      await assert.rejects(api('/admin/api/macro/news/fetch', {method: 'POST', body: '{}'}),
        e => e.message === '同任务正在排队中, 已忽略重复入队' && e.body && e.body.seq === OTHER,
        '入队被拒: 抛出的错要带着服务端的那句话和响应体(里面有拒我的那一个任务的凭据)');
      for (const body of [new SyntaxError('not json'), null]) {      // 响应体不是 JSON(网关的出错页之类), 或者就是 null
        reply = {status: 502, body};
        await assert.rejects(api('/x'),
          e => e.message === 'HTTP 502' && e.body && typeof e.body === 'object' && e.body.seq === undefined,
          `没有说明时显示 HTTP 状态码, 响应体当空的(响应体 ${body === null ? '是 null' : '不是 JSON'})`);
      }
    }
  });

  test('入队被拒、响应里没有可等的任务(队列满了; 或者服务进程还是旧代码、409 里不带凭据): 把原因留在按钮旁, 不查状态、不一直等', async () => {
    for (const post of [new Error('任务队列已满(20), 请稍后再试'), reject('同任务正在运行中, 已忽略重复入队', undefined),
                        Object.assign(new Error('HTTP 502'), {body: {}})]) {
      const P = open({post, stats: [BEFORE()]});
      await P.settle();
      assert(await P.click() !== 'disabled');
      assert(msg(P) === post.message, '入队一失败就显示服务端的话: ' + msg(P));
      await P.settle();
      assert(msg(P) === post.message && P.els.btnNewsInc.disabled === false, msg(P));
      assert(P.nStats() === 1 && P.delays().length === 0, `不查状态、不排任何等待: 查询 ${P.nStats()} 次, 定时器 ${P.delays().length} 个`);
      assert(card(P) === shown(SRC), '卡片不动');
    }
  });

  test('被拒后等的时候接口出错几次: 不中断, 接着等; 查不到它的状态时按钮旁留着的是服务端拒的话, 不能说成「已入队」', async () => {
    let k = 0;
    const P = open({post: reject('同任务正在运行中, 已忽略重复入队', OTHER),
                    stats: [BEFORE(), () => { k++; return k <= 3 ? E : withTicket(AFTER(), 'done'); }]});
    await P.settle();
    await P.click();                                   // 被拒后第 1 ~ 3 次查询出错, 第 4 次拿到结果
    await P.until(() => P.nStats() >= 4 || P.els.btnNewsInc.disabled === false, '出错的几次查询');
    assert(msg(P) === '同任务正在运行中, 已忽略重复入队' && P.els.btnNewsInc.disabled === true,
      '这次点击是被拒的, 按钮旁不能说成「已入队」: ' + msg(P));
    await P.until(() => msg(P) === DONE, '它的结论', 8000);
    assert(k === 4 && P.nStats() === 5, `加载 1 + 出错 3 次 + 第 4 次拿到结果 = 5 次, 实际 ${P.nStats()} 次(被拒后 ${k} 次)`);
    assert(P.delays().join() === '2000,2000,2000', P.delays().join());
    assert(P.els.newsStat.textContent === `共 ${total(AFTER().sources)} 条`);
  });

  test('被拒后等了很久那个任务也没结束(上限 15 分钟): 提示还在排队或运行, 按钮放开', async () => {
    const P = open({post: reject('同任务正在排队中, 已忽略重复入队', OTHER), stats: [BEFORE(), withTicket(BEFORE(), 'queued')]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.btnNewsInc.disabled === false, '等待结束', 30000);
    assert(msg(P) === GAVE_UP, msg(P));
    // 被拒后第一次查询不等: 定时器比入队成功那条路少一个(入队成功: 页面加载 1 + 450 个定时器 = 451 次查询、450 个定时器)
    assert(P.nStats() === 451 && P.delays().length === 449, `页面加载 1 次 + 最多 450 次 = 451 次, 实际 ${P.nStats()} 次; 定时器 ${P.delays().length} 个`);
    assert(P.delays().every(ms => ms === 2000), '每次都要求等 2 秒');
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

  test('等的时候接口出错几次: 不中断, 接着等', async () => {
    let k = 0;
    const P = open({stats: [BEFORE(), () => { k++; return k <= 3 ? E : withTicket(AFTER(), 'done'); }]});
    await P.settle();
    await P.click();                                   // 入队之后第 1 ~ 3 次查询出错, 第 4 次拿到结果
    await P.until(() => msg(P) === DONE, '任务结束后的结论', 8000);
    assert(k === 4 && P.nStats() === 5, `加载 1 + 出错 3 次 + 第 4 次拿到结果 = 5 次, 实际 ${P.nStats()} 次(入队后 ${k} 次)`);
    assert(P.delays().join() === '2000,2000,2000,2000', P.delays().join());
    assert(P.els.newsStat.textContent === `共 ${total(AFTER().sources)} 条`);
  });

  test('等了很久也没结束(上限 15 分钟): 提示还在排队或运行, 按钮放开', async () => {
    const P = open({stats: [BEFORE(), withTicket(BEFORE(), 'queued')]});
    await P.settle();
    await P.click();
    await P.until(() => P.els.btnNewsInc.disabled === false, '等待结束', 30000);
    assert(msg(P) === GAVE_UP, msg(P));
    assert(P.nStats() === 451, `页面加载 1 次 + 每 2 秒一次最多 450 次 = 451 次, 实际 ${P.nStats()} 次`);
    assert(P.delays().length === 450 && P.delays().every(ms => ms === 2000), '每次都要求等 2 秒, 一共 450 次(= 15 分钟)');
  });

  test('状态里最新的那个任务是以前跑完的(比如别的标签页刚点过), 我这次入队的还在排队: 不当成这次的结果', async () => {
    const other = Object.assign(AFTER(), {last_run: Object.assign(clone(RUN_DONE), {id: 570})});   // 别人那一次已经跑完
    const flag = {done: false};
    const P = open({stats: [BEFORE(), () => withTicket(flag.done ? AFTER() : other, flag.done ? 'done' : 'queued')]});
    await P.settle();
    const before = card(P);
    await P.click();
    await P.until(() => P.nStats() >= 5 || msg(P) === GAVE_UP, '查询过几次状态');
    assert(msg(P) === BEHIND, '别人那一次跑完了, 但不是这次的结果: ' + msg(P));
    assert(card(P) === before && P.els.btnNewsInc.disabled === true, '卡片不能换成别人那一次跑完时的样子');
    flag.done = true;
    await P.until(() => msg(P) === DONE, '这次的结果', 8000);
    assert(card(P) === shown(AFTER().sources) && P.els.btnNewsInc.disabled === false);
  });

  test('任务跑完了, 但结果没能记进任务表(收尾落库失败): 如实说、把卡片换成库里的现状 — 任务表里那一行还停在「运行中」, 接口把它如实标出来, 卡片上写「已结束」', async () => {
    const stuck = {id: 572, status: 'running', rc: null, at: RUN_DONE.at, duration: null, detail: [], unrecorded: true};   // 接口给的: 那一行的真实样子 + 如实的标注
    const P = open({stats: [BEFORE(), withTicket(Object.assign(AFTER(), {last_run: stuck}), 'unrecorded')]});
    await P.settle();
    await P.click();
    await P.until(() => msg(P).startsWith('⚠') || P.els.btnNewsInc.disabled === false, '这次的结论', 8000);
    assert(msg(P) === UNRECORDED && P.els.btnNewsInc.disabled === false, msg(P));
    assert(card(P) === shown(AFTER().sources) && P.nStats() === 2, `卡片要是库里的现状: ${card(P)}`);
    assert(P.els.newsLast.textContent === '最近拉取: 11-29 23:39 · 最近入库: 11-29 23:39\n上次增量 11-29 23:39 · 已结束(结果没记进任务表)',
      JSON.stringify(P.els.newsLast.textContent));
    // 这之后别的增量任务正在跑(不是这一条): 照常写「运行中」
    const other = {id: 573, status: 'running', rc: null, at: RUN_DONE.at, duration: null, detail: [], unrecorded: false};
    const Q = open({stats: [BEFORE(), withTicket(Object.assign(AFTER(), {last_run: other}), 'unrecorded')]});
    await Q.settle();
    await Q.click();
    await Q.until(() => msg(Q) === UNRECORDED, '这次的结论', 8000);
    assert(Q.els.newsLast.textContent.endsWith('上次增量 11-29 23:39 · 运行中'), JSON.stringify(Q.els.newsLast.textContent));
  });

  test('页面重新打开 / 点「刷新」(都走 loadNewsStat): 那一行同样写「已结束(结果没记进任务表)」, 不能又变回「运行中」', async () => {
    const stuck = {id: 572, status: 'running', rc: null, at: RUN_DONE.at, duration: null, detail: [], unrecorded: true};
    const P = open({stats: [Object.assign(AFTER(), {last_run: stuck})]});
    await P.settle();                                             // 页面加载: 没点过按钮, 照样要写对
    assert(P.els.newsLast.textContent.endsWith('\n上次增量 11-29 23:39 · 已结束(结果没记进任务表)'),
      JSON.stringify(P.els.newsLast.textContent));
    const Q = open({stats: [RUNNING(), Object.assign(AFTER(), {last_run: stuck})]});
    await Q.settle();
    assert(Q.els.newsLast.textContent.endsWith('运行中'), '还在跑的照常写「运行中」: ' + JSON.stringify(Q.els.newsLast.textContent));
    await Q.G('loadNewsStat()'); await Q.settle();               // 页面「刷新」按钮、任务中心的轮询走的就是它
    assert(Q.els.newsLast.textContent.endsWith('\n上次增量 11-29 23:39 · 已结束(结果没记进任务表)'),
      JSON.stringify(Q.els.newsLast.textContent));
  });

  test('服务重启过(排队的任务是内存里的, 丢了): 下一次查询就如实说「没有跑」, 请再点一次 — 不干等 15 分钟', async () => {
    const P = open({stats: [BEFORE(), withTicket(BEFORE(), null)]});
    await P.settle();
    const before = card(P);
    await P.click();
    await P.until(() => msg(P).startsWith('✗') || P.els.btnNewsInc.disabled === false, '这次的结论', 8000);
    assert(msg(P) === LOST, msg(P));
    assert(P.els.btnNewsInc.disabled === false && card(P) === before, '按钮放开, 卡片不动');
    assert(P.nStats() === 2 && P.delays().join() === '2000', `只查了一次: 查询 ${P.nStats()} 次, 定时器 ${P.delays().join()}`);
  });

  test('入队接口没回序号(页面是新模板、服务进程还是旧代码的时候): 认不出这一次的任务, 不等, 如实说', async () => {
    const P = open({post: {ok: true, msg: '已加入队列'}, stats: [BEFORE()]});
    await P.settle();
    await P.click();
    await P.settle();
    assert(msg(P) === NO_SEQ, msg(P));
    assert(P.nStats() === 1 && P.delays().length === 0, `不排任何等待: 查询 ${P.nStats()} 次, 定时器 ${P.delays().length} 个`);
    assert(P.els.btnNewsInc.disabled === false, '按钮要放开');
  });

  test('连点两下: 按钮在入队之前就禁用, 只入队一次、只有一轮等待', async () => {
    const flag = {done: false};
    const P = open({stats: [BEFORE(), () => withTicket(flag.done ? AFTER() : RUNNING(), flag.done ? 'done' : 'running')]});
    await P.settle();
    const first = P.click();                           // 不等第一下入队完就点第二下
    const second = P.click();
    await first;
    assert(second === 'disabled', '第一次还没入队完, 第二下点不动');
    assert(P.calls.filter(isPost).length === 1, '只该入队一次');
    await P.until(() => P.nStats() >= 3, '查询过几次状态');
    flag.done = true;
    await P.until(() => msg(P) === DONE, '任务结束后的结论', 8000);
    assert(P.els.btnNewsInc.disabled === false);
    assert(await P.click() !== 'disabled', '结束后按钮恢复');
    await P.until(() => P.els.btnNewsInc.disabled === false, '第二轮等待结束', 30000);
    assert(P.calls.filter(isPost).length === 2 && P.nStats() === 5, `第二轮: 入队 1 次 + 查询 1 次, 共 ${P.nStats()} 次查询`);
  });

  test('来源名、日期、任务日志里的标签只当文字显示, 不会被当成 HTML', async () => {
    const s = clone(SRC);
    s[1].name = '<img src=x onerror=alert(1)>';
    s[2].first = '<img src=x onerror=alert(2)>';                 // 日期来自库里每行的发布时间: 官方宏观那一路没有校验过格式
    s[3].last = '<script>alert(3)</script>';
    const run = Object.assign({}, RUN_DONE, {detail: ['<b>伪粗体</b> & <script>alert(1)</script>']});
    const P = open({stats: [Object.assign(BEFORE(), {sources: s, last_run: run})]});
    await P.settle();
    assert(card(P).includes('&lt;img src=x onerror=alert(1)&gt;: <b>7907</b>条'));
    assert(card(P).includes('条/24日(&lt;img src=x onerror=alert(2)&gt;~2026-11-29)'), card(P));
    assert(card(P).includes('条/24日(2026-11-03~&lt;script&gt;alert(3)&lt;/script&gt;)'), card(P));
    assert(!/<(img|script)/.test(card(P)), card(P));
    assert(P.els.newsLast.textContent.endsWith('\n<b>伪粗体</b> & <script>alert(1)</script>'));
    assert(/\$\('newsLast'\)\.textContent = last;/.test(js), '上次的任务日志要用 textContent 写');
  });

  test('任务中心的轮询(真实的 poll 函数)和按钮旁的等待同时进行: 两边都看到任务结束时, 卡片换成接口给的那一份, 结论照常', async () => {
    let running = true;
    const flag = {done: false};
    const poll = () => ({scheduler: '运行中', queued: 0, recent: [],
                         running: running ? {kind: 'news_inc', target: '宏观新闻·增量', at: '11-29 23:39', log: '[t] 开始', progress: null}
                                          : null});
    const P = open({withPoll: true, poll: [poll],
                    stats: [BEFORE(), () => withTicket(flag.done ? AFTER() : RUNNING(), flag.done ? 'done' : 'running')]});
    await P.settle();
    await P.click(); await P.settle();                 // 入队成功后 poll(true) 查了第一轮(任务在跑): 它不读新闻卡
    assert(P.nStats() === 1 && msg(P) === QUEUED, `入队之前之后都不多读: 页面加载那 1 次, 实际 ${P.nStats()} 次`);
    await P.fire(); await P.settle();                  // 两边的定时器都到点: 任务还在跑
    assert(P.nStats() === 2 && P.hooks.length === 0, P.nStats());
    running = false; flag.done = true;
    await P.fire(); await P.settle();                  // 任务结束: 等待的一边查到并收尾, poll 也刷新一次卡片
    assert(P.nStats() === 4 && P.hooks.join() === 'loadDatasets', `加载 1 + 跑着的时候 1 + 结束那一轮 2 = 4 次, 实际 ${P.nStats()} 次`);
    assert(msg(P) === DONE && P.els.btnNewsInc.disabled === false, msg(P));
    assert(card(P) === shown(AFTER().sources) && P.els.newsStat.textContent === `共 ${total(AFTER().sources)} 条`);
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
