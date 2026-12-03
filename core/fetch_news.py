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
次日 7 点整段是空洞)。所以增量会往前翻页补齐(pull_flash; 哪些时间取过记在 news_cov 里,
没补完的缺口下一次从缺口那儿接着补)。接口只留最近若干条(新浪 1 万条、同花顺三十天),
比这还早的空洞补不回来。按页号翻的两路(新浪 / 同花顺)两页交界处偶尔会漏一条: 每隔几天把最近的
重新取一遍(refresh → _rescan_window), 以前的拉取漏掉的用 --catch-up … --refetch 补。
下游的 AI 分析每次只处理 100 条, 积压会越来越多 — 见 CATCH_UP 上面的说明。

用法: python fetch_news.py [--start 20180601] [--refresh] [--deadline-min 720]
      python fetch_news.py --catch-up "2026-11-27 08:00:00"     # 维护: 把三路快讯往前补到这个时刻(补历史的空洞)
      python fetch_news.py --catch-up                           # 维护: 补到库里最早的一条为止(接口还给得出来的都取回来)
      python fetch_news.py --catch-up "2026-11-27 08:00:00" --refetch     # 维护: 这个时刻之后的重新取一遍(补回翻页时交界处漏掉的)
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
    # 三路快讯的覆盖记录: 每个来源「取到过的时间段」[lo 最早一条, hi 最新一条], 段与段之间就是还没取到的缺口
    # (见 pull_flash)。kind: ok = 真的取到过; guessed = 推定的(老库已有的行, 里面可能藏着空洞), 每个来源最多一条。
    # 只给抓取链自己用: 页面接口用只读连接打开老库时这张表可能还没有, 不去读它
    con.execute("CREATE TABLE IF NOT EXISTS news_cov("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, src TEXT NOT NULL, lo TEXT NOT NULL, hi TEXT NOT NULL, "
                "kind TEXT NOT NULL DEFAULT 'ok')")
    con.execute("CREATE INDEX IF NOT EXISTS idx_news_cov_src ON news_cov(src, lo)")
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


