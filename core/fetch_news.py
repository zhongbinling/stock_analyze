# -*- coding: utf-8 -*-
"""D1-28 N1: 宏观新闻抓取链 — news_raw 轻量标题层(macro.db)

实测语义(2026-11-01): major_news 日期过滤✓/800行每页+offset分页✓/
2018为海量灌入日(单日≥2400行)/近期官方口径2-5行每日/2023起稀疏缺日。
news接口无权限(40203), cls类接口名不存在 → 双源: tushare major_news
(深史回补) + 三路快讯(东财 / 新浪 / 同花顺, 增量; 东财带摘要)。

D1-28新闻回补实测(2026-11-05): 限频为多层(20次/分钟|30次/小时|40次/天
三层均实测触发过, 报错文本随触发层变化), 与夜间链共享token预算,
滚动24h窗口(实测21:45随昨夜repair链调用老化而恢复) →
run_rounds()自适应退避探测恢复, 不假设重置时刻。

N1只存标题层(title/pub_time/src/url, em源含摘要) — 海量正文由N2的
AI阶段按需重查(content字段按日+标题精确), 避免全史HTML灌库。

快讯三路(东财/新浪/同花顺)的接口每次只回「最新一页」(东财 200 条, 新浪/同花顺各 20 条):
两次增量之间发布的条数超过一页, 中间那些就抓不到(2026-11-27 实测: 东财 9~12 点、17 点到
次日 7 点整段是空洞)。往前翻页补齐的能力有了(pull_flash, CATCH_UP), 但默认不开: 下游的
AI 分析每晚只处理 100 条, 全补只会积压 — 见 CATCH_UP 上面的说明。

用法: python fetch_news.py [--start 20180601] [--refresh] [--deadline-min 720]
      python fetch_news.py --catch-up "2026-11-27 08:00:00"     # 维护: 把三路快讯往前补到这个时刻(补历史的空洞)
"""
import argparse
import re
import sqlite3
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import tushare_api as T                                    # noqa: E402

MACRO_DB = BASE / "data" / "macro.db"
PAGE = 800                     # 实测单页上限
RATE_LIMIT_PER_MIN = 18        # 实测20次/分钟(留余量)
INTERVAL = 60.0 / RATE_LIMIT_PER_MIN   # 调用间隔≈3.3s(天间+翻页共用)
MAX_EMPTY_ROUNDS = 5           # run_rounds: 连续零进展轮上限(配额窗口未恢复→退出)
BACKFILL_DAYS = 10             # refresh(): 渐进回补的天数(仅晚间驱动用)
SRC_MN = "major_news"          # tushare官方宏观(深史)
SRC_EM = "em_flash"            # 东财快讯(增量, 带摘要)
SRC_SINA = "sina_flash"        # 新浪全球快讯(增量)
SRC_THS = "ths_flash"          # 同花顺快讯(增量)
FLASH = (SRC_EM, SRC_SINA, SRC_THS)
NAME = {SRC_MN: "官方宏观", SRC_EM: "东财快讯", SRC_SINA: "新浪快讯", SRC_THS: "同花顺快讯"}
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/111.0.0.0 Safari/537.36")