def _stamp_pull(con, key="last_pull", value=None):
    """记下「最近一次拉取」的时刻: refresh() / catch_up() 走完时在自己的连接上调一次(经 _note_pull)。
    不能拿 MAX(news_raw.fetched_at) 当它 — 那是最近一次有新行入库的时刻, 一次全是 +0 行的成功拉取不会让它变。
    key / value: 记在别的笔上、记别的时刻用(某一路快讯上一次重取的时刻, 见 _rescan_window); 不给就是 last_pull = 现在"""
    con.execute("INSERT INTO news_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value or _now()))
    con.commit()


def _note_pull(con, key="last_pull"):
    """_stamp_pull 加上兜底: 写不进去(库被锁 / 磁盘满)只是卡片上少一项 — 不能让一次已经完成的拉取变成失败,
    更不能让它挡住更新链后面的 AI 分析"""
    try:
        _stamp_pull(con, key)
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


_RESCAN_MAX_DAYS = 30            # 上一次重取隔得太久(电脑一直休眠 / 放假)时, 最多从那时候起重取这么多天


def _rescan_window(src, now, path=None):
    """这一路的快讯到不到定期重取的时候了(重取几天见 FEEDS 的 rescan_days; 为什么重取见 pull_flash 的 refetch)。
    now = 现在的时刻('YYYY-MM-DD HH:MM:SS')。到了 → 从哪个时刻起重取; 还没到 → None。这一趟重取的范围就是
    [返回的时刻, now]。

    每一路隔 rescan_days − 1 天重取一次: 比重取的范围短一天, 前后两趟的范围才有重叠 — 哪一条都至少被重取过一遍。
    上一趟隔得太久(电脑休眠 / 放假, 中间没有拉取过): 从上一趟的时刻起, 不然夹在中间的那几天的条目再没有机会重取
    (平时的拉取只取最新一页); 最多往回 _RESCAN_MAX_DAYS(同花顺也只留三十天)。
    上一次重取的时刻记在 news_meta(last_rescan:<来源>), 记的必须是算范围用的那个 now: 记成走完的时刻的话,
    重取的那几分钟里发布的条目下一趟就够不着了"""
    import datetime as dt
    at = dt.datetime.strptime(now, _TS)
    days = dt.timedelta(days=FEEDS[src]["rescan_days"])
    con = _conn(path)
    try:
        row = con.execute("SELECT value FROM news_meta WHERE key=?", (f"last_rescan:{src}",)).fetchone()
    finally:
        con.close()
    if row is not None:
        try:
            last = dt.datetime.strptime(row[0], _TS)
        except ValueError:                                # 记下来的不是 19 位的时刻(不该有): 当作没重取过
            last = None
        if last is not None:
            if at - last < days - dt.timedelta(days=1):
                return None
            days = max(days, min(at - last, dt.timedelta(days=_RESCAN_MAX_DAYS)))
    return (at - days).strftime(_TS)


def _refetched(r: dict) -> bool:
    """pull_flash(refetch=True) 的结果: 这一趟重取做完没有 — 翻到了起点, 或者接口没有更早的了。
    「接口没有更早的了」要这一次翻到的底确认过才算(在 lost 里: 两次拉取都翻到了它, 或者是新浪封顶那种按条数算出来的,
    见 _set_floor): 翻到接口回空就停、可这个底只见过一次的, 可能只是接口一时的毛病, 不算做完。
    中途出错、到了页数上限的也不算: 不记时刻, 下一次拉取接着重取"""
    return not r.get("error") and (r.get("joined", True) or any(hi == r.get("bottom") for _lo, hi in r.get("lost") or []))


def _note_rescan(con, src, at):
    """记下这一路快讯上一次重取的时刻(算范围用的那个时刻 at)。写不进去只是下一趟再多重取一遍 —
    不能让它把一次已经完成的拉取变成失败"""
    try:
        _stamp_pull(con, f"last_rescan:{src}", at)
    except sqlite3.Error as e:
        con.rollback()
        print(f"[news] 记「{NAME[src]}上次重取」的时刻失败: {e}")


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
# 接口每次只回「最新一页」。实测 2026-11-30 ~ 12-02:
#   东财   每页固定 200 条(pageSize 再大也只给 200)。往前翻靠响应里回的游标 sortEnd = 本页最早一条的 realSort,
#          realSort 就是发布时刻的 unix 秒 × 1e6 + 微秒 — 所以游标也能由时间算出来, 跳到任意时刻往回翻都行
#          (2025-06 的也取得到); 顺着游标连翻 60 页以上也没问题
#   新浪   page_size 最大 100(再大退回 10 条), 按页号翻; 只留最近 1 万条 — 第 100 页封顶, 再往后翻回来的还是这一页(约六天)
#   同花顺 pagesize 最大 100(再大退回 20 条), 按页号翻; 留最近三十天 — 12-02 实测最后一页有数据的是第 126 页
#          (约 1.26 万条, 最早 11-02 08:55), 再往后回空页
# 地址、参数、字段与 akshare 的 stock_info_global_* 同源(原先经 akshare 调: 东财 200 条、新浪 / 同花顺各 20 条, 都只取第 1 页)。
# 新浪的量很大(每小时 50 ~ 140 条, 一天近 2000 条)。

_EM_URL = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
_SINA_URL = "https://zhibo.sina.com.cn/api/zhibo/feed"
_THS_URL = "https://news.10jqka.com.cn/tapp/news/push/stock"
FEEDS = {
    # max_pages:   增量拉取一次最多请求几页。电脑一休眠就是十几个小时, 醒来后的第一次拉取要把这段补齐:
    #              东财 200 条 × 30 页约二十天; 新浪 100 条 × 100 页就是接口留的全部; 同花顺 100 条 × 130 页够翻到它回空页
    # keep:        接口还留着的条数, 按条数封顶的接口才有(12-02 实测: 新浪正好 1 万条封顶)。一段缺口上面积着的行数到了它,
    #              这一段就补不回来了(行数会略少于接口的排名, 见 _seek_key)。
    #              同花顺不设: 它按时间留三十天, 条数随行情冷热变(12-02 量是 12,600 条, 12-03 是 12,654 条) — 按条数卡的话
    #              排在后面的那几百条明明取得到却被说成「补不回来」; 翻到它回空页才算到底
    # rescan_days: 定期把最近这么多天重新取一遍(refresh → _rescan_window): 按页号翻的接口(新浪 / 同花顺)两页交界处
    #              偶尔会漏一条, 重取一遍就补上了(见 pull_flash 的 refetch)。每路隔 rescan_days − 1 天重取一次, 比重取的
    #              范围短一天, 前后两趟的范围才有重叠。新浪只留约六天, 所以只重取五天
    SRC_EM: {"max_pages": 30, "rescan_days": 7},
    SRC_SINA: {"max_pages": 100, "keep": 10000, "rescan_days": 5},
    SRC_THS: {"max_pages": 130, "rescan_days": 7},
}
# 增量要不要往前翻页, 把两次拉取之间超过一页的快讯补齐。2026-12-02 起默认打开(用户决定: 不补的话有数据缺失 —
# 那之前每次只取最新一页: 东财 200 条, 新浪 / 同花顺各 20 条, 电脑一休眠, 中间的就漏了)。哪些时间取过记在
# news_cov 里(见 pull_flash): 补不完的缺口下一次从缺口那儿接着补, 不用从最新一页一路重翻。
# 下游: 补进来的每一行都排进 AI 分析的队列, 而 core/analyze_news.auto_analyze 每次只分析 100 条(各来源轮着挑) —
# 三路全开一天进来的远不止 100 条, 积压只会越来越多。
CATCH_UP = True
_PUB_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?")
_TIME_SUFFIX = re.compile(r"(?:\.\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?")     # 19 位之后允许的: 毫秒 / 时区一类的后缀


def _norm_time(s) -> str | None:
    """时间串 → 'YYYY-MM-DD HH:MM:SS'; 认不出返回 None。只给到分钟的(接口或 --catch-up 的参数)补上秒:
    库里的时间和比较都按 19 位算 — 按字符串比的话 '…08:00:00' <= '…08:00' 为假。
    19 位之后带毫秒 / 时区后缀的截掉(按接口给的那个时刻算, 不换算时区); 别的形式(ISO 的 T 分隔)算认不出。
    取值也得是真的时刻: 13 月 45 日、25:99:59、平年 2 月 29 日这种格式对、日历上没有的, 同样算认不出 —
    留着它的话「接上了没有」和「最新一条」都会被它带偏"""
    s = str(s or "").strip()
    if len(s) > 19:                                    # 19 位之后带毫秒 / 时区后缀的截掉(按接口给的那个时刻算, 不换算时区)
        if not _TIME_SUFFIX.fullmatch(s[19:]):
            return None
        s = s[:19]
    if not _PUB_RE.fullmatch(s):
        return None
    s = s if len(s) == 19 else s + ":00"
    import datetime as dt
    try:
        dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return s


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


_FLUSH_EVERY = 10              # 往前翻页时每取几页写一次库: 中途断了(断网 / Ctrl-C), 已经取到的也在库里, 下一次从断的地方接着补
_ASKS_PER_PAGE = 2              # 一次拉取的请求总数上限 = 页数上限 × 它(落空后再要一次的那一回不计页数, 所以是两倍); 见 pull_flash
_TS = "%Y-%m-%d %H:%M:%S"


def _newest(rows):
    pubs = [r["pub"] for r in rows if r["pub"] and r["title"]]
    return max(pubs) if pubs else None


def _cov_rows(con, src) -> list:
    """这个来源的覆盖记录 [(最早一条, 最新一条, 类别), …], 按时间排好。
    类别 "ok" = 真的取到过(顺着接口一页一页翻下来的); "guessed" = 推定的 — 这张表之前没有的库第一次用的时候,
    把库里已有的行当成取到过的(那时每次只取最新一页, 这中间其实可能藏着空洞)。推定的每个来源最多一条。
    (「接口的底」另记一笔, 不在这里: 见 _floor)"""
    return [tuple(r) for r in con.execute(
        "SELECT lo, hi, kind FROM news_cov WHERE src=? AND kind<>'floor' ORDER BY lo, kind", (src,))]


def _cov_touches(a_hi, b_lo) -> bool:
    """a 段的最后一条和 b 段的第一条之间还放得下别的条目吗(时间精确到秒: 相隔不超过一秒就是挨着的)"""
    if b_lo <= a_hi:
        return True
    import datetime as dt
    try:
        return dt.datetime.strptime(b_lo, _TS) - dt.datetime.strptime(a_hi, _TS) <= dt.timedelta(seconds=1)
    except ValueError:
        return False


def _spans(cov) -> list:
    """覆盖记录(不分类别)按时间并起来的时间段 [(最早一条, 最新一条), …]: 重叠的、挨着的并成一段 — 段与段之间就是还没取到的地方"""
    out = []
    for lo, hi in sorted((lo, hi) for lo, hi, _kind in cov):
        if out and _cov_touches(out[-1][1], lo):
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def _cov_bootstrap(con, src):
    """这张表之前没有的库第一次用: 把库里已有的行推定为取到过的(从最早一条到最新一条算一段)。
    增量拉取只补最新一条之后的, 推定里面藏着的空洞不管; 要补就用维护命令 --catch-up(见 _cov_unguess)"""
    if _cov_rows(con, src):
        return
    row = con.execute("SELECT MIN(pub_time), MAX(pub_time) FROM news_raw WHERE src=?", (src,)).fetchone()
    if row and row[0]:
        con.execute("INSERT INTO news_cov(src, lo, hi, kind) VALUES(?,?,?,'guessed')", (src, row[0], row[1]))


def _cov_unguess(con, src, since):
    """维护命令: 推定的那一段, since 之后就不再推定了(这一段要重新取一遍); 比 since 早的还留着。
    真取到过的记录不动 — 上一次维护命令取到一半中断了, 已经取到的那几段还是作数的, 接着补就行"""
    for lo, hi, kind in _cov_rows(con, src):
        if kind != "guessed":
            continue
        if lo >= since:
            con.execute("DELETE FROM news_cov WHERE src=? AND lo=? AND hi=? AND kind='guessed'", (src, lo, hi))
        elif hi > since:
            con.execute("UPDATE news_cov SET hi=? WHERE src=? AND lo=? AND hi=? AND kind='guessed'", (since, src, lo, hi))


def _holes(spans) -> list:
    """已取过的各段之间的空档, 新→旧 → [(下沿 = 下面那段的最新一条, 上沿 = 上面那段的最早一条), …]。
    最上面一段(已取到的最新一条之后)不在这里: 它单独算 — 下沿 = 已取到的最新一条, 没有上沿"""
    return [(spans[i - 1][1], spans[i][0]) for i in range(len(spans) - 1, 0, -1)]


def _seek_key(src, top, n_above, size):
    """缺口在已取过的数据中段时, 从哪里开始往回翻才能落到缺口上 — 不用从最新一页一路翻下来。
    top = 缺口上面那段最早一条的时间; n_above = 这一条(含)之后入库的行数 ≈ 它在接口里的排名(见 pull_flash 里怎么数的)。
    东财: 游标能由时间算出来(unix 秒 × 1e6 + 微秒), 多加一秒把 top 这一秒本身也包含进来 — 按时间跳, 落点准。
    新浪 / 同花顺: 按页号翻, 页号 ≈ 缺口上沿之后的行数 ÷ 页长。这只是个估计: 入库时跨来源按「同日同标题」
    去重, 别的来源已经存过的条目这个来源就不再存, 所以行数会比接口里实际的排名少(12-02 实测新浪少了百分之几)。
    往回收半页是给「行数偏多」留的余量(宁可不跳过缺口的头几条); 偏少的话落点比缺口新, 接着顺着往下翻就是
    (见 pull_flash); 落点整页都比缺口还早的话那一页不算, 往新的一页重来; 落点那一页是空的(估过了头)也是一页页往新退"""
    if src == SRC_EM:
        import datetime as dt
        return str(int(dt.datetime.strptime(top, _TS).timestamp() * 1_000_000) + 1_000_000)
    return max(1, (max(n_above, 0) - size // 2) // size + 1)


def _floor(con, src):
    """接口还给得出来的最早一条 — 确认过的才算(见 _set_floor)。
    比它还早的缺口就再也不去要了 — 不然每一次拉取都要翻到接口的底才发现够不着。
    没记过 / 只见过一次、还没确认 → None"""
    row = con.execute("SELECT lo FROM news_cov WHERE src=? AND kind='floor'", (src,)).fetchone()
    return row[0] if row and row[0] else None


def _set_floor(con, src, t, certain: bool = False):
    """翻到接口的底了: 记下还给得出来的最早一条。floor 那一笔: lo = 确认过的底(没有就空着), hi = 只见过一次、还没确认的底(没有就空着)。
    「到底了」和「接口一阵抽风连着回两个空页 / 一个空游标」从返回上看一模一样, 而底只往新的方向挪、记错了改不回来 —
    只凭一次就把缺口判成补不回来的话, 接口恢复以后也再不会去要它。所以不管是第一次见到底, 还是底比确认过的往新的方向挪了,
    都要两次拉取都翻到了才算数(第二次不早于第一次: 接口按时间 / 条数往前留, 底只会越来越新); 这中间那一段缺口留在缺口里, 下一次拉取接着要。
    这回见到的底比上一次见到的还早: 上一次多半是一时的毛病, 以这回为准(还是不算确认)。比确认过的底还早的不采信。
    certain=True: 这个底不是凭一次回空推出来的, 是确定的(新浪翻到了它留着的条数封顶) — 不用再确认。
    这张表之前记下的底是 lo = hi(那时逐条核对过接口): 就是确认过的、没有待确认的"""
    row = con.execute("SELECT id, lo, hi FROM news_cov WHERE src=? AND kind='floor'", (src,)).fetchone()
    if row is None:
        con.execute("INSERT INTO news_cov(src, lo, hi, kind) VALUES(?,?,?,'floor')", (src, t if certain else "", "" if certain else t))
        return
    firm, seen = row[1], ("" if row[2] == row[1] else row[2])
    if certain:
        firm, seen = (t if t > firm else firm), ""
    elif firm and t <= firm:
        return                                   # 比确认过的底早: 不采信
    else:
        twice = bool(seen) and t >= seen         # 这是不是第二次见到(不早于上一次见到的)
        firm, seen = (t if twice else firm), ("" if twice else t)
    con.execute("UPDATE news_cov SET lo=?, hi=? WHERE id=?", (firm, seen, row[0]))


def _floor_correct(con, src, oldest):
    """这一次取到了比记下的底还早的条目 — 铁证: 那个底是假的(接口一时的毛病被当成了「到底」), 划掉, 以后重新记(又是两次才算)。
    待确认的底不划掉的话它一直留着: 隔一阵接口再抽风一次, 见到的底不早于它, 两次「见到」就凑成了一次确认(评审发现)。
    确认过的底(也可能是两次抽风凑出来的)不划掉的话, 比它早的缺口一直被判成补不回来 — 可库里明明有比它早的行
    (定期复查从最新一页重取, 会取到)。只有这一次翻过的页里最早的那一条比它早才算: 够不着的缺口本来就不会去翻, 翻不到那儿"""
    row = con.execute("SELECT id, lo, hi FROM news_cov WHERE src=? AND kind='floor'", (src,)).fetchone()
    if row is None:
        return
    firm, seen = row[1], ("" if row[2] == row[1] else row[2])
    if seen and oldest < seen:
        seen = ""
    if firm and oldest < firm:
        firm = ""
    if (firm, seen) != (row[1], "" if row[2] == row[1] else row[2]):
        con.execute("UPDATE news_cov SET lo=?, hi=? WHERE id=?", (firm, seen, row[0]))


def _write_pages(path, src, rows, ranges, stamp, floor=None, floor_certain=False, oldest=None) -> dict:
    """把取到的写进库: 覆盖记录(ranges: 这一串串翻过的页各覆盖的时间段)+ 行 + 接口的底(floor), 写完就提交 —
    之后还要去调接口, 写锁不能握着(见 tests/test_db_lock_across_io.py)。覆盖记录是读-改-写, 和写行放在同一个写事务里:
    两个进程同时给同一个来源记一段也不丢 → {"added", "fetched"}
    oldest: 这一串翻过的页里最早的一条(给 _floor_correct: 取到了比记下的底还早的条目, 那个底划掉 — 和行、底记在同一个事务里)"""
    if not rows and not ranges and floor is None and oldest is None:
        return {"added": 0, "fetched": 0}
    con = _conn(path)
    try:
        con.execute("BEGIN IMMEDIATE")
        if ranges:
            cov = _cov_rows(con, src)
            ok = [(lo, hi, "ok") for lo, hi, kind in cov if kind == "ok"] + [(lo, hi, "ok") for lo, hi in ranges]
            con.execute("DELETE FROM news_cov WHERE src=? AND kind<>'floor'", (src,))
            con.executemany(
                "INSERT INTO news_cov(src, lo, hi, kind) VALUES(?,?,?,?)",
                [(src, lo, hi, "ok") for lo, hi in _spans(ok)]
                + [(src, lo, hi, "guessed") for lo, hi, kind in cov if kind == "guessed"])
        if oldest is not None:
            _floor_correct(con, src, oldest)            # 先划掉记错的底, 再记这一次见到的(这次见到的就是最早的那一条: 算「见过一次」)
        if floor is not None:
            _set_floor(con, src, floor, certain=floor_certain)
        got = _store_rows(con, src, rows, stamp) if rows else {"added": 0, "fetched": 0}
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()
    return got


def pull_flash(src: str, path=None, since=None, max_pages=None, refetch=False) -> dict:
    """一路快讯的增量: 取最新一页; 两次拉取之间发布的超过一页时往前翻页, 翻到接上库里已取过的为止(有页数上限)。
    哪些时间取过记在 news_cov(每个来源几段 [最早一条, 最新一条]); 还没取过的 = 最新一段之后 + 各段之间的空档,
    按新→旧逐段补。缺口在已有数据的中段时直接跳到缺口那儿往回翻(见 _seek_key), 不从最新一页一路翻下来 —
    上一次翻到页数上限、或者中途出错没补完的时候, 这样才补得到, 也不浪费请求。
    翻到接口的底(封顶 / 空页 / 空游标)就记下「接口还给得出来的最早一条」: 比它还早的缺口是补不回来的, 以后不再去要 —
    但这个底要两次拉取都翻到才算数(见 _set_floor): 只凭一次, 接口一阵抽风就会把一段缺口永远判成补不回来。
    接口调用之间不握写锁: 每取 _FLUSH_EVERY 页写一次库(行; 覆盖记录等一串翻完再记, 写完就提交)。

    since: 维护命令用(catch_up): since 之后的覆盖记录作废、重新取一遍, 一直取到 since(或者接口没有更早的了)。
    max_pages: 这一次最多请求几页(缺省 FEEDS[src]["max_pages"])。
    refetch=True(要和 since 一起给): 不看已有的覆盖记录, 从最新一页顺着翻到 since 为止, 取到的并进去 —
      「把 since 之后的重新取一遍」。已有的记录不动: 结果和先作废再取一样, 中途断了也不会留下缺口。
      为什么要重取: 按页号翻的接口(新浪 / 同花顺)两次请求之间要是撤掉了条目, 后面的都往前挪一位,
      两页交界处的那一条就被跳过了(12-03 实测: 1 万条里漏了 1 条)。交界落在哪儿是随机的, 隔一段时间
      重取一遍, 上一轮漏的就在这一轮补上。东财按时间跳转 / 按游标翻, 没有这个问题, 重取只是顺手。
    → {added 入库行数, fetched 接口给的有效行数, raw 接口给的行数(含没有标题 / 时间认不出、被丢掉的),
       pages 取到了几页(空页第一次落空、还没确认的那一回不计: 页数是给「往前翻了几页」和页数上限用的), oldest 这次取到的最早一条,
       before 这次要接上的时刻(已取到的最新一条; since 给了且比它早, 就是 since),
       reached 这次接上了哪一段的下沿(往前翻补齐了中段的空档时, 比 before 更早),
       latest 入库后这个来源最新的一条, error None | 失败原因,
       joined True = 这次该补的、补得回来的都补上了(False = 还有没接上的: 出错 / 到了页数上限 / 接口没有更早的了),
       gaps 还空着、还补得回来、下一次接着补的时间段 [(下沿, 上沿), …](上沿 None = 最新一段之后);
             翻到接口的底、剩下的够不着的在 lost 里, 不在这里
       lost 补不回来的时间段(比接口留着的还早 — 接口的底确认过, 或者缺口上面积着的行数到了接口留着的条数), bottom 这次翻到的
             接口的底(翻到底的时候才有; 只见过一次的还不算数, 这一段留在 gaps / below 里, 下一次接着要),
       below 维护命令要补到 since 为止、since 比库里最早取到的一条还早的时候, 「since ~ 最早一条」是最后要补的一段:
             没补完时是 (since, 这次补到的最早一条), 其余时候 None}"""
    raw_since = since
    since = _norm_time(since) if since is not None else None
    if since is None and raw_since is not None:
        raise ValueError(f"since 应为 YYYY-MM-DD HH:MM:SS, 收到 {str(raw_since).strip()!r}")
    if refetch and since is None:
        raise ValueError("refetch 要和 since(重新取的起点)一起给")
    out = {"added": 0, "fetched": 0, "raw": 0, "pages": 0, "oldest": None, "before": None, "reached": None,
           "latest": None, "error": None, "joined": True, "gaps": [], "lost": [], "bottom": None, "below": None}
    chase = CATCH_UP or since is not None                # 要往前翻: 开关打开了, 或者是维护命令
    size = 100 if chase else 20
    feed = FEEDS[src]
    keep, by_page = feed.get("keep"), src != SRC_EM
    budget = max(1, feed["max_pages"] if max_pages is None else int(max_pages))
    con = _conn(path)
    try:
        if since is None:
            _cov_bootstrap(con, src)
        elif not refetch:
            _cov_unguess(con, src, since)
        spans = _spans(_cov_rows(con, src))
        floor = _floor(con, src)
        if refetch:
            # 重新取一遍: 从最新一页顺着翻到 since, 已有的覆盖记录不动(见函数说明)
            out["before"] = since
            holes = []
        else:
            # 最上面一段的下沿 = 已取到的最新一条; 还没有任何覆盖记录的时候: 维护命令给了 since 就以它为下沿, 增量拉取就没有下沿
            out["before"] = (spans[-1][1] if spans else None) or since
            # 要补的缺口(最上面一段之外): 已取过的各段之间的空档(新→旧); 维护命令要求补到 since 为止, 已取到的最早一段
            # 比 since 晚的话, since 到那一段之间也是一段缺口
            holes = _holes(spans)
            if chase and since is not None and spans and since < spans[0][0]:
                holes.append((since, spans[0][0]))
        # 每一段从哪里往回翻(最上面一段从第一页顺着翻); 补不回来的段记成 False, 不去要:
        # 上沿比「接口的底」还早, 或者它上面积着的行数已经到了接口留着的上限。
        # 「上面积着的行数」数的是缺口上沿那一条(含)之后入库的行 ≈ 上沿在接口里的排名; 缺口里面以前写进去、却没记覆盖的行不算 —
        # 那些行多半早就不在接口的排名里(撤走了 / 别的来源去重掉了), 算进去会把够得着的缺口判成补不回来, 估出来的页号也偏旧
        plan = [(out["before"], None, None)]
        for lo, hi in (holes if chase else []):
            n = con.execute("SELECT COUNT(*) FROM news_raw WHERE src=? AND pub_time>=?", (src, hi)).fetchone()[0]
            gone = (floor is not None and hi <= floor) or (keep is not None and n >= keep)
            plan.append((lo, hi, False if gone else _seek_key(src, hi, n, size)))
        con.commit()
    finally:
        con.close()

    # rows: 取到了还没写库的; run: 正在翻的这一串页覆盖的时间段 [最早一条, 最晚一条](一串翻完记一段, 进 ranges)。
    # 同一串里相邻的两页在接口那儿是紧挨着的: 中间哪怕隔了几个小时(夜里没新闻)也没有漏掉的条目, 所以按「串」记成一段,
    # 不按每页自己的时间范围记。跳过去开始的那一串, 上沿 = 跳过去的那个时刻(接口在这一刻之前还能给的全在这一页里了)
    stamp, rows, ranges, run, writing = _now(), [], [], None, False

    def close_run():
        nonlocal run
        if run is not None and run[0] <= stamp:        # 时间在未来的那一头不算取到过
            ranges.append((run[0], min(run[1], stamp)))
        run = None

    def jumping(cur):
        """plan[cur] 这一段要不要「跳过去」(循环开头判断; 接上之后问「下一轮会不会跳」也问它, 两处必须是同一个答案 —
        答「跳」而没跳的话, 接上时游标不往前走, 同一页会被再要一遍):
        已经经过了(手里的最早一条不比缺口上沿晚)不跳; 估出来的页号不比手里这页更旧也不跳 — 页号只数库里的行, 刚取到的那几页
        还没入库, 上面积了几页新的、最新那一两页下面就是缺口的时候, 估出来的页号落回刚取过的几页里, 跳过去等于回头再取一遍"""
        hi_b, seek = plan[cur][1], plan[cur][2]
        return not (out["oldest"] is not None and out["oldest"] <= hi_b) and not (by_page and int(seek) <= int(key))

    pager, key, cur, prev, sought, fresh = _PAGERS[src], ("" if src == SRC_EM else 1), 0, None, -1, False
    empty, asks, certain = False, 0, False             # certain: 这一下翻到的「接口的底」是不是确定的(见 _set_floor)
    try:
        # 请求总数另有一条硬上限(页数上限 × _ASKS_PER_PAGE)。正常情况下用不到它: 落空的那一回之后紧跟的一次一定计页数,
        # 请求次数最多是页数的两倍 — 翻页的判断万一有漏洞停不下来, 也不能拿着接口一直请求下去
        while cur < len(plan) and out["pages"] < budget and asks < _ASKS_PER_PAGE * budget:
            lo_b, hi_b, seek = plan[cur]
            if seek is False:                          # 补不回来的一段: 跳过
                cur += 1
                continue
            if seek is not None and sought != cur and jumping(cur):
                # 缺口在已取过的数据中段, 而且翻到这儿的那几页还没经过它: 从缺口那儿重新开始翻(见 _seek_key)。
                # 每一段只跳这一次 — 跳过去的落点比缺口新的时候, 接着顺着往下翻就是, 不能每一轮都再跳回去。
                # 已经经过了的(刚接上那段再往下的空档)也不用跳: 相邻两段之间本来就是挨着的; 估出来的页号不比手里这页更旧也不跳(见 jumping)
                close_run()
                key, prev, fresh = seek, None, True    # fresh: 接下来取到的那一页是跳过去的落点(还没被接受)
            sought = cur
            if keep is not None and by_page and (int(key) - 1) * size >= keep:
                out["bottom"] = out["oldest"]           # 再往后的页号接口根本不给(回的还是封顶的那一页): 不去要
                certain = True                          # 这个底是按接口留着的条数算出来的, 不是凭一次回空推出来的
                break
            asks += 1
            try:
                got, nxt = pager(key, size)
            except Exception as e:                     # noqa: BLE001   接口失败: 记下原因, 已取到的照常入库
                out["error"] = (f"第 {out['pages'] + 1} 页没取到: " if out["pages"] else "") + f"{type(e).__name__}: {str(e)[:120]}"
                break
            out["pages"] += 1
            out["raw"] += len(got)
            rows.extend(got)
            part, top = _oldest(got), _newest(got)
            if part is None:
                if fresh and by_page and key > 1:
                    # 跳过去的落点那一页是空的: 页号是按缺口下沿之后的行数估的, 库里的行比接口现在的排名多出好几页(接口撤掉过
                    # 很多条)才会估过了头 — 缺口其实还在前面的页里, 往新一页页退回去找。退的时候不用再要一次确认: 空页上不记任何东西
                    key, prev = key - 1, None
                    continue
                # 空页 / 一条能用的都没有: 多半是接口给的就到这儿了 — 也可能只是一时的毛病。同一页再要一次确认:
                # 还是空的才算到底(才记「接口的底」— 记错了的话, 比它早的缺口会被一直当成补不回来); 这次有内容就接着翻
                if not empty:
                    empty = True
                    out["pages"] -= 1                     # 这一回不算「请求了一页」: 页数是给「往前翻了几页」和页数上限用的,
                    if got:                           # 这一次给的条目不计(同一页再要一次, 不能算成两倍)
                        out["raw"] -= len(got)
                        del rows[len(rows) - len(got):]
                    continue
                # 落点那一页连着两次都是空的(接口正好在抽风): 这时候手里的「最早一条」是上面几页的, 不能当接口的底 —
                # 底只往新的方向挪, 记错了改不回来。当作这一段这一回没补成
                out["bottom"] = None if fresh else out["oldest"]
                break
            empty = False
            if prev == (len(got), part, top):
                # 再往后翻, 回来的还是同一页。按页号翻到这儿是接口封顶了(页号已经到了接口留着的上限, 后面不会再有别的页);
                # 东财是游标不往前走 — 多半是接口一时的毛病, 不当成「到头了」(不说补不回来, 也不记接口的底): 这一段留作缺口, 下一次再试。
                # 这一回不算「请求了一页」(页数是给「往前翻了几页」和页数上限用的), 条目也不重复计: 同一页要了两次, 不能算成两倍
                out["pages"] -= 1
                out["raw"] -= len(got)
                del rows[len(rows) - len(got):]
                if by_page and keep is not None and int(key) * size >= keep:
                    out["bottom"] = part              # 封顶的那一页: 到这儿为止(按条数算出来的, 是确定的)
                    certain = True
                break
            if fresh and hi_b is not None and by_page and key > 1 and top < hi_b:
                # 跳过去的落点整页都比缺口的上沿还早(页号估偏旧了): 缺口上面那一段还没取到, 这一页不算数,
                # 往新的一页重来 — 不然「接上了」是假的, 缺口被盖在覆盖记录底下。
                # 只对落点那一页看: 这一串顺着往下翻的后几页本来就比缺口上沿早
                key, prev = key - 1, None
                continue
            fresh = False
            prev = (len(got), part, top)
            if run is None:
                run = [part, max(top, hi_b) if seek is not None else top]
            else:
                run[0] = min(run[0], part)
            out["oldest"] = part
            if lo_b is not None and part <= lo_b:
                cur += 1                              # 接上了下面已取过的那一段(或者维护命令给的起点)
                out["reached"] = lo_b                 # 越往下补下沿越早: 最后记下的就是这次接上的最深的一段
                while cur < len(plan) and (plan[cur][2] is False or out["oldest"] <= plan[cur][0]):
                    # 这一页同时越过了下面几道缺口(缺口很小、挤在同一页里): 一样算接上了, 不用再为它们各翻一页 —
                    # 多翻的那一页到了接口的底, 还会把「接上了」说成没接上、多记一个底。
                    # 本来就知道补不回来的那几段也一并跳过: 不然正好翻到页数上限才停的时候它们留在计划里, 「接上了」被说成没接上
                    if plan[cur][2] is not False:
                        out["reached"] = plan[cur][0]
                    cur += 1
                following = plan[cur] if cur < len(plan) else None
                if following is None or following[2] is False or jumping(cur):
                    continue                          # 没有下一段了, 或者下一段要跳过去才够得着: 这几页到此为止, 游标用不着
            elif lo_b is None or not chase:
                break                                 # 下面没有已取过的(这个来源第一次拉), 或者不往前翻: 只取这一页
            if nxt is None:                           # 东财没回翻页用的游标: 翻不下去, 如实报一句
                out["error"] = "接口没有回翻页用的游标(data.sortEnd)"
                break
            if not nxt or nxt == key:                 # 东财回了空的游标 = 到头了; 回的还是同一个键 = 翻不动了(不算到头, 下一次再试)
                if not nxt:
                    out["bottom"] = part
                break
            key = nxt
            if out["pages"] % _FLUSH_EVERY == 0:       # 先把取到的行写进库(覆盖记录等这一串翻完再记): 中途断了不白取
                writing = True                        # 这一下写库要是失败了, 下面的中断处理不再试第二遍(同一把锁, 又得等到超时)
                got = _write_pages(path, src, rows, [], stamp)
                writing = False
                out["added"] += got["added"]
                out["fetched"] += got["fetched"]
                rows = []
    except BaseException:                             # 被中断(Ctrl-C / 进程被杀): 翻到这儿的那一串照样记下来
        close_run()
        if not writing:                               # (定时写库自己失败的除外: 那一下已经等过锁了, 再试一遍还是它)
            try:                                      # 行和覆盖记录一起写(同一个事务): 还没到「每几页写一次」的那几页也在里面 —
                _write_pages(path, src, rows, ranges, stamp, oldest=out["oldest"])   # 只记覆盖记录、不写行的话, 这一段算取到过、行却不在库里, 以后再也不会去要它们
            except Exception:                         # noqa: BLE001   这一下也写不进去: 覆盖记录也没记上, 下一次从上次写库的地方接着补
                pass
        raise
    if keep is not None and by_page and out["oldest"] is not None and (int(key) - 1) * size >= keep:
        # 循环是因为页数(请求数)用完、或者该补的都补完了才停的, 下一页接口根本不给(回的还是封顶的那一页): 到这儿为止。
        # 这一轮循环进不去, 开头同一个判断跑不到 — 不在这儿补看一眼的话, 页数正好用完的时候这个底和「补不回来」就漏了,
        # 够不着的缺口被说成还补得回来(评审发现)
        out["bottom"] = out["oldest"]
        certain = True                              # 这个底是按接口留着的条数算出来的, 不是凭一次回空推出来的
    close_run()                                       # 没翻到头的一串(出错 / 到了上限 / 接口到头了): 取到的那部分也算取过
    got = _write_pages(path, src, rows, ranges, stamp, floor=out["bottom"], floor_certain=certain, oldest=out["oldest"])
    out["added"] += got["added"]
    out["fetched"] += got["fetched"]

    con = _conn(path)
    try:
        out["latest"] = con.execute("SELECT MAX(pub_time) FROM news_raw WHERE src=?", (src,)).fetchone()[0]
        after = _spans(_cov_rows(con, src))            # 这次补完之后的样子
        floor = _floor(con, src)                       # 这一下翻到的「接口的底」记过之后是不是已经确认过(见 _set_floor)
    finally:
        con.close()
    # 没补上的分两类: 还能补的(gaps, 下一次接着补)和补不回来的(lost)。
    # 按补完之后的覆盖记录算: 补了一半的那一段, 剩下部分的上沿已经往下挪了
    lost = [(lo, hi) for lo, hi, seek in plan if seek is False]              # 一开始就知道够不着的
    whole = None                                                              # 最新那一块本身够不着的部分(见下)
    rest = list(_holes(after)) if chase else []                              # 补完之后已取过的各段之间还空着的
    tail = None                                                              # 维护命令要补到 since 为止、since 又比库里最早取到的一条还早: 「since ~ 最早一条」是最后要补的一段
    if chase and not refetch and since is not None and after and since < after[0][0]:
        tail = (since, after[0][0])
        rest.append(tail)                                                    # 它不在「已取过的各段之间」, 判补不回来的时候一起判
    if chase and cur == 0 and plan[0][0] is not None and out["bottom"] is not None \
            and out["bottom"] > plan[0][0] and floor is not None and floor >= out["bottom"]:
        whole = (plan[0][0], out["bottom"])          # 最新那一块(重取时是 since 之后的整块): 接口没有更早的了, 这一块够不着(这一次翻到的底确认过才算)
        lost.append(whole)
    if floor is not None:
        # 补完之后还空着、上沿不比确认过的底晚的缺口都够不着, 不光是翻到接口的底时正在补的那一段: 还有这一趟没轮到的更早几段
        # (底是在这一趟里才确认的, 排计划的时候还不知道)、重取时本来就有、比底还早的几段。范围照缺口剩下的部分写 —
        # 不伸进库里已有的那一段, 也不和「还补得回来」同时出现(评审 skill 指出)。已经被上面整块盖住的(重取时)不重复记
        lost += [h for h in rest if h[1] <= floor and not any(lo <= h[0] and h[1] <= hi for lo, hi in lost)]
    out["lost"] = sorted(set(lost))
    # 最新那一块没补完: 除非这一块本身已经写进 lost(接口没有更早的了)— 那就不是「可能还有缺口」, 是补不回来。
    # 只看这一块自己那一笔: 别的补不回来的段落起点碰巧和它一样(重取时老缺口的下沿正好是 since)不算
    left = [(plan[0][0], None)] if (chase and cur == 0 and plan[0][0] is not None and whole is None) else []
    if chase:
        # 已取过的各段之间还空着的。最新那一块没补完时, 它下面紧挨着的空档是同一块里的事(下沿不比它深), 不重复列。
        # 维护命令要把缺口补到 since 为止, 比 since 还早的中段缺口也在它的计划里(往下翻要经过), 没补完的照实报;
        # 重取不去补缺口, 只报比 since 晚的
        left += [h for h in _holes(after) if h not in out["lost"] and (refetch is False or since is None or h[1] > since)
                 and (cur > 0 or (plan[0][0] is not None and h[0] < plan[0][0]))]
    out["gaps"] = left
    # 「since ~ 最早一条」没补完的(到了页数上限 / 落点落空 / 出错)在这儿报出来; 知道补不回来的(在 lost 里)不算
    out["below"] = None
    if tail is not None and 0 < cur < len(plan) and tail not in out["lost"]:
        out["below"] = tail
    # 「接上了」= 这次要补的每一段都补完了。一开始就知道补不回来的那几段(seek 是 False)不算在内。
    # 翻到了接口的底、剩下的够不着的时候 joined 也是 False(没接上): 剩下的部分在 lost 里、不在 gaps 里,
    # 任务日志那一行照 lost 说「补不回来」, 不说「接上了库里原有的 X」。这个来源第一次拉(没有下沿)只取一页, 没什么可接的
    out["joined"] = out["error"] is None and (not chase or cur >= len(plan) or plan[0][0] is None)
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
    """日增: major_news 近 3 日(含 content 富化) + em / sina / ths 三路快讯(CATCH_UP 打开时接不上库里原有的就往前翻页补齐)
    + 到了时候的来源把最近几天的快讯重新取一遍(定期复查, 见 _rescan_window)。
    backfill=True 顺带渐进回补 10 日 — 仅晚间驱动用; 修复链(fetch_daily)传 False: 近端缺口大时渐进回补
    耗光 40 次/天配额, 拖慢修复主链(用户实测: '修复最近30天'里新闻回补吃掉全部配额)。

    → 每个来源一项的结果(写成任务日志的几行见 summary_lines): 新增多少行、到哪一天、哪一步失败了。
      原先无论成败都返回 True: 某一路快讯挂了、某一天限频, 从外面都看不出来。
      major_news: {added, recent [(日期, fetch_day 的返回值: 行数 / -1 失败 / -2 限频)],
                  backfill, backfilled, backfill_added, limited}
      三路快讯: pull_flash 的结果; latest: 各来源入库后的最新发布时间
      rescan: 这次做了定期复查才有 — {来源: 重取(refetch=True)的 pull_flash 结果}"""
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
    # 定期复查: 到了时候的来源把最近几天的快讯重新取一遍(按页号翻的接口两页交界处偶尔漏一条, 见 pull_flash 的 refetch)。
    # 放在平时的拉取之后: 平时那一次该取的(最新一页、中段的空档)先取到, 复查只是把以前交界处漏掉的补回来
    rescan, at = {}, _now()
    for src in (FLASH if CATCH_UP else []):            # 开关关着就是不补缺口: 定期复查是补缺口的一部分(重取到 since 为止), 也不做
        since = _rescan_window(src, at, path)
        if since is not None:
            rescan[src] = pull_flash(src, path, since=since, max_pages=_CATCH_UP_PAGES, refetch=True)
    if rescan:
        res["rescan"] = rescan
    _summary(path)
    # 记下「最近一次拉取」的时刻; 再取官方宏观入库后的最新发布时间(三路快讯的取自各自的拉取结果 —
    # 任务日志里的「至 …」只用 res["latest"] 这一份)
    con = _conn(path)
    try:
        res["latest"] = {SRC_MN: con.execute("SELECT MAX(pub_time) FROM news_raw WHERE src=?", (SRC_MN,)).fetchone()[0]}
        _note_pull(con)
        for src, r in rescan.items():
            if _refetched(r):                             # 没做完的不记: 下一次拉取接着重取(范围不会变小, 见 _rescan_window)
                _note_rescan(con, src, at)
    finally:
        con.close()
    res["latest"].update({src: res[src]["latest"] for src in FLASH})
    cnt = {src: _count(res[src], src) for src in FLASH}          # 取不到 / 中途出错的来源在这里打印一行
    # D1-31: 「本次增量」行 — _summary是库存快照, 曾以"major_news: 66330行"
    # 混在增量日志流里被误读为本次拉了6万条(用户实测困惑)
    added = {src: max(n, 0) for src, n in cnt.items()}            # 取失败的那一路 _count 回 -1: 行里写 +0
    refound = sum(r.get("added") or 0 for r in rescan.values())   # 复查补回来的行不在上面三路里: 另写一段
    print(f"[news] 本次增量: major_news +{mn['added']}行 · em +{added[SRC_EM]} · "
          f"sina +{added[SRC_SINA]} · ths +{added[SRC_THS]}"
          + (f" · 定期复查补回 +{refound}行" if rescan else ""))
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
    rescan = res.get("rescan") or {}
    if rescan:                                           # 这次做了定期复查才有(res["rescan"] 的来历见 refresh)
        lines.append(_rescan_line(rescan))
        total += sum((r.get("added") or 0) for r in rescan.values())   # 复查补回来的也是这次新入库的行
    if failed:
        lines.append(f"增量拉取完成, 但有来源没取到: {'、'.join(failed)}(见上)")
    else:
        lines.append(f"增量拉取完成: 共新增 {total} 行")
    return lines, failed


def _rescan_line(rescan: dict) -> str:
    """定期复查的结果(refresh 的 res["rescan"]: 到了时候的来源 → 重取的结果) → 任务日志里的一行。
    重取只是把以前两页交界处漏掉的条目补回来, 没做完不算这次拉取失败(该取的, 平时那一次已经取到了): 用 ⚠ 写明"""
    done = [src for src, r in rescan.items() if _refetched(r)]
    undone = [src for src, r in rescan.items() if not _refetched(r)]
    line = ""
    if done:
        listed = "、".join(f"{NAME[src]} {(rescan[src].get('before') or '')[:10]} 起 {rescan[src].get('pages') or 0} 页" for src in done)
        # 「补回」算上没做完的那几路已经补回来的行: 它们在库里、也算进「共新增」, 两处要对得上
        line = (f"定期复查: 重新取了最近的快讯({listed}), "
                f"补回 {sum((r.get('added') or 0) for r in rescan.values())} 行")
    if undone:
        why = "、".join(f"{NAME[src]}({_rescan_why(rescan[src])})" for src in undone)
        line += (" · " if line else "定期复查: ") + f"⚠ 没做完: {why}, 下一次拉取接着做"
    return line


def _rescan_why(r: dict) -> str:
    """这一趟重取为什么没做完(没做完的几种: 出错 / 翻到了 refresh 给的页数上限 / 翻到接口回空就停了、可这个底只见过一次 /
    没出错也没到底、接口就是不往前给了 — 东财的游标不动、按页号翻的回来同一页; 后两种 pull_flash 不记 error)"""
    if r.get("error"):
        return r["error"]
    if (r.get("pages") or 0) >= _CATCH_UP_PAGES:              # refresh() 给重取的页数上限就是它
        return "到了页数上限"
    if r.get("bottom"):
        return "翻到接口回空就停了, 这个底只见过这一次(可能只是一时的毛病), 下一次再确认"
    return "接口不往前给了(游标不动 / 回来同一页), 没出错"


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
    # 没补上的是「最新一段之后」的那一块, 还是「已有数据中段」的空档: 前者说接没接上, 后者只说哪一段还空着
    top_open = True if r.get("gaps") is None else any(g[1] is None for g in r["gaps"])
    joined = r.get("joined", True)
    gap = f", 与库里原有的 {r.get('before')} 之间可能还有缺口"
    if not joined and r.get("oldest") and r.get("error"):
        line += f" · ⚠ 往前翻页时出错({r['error']}), 只补到 {r['oldest']}" + (gap if top_open else "")
    elif not joined and r.get("oldest") and top_open:
        line += (f" · ⚠ 往前翻了 {more} 页只补到 {r['oldest']}{gap}" if more > 0
                 else f" · ⚠ 只取到 {r['oldest']}{gap}")     # 只请求了最新一页(页数上限是 1 之类): 不猜原因
    elif more > 0 and r.get("oldest") and (joined or (r.get("reached") or r.get("before")) != r.get("before")):
        # 接上了(或者: 最新一段本来就是接上的, 中段的空档也接上了一部分)。
        # 只是最新一页接上了已取到的、中段的空档还一点儿没补的时候, 不说这句 — 该说的是下面那一句
        line += (f" · 往前翻了 {more} 页, 补到 {r['oldest']}"
                 f"(接上了库里原有的 {r.get('reached') or r.get('before')})")
    inner = [g for g in (r.get("gaps") or []) if g[1] is not None]   # 已有数据中段的空档(最新一段之后没补完的, 上面已经说了)
    if inner:
        line += f" · ⚠ 库里中段还有 {len(inner)} 段没取到(最晚的一段到 {inner[0][1]}), 下一次拉取接着补"
    lost = r.get("lost") or []
    if lost:
        line += f" · ⚠ {len(lost)} 段比接口留着的还早({lost[0][0]} ~ {lost[-1][1]}), 补不回来"
    if not joined and r.get("bottom") and not any(hi == r["bottom"] for _lo, hi in lost):
        # 翻到接口回空就停了, 可这个「底」还只见过一次(可能只是接口一时的毛病): 不说补不回来,
        # 没补上的那一段留在缺口里, 下一次拉取接着要、顺便再确认
        line += " · 这一次翻到接口回空(可能只是一时的毛病), 下一次拉取再确认是不是真的到底了"   # 从最早一段的起点到最晚一段的终点
    if r.get("below"):                               # 维护命令要补到 since 为止, 最后那一段没补完(平时的拉取没有这一项)
        line += f" · ⚠ 还有 {r['below'][0]} ~ {r['below'][1]} 没补到, 再跑一次维护命令接着补"
    return line + f" · 至 {_day(r.get('latest'))}", False


_CATCH_UP_PAGES = 5000          # 维护命令一次最多请求几页: 实际上每一路翻到自己到底(或者翻到 since)为止


def _joins_last_rescan(con, src, since) -> bool:
    """手动重取的这一趟接得上上一次重取吗 — 接得上才把「上一次重取」的时刻往前挪(见 catch_up):
    从没重取过, 或者这一趟的起点不晚于上一次重取的时刻。起点比它晚的话, 「上一次重取 ~ 起点」之间那一段还没重取过,
    时刻记成现在, 那一段就再也不会被重取(评审发现)"""
    row = con.execute("SELECT value FROM news_meta WHERE key=?", (f"last_rescan:{src}",)).fetchone()
    last = _norm_time(row[0]) if row else None
    return since is None or last is None or since <= last


def catch_up(since=None, path=None, refetch: bool = False) -> dict:
    """把三路快讯往前补到 since(YYYY-MM-DD HH:MM[:SS])为止 — 补历史空洞用的维护命令
    (python fetch_news.py --catch-up "2026-11-27 08:00:00"; 不给时刻 = 补到库里这个来源最早的一条为止)。
    不看 CATCH_UP: 这是明确要补。比接口留着的还早的补不了, 结果里写明(lost)。
    一次没补完(断网 / 中断)再跑一遍就接着补: 取到哪儿都记在覆盖记录里。
    refetch=True(--refetch): 不作废已有的覆盖记录, 把 since 之后的重新取一遍(见 pull_flash 的 refetch) —
      按页号翻的接口以前在两页交界处漏掉的条目, 这样补回来。做完了的那几路记下「上一次重取」的时刻(见 _rescan_window),
      定期复查就从这次算起 — 前提是接得上上一次重取(见 _joins_last_rescan); 做完的才记, 没做完的再跑一遍就是。
    想清楚再跑: 补进来的每一行都会排进 AI 分析的队列(core/analyze_news.auto_analyze 每次只分析 100 条)。
    → {来源: pull_flash 的结果}"""
    raw = "" if since is None else str(since).strip()
    floor = _norm_time(raw) if raw else None
    if raw and floor is None:                         # 格式和取值都查: 2 月 30 日这样的时刻不能拿去比
        raise ValueError(f"since 应为 YYYY-MM-DD HH:MM:SS, 收到 {raw!r}")
    at, res, used = _now(), {}, {}
    for src in FLASH:
        since = floor
        if since is None:                             # 没给时刻: 补到库里这个来源最早的一条
            con = _conn(path)
            try:
                since = con.execute("SELECT MIN(pub_time) FROM news_raw WHERE src=?", (src,)).fetchone()[0]
            finally:
                con.close()
        used[src] = since
        res[src] = (pull_flash(src, path, since=since, max_pages=_CATCH_UP_PAGES, refetch=refetch) if since
                    else pull_flash(src, path))       # 库里一条都没有的来源: 只取最新一页
    con = _conn(path)
    try:
        _note_pull(con)
        for src, r in res.items():
            # 只记真的重取过的(库里一条都没有的来源只取了最新一页): 记成「刚重取过」的话, 这一路的定期复查要晚好几天
            if refetch and used[src] and _refetched(r) and _joins_last_rescan(con, src, used[src]):
                _note_rescan(con, src, at)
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
    ap.add_argument("--catch-up", nargs="?", const="", default=None, metavar="TIME",
                    help="维护: 把三路快讯往前补到这个时刻为止(YYYY-MM-DD HH:MM:SS), 用来补历史的空洞; "
                         "不给时刻 = 补到库里最早的一条为止。一次没补完再跑一遍就接着补")
    ap.add_argument("--refetch", action="store_true",
                    help="和 --catch-up 一起用: 不作废已有的覆盖记录, 把那个时刻之后的快讯重新取一遍 — "
                         "按页号翻的接口(新浪 / 同花顺)两页交界处偶尔会漏一条, 重取一遍就补上")
    a = ap.parse_args()
    if a.refetch and a.catch_up is None:
        ap.error("--refetch 要和 --catch-up 一起用(先说从哪个时刻起重新取)")
    if a.refresh:
        refresh()
    elif a.clean:
        clean_existing()
    elif a.catch_up is not None:
        try:
            catch_up(a.catch_up or None, refetch=a.refetch)
        except ValueError as e:                      # 时刻写错了(格式不对 / 日历上没有的): 像用法错误一样报, 不抛一屏回溯
            ap.error(str(e))
    elif a.deadline_min:
        run_rounds(a.deadline_min, a.start, a.end)
    else:
        run(a.start, a.end)
    return 0


if __name__ == "__main__":
    sys.exit(main())