def ensure_db(path=None):
    p = path or MACRO_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p))
    con.execute("""CREATE TABLE IF NOT EXISTS news_raw(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      src TEXT NOT NULL, pub_time TEXT NOT NULL, title TEXT NOT NULL,
      url TEXT, content TEXT, fetched_at TEXT,
      UNIQUE(src, pub_time, title))""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_news_pub ON news_raw(pub_time)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_news_src ON news_raw(src)")
    # P4r: 跨源去重按title查 — 无索引时O(n×m)扫全表, 有索引O(m×log n)
    con.execute("CREATE INDEX IF NOT EXISTS idx_news_title ON news_raw(title)")
    # 抓取链自己的记事(key → value): 目前只有 last_pull = 最近一次拉取走完的时刻
    con.execute("CREATE TABLE IF NOT EXISTS news_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.commit()
    con.close()


def _conn(path=None):
    ensure_db(path)
    # timeout=30s: 与夜间链(repair/auto_analyze)并发写macro.db时等待
    # 而非立即database is locked崩掉(2026-11-09实测: 21:54驱动撞22:03 repair)
    return sqlite3.connect(str(path or MACRO_DB), timeout=30)


def _now() -> str:
    """当前本地时间 'YYYY-MM-DD HH:MM:SS'"""
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _stamp_pull(con):
    """记下「最近一次拉取」的时刻: refresh() / catch_up() 走完时在自己的连接上调一次(经 _note_pull)。
    不能拿 MAX(news_raw.fetched_at) 当它 — 那是最近一次有新行入库的时刻, 一次全是 +0 行的成功拉取不会让它变"""
    con.execute("INSERT INTO news_meta(key, value) VALUES('last_pull', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_now(),))
    con.commit()


def _note_pull(con):
    """_stamp_pull 加上兜底: 写不进去(库被锁 / 磁盘满)只是卡片上少一项 — 不能让一次已经完成的拉取变成失败,
    更不能让它挡住更新链后面的 AI 分析"""
    try:
        _stamp_pull(con)
    except sqlite3.Error as e:
        con.rollback()
        print(f"[news] 记「最近拉取」的时刻失败: {e}")


def last_pull(path=None, con=None):
    """最近一次拉取走完的时刻(news_meta.last_pull); 没记过返回 None。
    给了 con 就用它、不关它(页面接口传只读连接; 老库还没有这张表时抛 sqlite3.Error, 由调用方兜)"""
    own = con is None
    con = _conn(path) if own else con
    try:
        row = con.execute("SELECT value FROM news_meta WHERE key='last_pull'").fetchone()
    finally:
        if own:
            con.close()
    return row[0] if row else None


def fetch_day(day_ymd: str, path=None, with_content: bool = False) -> int:
    """单日 major_news(分页拉全, 轻量字段), 幂等upsert; 返回入库行数/-1失败

    with_content: 近期日增量拉content字段(富化事件详情 — 轻量层设计下
    content为空导致macro_events内容=标题; 稀疏日载荷可忽略)。已存在的
    同日同标题薄行顺带回填content(不重复插入)。"""
    fields = "title,content,pub_time,src,url" if with_content else "title,pub_time,src,url"
    frames, offset = [], 0
    try:
        while True:
            df = T.call("major_news", fields,
                        start_date=day_ymd, end_date=day_ymd,
                        limit=PAGE, offset=offset)
            frames.append(df)
            if len(df) < PAGE:
                break
            # 翻页间也限速: 海量日3页连发2s内3次调用, 混合速率超20次/分层
            time.sleep(INTERVAL)
            offset += PAGE
            if offset >= 4800:            # 单日>6页的保护(6×800)
                break
    except Exception as e:                                 # noqa: BLE001
        if "频率超限" in str(e):
            # 打印API原始限额文本(40次/天|20次/分钟), 便于判断窗口语义
            lim = str(e).split("频率超限")[-1].split("，")[0][:20]
            print(f"[news] {day_ymd} 频率超限{lim}, 跳过本轮")
            return -2                       # 调用方可判断是否继续
        print(f"[news] {day_ymd} 拉取失败: {str(e)[:80]}")
        return -1
    con = _conn(path)
    n = 0
    now = _now()
    for df in frames:
        for _, r in df.iterrows():
            title = str(r.get("title") or "").strip()
            pub = str(r.get("pub_time") or "")
            if not title or not pub:
                continue
            url = str(r.get("url")) if r.get("url") and str(r.get("url")) != "None" else None
            ctext = str(r.get("content") or "").strip() or None if with_content else None
            title = _clean_title(title)
            if ctext:                                # 富化: 已有薄行回填content
                rid = con.execute(
                    "SELECT id FROM news_raw WHERE title=? AND substr(pub_time,1,10)=substr(?,1,10)",
                    (title, pub)).fetchone()
                if rid:                              # 跨源已有(em摘要版更优, 不覆盖)
                    cur = con.execute(
                        "UPDATE news_raw SET content=? WHERE id=? AND COALESCE(content,'')=''",
                        (ctext[:2000], rid[0]))
                    if cur.rowcount:
                        n += 1
                    continue
            n += _dedup_insert(con, SRC_MN, pub, title, url, ctext, now)
    con.commit()
    con.close()
    return n


def _clean_title(raw: str, limit: int = 60) -> str:
    """快讯标题清洗: em源"标题"字段常为【主题】+全文, sina源拿内容当标题 —
    【主题】6~40字→取主题, 短主题(如"央行")→拼接保留不丢主语;
    超70字→句边界截断(≤70字视为合格直接放行 — 幂等, 二次清洗不再缩短);
    标题=内容由清洗解耦, 全文在content"""
    t = re.sub(r"\s+", " ", str(raw or "").strip())
    m = re.match(r"^【(.+?)】(.*)$", t, re.S)
    if m:
        theme, rest = m.group(1).strip(), m.group(2).strip()
        if 6 <= len(theme) <= 40:
            return theme[:limit]
        if rest:                          # 短前缀: 噪音(快讯)或主语(央行)都不丢
            t = f"{theme}：{rest}" if len(theme) >= 2 else rest
    if len(t) <= limit + 10:
        return t
    cut = t[:limit + 10]
    for p in ("。", "；", ";", "！", "？", "?", "，", "、", ",", " "):
        i = cut.rfind(p)
        if i >= 20:
            return t[:i].rstrip("。，,、；;！!？? ")
    return t[:limit]


def _dedup_insert(con, src, pub, title, url, content, now):
    """跨源去重: 同日同标题已从其他源入库则跳过(东财/同花顺/新浪
    覆盖同一市场事件, 重复入库浪费AI分析算力); 标题先清洗(快讯体全文→主题)。
    内容升级: 已有行content为空(major_news轻量层/短快讯)且新源带富文本
    (em摘要) → 回填 — 实测major_news接口无content值, 富化靠跨源回流。"""
    title = _clean_title(title)[:500]      # 与INSERT截断一致(原文>500时查询会漏)
    import re as _re
    if content and "<" in content:          # 剥离网页HTML(广告/正文标记 — 全文
        content = _re.sub(r"<[^>]+>", "", content)  # HTML入库会污染下游HTML生成)
        content = _re.sub(r"\s+", " ", content).strip()[:2000] or None
    existing = con.execute(
        "SELECT id FROM news_raw WHERE title=? AND substr(pub_time,1,10)=substr(?,1,10)",
        (title, pub)).fetchone()
    if existing:
        if content and len(content) > len(title):      # 富文本才值得升级
            con.execute(
                "UPDATE news_raw SET content=? WHERE id=? AND COALESCE(content,'')=''",
                (content[:2000], existing[0]))
        return 0                       # 跨源重复, 跳过
    con.execute(
        "INSERT OR IGNORE INTO news_raw(src,pub_time,title,url,content,fetched_at)"
        " VALUES(?,?,?,?,?,?)",
        (src, pub[:19], title[:500], url, content, now))
    return 1


# ---------------------------------------------------------------- 快讯三路(东财 / 新浪 / 同花顺)
# 接口每次只回「最新一页」。实测 2026-11-30 / 12-01: 东财每页最多 200 条(pageSize 再大也只给 200, 最多回溯约 5000 条),
# 往前翻靠响应里回的游标 sortEnd(= 本页最早一条的 realSort; 翻页不漏条, 已拿库里整天的数据对过);
# 新浪 page_size 最大 100、同花顺 pagesize 最大 100(再大就退回 10 条 / 20 条), 靠页号往前翻, 都能翻到好几天以前。
# 地址、参数、字段与 akshare 的 stock_info_global_* 同源(原先经 akshare 调: 东财 200 条、新浪 / 同花顺各 20 条, 都只取第 1 页)。
# 新浪的量很大(12-01 实测每小时 50 ~ 140 条), 往前翻的时候页长要拉满、页数上限也要够。

_EM_URL = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
_SINA_URL = "https://zhibo.sina.com.cn/api/zhibo/feed"
_THS_URL = "https://news.10jqka.com.cn/tapp/news/push/stock"
FEEDS = {
    # 每路只有「往前翻页时一次最多请求几页」这一项配置(地址与参数在各自的取页函数里)。东财 200 条 × 10 页约 5 ~ 9 天;
    # 新浪 100 条 × 30 页约 2 天; 同花顺 100 条 × 20 页约 8 天。到上限还接不上就在结果里写明「可能还有缺口」。
    SRC_EM: {"max_pages": 10},
    SRC_SINA: {"max_pages": 30},
    SRC_THS: {"max_pages": 20},
}
# 增量要不要往前翻页, 把两次拉取之间超过一页的快讯补齐。
# 默认不补: 和以前一样每次只取最新一页(东财 200 条, 新浪 / 同花顺各 20 条)。原因在下游 — AI 分析对每一行入库的
# 新闻都要调一次模型, 夜间链每晚只分析 100 条(core/analyze_news.auto_analyze, 按「东财日增约 200 条」调的), 现在就有
# 积压; 全补的话光新浪一路一天就要多出近 2000 条(12-01 实测 22 小时 1945 条), 只会越积越多。
# AI 的处理量提上去之后改成 True; 或者用维护命令按需补一段: python fetch_news.py --catch-up "2026-11-27 08:00:00"
CATCH_UP = False
_PUB_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?")
_TIME_SUFFIX = re.compile(r"(?:\.\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?")     # 19 位之后允许的: 毫秒 / 时区一类的后缀


def _norm_time(s) -> str | None:
    """时间串 → 'YYYY-MM-DD HH:MM:SS'; 认不出返回 None。只给到分钟的(接口或 --catch-up 的参数)补上秒:
    库里的时间和比较都按 19 位算 — 按字符串比的话 '…08:00:00' <= '…08:00' 为假。
    19 位之后带毫秒 / 时区后缀的截掉(按接口给的那个时刻算, 不换算时区); 别的形式(ISO 的 T 分隔)算认不出"""
    s = str(s or "").strip()
    if len(s) > 19:
        return s[:19] if _PUB_RE.fullmatch(s[:19]) and _TIME_SUFFIX.fullmatch(s[19:]) else None
    if not _PUB_RE.fullmatch(s):
        return None
    return s if len(s) == 19 else s + ":00"


def _get_json(url, params):
    """快讯接口的 GET → JSON。失败直接抛(调用方记进结果), 不重试"""
    import requests
    r = requests.get(url, params=params, headers={"User-Agent": _UA}, timeout=20)
    r.raise_for_status()
    return r.json()


def _row(pub, title, url=None, content=None) -> dict:
    """接口的一行 → 统一的一行; 时间认不出的(pub=None)由入库那一步丢掉"""
    url = str(url or "").strip()[:500]
    return {"pub": _norm_time(pub),
            "title": str(title or "").strip(),
            "url": url or None,
            "content": str(content or "").strip()[:2000]}


def _field(obj, path: str, kind):
    """按路径取接口返回里的那一块('data.fastNewsList' 这样的); 结构变了(字段不在、类型不对)就报错, 并指到
    第一处不对的地方(字段不在和类型不对是两句话: 类型不对也写「没有 x」的话, 排查的人会去查字段名)。
    不能悄悄当成空列表: 那样接口一改格式, 这一路就永远是「+0 行」还报成功。
    列表里的条目不在这里查: 偶尔混进一条不是对象的, 只丢那一条(见 _fields)"""
    cur = obj
    seen = []
    for name in path.split("."):
        seen.append(name)
        if not isinstance(cur, dict) or name not in cur:
            raise RuntimeError(f"接口返回的结构变了(没有 {'.'.join(seen)})")
        cur = cur[name]
    if not isinstance(cur, kind):
        raise RuntimeError(f"接口返回的结构变了({path} 的类型变了(要 {kind.__name__}, 得到 {type(cur).__name__}))")
    return cur


def _fields(item):
    """接口的一个条目 → 取字段的函数(就是 item.get)。条目不是对象的(接口偶尔混进来的占位 / 灰度条目)取什么都没有:
    这一条会记成脏行 — 计入「接口给的行数」、不入库, 结果里写明丢了几条。只丢这一条, 不连累同一页里其余的
    (这几个接口每次只取最新一页, 整页丢掉就补不回来了); 整页都是这种条目才算这一路失败"""
    return item.get if isinstance(item, dict) else (lambda key, default=None: default)


def _em_page(cursor):
    """东财快讯的一页(固定 200 条)。cursor: 上一页响应里回的游标(第一页传空)→ (这一页的行, 下一页的游标)"""
    js = _get_json(_EM_URL, {"client": "web", "biz": "web_724", "fastColumn": "102", "sortEnd": cursor,
                             "pageSize": "200", "req_trace": str(int(time.time() * 1000))})
    items = [_fields(x) for x in _field(js, "data.fastNewsList", list)]
    rows = [_row(g("showTime"), g("title"),
                 f"https://finance.eastmoney.com/a/{g('code')}.html" if g("code") else None, g("summary")) for g in items]
    return rows, _em_cursor(js)


def _em_cursor(js):
    """东财翻页用的游标(data.sortEnd)→ "" = 到头了(接口回的是空值) / None = 接口没回这一项, 或者类型不对。
    它只在往前翻页时用得到, 所以不在这里报错: 不往前翻时这一页照常入库(不能因为游标一改名, 把已经解析好的
    200 条也丢掉); 要往前翻、又还没接上时翻不下去, 由 pull_flash 如实报"""
    data = js["data"]
    if "sortEnd" not in data:
        return None
    end = data["sortEnd"]
    if end is None or end == "" or end == 0 or end == "0":
        return ""
    return str(end) if isinstance(end, (str, int)) and not isinstance(end, bool) else None


def _sina_page(page, size=20):
    """新浪全球快讯的一页(size 条, 默认 20 = akshare 的页长; 要往前翻时用 100): 拿内容当标题, 全文留在 content。
    按页号往前翻的期间最前面还在来新条目: 新条目把旧条目往后挤, 后一页和前一页重叠几条(入库时去重), 不会漏条
    (out/_probe/news_inc/review/probe_drift.py 对照过; 会漏的只有「最前面的条目被撤掉」这种接口行为, 没见过)"""
    js = _get_json(_SINA_URL, {"page": str(page), "page_size": str(size), "zhibo_id": "152", "tag_id": "0",
                               "dire": "f", "dpc": "1", "pagesize": str(size), "type": "1"})
    items = [_fields(x) for x in _field(js, "result.data.feed.list", list)]
    rows = [_row(g("create_time"), g("rich_text"), None, g("rich_text")) for g in items]
    return rows, page + 1


def _ths_page(page, size=20):
    """同花顺快讯的一页(size 条, 默认 20; 要往前翻时用 100): 接口给的时间是 unix 秒"""
    from datetime import datetime
    js = _get_json(_THS_URL, {"page": str(page), "tag": "", "track": "website", "pagesize": str(size)})
    rows = []
    for g in [_fields(x) for x in _field(js, "data.list", list)]:
        pub = None
        try:
            pub = datetime.fromtimestamp(int(g("rtime"))).isoformat(sep=" ", timespec="seconds")
        except (TypeError, ValueError, OSError, OverflowError):
            pass
        rows.append(_row(pub, g("title"), g("url"), g("digest")))
    return rows, page + 1


_PAGERS = {SRC_EM: lambda cursor, size: _em_page(cursor), SRC_SINA: _sina_page, SRC_THS: _ths_page}   # (页键, 页长) → (行, 下一页的键)


def _store_rows(con, src, rows, now) -> dict:
    """一页(或几页)的行入库 → {新增行数, 有效行数, 最早的发布时间}; 脏行(没标题 / 时间认不出)丢掉"""
    added = fetched = 0
    lo = None
    for r in rows:
        if not r["title"] or not r["pub"]:
            continue
        fetched += 1
        added += _dedup_insert(con, src, r["pub"], r["title"], r["url"], r["content"], now)
        lo = r["pub"] if lo is None or r["pub"] < lo else lo
    return {"added": added, "fetched": fetched, "oldest": lo}


def pull_flash(src: str, path=None, since=None) -> dict:
    """一路快讯的增量: 取最新一页。往前翻页时(CATCH_UP 打开、或维护命令给了 since): 这一页最早的一条比要接上的时刻还晚
    (两次拉取之间发布的条数超过了一页), 就按接口的游标 / 页号往前翻, 翻到接上为止(有页数上限)。
    接口全部调完才开始写库(写锁不横跨接口调用)。

    since: 给了就以它为「要接上的时刻」(补历史空洞用的维护命令 catch_up), 并且一定往前翻;
    不给 = 库里这个来源最新的一条, 翻不翻看 CATCH_UP。
    → {added 入库行数, fetched 接口给的有效行数, raw 接口给的行数(含没有标题 / 时间认不出、被丢掉的),
       pages 请求了几页, oldest 这次取到的最早一条,
       before 要接上的那条的时间(不翻页时只是库里原有的最新一条), latest 入库后这个来源最新的一条,
       error None | 失败原因, joined True = 接上了、或者没有要接的(False = 之间可能还有缺口)}"""
    out = {"added": 0, "fetched": 0, "raw": 0, "pages": 0, "oldest": None, "before": None, "latest": None,
           "error": None, "joined": True}
    con = _conn(path)
    try:
        out["before"] = con.execute("SELECT MAX(pub_time) FROM news_raw WHERE src=?", (src,)).fetchone()[0]
    finally:
        con.close()
    since = _norm_time(since) if since is not None else None
    if since is not None and (out["before"] is None or out["before"] > since):
        out["before"] = since
    chase = CATCH_UP or since is not None                # 要往前翻: 开关打开了, 或者是维护命令
    rows, pager, key = [], _PAGERS[src], "" if src == SRC_EM else 1
    reached = False                                   # 接上了 = 这一页最早的一条不晚于要接上的时刻
    while out["pages"] < FEEDS[src]["max_pages"]:     # 最新一页总要取; 之后要不要往前翻看接没接上
        try:
            got, nxt = pager(key, 100 if chase else 20)
        except Exception as e:                         # noqa: BLE001   接口失败: 记下原因, 已取到的照常入库
            out["error"] = (f"第 {out['pages'] + 1} 页没取到: " if out["pages"] else "") + f"{type(e).__name__}: {str(e)[:120]}"
            break
        out["pages"] += 1
        out["raw"] += len(got)
        rows.extend(got)
        part = _oldest(got)
        if part:
            out["oldest"] = part if out["oldest"] is None or part < out["oldest"] else out["oldest"]
        reached = out["before"] is None or (part is not None and part <= out["before"])
        if nxt is None:                      # 东财没回翻页用的游标: 不往前翻、或者这一页已经接上了, 都用不到它; 否则翻不下去, 如实报一句
            if chase and not reached:
                out["error"] = "接口没有回翻页用的游标(data.sortEnd)"
            break
        if not chase or reached or not got or not nxt or nxt == key:   # 不往前翻 / 接上了 / 接口没有更早的了 / 到头了(空游标, 不论第几页) / 不认游标(回的还是同一页)
            break
        key = nxt
    out["joined"] = out["error"] is None and (reached or not chase)
    con = _conn(path)
    try:
        out.update(_store_rows(con, src, rows, _now()))
        con.commit()
        out["latest"] = con.execute("SELECT MAX(pub_time) FROM news_raw WHERE src=?", (src,)).fetchone()[0]
    finally:
        con.close()
    return out


def _oldest(rows):
    pubs = [r["pub"] for r in rows if r["pub"] and r["title"]]
    return min(pubs) if pubs else None


def _count(res: dict, src: str) -> int:
    """pull_flash 的结果 → 旧的调用面要的整数: 入库行数; 这一路取失败了是 -1。
    「取失败」和任务日志那几行是同一个口径(_flash_line): 第一页没取到、回空页、给了条目却一条都用不了都算,
    打印的就是任务日志里那一行(只把「空页算失败」加在任务日志那一边的话, 这里遇到空页是静默返回 0)。
    翻页中途出错不算失败(已取到的照常入库了), 只报一句。
    run() 的轮尾、run_rounds() 的收尾走的就是这条路, 除了这里没有别处会报"""
    line, dead = _flash_line(src, res)
    if dead:
        print(f"[news] {line}")
        return -1
    if res["error"]:
        print(f"[news] {NAME[src]}: {res['error']}")
    return res["added"]


def refresh_em(path=None) -> int:
    """东财快讯增量(CATCH_UP 打开时往前翻页补齐) → 入库行数; 这一路取失败了返回 -1(见 _count)"""
    return _count(pull_flash(SRC_EM, path), SRC_EM)


def refresh_sina(path=None) -> int:
    """新浪全球快讯增量 → 入库行数; 这一路取失败了返回 -1(见 _count)"""
    return _count(pull_flash(SRC_SINA, path), SRC_SINA)


def refresh_ths(path=None) -> int:
    """同花顺快讯增量 → 入库行数; 这一路取失败了返回 -1(见 _count)"""
    return _count(pull_flash(SRC_THS, path), SRC_THS)


def days_done(src: str, path=None) -> set:
    """该源已覆盖的日期集(YYYY-MM-DD)"""
    con = _conn(path)
    out = {r[0] for r in con.execute(
        "SELECT DISTINCT substr(pub_time,1,10) FROM news_raw WHERE src=?", (src,))}
    con.close()
    return out


def _missing_dates(start_d, end_d, done: set) -> list:
    """区间内未覆盖日列表 — 近端优先(用户最关心近期事件, 情绪图标注
    主要落在近端; 深史2018海量日放后)。返回按'离今天近→远'排序。"""
    import datetime as dt
    out, cur = [], start_d
    while cur <= end_d:
        if cur.isoformat() not in done:
            out.append(cur)
        cur += dt.timedelta(days=1)
    return sorted(out, reverse=True)          # 近端在前


def run(start: str = "20180601", end: str = None, path=None, tail: bool = True):
    """全史回补: 逐自然日幂等(已覆盖日跳过), 支持断点续传。
    遍历序=近端优先(_missing_dates) — 修双头推进中间空洞(2026-08~10
    62日缺口实测: 旧正向遍历从2018起, 近端缺口永远轮不到)。

    返回: True=区间全覆盖完成 / "capped"=限频中断(真值, fetch_daily
    backfill协议把False当自报失败, 故限频不用False)
    tail: 轮尾是否跑refresh_em+_summary(驱动多轮场景跳过, 免重复拉快讯)"""
    if not T.has_token():
        print("[news] 无 token, 跳过")
        return True
    import datetime as dt
    end = end or dt.date.today().strftime("%Y%m%d")
    done = days_done(SRC_MN, path)
    d = dt.date(int(start[:4]), int(start[4:6]), int(start[6:8]))
    d2 = dt.date(int(end[:4]), int(end[4:6]), int(end[6:8]))
    missing = _missing_dates(d, d2, done)
    todo = len(missing)
    front = missing[0].isoformat() if missing else "-"
    print(f"[news] major_news 待回补 {todo} 日 ({start}~{end}), 本轮自 {front} (近端优先)")
    t0, i = time.time(), 0
    rate_capped = False
    for cur in missing:
        if rate_capped:                           # 限频(40次/天)耗尽 → 本轮到此
            break
        iso = cur.isoformat()
        time.sleep(INTERVAL)                  # 均匀限速(18次/分≈3.3s间隔)
        n = fetch_day(cur.strftime("%Y%m%d"), path)
        if n == -2:                           # 限频 → 不再空转(曾空转500日×3.3s)
            print(f"  ⏳ 限频耗尽于{iso}, 本轮结束(渐进回补次轮续)")
            rate_capped = True
        i += 1
        if i % 30 == 0:
            print(f"  [{i}/{todo}] {time.time()-t0:.0f}s → {iso}", flush=True)
    if tail:
        refresh_em(path)
        _summary(path)
    print(f"[news] 回补轮结束 {time.time()-t0:.0f}s"
          + (f" (限频中断于{i}/{todo})" if rate_capped else ""))
    return "capped" if rate_capped else True


def clean_existing(path=None) -> dict:
    """存量清洗: news_raw与macro_events两侧同步清洗超长标题(>60字快讯体)。
    同步用同一清洗函数 → _attach_ai_analysis按标题的匹配不断链;
    news_raw撞UNIQUE(src,pub_time,title)的行跳过(OR IGNORE)。"""
    con = _conn(path)
    out = {"news_raw": 0, "macro_events": 0, "skipped": 0}
    for nid, t in con.execute(
            "SELECT id, title FROM news_raw WHERE length(title) > 60").fetchall():
        c = _clean_title(t)
        if c == t:
            continue
        cur = con.execute("UPDATE OR IGNORE news_raw SET title=? WHERE id=?",
                          (c, nid))
        if cur.rowcount:
            out["news_raw"] += 1
        else:
            out["skipped"] += 1
    has_ev = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='macro_events'").fetchone()
    if has_ev:
        for eid, t in con.execute(
                "SELECT id, title FROM macro_events WHERE length(title) > 60").fetchall():
            c = _clean_title(t)
            if c == t:
                continue
            con.execute("UPDATE macro_events SET title=? WHERE id=?", (c, eid))
            out["macro_events"] += 1
    con.commit()
    con.close()
    print(f"[news] 存量清洗: news_raw {out['news_raw']}行 / macro_events "
          f"{out['macro_events']}行" + (f" / UNIQUE跳过{out['skipped']}" if out["skipped"] else ""))
    return out


def refresh(path=None, backfill: bool = True) -> dict:
    """日增: major_news 近 3 日(含 content 富化) + em / sina / ths 三路快讯(CATCH_UP 打开时接不上库里原有的就往前翻页补齐)。
    backfill=True 顺带渐进回补 10 日 — 仅晚间驱动用; 修复链(fetch_daily)传 False: 近端缺口大时渐进回补
    耗光 40 次/天配额, 拖慢修复主链(用户实测: '修复最近30天'里新闻回补吃掉全部配额)。

    → 每个来源一项的结果(写成任务日志的几行见 summary_lines): 新增多少行、到哪一天、哪一步失败了。
      原先无论成败都返回 True: 某一路快讯挂了、某一天限频, 从外面都看不出来。
      major_news: {added, recent [(日期, fetch_day 的返回值: 行数 / -1 失败 / -2 限频)],
                  backfill, backfilled, backfill_added, limited}
      三路快讯: pull_flash 的结果; latest: 各来源入库后的最新发布时间"""
    import datetime as dt
    done = days_done(SRC_MN, path)
    today = dt.date.today()
    mn = {"added": 0, "recent": [], "backfill": bool(backfill), "backfilled": 0, "backfill_added": 0, "limited": False}
    for back in range(3):
        d = (today - dt.timedelta(days=back)).strftime("%Y%m%d")
        n = fetch_day(d, path, with_content=True)   # 近期稀疏日顺带拉content
        mn["recent"].append((d, n))
        if n > 0:
            mn["added"] += n
    if backfill:
        # 渐进回补: 从最近未覆盖日往前推 10 日(多层限频下安全余量)
        probe = today - dt.timedelta(days=4)
        while mn["backfilled"] < BACKFILL_DAYS and probe >= dt.date(2018, 6, 1):
            iso = probe.isoformat()
            if iso not in done:
                n = fetch_day(probe.strftime("%Y%m%d"), path)
                if n == -2:                   # 限频 → 本轮回补到此为止
                    mn["limited"] = True
                    break
                if n >= 0:
                    mn["backfilled"] += 1
                    if n > 0:
                        mn["added"] += n
                        mn["backfill_added"] += n
            probe -= dt.timedelta(days=1)
    res = {"major_news": mn}
    for src in FLASH:
        res[src] = pull_flash(src, path)
    _summary(path)
    # 记下「最近一次拉取」的时刻; 再取官方宏观入库后的最新发布时间(三路快讯的取自各自的拉取结果 —
    # 任务日志里的「至 …」只用 res["latest"] 这一份)
    con = _conn(path)
    try:
        res["latest"] = {SRC_MN: con.execute("SELECT MAX(pub_time) FROM news_raw WHERE src=?", (SRC_MN,)).fetchone()[0]}
        _note_pull(con)
    finally:
        con.close()
    res["latest"].update({src: res[src]["latest"] for src in FLASH})
    cnt = {src: _count(res[src], src) for src in FLASH}          # 取不到 / 中途出错的来源在这里打印一行
    # D1-31: 「本次增量」行 — _summary是库存快照, 曾以"major_news: 66330行"
    # 混在增量日志流里被误读为本次拉了6万条(用户实测困惑)
    added = {src: max(n, 0) for src, n in cnt.items()}            # 取失败的那一路 _count 回 -1: 行里写 +0
    print(f"[news] 本次增量: major_news +{mn['added']}行 · em +{added[SRC_EM]} · "
          f"sina +{added[SRC_SINA]} · ths +{added[SRC_THS]}")
    return res


def summary_lines(res) -> tuple:
    """refresh() 的结果 → (任务日志里的几行, 没取到的来源名单)。每个来源一行: 新增多少行、到哪一天;
    失败或可能留缺口的地方用 ⚠ / ✗ 写明。最后一行是给任务中心看的结论。

    res 不是字典(别的调用处的替身还回 True / None)时写一句没有明细的完成行。"""
    if not isinstance(res, dict):
        return ["增量拉取完成: 近3日 major_news + 三路快讯 + 渐进回补 10 日(这次没有明细)"], []
    lines, failed = [], []
    mn = res.get("major_news") or {}
    recent = mn.get("recent") or []
    bad = [(d, n) for d, n in recent if n < 0]
    limited = sum(1 for _d, n in bad if n == -2)
    broke = len(bad) - limited
    why = " / ".join(x for x in (f"限频 {limited}" if limited else "", f"失败 {broke}" if broke else "") if x)
    latest = _day((res.get("latest") or {}).get(SRC_MN))
    if recent and len(bad) == len(recent):
        line = f"✗ {NAME[SRC_MN]}: 近 3 日都没取到({why.replace(' / ', '、')})"
        failed.append(NAME[SRC_MN])
    else:
        line = f"{NAME[SRC_MN]}: 近 3 日 +{sum(n for _d, n in recent if n > 0)} 行"
        if mn.get("backfill"):
            line += f" · 渐进回补 {mn.get('backfilled', 0)} 日 +{mn.get('backfill_added', 0)} 行"
        line += f" · 至 {latest}"
        if bad:
            line += f" · ⚠ 近 3 日里有 {len(bad)} 天没取到({why}), 下一次增量会再取"
    if mn.get("limited"):
        line += " · ⚠ 渐进回补中途限频"
    lines.append(line)
    total = mn.get("added") or 0
    for src in FLASH:
        line, dead = _flash_line(src, res.get(src) or {})
        lines.append(line)
        if dead:
            failed.append(NAME[src])
        else:
            total += (res.get(src) or {}).get("added") or 0
    if failed:
        lines.append(f"增量拉取完成, 但有来源没取到: {'、'.join(failed)}(见上)")
    else:
        lines.append(f"增量拉取完成: 共新增 {total} 行")
    return lines, failed


def _flash_line(src, r: dict) -> tuple:
    """一路快讯的 pull_flash 结果 → (任务日志里的一行, 这一路是不是整个没取到)"""
    if r.get("error") and not r.get("pages"):            # 第一页就没取到
        return f"✗ {NAME[src]}: 没取到 — {r['error']}", True
    line = f"{NAME[src]}: +{r.get('added', 0)} 行"
    raw = r.get("raw")
    if raw and not r.get("fetched"):                     # 接口给了条目, 一条都用不了: 时间格式变了之类, 算这一路失败
        return f"✗ {NAME[src]}: 接口返回的 {raw} 条一条都用不了(没有标题, 或时间的格式认不出)", True
    if r.get("raw") == 0:
        # 接口回的是空页。这三路平时一直有新条目, 空页多半是返回格式变了: 算失败。
        # 往前翻到后面才是空页是另一回事(接口没有更早的了), 那时 raw 不为 0
        return f"✗ {NAME[src]}: 接口回的是空页(这个接口平时一直有新条目, 多半是返回格式变了)", True
    if "raw" in r and raw > r.get("fetched", 0):
        line += f" · ⚠ {raw - r.get('fetched', 0)} 条没有标题或时间认不出, 没有入库"
    more = (r.get("pages") or 0) - 1                     # 最新一页之外又翻了几页
    if not r.get("joined", True) and r.get("oldest"):    # 没接上(一条可用的都没有时上面已经说过原因)
        gap = f", 与库里原有的 {r.get('before')} 之间可能还有缺口"
        if r.get("error"):
            line += f" · ⚠ 往前翻页时出错({r['error']}), 只补到 {r['oldest']}{gap}"
        elif more > 0:
            line += f" · ⚠ 往前翻了 {more} 页只补到 {r['oldest']}{gap}"
        else:
            line += f" · ⚠ 接口没有更早的了, 只补到 {r['oldest']}{gap}"
    elif more > 0 and r.get("oldest"):
        line += f" · 往前翻了 {more} 页, 补到 {r['oldest']}(接上了库里原有的 {r.get('before')})"
    return line + f" · 至 {_day(r.get('latest'))}", False


def catch_up(since: str, path=None) -> dict:
    """把三路快讯往前补到 since(YYYY-MM-DD HH:MM[:SS])为止 — 补历史空洞用的维护命令
    (python fetch_news.py --catch-up "2026-11-27 08:00:00")。不看 CATCH_UP: 这是明确要补。
    想清楚再跑: 补进来的每一行都会排进 AI 分析的队列(每晚只分析 100 条), 新浪一路一天近 2000 条。
    → {来源: pull_flash 的结果}"""
    since = str(since or "").strip()
    if not _PUB_RE.fullmatch(since):
        raise ValueError(f"since 应为 YYYY-MM-DD HH:MM:SS, 收到 {since!r}")
    res = {src: pull_flash(src, path, since=since) for src in FLASH}
    con = _conn(path)
    try:
        _note_pull(con)
    finally:
        con.close()
    for src in FLASH:
        print(f"[news] {_flash_line(src, res[src])[0]}")
    return res


def _day(ts) -> str:
    """显示用: 午夜零点的时间只写日期(官方宏观的发布时间都是零点)"""
    return ts[:-9] if ts and ts.endswith(" 00:00:00") else (ts or "--")


def _mn_days(path=None) -> int:
    """major_news已覆盖日数(驱动轮间进展度量)"""
    return len(days_done(SRC_MN, path))


def _driver_heartbeat(on=True):
    """任务运行中心心跳登记(外部进程视角可见; on=False清除)"""
    try:
        import json as _j
        import time as _t
        f = BASE.parent / "data" / "task_heartbeat.json"
        beats = {}
        if f.exists():
            try:
                beats = _j.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                pass
        beats["news_driver"] = _t.time() if on else 0
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(_j.dumps(beats, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def run_rounds(deadline_min: float = 720, start: str = "20180601",
               end: str = None, path=None) -> bool:
    """D1-28新闻回补: 限频自适应驱动 — run()至限频→指数退避→续传, 直至完成/截止/连续空轮

    限频窗口语义不明(官方口径40次/天, 实测与夜间链共享预算burst即触发,
    非整点滚动) → 不假设重置时刻: 退避5→10→20→40→60min封顶探测恢复;
    有进展即重置退避; 空轮容忍随截止时长放大(长驱动可等到日内/午夜
    窗口恢复, 60min退避下探测成本仅1次/小时), 短驱动快速退出防空转。
    """
    t0 = time.time()
    empty, backoff = 0, 5 * 60
    bail = max(MAX_EMPTY_ROUNDS, int(deadline_min // 60) + 1)
    try:
        _driver_heartbeat(True)                    # 心跳续期(任务运行中心可见)
        while time.time() - t0 < deadline_min * 60:
            _driver_heartbeat(True)
            before = _mn_days(path)
            r = run(start, end, path, tail=False)   # 轮尾快讯/汇总只做一次(退出前)
            if r is True:
                print(f"[news] ✓ 全史回补完成 ({time.time()-t0:.0f}s)")
                return True
            if _mn_days(path) > before:            # 本轮有新覆盖日 → 重置退避
                empty, backoff = 0, 5 * 60
                print(f"[news] 本轮有进展, 立即续传下一轮")
                continue
            empty += 1
            if empty >= bail:
                print(f"[news] 连续{empty}轮零进展(配额窗口未恢复), 驱动退出"
                      f" — 断点已保存, 稍后重跑或等夜间渐进10日/天")
                return False
            print(f"[news] 限频未恢复, 退避{backoff//60}min后重试"
                  f" (空轮{empty}/{bail})", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60 * 60)
        _driver_heartbeat(False)
        print(f"[news] 截止{deadline_min:.0f}min到, 驱动退出(断点已保存, 重跑续传)")
        return False
    finally:
        refresh_em(path)                           # 驱动收尾: 增量+汇总各一次
        _summary(path)


def _summary(path=None):
    con = _conn(path)
    rows = con.execute(
        "SELECT src, COUNT(*), MIN(substr(pub_time,1,10)), MAX(substr(pub_time,1,10)), "
        "COUNT(DISTINCT substr(pub_time,1,10)) FROM news_raw GROUP BY src").fetchall()
    con.close()
    for src, n, lo, hi, nd in rows:
        print(f"[news] 库存 {src}: {n}行 / 覆盖{nd}日 ({lo}~{hi})")


def sync_map(path=None, con=None) -> dict:
    """同步区间图(数据管理页的新闻卡): 每源 行数 / 覆盖日数 / 起止 / 中文名。
    给了 con 就用它、不关它(页面接口传只读连接: Web 进程里不建表、不拿写锁)"""
    own = con is None
    con = _conn(path) if own else con
    try:
        rows = con.execute(
            "SELECT src, COUNT(*), MIN(substr(pub_time,1,10)), "
            "MAX(substr(pub_time,1,10)), COUNT(DISTINCT substr(pub_time,1,10)) "
            "FROM news_raw GROUP BY src").fetchall()
    finally:
        if own:
            con.close()
    rows.sort(key=lambda r: (SRC_MN, *FLASH).index(r[0]) if r[0] in NAME else 99)   # 官方宏观在前, 与 summary_lines 同序
    return {src: {"rows": n, "days": nd, "first": lo, "last": hi, "name": NAME.get(src, src)}
            for src, n, lo, hi, nd in rows}


def main():
    ap = argparse.ArgumentParser(description="宏观新闻抓取(D1-28 N1)")
    ap.add_argument("--start", default="20180601")
    ap.add_argument("--end", default=None)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--clean", action="store_true",
                    help="存量清洗: news_raw/macro_events超长标题(快讯体)两侧同步")
    ap.add_argument("--deadline-min", type=float, default=None,
                    help="驱动模式: 限频自适应多轮回补直至完成/截止(分钟)")
    ap.add_argument("--catch-up", metavar="TIME", default=None,
                    help="维护: 把三路快讯往前补到这个时刻为止(YYYY-MM-DD HH:MM:SS), 用来补历史的空洞")
    a = ap.parse_args()
    if a.refresh:
        refresh()
    elif a.clean:
        clean_existing()
    elif a.catch_up:
        catch_up(a.catch_up)
    elif a.deadline_min:
        run_rounds(a.deadline_min, a.start, a.end)
    else:
        run(a.start, a.end)
    return 0


if __name__ == "__main__":
    sys.exit(main())
