# -*- coding: utf-8 -*-
"""宏观新闻「增量拉取」: core/fetch_news.py 的 pull_flash / refresh / summary_lines,
/admin/api/macro/news 的两个接口, 数据管理页的新闻卡(tests/data_news_card.js)。

起因(2026-11-30 用户反馈): 周六晚上点了「增量拉取」, 卡片上的日期还停在 11-27。
取证(data/service.log、jobs 表、macro.db 的 fetched_at): 那次任务其实拉到了 — 26.5 秒后三路快讯都写到了 11-28;
页面却在点击后第 20 秒刷新了一次卡片(那时三路快讯还没写库), 之后不再刷新; 任务日志里也没有任何数字。
另外两处: 三路快讯的接口只回「最新一页」, 两次拉取之间超过一页的条数会漏掉(11-27 东财快讯 9~12 点、17 点到
次日 7 点是空洞); 任一来源失败时任务照样报成功。

不碰任何生产库: 一律用临时库; 三个快讯接口全部走替身(FN._get_json)。"""
import collections
import datetime as dt
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))

import fetch_news as FN  # noqa: E402


def _ymd(d):
    return d.strftime("%Y%m%d")


def _days_ago(n):
    return _ymd(dt.date.today() - dt.timedelta(days=n))


@pytest.fixture()
def db(tmp_path, monkeypatch):
    p = tmp_path / "macro.db"
    monkeypatch.setattr(FN, "MACRO_DB", p)
    return p


# ── 夹具: 库里原有的行、三个接口的原始返回、替身 ──

def _seed(db, src, pubs, title="库里原有"):
    """这个来源在这次拉取之前已有的行(标题各不相同, 发布时间见 pubs)"""
    con = FN._conn(db)
    con.executemany("INSERT INTO news_raw(src,pub_time,title) VALUES(?,?,?)",
                    [(src, p, f"{title}{i}") for i, p in enumerate(pubs)])
    con.commit()
    con.close()


def _rows(db, src):
    con = sqlite3.connect(str(db))
    out = sorted(con.execute("SELECT pub_time, title, url, content FROM news_raw WHERE src=?", (src,)).fetchall())
    con.close()
    return out


def _em(items, cursor):
    """东财快讯接口一页的原始返回(与线上同构); items: [(发布时间, 标题, 摘要)]"""
    return {"data": {"fastNewsList": [{"title": t, "summary": s, "showTime": ts, "code": f"2026113000{i}",
                                       "realSort": f"{i}"} for i, (ts, t, s) in enumerate(items)],
                     "sortEnd": cursor, "index": 1, "size": 200, "total": 5000}}


def _sina(items):
    """新浪快讯接口一页的原始返回; items: [(发布时间, 内容)]"""
    return {"result": {"data": {"feed": {"list": [{"create_time": ts, "rich_text": txt} for ts, txt in items]}}}}


def _ths(items):
    """同花顺快讯接口一页的原始返回; items: [(发布时间, 标题, 要点, 链接)] — 接口给的时间是 unix 秒"""
    return {"data": {"list": [{"title": t, "digest": d, "rtime": str(int(time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M:%S")))),
                               "url": u} for ts, t, d, u in items]}}


class _Get:
    """FN._get_json 的替身: 按参数分发, 记下每一次请求; 处理函数可以抛异常模拟接口失败"""

    def __init__(self, handlers):
        self.handlers, self.calls = handlers, []

    def __call__(self, url, params):
        self.calls.append((url, dict(params)))
        h = self.handlers.get(url)
        if h is None:
            raise AssertionError(f"测试没准备这个地址: {url}")
        key = params.get("sortEnd") if "getFastNewsList" in url else int(params["page"])
        out = h[key] if isinstance(h, dict) else h(self, params)
        if isinstance(out, Exception):
            raise out
        return out


def _fake_get(monkeypatch, **handlers):
    get = _Get({getattr(FN, k): v for k, v in handlers.items()})
    monkeypatch.setattr(FN, "_get_json", get)
    return get


# ── 替身接口(按各路线上真实的翻页规则给页)和几个查库的小工具 ──

_FMT = "%Y-%m-%d %H:%M:%S"


def _us(ts):
    """东财的 realSort: 发布时刻的 unix 秒 × 1e6"""
    return int(dt.datetime.strptime(ts, _FMT).timestamp() * 1_000_000)


def _stream(newest, n, step=60, tag=""):
    """n 条快讯, 从 newest 往前每 step 秒一条 → [(发布时间, 标题)] 新→旧。
    入库时跨来源按「同日同标题」去重: 几路同时出现在一个用例里时给各路不同的 tag"""
    t0 = dt.datetime.strptime(newest, _FMT)
    return [((t0 - dt.timedelta(seconds=step * i)).strftime(_FMT), f"{tag}条目{i:04d}") for i in range(n)]


class _FeedEm:
    """东财接口的替身: 游标是「unix 秒 × 1e6 + 微秒」, 回的是游标之前的 200 条(由时间算出来的游标多带一秒,
    所以那一秒里的条目也包含在内); 下一页的游标 = 本页最早一条; 没有更早的了回空游标"""

    def __init__(self, items):
        self.items = items

    def __call__(self, get, params):
        cur = params["sortEnd"]
        after = [x for x in self.items if cur == "" or _us(x[0]) < int(cur)]
        page = after[:200]
        return _em([(ts, t, "") for ts, t in page], "" if len(after) <= 200 else str(_us(page[-1][0])))


def _feed_pages(items, url, keep=None):
    """新浪 / 同花顺接口的替身: 按页号、页长给页。keep = 接口留着的条数 — 新浪翻过封顶页, 回回来的还是封顶的那一页;
    不给 keep = 同花顺那样翻过了头回空页"""
    def serve(get, params):
        page, size = int(params["page"]), int(params.get("page_size") or params.get("pagesize"))
        if keep is not None:
            page = min(page, max(1, -(-keep // size)))      # 新浪: 翻过封顶页, 回回来的还是封顶的那一页
            chunk = items[(page - 1) * size: min(page * size, keep)]     # 封顶的那一页可能不满一页
        else:
            chunk = items[(page - 1) * size: page * size]  # 同花顺: 翻过了头回空页
        return _sina(chunk) if "sina" in url else _ths([(ts, t, "", "") for ts, t in chunk])
    return serve


def _seed_exact(db, src, items):
    """把接口替身里的这些条目原样放进库(当作以前取到过的); items: [(发布时间, 标题)]"""
    con = FN._conn(db)
    con.executemany("INSERT INTO news_raw(src,pub_time,title) VALUES(?,?,?)", [(src, ts, t) for ts, t in items])
    con.commit()
    con.close()


def _no_coverage(db):
    """把覆盖记录清掉: 让下一次拉取从「库里有行、但不知道哪些时间取到过」起步"""
    con = FN._conn(db)
    con.execute("DELETE FROM news_cov")
    con.commit()
    con.close()


def _cov(db, src):
    """这个来源取到过的时间段(覆盖记录按时间并起来之后的样子, 不分「真取到过 / 推定的」)"""
    con = FN._conn(db)
    try:
        return FN._spans(FN._cov_rows(con, src))
    finally:
        con.close()


def _cov_raw(db, src):
    """覆盖记录的原样(带类别): [(最早一条, 最新一条, 'ok' | 'guessed'), …]"""
    con = FN._conn(db)
    try:
        return FN._cov_rows(con, src)
    finally:
        con.close()


def _cov_con(db):
    return FN._conn(db)


_closing = __import__("contextlib").closing                # with _closing(_cov_con(db)) as con: 用完自己关


def _set_cov(db, src, rows):
    """直接写这个来源的覆盖记录 rows [(最早一条, 最新一条, 类别), …](以前翻页翻出来的样子, 用例里直接摆出来)"""
    con = FN._conn(db)
    try:
        con.execute("DELETE FROM news_cov WHERE src=? AND kind<>'floor'", (src,))
        con.executemany("INSERT INTO news_cov(src, lo, hi, kind) VALUES(?,?,?,?)", [(src, *r) for r in rows])
        con.commit()
    finally:
        con.close()


def _titles(db, src):
    return {t for _p, t, _u, _c in _rows(db, src)}


def _res(**kw):
    """一个快讯来源的拉取结果(缺省: 一页、成功)"""
    base = {"added": 0, "fetched": 0, "pages": 0, "oldest": None, "latest": None, "before": None, "error": None, "joined": True}
    base.update(kw)
    return base


@pytest.fixture()
def chase(monkeypatch):
    """打开「增量往前翻页补齐」的开关。默认是关的(FN.CATCH_UP 上面的说明: 下游 AI 分析每晚只处理 100 条,
    全补只会积压) — 涉及翻页的用例都显式带上这个夹具"""
    monkeypatch.setattr(FN, "CATCH_UP", True)


# ════════════ ① 开关: 默认往前翻页补齐; 关上就回到每次只取最新一页 ════════════

def test_catching_up_is_on_by_default():
    """增量默认往前翻页补齐(2026-12-02 用户决定: 不补的话有数据缺失)"""
    assert FN.CATCH_UP is True


def test_with_the_switch_off_a_pull_takes_one_page_with_the_old_page_sizes(db, monkeypatch):
    """开关关着时不往前翻: 即使最新一页接不上库里原有的(两次拉取之间超过一页), 也只请求一次, 页长和以前一样
    (东财 200, 新浪 / 同花顺 20); 结果里不报「缺口」(没有去接, 就不该说接没接上)"""
    monkeypatch.setattr(FN, "CATCH_UP", False)
    _seed(db, FN.SRC_SINA, ["2026-11-29 22:00:00"])
    get = _fake_get(monkeypatch,
                    _SINA_URL={1: _sina([("2026-11-30 08:53:35", "新浪A"), ("2026-11-30 08:31:25", "新浪B")]),
                               2: _sina([("2026-11-29 22:10:18", "新浪C")])},
                    _THS_URL={1: _ths([("2026-11-30 08:54:14", "同花顺A", "", "")])},
                    _EM_URL={"": _em([("2026-11-30 09:00:00", "东财A", ""), ("2026-11-30 08:00:00", "东财B", "")], "游标1")})
    _seed(db, FN.SRC_THS, ["2026-11-29 21:00:00"])
    _seed(db, FN.SRC_EM, ["2026-11-29 22:00:00"])
    res = {src: FN.pull_flash(src, db) for src in FN.FLASH}
    assert [(u.split("/")[2], p.get("page")) for u, p in get.calls] == [
        ("np-weblist.eastmoney.com", None), ("zhibo.sina.com.cn", "1"), ("news.10jqka.com.cn", "1")]
    sina = [x for x in get.calls if "sina" in x[0]][0][1]
    ths = [x for x in get.calls if "10jqka" in x[0]][0][1]
    assert sina["page_size"] == sina["pagesize"] == "20" and ths["pagesize"] == "20"
    assert [(res[s]["added"], res[s]["pages"], res[s]["joined"]) for s in FN.FLASH] == [(2, 1, True), (2, 1, True), (1, 1, True)]
    assert res[FN.SRC_SINA]["oldest"] > res[FN.SRC_SINA]["before"]        # 明明接不上, 但默认不去接
    lines, failed = FN.summary_lines({"latest": {}, "major_news": {}, **res})
    assert failed == [] and not any("缺口" in ln or "翻" in ln for ln in lines), lines
    assert lines[1:] == ["东财快讯: +2 行 · 至 2026-11-30 09:00:00", "新浪快讯: +2 行 · 至 2026-11-30 08:53:35",
                         "同花顺快讯: +1 行 · 至 2026-11-30 08:54:14", "增量拉取完成: 共新增 5 行"], lines


# ════════════ ② 开关打开 / 维护命令: 接不上就往前翻页补齐 ════════════

def test_latest_page_reaches_the_stored_rows_one_request(db, monkeypatch, chase):
    """平时(两次拉取间隔不长): 最新一页的最早一条已经早于库里最新的一条 → 不翻页, 只请求一次"""
    _seed(db, FN.SRC_EM, ["2026-11-29 14:30:00", "2026-11-29 15:00:00"])
    get = _fake_get(monkeypatch, _EM_URL={"": _em([
        ("2026-11-29 15:10:00", "快讯A", "摘要A"), ("2026-11-29 14:20:00", "快讯B", ""), ("x", "没有时间", ""),
        ("2026-11-29 14:10:00", "", "没有标题")], "游标1")})     # 第 3 行有标题但时间认不出、第 4 行有时间但没标题: 都不入库
    r = FN.pull_flash(FN.SRC_EM, db)
    assert set(r) == {"added", "fetched", "raw", "pages", "oldest", "before", "reached", "latest", "error", "joined",
                      "gaps", "lost", "bottom", "below"}, set(r)                  # 只带说明过的那几项
    assert (r["added"], r["fetched"], r["raw"], r["pages"], r["joined"], r["error"]) == (2, 2, 4, 1, True, None)
    assert r["before"] == "2026-11-29 15:00:00"      # 这次之前库里最新的一条
    assert r["reached"] == r["before"] and r["gaps"] == [] and r["lost"] == [] and r["bottom"] is None
    assert r["oldest"] == "2026-11-29 14:20:00" and r["latest"] == "2026-11-29 15:10:00"
    assert len(get.calls) == 1 and get.calls[0][1]["sortEnd"] == "" and get.calls[0][1]["pageSize"] == "200"
    # 取到过的时间段记下来: 这以前库里有的(14:30、15:00)和这一页(14:20 ~ 15:10)并成了一段
    assert _cov(db, FN.SRC_EM) == [("2026-11-29 14:20:00", "2026-11-29 15:10:00")]
    assert _rows(db, FN.SRC_EM) == [
        ("2026-11-29 14:20:00", "快讯B", "https://finance.eastmoney.com/a/20261130001.html", ""),
        ("2026-11-29 14:30:00", "库里原有0", None, None), ("2026-11-29 15:00:00", "库里原有1", None, None),
        ("2026-11-29 15:10:00", "快讯A", "https://finance.eastmoney.com/a/20261130000.html", "摘要A")]


def test_empty_source_takes_the_latest_page_only(db, monkeypatch, chase):
    """这个来源一条都没有: 没有可衔接的, 只取最新一页"""
    _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026-11-30 08:53:35", "新浪快讯内容"), ("2026-11-30 08:31:25", "更早的一条")])})
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert (r["added"], r["pages"], r["joined"], r["error"]) == (2, 1, True, None)
    assert _rows(db, FN.SRC_SINA) == [("2026-11-30 08:31:25", "更早的一条", None, "更早的一条"),
                                      ("2026-11-30 08:53:35", "新浪快讯内容", None, "新浪快讯内容")]


def test_em_catches_up_by_paging_until_it_reaches_the_stored_rows(db, monkeypatch, chase):
    """11-28 周六 22:27 那次的情形: 库里东财快讯最新到周五 16:39, 最新一页只到周六 07:57 → 按接口回的游标往前翻,
    一直翻到最早一条早于库里最新的一条为止; 翻到的行全部入库, 重复请求到的(游标不对)不会重复入库"""
    _seed(db, FN.SRC_EM, ["2026-11-27 13:02:36", "2026-11-27 16:39:52"])
    get = _fake_get(monkeypatch, _EM_URL={
        "": _em([("2026-11-28 22:01:00", "周六晚间", ""), ("2026-11-28 07:57:21", "周六早上", "")], "游标1"),
        "游标1": _em([("2026-11-28 07:50:00", "周六清晨", ""), ("2026-11-27 23:17:33", "周五深夜", "")], "游标2"),
        "游标2": _em([("2026-11-27 23:10:00", "周五夜里", ""), ("2026-11-27 17:05:00", "周五傍晚", "")], "游标3"),
        "游标3": _em([("2026-11-27 17:00:00", "周五傍晚二", ""), ("2026-11-27 16:30:00", "周五尾盘", "")], "游标4"),
    })
    r = FN.pull_flash(FN.SRC_EM, db)
    assert [p["sortEnd"] for _u, p in get.calls] == ["", "游标1", "游标2", "游标3"]     # 第 4 页回的游标不再用: 已经接上了
    assert (r["added"], r["fetched"], r["pages"], r["joined"], r["error"]) == (8, 8, 4, True, None)
    assert r["oldest"] == "2026-11-27 16:30:00" and r["before"] == "2026-11-27 16:39:52"
    assert r["latest"] == "2026-11-28 22:01:00"
    link = "https://finance.eastmoney.com/a/2026113000{}.html"                    # 每页第 1 条 …000, 第 2 条 …001
    assert _rows(db, FN.SRC_EM) == [
        ("2026-11-27 13:02:36", "库里原有0", None, None),
        ("2026-11-27 16:30:00", "周五尾盘", link.format(1), ""),
        ("2026-11-27 16:39:52", "库里原有1", None, None),
        ("2026-11-27 17:00:00", "周五傍晚二", link.format(0), ""),
        ("2026-11-27 17:05:00", "周五傍晚", link.format(1), ""),
        ("2026-11-27 23:10:00", "周五夜里", link.format(0), ""),
        ("2026-11-27 23:17:33", "周五深夜", link.format(1), ""),
        ("2026-11-28 07:50:00", "周六清晨", link.format(0), ""),
        ("2026-11-28 07:57:21", "周六早上", link.format(1), ""),
        ("2026-11-28 22:01:00", "周六晚间", link.format(0), ""),
    ]


def test_sina_and_ths_page_by_page_number(db, monkeypatch, chase):
    """新浪 / 同花顺按页号往前翻(往前翻的时候页长用 100); 同花顺给的时间是 unix 秒, 入库是本地时间"""
    _seed(db, FN.SRC_SINA, ["2026-11-29 22:00:00"])
    _seed(db, FN.SRC_THS, ["2026-11-29 21:00:00"])
    get = _fake_get(monkeypatch,
                    _SINA_URL={1: _sina([("2026-11-30 08:53:35", "新浪A"), ("2026-11-30 08:31:25", "新浪B")]),
                               2: _sina([("2026-11-30 08:12:12", "新浪C"), ("2026-11-29 22:10:18", "新浪D")]),
                               3: _sina([("2026-11-29 21:50:00", "新浪E")])},
                    _THS_URL={1: _ths([("2026-11-30 08:54:14", "同花顺A", "要点A", "http://t/a")]),
                              2: _ths([("2026-11-29 22:27:50", "同花顺B", "要点B", "http://t/b")]),
                              3: _ths([("2026-11-29 20:00:00", "同花顺C", "", "")])})
    assert FN.refresh_sina(db) == 5 and FN.refresh_ths(db) == 3
    assert [(u.split("/")[2], p.get("page")) for u, p in get.calls] == [
        ("zhibo.sina.com.cn", "1"), ("zhibo.sina.com.cn", "2"), ("zhibo.sina.com.cn", "3"),
        ("news.10jqka.com.cn", "1"), ("news.10jqka.com.cn", "2"), ("news.10jqka.com.cn", "3")]
    sina = [x for x in get.calls if "sina" in x[0]][0][1]
    ths = [x for x in get.calls if "10jqka" in x[0]][0][1]
    assert sina["page_size"] == sina["pagesize"] == "100" and sina["zhibo_id"] == "152"   # 页长拉满: 新浪的量很大
    assert ths["pagesize"] == "100" and ths["track"] == "website"
    assert _rows(db, FN.SRC_SINA) == [
        ("2026-11-29 21:50:00", "新浪E", None, "新浪E"), ("2026-11-29 22:00:00", "库里原有0", None, None),
        ("2026-11-29 22:10:18", "新浪D", None, "新浪D"), ("2026-11-30 08:12:12", "新浪C", None, "新浪C"),
        ("2026-11-30 08:31:25", "新浪B", None, "新浪B"), ("2026-11-30 08:53:35", "新浪A", None, "新浪A")]
    assert _rows(db, FN.SRC_THS) == [
        ("2026-11-29 20:00:00", "同花顺C", None, ""), ("2026-11-29 21:00:00", "库里原有0", None, None),
        ("2026-11-29 22:27:50", "同花顺B", "http://t/b", "要点B"), ("2026-11-30 08:54:14", "同花顺A", "http://t/a", "要点A")]


def test_paging_stops_at_the_page_cap_and_says_the_gap_may_remain(db, monkeypatch, chase):
    """隔得太久(翻到页数上限还接不上): 到此为止, 结果里写明「可能还有缺口」, 不无限翻下去"""
    _seed(db, FN.SRC_EM, ["2026-09-01 09:00:00"])
    step = {"n": 0}

    def older(get, params):
        step["n"] += 1
        base = dt.datetime(2026, 11, 30) - dt.timedelta(days=step["n"])
        return _em([(base.strftime("%Y-%m-%d %H:%M:%S"), f"第{step['n']}页", "")], f"游标{step['n']}")
    get = _fake_get(monkeypatch, _EM_URL=older)
    r = FN.pull_flash(FN.SRC_EM, db)
    cap = FN.FEEDS[FN.SRC_EM]["max_pages"]
    assert r["pages"] == cap == len(get.calls) == r["added"]      # 页数上限 = 请求数上限
    assert r["joined"] is False and r["error"] is None and r["oldest"] > r["before"]
    monkeypatch.setattr(FN, "pull_flash", lambda src, path=None: r)
    assert FN.refresh_em(db) == cap                                # 旧的调用面: 翻到上限也按「取到了多少行」算, 不算失败


def test_feed_that_runs_out_of_pages_is_flagged_too(db, monkeypatch, chase):
    """接口翻到底了还没有接上库里原有的(库里最新的比接口能给的全部历史还早)"""
    _seed(db, FN.SRC_SINA, ["2026-11-01 09:00:00"])
    _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026-11-30 08:53:35", "新浪A")]), 2: _sina([])})
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert r["pages"] == 2 and r["joined"] is False and r["error"] is None and r["added"] == 1   # 第 2 页是空的: 同一页再要一次, 还是空的才算到底(第一次落空的那一回不计页数)


def test_a_cursor_that_stays_the_same_while_the_pages_keep_changing_stops_the_paging(db, monkeypatch, chase):
    """接口回的游标一直是同一个, 页的内容却每次都不一样(接口不认游标): 不能拿同一个游标一直请求到页数上限。
    (回的还是同一页的情形见 test_a_cursor_that_does_not_advance_stops_the_paging)"""
    _seed(db, FN.SRC_EM, ["2026-09-01 09:00:00"])
    step = {"n": 0}

    def serve(get, params):
        step["n"] += 1
        base = dt.datetime(2026, 11, 30) - dt.timedelta(days=step["n"])
        return _em([(base.strftime("%Y-%m-%d %H:%M:%S"), f"第{step['n']}页", "")], "游标1")   # 游标永远不变
    get = _fake_get(monkeypatch, _EM_URL=serve)
    r = FN.pull_flash(FN.SRC_EM, db)
    assert [p["sortEnd"] for _u, p in get.calls] == ["", "游标1"], "再要一次又是拿「游标1」去: 和这一次一样, 到此为止"
    assert (r["pages"], r["joined"], r["error"], r["added"]) == (2, False, None, 2), r


def test_no_write_lock_is_held_while_paging(db, monkeypatch, chase):
    """翻页是在调接口: 这期间手里不能有没提交的写事务(写锁不横跨接口调用) — 替身接口里用另一个连接往同一个库写"""
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    pages = {"": _em([("2026-11-28 22:01:00", "a", ""), ("2026-11-28 07:57:21", "b", "")], "游标1"),
             "游标1": _em([("2026-11-27 17:00:00", "c", ""), ("2026-11-27 16:30:00", "d", "")], "游标2")}
    wrote = []

    def serve(get, params):
        c = sqlite3.connect(str(db), timeout=0.05)                  # 等锁 50 毫秒: 有人握着写锁就会报 database is locked
        try:
            c.execute("INSERT OR IGNORE INTO news_raw(src,pub_time,title) VALUES('major_news',?,'别的写入方')",
                      (f"2026-11-30 09:0{len(wrote)}:00",))
            c.commit()
        finally:
            c.close()
        wrote.append(params["sortEnd"])
        return pages[params["sortEnd"]]
    _fake_get(monkeypatch, _EM_URL=serve)
    assert FN.pull_flash(FN.SRC_EM, db)["joined"] is True
    assert wrote == ["", "游标1"] and len(_rows(db, "major_news")) == 2


# ════════════ ③ 失败不再被吞掉 ════════════

def test_a_failing_feed_is_reported_not_swallowed(db, monkeypatch):
    """第一页就没取到: 结果里带着原因; 旧的调用面返回 -1(原先只打印一行, 任务照样报成功)"""
    _fake_get(monkeypatch, _EM_URL={"": RuntimeError("连接超时")})
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["added"], r["pages"], r["error"], r["joined"]) == (0, 0, "RuntimeError: 连接超时", False)
    assert FN.refresh_em(db) == -1 and _rows(db, FN.SRC_EM) == []


def test_failure_while_paging_keeps_what_was_fetched_and_flags_the_gap(db, monkeypatch, chase):
    """翻页中途接口出错: 已经取到的照常入库, 结果里写明从哪一页起失败、缺口还在"""
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    _fake_get(monkeypatch, _EM_URL={
        "": _em([("2026-11-28 22:01:00", "a", ""), ("2026-11-28 07:57:21", "b", "")], "游标1"),
        "游标1": ValueError("Expecting value")})
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["added"], r["pages"], r["joined"]) == (2, 1, False)
    assert r["error"] == "第 2 页没取到: ValueError: Expecting value"
    assert r["latest"] == "2026-11-28 22:01:00"
    monkeypatch.setattr(FN, "pull_flash", lambda src, path=None: r)
    assert FN.refresh_em(db) == 2                                  # 旧的调用面: 已经取到的不因为后面失败而算失败


def test_a_cursor_that_does_not_advance_stops_the_paging(db, monkeypatch, chase):
    """接口不认游标(带着游标去要下一页, 回的还是同一个游标、同一页): 不能拿同一个游标一直请求下去。
    (第一页就回空游标是另一回事 —「到头了」, 见 test_em_cursor_is_only_needed_when_paging)"""
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    same = _em([("2026-11-28 22:01:00", "a", ""), ("2026-11-28 07:57:21", "b", "")], "游标1")
    get = _fake_get(monkeypatch, _EM_URL={"": same, "游标1": same})
    r = FN.pull_flash(FN.SRC_EM, db)                      # 要往前翻(CATCH_UP 已打开), 而且一直接不上
    assert [p["sortEnd"] for _u, p in get.calls] == ["", "游标1"], "第二次请求带上了游标, 回的还是它: 到此为止"
    # 回来的还是同一页: 这一回不算「往前翻了一页」, 条目也不重复计(同一个游标把同一页要了两次, 不能算成两倍)
    assert (r["pages"], r["joined"], r["error"], r["added"], r["raw"], r["fetched"]) == (1, False, None, 2, 2, 2), r


def test_page_sizes_when_paging(db, monkeypatch, chase):
    """往前翻的时候页长按实测的上限要(东财固定 200, 新浪 / 同花顺 100): 新浪每小时 50 ~ 140 条, 页长 20 的时候
    翻 15 页才 300 条, 12-01 实跑接不上; 页数上限按「电脑休眠十几个小时之后要一次补齐」配, 新浪 / 同花顺的就是接口
    留的全部(100 页 / 130 页), 另记着接口留多少条(keep)"""
    assert {s: FN.FEEDS[s]["max_pages"] for s in FN.FLASH} == {FN.SRC_EM: 30, FN.SRC_SINA: 100, FN.SRC_THS: 130}
    assert {s: set(FN.FEEDS[s]) for s in FN.FLASH} == {
        FN.SRC_EM: {"max_pages", "rescan_days"}, FN.SRC_SINA: {"max_pages", "keep", "rescan_days"},
        FN.SRC_THS: {"max_pages", "rescan_days"}}
    assert FN.FEEDS[FN.SRC_SINA]["keep"] == 10000        # 12-02 实测: 新浪 1 万条封顶(按条数)。同花顺按时间留三十天, 条数不固定: 不设
    get = _fake_get(monkeypatch, _EM_URL={"": _em([("2026-11-30 09:00:00", "a", "")], "")},
                    _SINA_URL={1: _sina([("2026-11-30 09:00:00", "b")])}, _THS_URL={1: _ths([("2026-11-30 09:00:00", "c", "", "")])})
    for src in FN.FLASH:
        FN.pull_flash(src, db)
    params = {u.split("/")[2]: p for u, p in get.calls}
    assert params["np-weblist.eastmoney.com"]["pageSize"] == "200"
    assert params["zhibo.sina.com.cn"]["page_size"] == "100" and params["news.10jqka.com.cn"]["pagesize"] == "100"


def test_since_override_targets_an_older_moment_than_the_newest_stored_row(db, monkeypatch):
    """维护命令用的: 给了 since 就以它为要接上的时刻(空洞在已有数据的中段时, 按「库里最新的一条」是发现不了的);
    since 比库里最新的一条还晚时, 仍以库里最新的一条为准"""
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    get = _fake_get(monkeypatch, _EM_URL={
        "": _em([("2026-11-30 09:00:00", "p1", ""), ("2026-11-30 08:00:00", "p1旧", "")], "游标1"),
        "游标1": _em([("2026-11-29 12:00:00", "p2", ""), ("2026-11-28 23:00:00", "p2旧", "")], "游标2"),
        "游标2": _em([("2026-11-27 17:00:00", "p3", ""), ("2026-11-27 15:00:00", "p3旧", "")], "游标3"),
    })
    r = FN.pull_flash(FN.SRC_EM, db, since="2026-11-27 15:30:00")
    assert [p["sortEnd"] for _u, p in get.calls] == ["", "游标1", "游标2"]
    assert (r["before"], r["joined"], r["added"], r["oldest"]) == ("2026-11-27 15:30:00", True, 6, "2026-11-27 15:00:00")
    r = FN.pull_flash(FN.SRC_EM, db, since="2026-11-30 12:00:00")      # 比库里最新的一条(09:00)还晚: 以库里的为准
    assert r["before"] == "2026-11-30 09:00:00" and r["pages"] == 1


def test_catch_up_command(db, monkeypatch, capsys):
    """python fetch_news.py --catch-up <时刻>: 三路快讯各补到这个时刻为止, 每路打印一行结果; 时刻格式不对直接报错"""
    for src in FN.FLASH:
        _seed(db, src, ["2026-11-27 16:39:52"])
    _fake_get(monkeypatch,
              _EM_URL={"": _em([("2026-11-30 09:00:00", "东财新", "")], "游标1"),
                       "游标1": _em([("2026-11-27 12:00:00", "东财旧", "")], "游标2")},
              _SINA_URL={1: _sina([("2026-11-30 09:00:00", "新浪新"), ("2026-11-27 09:00:00", "新浪旧")])},
              _THS_URL={1: _ths([("2026-11-30 09:00:00", "同花顺新", "", "")]), 2: _ths([])})
    res = FN.catch_up("2026-11-27 12:00:00", db)
    assert {s: res[s]["joined"] for s in FN.FLASH} == {FN.SRC_EM: True, FN.SRC_SINA: True, FN.SRC_THS: False}
    assert {s: res[s]["added"] for s in FN.FLASH} == {FN.SRC_EM: 2, FN.SRC_SINA: 2, FN.SRC_THS: 1}
    # 同花顺翻到接口回空就停了, 比要补到的时刻还早 — 但这个「底」只见过这一次, 先不下「补不回来」的结论(见 _set_floor)
    assert res[FN.SRC_THS]["lost"] == [] and res[FN.SRC_THS]["gaps"] == [("2026-11-27 12:00:00", None)]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "[news] 东财快讯: +2 行 · 往前翻了 1 页, 补到 2026-11-27 12:00:00(接上了库里原有的 2026-11-27 12:00:00) · 至 2026-11-30 09:00:00",
        "[news] 新浪快讯: +2 行 · 至 2026-11-30 09:00:00",
        "[news] 同花顺快讯: +1 行 · ⚠ 往前翻了 1 页只补到 2026-11-30 09:00:00, 与库里原有的 2026-11-27 12:00:00 之间可能还有缺口"
        " · 这一次翻到接口回空(可能只是一时的毛病), 下一次拉取再确认是不是真的到底了 · 至 2026-11-30 09:00:00",
    ]
    res = FN.catch_up("2026-11-27 12:00:00", db)              # 再跑一遍: 接口还是回空 → 这才确认是到底了
    assert res[FN.SRC_THS]["lost"] == [("2026-11-27 12:00:00", "2026-11-30 09:00:00")]   # 这一段补不回来
    assert [_cov(db, s) for s in FN.FLASH] == [[("2026-11-27 12:00:00", "2026-11-30 09:00:00")],
                                               [("2026-11-27 09:00:00", "2026-11-30 09:00:00")],
                                               [("2026-11-30 09:00:00", "2026-11-30 09:00:00")]]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) == "2026-11-30 09:00:00"
    assert capsys.readouterr().out.splitlines() == [
        "[news] 东财快讯: +0 行 · 至 2026-11-30 09:00:00",
        "[news] 新浪快讯: +0 行 · 至 2026-11-30 09:00:00",
        "[news] 同花顺快讯: +0 行 · ⚠ 1 段比接口留着的还早(2026-11-27 12:00:00 ~ 2026-11-30 09:00:00), 补不回来 · 至 2026-11-30 09:00:00",
    ]
    with pytest.raises(ValueError, match="since 应为"):
        FN.catch_up("2026-11-27", db)
    # 平常的维护命令不算「重取过」: 它自己往前翻的时候同样会在两页交界处漏, 定期复查照常到期
    assert FN._rescan_window(FN.SRC_EM, "2026-12-01 00:00:00", db) == _shift("2026-12-01 00:00:00", -7)


# ════════════ ③ 覆盖记录: 哪些时间取过、哪些还空着; 没补完的下一次从缺口那儿接着补 ════════════

def test_which_times_were_fetched_is_recorded_and_a_normal_pull_is_one_request(db, monkeypatch, chase):
    """平时(两次拉取之间不超过几页): 翻到接上为止; 取到过的时间段记进覆盖记录(以前库里有的和这次取的, 按时间看是连着的);
    之后再拉, 最新一页的最早一条已经早于已取到的最新一条 → 只请求一次"""
    items = _stream("2026-11-28 22:01:00", 400)             # 每分钟一条, 回到 11-28 15:22
    _seed(db, FN.SRC_EM, [items[300][0]])                   # 库里原有的最新一条: 翻到第二页才够得着
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["pages"], r["added"], r["joined"], r["error"]) == (2, 400, True, None)
    assert r["before"] == r["reached"] == items[300][0] and r["oldest"] == items[399][0]
    assert _cov(db, FN.SRC_EM) == [(items[399][0], items[0][0])]         # 顺着翻的两页(中间隔着几小时)只是一段, 翻过了头也算
    assert FN._flash_line(FN.SRC_EM, r) == (
        f"东财快讯: +400 行 · 往前翻了 1 页, 补到 {items[399][0]}(接上了库里原有的 {items[300][0]}) · 至 {items[0][0]}", False)
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["pages"], r["added"], r["joined"], r["gaps"], r["lost"], len(get.calls)) == (1, 0, True, [], [], 1)
    assert _cov(db, FN.SRC_EM) == [(items[399][0], items[0][0])]


def test_when_the_page_cap_stops_a_pull_the_rest_is_a_known_gap_and_the_next_pull_resumes_there(db, monkeypatch, chase):
    """翻到页数上限还没接上: 取到的那一段记进覆盖记录, 剩下的明确记成缺口。下一次拉取: 最新一页接上刚补的那一段(1 次),
    然后直接跳到缺口那儿往回翻 — 东财的游标由缺口上面那段最早一条的时间算出来, 不把上一次取过的几页再取一遍"""
    items = _stream("2026-11-30 09:00:00", 1400)            # 每分钟一条
    _seed(db, FN.SRC_EM, [items[1300][0]])
    monkeypatch.setitem(FN.FEEDS[FN.SRC_EM], "max_pages", 3)
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["pages"], r["added"], r["joined"], r["error"], r["lost"], r["bottom"], r["reached"]) == (
        3, 600, False, None, [], None, None)
    assert r["before"] == items[1300][0] and r["oldest"] == items[599][0]
    assert r["gaps"] == [(items[1300][0], None)]                        # 上沿 None = 最新一段之后那一块没补完
    assert _cov_raw(db, FN.SRC_EM) == [(items[1300][0], items[1300][0], "guessed"), (items[599][0], items[0][0], "ok")]
    assert FN._flash_line(FN.SRC_EM, r) == (
        f"东财快讯: +600 行 · ⚠ 往前翻了 2 页只补到 {items[599][0]}, 与库里原有的 {items[1300][0]} 之间可能还有缺口"
        f" · 至 {items[0][0]}", False)
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_EM, db)
    assert [p["sortEnd"] for _u, p in get.calls] == ["", str(_us(items[599][0]) + 1_000_000), str(_us(items[798][0]))]
    assert (r["pages"], r["added"], r["joined"], r["error"], r["lost"]) == (3, 399, False, None, [])
    assert r["oldest"] == items[998][0] and r["gaps"] == [(items[1300][0], items[998][0])]
    assert r["before"] == r["reached"] == items[0][0]                   # 最新一段接上了; 缺口挪到了已取过的两段之间
    assert FN._flash_line(FN.SRC_EM, r) == (
        f"东财快讯: +399 行 · ⚠ 库里中段还有 1 段没取到(最晚的一段到 {items[998][0]}), 下一次拉取接着补 · 至 {items[0][0]}", False)
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_EM, db)
    assert [p["sortEnd"] for _u, p in get.calls] == ["", str(_us(items[998][0]) + 1_000_000), str(_us(items[1197][0]))]
    assert (r["pages"], r["added"], r["joined"], r["gaps"], r["lost"]) == (3, 399, True, [], [])
    assert r["oldest"] == items[1397][0] and r["reached"] == items[1300][0]
    assert FN._flash_line(FN.SRC_EM, r) == (
        f"东财快讯: +399 行 · 往前翻了 2 页, 补到 {items[1397][0]}(接上了库里原有的 {items[1300][0]}) · 至 {items[0][0]}", False)
    assert _cov(db, FN.SRC_EM) == [(items[1397][0], items[0][0])] and len(_rows(db, FN.SRC_EM)) == 1399   # 最后一页翻过了头: 翻到的都算
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["pages"], r["added"], r["joined"], len(get.calls)) == (1, 0, True, 1)     # 补齐了: 回到只请求一次


def test_page_number_feeds_jump_to_the_page_the_gap_is_on(db, monkeypatch, chase):
    """新浪 / 同花顺按页号翻: 缺口下沿之后入库了多少行是数得出来的, 页号 ≈ 行数 ÷ 页长(往回收半页: 那一段里被去重掉、
    或者接口撤掉的条目会让行数偏多, 宁可重叠一页也不能跳过缺口的头几条)"""
    items = _stream("2026-11-30 09:00:00", 450)             # 每分钟一条
    _seed(db, FN.SRC_SINA, [items[400][0]])
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "max_pages", 2)
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert (r["pages"], r["added"], r["joined"]) == (2, 200, False) and r["gaps"] == [(items[400][0], None)]
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_SINA, db, max_pages=3)
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3"]         # 最新一页; 然后从缺口上面那一页(重叠)接着往下翻
    assert (r["added"], r["joined"]) == (100, False) and r["gaps"] == [(items[400][0], items[299][0])]
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_SINA, db, max_pages=10)
    assert [p["page"] for _u, p in get.calls] == ["1", "3", "4", "5"]    # 缺口下沿之后已有 300 行 → 第 3 页(重叠)
    assert (r["added"], r["joined"], r["gaps"]) == (150, True, [])
    assert r["oldest"] == items[449][0] and r["reached"] == items[400][0]
    assert _cov(db, FN.SRC_SINA) == [(items[449][0], items[0][0])] and len(_rows(db, FN.SRC_SINA)) == 451


def test_a_seek_that_lands_too_new_just_goes_on_page_by_page(db, monkeypatch, chase):
    """跳过去的落点比缺口新(页号是按缺口下沿之后的行数估的, 而入库时跨来源去重会让行数比接口的排名少 — 实跑新浪时
    落点比缺口新了好几页): 接着顺着往下翻到缺口为止。每一段只跳一次 — 12-02 实跑时这里每一轮都重新跳回去,
    同一页被反复请求到页数上限, 缺口一点儿没补(用例的页都是满的, 以前没暴露)。
    这里估出来是第 4 页(库里那一段只有 350 行), 缺口上沿在第 7 页: 落点比它新了 3 页"""
    items = _stream("2026-11-30 09:00:00", 1200)
    _seed_exact(db, FN.SRC_SINA, items[:700:2] + items[1000:])            # 上面那一段库里只有一半的行(另一半被别的来源去重掉了)
    _set_cov(db, FN.SRC_SINA, [(items[699][0], items[0][0], "ok"), (items[1199][0], items[1000][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL))
    r = FN.pull_flash(FN.SRC_SINA, db, max_pages=10)
    assert [p["page"] for _u, p in get.calls] == ["1", "4", "5", "6", "7", "8", "9", "10", "11"]   # 第 1 页接上最新一段; 跳到估出来的第 4 页, 顺着往下翻到接上
    got = items[:100] + items[300:1100]                                  # 请求过的页上的条目(第 2、3 页跳过去了: 那是库里覆盖过的一段)
    had = {t for _ts, t in items[:700:2] + items[1000:]}                 # 跳过去的两页里这个来源缺的那 100 条(被别的来源去重掉的)不去要: 覆盖记录上说取到过
    assert (r["added"], r["joined"], r["gaps"], r["lost"]) == (len(got) - len(had & {t for _ts, t in got}), True, [], [])
    assert r["added"] == 550
    assert r["oldest"] == items[1099][0] and r["reached"] == items[1000][0]
    assert _cov(db, FN.SRC_SINA) == [(items[1199][0], items[0][0])] and _titles(db, FN.SRC_SINA) == had | {t for _ts, t in got}


def test_a_seek_to_the_page_in_hand_is_not_taken_either(db, monkeypatch, chase):
    """估出来的页号正是手里这一页(刚取过): 不跳, 也不再要一遍 — 原先跳回去把同一页再请求一次, 当成落点"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_SINA, items[:200:2] + items[500:])             # 上面那一段库里只有一半的行: 缺口的页号估成第 1 页
    _set_cov(db, FN.SRC_SINA, [(items[199][0], items[0][0], "ok"), (items[599][0], items[500][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL))
    r = FN.pull_flash(FN.SRC_SINA, db, max_pages=6)
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3", "4", "5", "6"]      # 省下的一页: 页数上限正好是 6 页才够
    assert (r["added"], r["joined"], r["gaps"], r["lost"]) == (400, True, [], [])
    assert r["oldest"] == items[599][0] and r["reached"] == items[500][0]
    assert _cov(db, FN.SRC_SINA) == [(items[599][0], items[0][0])] and _titles(db, FN.SRC_SINA) == {t for _ts, t in items}


def test_a_seek_that_lands_too_old_steps_back_one_page(db, monkeypatch, chase):
    """跳过去的落点整页都比缺口上沿还早(行数比接口的排名多: 接口撤过条目之类): 那一页不算数, 往新的一页重来。
    不重来的话「接上了」是假的 — 缺口上面那一段没取到, 却被盖在覆盖记录底下"""
    items = _stream("2026-11-30 09:00:00", 600)
    extra = [(f"2026-12-05 10:{i:02d}:00", f"接口早就不给的{i:03d}") for i in range(150)]   # 库里有、接口的排名里没有的行
    _seed_exact(db, FN.SRC_SINA, items[:200] + items[400:] + extra)
    _set_cov(db, FN.SRC_SINA, [(items[599][0], items[400][0], "ok"), (items[199][0], items[0][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL))
    r = FN.pull_flash(FN.SRC_SINA, db, max_pages=10)
    assert [p["page"] for _u, p in get.calls] == ["1", "4", "3", "2", "3", "4", "5"]   # 估出来第 4 页(350 行)偏旧 → 一页页往新退, 退到盖住缺口上沿的第 2 页, 再往下翻到接上
    assert (r["added"], r["joined"], r["gaps"], r["lost"]) == (200, True, [], [])
    assert r["oldest"] == items[499][0] and r["reached"] == items[400][0]
    assert _cov(db, FN.SRC_SINA) == [(items[599][0], items[0][0])]
    assert {t for _ts, t in items[:400]} <= _titles(db, FN.SRC_SINA)     # 缺口里(和它上面那一段)的条目一条不少


def test_a_page_feed_that_repeats_a_page_before_its_cap_is_not_mistaken_for_the_end(db, monkeypatch, chase):
    """按页号翻的接口在封顶之前回来同一页(接口一时的毛病): 和东财的游标不往前走一样 — 停, 但不说「补不回来」、不记接口的底"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 10000)
    _seed(db, FN.SRC_SINA, ["2026-09-01 09:00:00"])
    page = _sina([(f"2026-11-30 {8 - k // 60:02d}:{59 - k % 60:02d}:00", f"p{k:03d}") for k in range(100)])
    get = _fake_get(monkeypatch, _SINA_URL={1: page, 2: page})       # 第 2 页回来的还是第 1 页: 那一回不计页数、条目不重复计
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert (r["pages"], r["joined"], r["error"], r["lost"], r["bottom"], r["raw"], r["fetched"]) == (
        1, False, None, [], None, 100, 100)
    assert r["gaps"] == [("2026-09-01 09:00:00", None)]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_SINA) is None
    assert "补不回来" not in FN._flash_line(FN.SRC_SINA, r)[0]


def test_the_end_of_the_feed_is_remembered_so_unreachable_holes_are_not_chased_again(db, monkeypatch, chase):
    """翻到接口的底就记下「接口还给得出来的最早一条」, 比它还早的缺口以后不再去要 — 哪怕它上面积着的行数还没到接口留着的上限
    (行数比接口的排名少), 也不用每次都翻到底才发现够不着。这里的底是按接口留着的条数算出来的(封顶): 是确定的, 不用再确认一次
    (回空页那种底才要, 见 test_a_feed_that_goes_dark_midway…)"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 250)
    _seed(db, FN.SRC_SINA, ["2026-11-20 09:00:00"])
    items = _stream("2026-11-30 09:00:00", 230)                        # 比接口留着的上限还少
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert (r["pages"], r["added"], r["joined"], r["error"]) == (3, 230, False, None)   # 两满页 + 30 条; 第 4 页超出了接口留着的页数, 不去要
    assert r["bottom"] == items[229][0] and r["lost"] == [("2026-11-20 09:00:00", items[229][0])]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_SINA) == items[229][0]
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert [p["page"] for _u, p in get.calls] == ["1"] and r["lost"] == [("2026-11-20 09:00:00", items[229][0])]
    # 超过接口留着的页数就不去要了(要回来的是封顶的那一页), 「接口的底」照着封顶那一页记
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 200)
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL, keep=200))
    _set_cov(db, FN.SRC_SINA, [])
    r = FN.pull_flash(FN.SRC_SINA, db, since="2026-11-29 00:00:00")
    assert [p["page"] for _u, p in get.calls] == ["1", "2"] and r["bottom"] == items[199][0]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_SINA) == items[199][0]           # 底只会往新的方向挪: 这回翻到的底比之前记的新


def test_one_empty_page_is_not_mistaken_for_the_end_of_the_feed(db, monkeypatch, chase):
    """接口一时回了个空页(其实后面还有): 同一页再要一次 — 第二次有内容就接着翻、照常接上;
    不确认就当成「接口的底」的话, 底会记错, 比它早的缺口从此一直被当成补不回来"""
    items = _stream("2026-11-30 09:00:00", 150)
    _seed(db, FN.SRC_THS, [items[120][0]])
    calls = []
    feed = _feed_pages(items, FN._THS_URL)

    def serve(get, params):
        page = int(params["page"])
        calls.append(page)
        if page == 2 and calls.count(2) == 1:
            return _ths([])                          # 第 2 页第一次回空
        return feed(get, params)
    get = _fake_get(monkeypatch, _THS_URL=serve)
    r = FN.pull_flash(FN.SRC_THS, db)
    assert calls == [1, 2, 2]
    assert (r["pages"], r["added"], r["joined"], r["lost"], r["bottom"], r["error"]) == (2, 150, True, [], None, None)   # 第一次落空的那一回不计页数
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None
    assert FN._flash_line(FN.SRC_THS, r) == (f"同花顺快讯: +150 行 · 往前翻了 1 页, 补到 {items[149][0]}(接上了库里原有的 {items[120][0]}) · 至 {items[0][0]}", False)
    glitch = {"left": 1}

    def flaky(get, params):                                     # 最新一页第一次落空(接口一时的毛病), 第二次有内容
        if int(params["page"]) == 1 and glitch["left"]:
            glitch["left"] -= 1
            return _ths([])
        return feed(get, params)
    get = _fake_get(monkeypatch, _THS_URL=flaky)
    r = FN.pull_flash(FN.SRC_THS, db)
    assert [p["page"] for _u, p in get.calls] == ["1", "1"] and (r["pages"], r["added"], r["joined"]) == (1, 0, True)
    assert FN._flash_line(FN.SRC_THS, r) == (f"同花顺快讯: +0 行 · 至 {items[0][0]}", False), "没往前翻, 就不写「往前翻了 1 页」(评审发现)"


def test_a_feed_that_returns_an_empty_page_first_every_time_is_still_bounded(db, monkeypatch, chase):
    """接口每一页都先落空一回、再要一次才有内容: 每一回落空之后紧跟的那一次一定计页数, 所以请求次数最多是页数上限的两倍,
    翻到页数上限就停 — 不会拿着接口一直请求下去。落空之后来了内容, 「落空过一次」要清掉:
    不清的话下一页第一次落空就被当成接口的底(底会记错, 比它早的缺口从此全被当成补不回来)"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed(db, FN.SRC_THS, ["2026-09-01 09:00:00"])            # 库里最新的比接口能给的全部历史还早: 永远接不上
    monkeypatch.setitem(FN.FEEDS[FN.SRC_THS], "max_pages", 3)
    seen = []

    def serve(get, params):
        page = int(params["page"])
        seen.append(page)
        return _ths([]) if seen.count(page) == 1 else _feed_pages(items, FN._THS_URL)(get, params)
    _fake_get(monkeypatch, _THS_URL=serve)
    r = FN.pull_flash(FN.SRC_THS, db)
    assert seen == [1, 1, 2, 2, 3, 3]                            # 页数上限 3 页, 每页先落空一回: 一共 6 次请求, 到此为止
    assert (r["pages"], r["added"], r["joined"], r["error"], r["bottom"], r["lost"]) == (3, 300, False, None, None, [])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None


def test_the_total_number_of_requests_has_a_hard_cap(db, monkeypatch, chase):
    """请求总数另有一条硬上限(每个页数上限最多 _ASKS_PER_PAGE 次请求): 正常情况下用不到 — 翻页的判断万一有漏洞停不下来
    (比如把「落空过一次」的判断写坏), 也不能拿着接口一直请求下去。这里把上限收紧到「每页一次请求」让它看得见"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed(db, FN.SRC_THS, ["2026-09-01 09:00:00"])
    monkeypatch.setitem(FN.FEEDS[FN.SRC_THS], "max_pages", 3)
    monkeypatch.setattr(FN, "_ASKS_PER_PAGE", 1)
    seen = []

    def serve(get, params):
        page = int(params["page"])
        seen.append(page)
        return _ths([]) if seen.count(page) == 1 else _feed_pages(items, FN._THS_URL)(get, params)
    _fake_get(monkeypatch, _THS_URL=serve)
    r = FN.pull_flash(FN.SRC_THS, db)
    assert seen == [1, 1, 2] and (r["pages"], r["added"], r["joined"]) == (1, 100, False)   # 请求数到了上限(3 次)就停


def test_a_cursor_that_stops_advancing_is_not_mistaken_for_the_end_of_the_feed(db, monkeypatch, chase):
    """东财的游标不往前走(回的还是同一页): 多半是接口一时的毛病 — 翻不动了就停, 但不说「补不回来」, 也不记接口的底;
    下一次拉取照常再试(真的到头了是空游标, 那才记)"""
    _seed(db, FN.SRC_EM, ["2026-09-01 09:00:00"])
    same = _em([("2026-11-28 22:01:00", "a", ""), ("2026-11-28 07:57:21", "b", "")], "游标1")
    get = _fake_get(monkeypatch, _EM_URL={"": same, "游标1": same})
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["pages"], r["joined"], r["error"], r["lost"], r["bottom"], r["raw"], r["fetched"]) == (1, False, None, [], None, 2, 2)
    assert r["gaps"] == [("2026-09-01 09:00:00", None)]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_EM) is None
    more = _stream("2026-11-28 22:01:00", 1200)                         # 接口正常了(给得更早了): 顺着翻到底(空游标)
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(more))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["joined"], r["bottom"], r["lost"]) == (False, more[1199][0], [])   # 第一次见到底(空游标): 还不下结论
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_EM) is None
    r = FN.pull_flash(FN.SRC_EM, db)                                    # 下一次拉取又翻到了这个底 → 确认
    assert (r["joined"], r["bottom"], r["lost"]) == (False, more[1199][0], [("2026-09-01 09:00:00", more[1199][0])])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_EM) == more[1199][0]


def test_a_gap_buried_deeper_than_the_feed_still_keeps_is_reported_not_chased(db, monkeypatch, chase):
    """新浪只留最近 1 万条。缺口上面积着的条数到了这个数, 这一段就补不回来了: 第一次碰上时翻到接口封顶为止
    (封顶之后的那一页不去要 — 要回来的是封顶的那一页), 如实说「补不回来」(封顶是按条数算的, 这个底是确定的);
    之后的拉取不再为它发一个请求"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 250)
    _seed(db, FN.SRC_SINA, ["2026-11-20 09:00:00"])
    items = _stream("2026-11-30 09:00:00", 300)
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL, keep=250))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert (r["pages"], r["added"], r["joined"], r["error"]) == (3, 250, False, None)      # 第 4 页超出接口留着的页数: 不去要
    assert r["bottom"] == items[249][0] and r["lost"] == [("2026-11-20 09:00:00", items[249][0])]
    assert r["gaps"] == []                                       # 剩下的那一段已经知道补不回来(在 lost 里): 不再说「可能还有缺口」
    assert FN._flash_line(FN.SRC_SINA, r) == (
        f"新浪快讯: +250 行 · ⚠ 1 段比接口留着的还早(2026-11-20 09:00:00 ~ {items[249][0]}), 补不回来 · 至 {items[0][0]}", False)
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert [p["page"] for _u, p in get.calls] == ["1"] and r["joined"] is True
    assert r["lost"] == [("2026-11-20 09:00:00", items[249][0])] and r["gaps"] == []
    assert FN._flash_line(FN.SRC_SINA, r) == (
        f"新浪快讯: +0 行 · ⚠ 1 段比接口留着的还早(2026-11-20 09:00:00 ~ {items[249][0]}), 补不回来 · 至 {items[0][0]}", False)


def test_ths_running_past_its_last_page_stops_there(db, monkeypatch, chase):
    """同花顺翻过了头回空页: 接口到头了(第一页不是空的, 不算这一路取失败)。第一次只记下这个底、不下结论;
    下一次拉取又翻到了同一个底, 才确认: 比接口留着的还早的那一段补不回来"""
    items = _stream("2026-11-30 09:00:00", 150)
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db, since="2026-11-29 00:00:00")
    assert (r["pages"], r["added"], r["joined"], r["error"]) == (3, 150, False, None)   # 不满一页的第 2 页, 空的第 3 页(再要一次确认到底; 第一次落空的不计页数)
    assert r["bottom"] == items[149][0] and r["lost"] == [] and r["gaps"] == [("2026-11-29 00:00:00", None)]
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3", "3"]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_THS, db, since="2026-11-29 00:00:00")
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3", "3"]   # 最新一页; 从缺口那儿(第 2 页)接着往下翻; 第 3 页空(再要一次)
    assert r["bottom"] == items[149][0] and r["lost"] == [("2026-11-29 00:00:00", items[149][0])] and r["gaps"] == []
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) == items[149][0]


def test_a_pull_cut_off_halfway_keeps_what_it_fetched_and_the_next_one_goes_on_from_there(db, monkeypatch, chase):
    """翻到一半被中断(Ctrl-C / 进程被杀): 行每几页写一次, 翻过的那几页在走之前也记成「取到过」; 下一次从断的地方接着补"""
    items = _stream("2026-11-30 09:00:00", 1400)
    _seed(db, FN.SRC_EM, [items[1300][0]])
    monkeypatch.setattr(FN, "_FLUSH_EVERY", 2)

    class Cut(_FeedEm):
        def __call__(self, get, params):
            if len(get.calls) >= 5:
                raise KeyboardInterrupt()
            return super().__call__(get, params)
    _fake_get(monkeypatch, _EM_URL=Cut(items))
    with pytest.raises(KeyboardInterrupt):
        FN.pull_flash(FN.SRC_EM, db)
    assert len(_rows(db, FN.SRC_EM)) == 801                       # 前 4 页每 2 页写一次; 第 5 页没取到
    assert _cov(db, FN.SRC_EM) == [(items[1300][0], items[1300][0]), (items[799][0], items[0][0])]   # 翻过的 4 页记成一段
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert [p["sortEnd"] for _u, p in get.calls][:2] == ["", str(_us(items[799][0]) + 1_000_000)]
    assert (r["pages"], r["added"], r["joined"], r["gaps"]) == (4, 599, True, [])
    assert len(_rows(db, FN.SRC_EM)) == 1400 and _cov(db, FN.SRC_EM) == [(items[1398][0], items[0][0])]


def test_a_pull_interrupted_between_two_flushes_keeps_the_unflushed_pages_too(db, monkeypatch, chase):
    """被中断的时候还没到「每几页写一次」的那一页: 这几页也要在走之前写进去 — 只记覆盖记录、不写行的话, 覆盖记录说这一段
    取到过, 行却永远不在库里, 以后的拉取也不会再去要它们(评审发现: 上一个用例正好断在一次写库之后, 没覆盖到这儿)"""
    items = _stream("2026-11-30 09:00:00", 1400)
    _seed(db, FN.SRC_EM, [items[1300][0]])
    monkeypatch.setattr(FN, "_FLUSH_EVERY", 3)

    class Cut(_FeedEm):
        def __call__(self, get, params):
            if len(get.calls) >= 5:
                raise KeyboardInterrupt()
            return super().__call__(get, params)
    _fake_get(monkeypatch, _EM_URL=Cut(items))
    with pytest.raises(KeyboardInterrupt):
        FN.pull_flash(FN.SRC_EM, db)
    assert len(_rows(db, FN.SRC_EM)) == 801                       # 翻过的 4 页都在库里: 第 3 页之后写了一次, 第 4 页是走之前补写的
    assert _cov(db, FN.SRC_EM) == [(items[1300][0], items[1300][0]), (items[799][0], items[0][0])]
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert r["joined"] is True and r["gaps"] == []
    assert {t for _ts, t in items[:1301]} <= _titles(db, FN.SRC_EM)   # 接上点为止一条不少(比接上点更早的不在要补的范围里)


def test_when_the_last_write_before_an_interrupt_fails_nothing_is_recorded_as_fetched(db, monkeypatch, chase):
    """被中断时那一下补写也写不进去(库被占着): 覆盖记录跟着不记(写进去的只有第 3 页之后那一次的行, 覆盖记录要等一串翻完才记) —
    下一次拉取重新把这几页过一遍, 不能记下「取到过」却没有行"""
    items = _stream("2026-11-30 09:00:00", 1400)
    _seed(db, FN.SRC_EM, [items[1300][0]])
    monkeypatch.setattr(FN, "_FLUSH_EVERY", 3)
    state = {"locked": 0}                                        # 接下来几次写库要失败

    class Cut(_FeedEm):
        def __call__(self, get, params):
            if len(get.calls) >= 5:
                state["locked"] = 1                              # 中断之后的那一下补写写不进去
                raise KeyboardInterrupt()
            return super().__call__(get, params)
    real = FN._write_pages

    def flaky(*a, **k):
        if state["locked"]:
            state["locked"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(FN, "_write_pages", flaky)
    _fake_get(monkeypatch, _EM_URL=Cut(items))
    with pytest.raises(KeyboardInterrupt):
        FN.pull_flash(FN.SRC_EM, db)
    assert state["locked"] == 0                                  # 那一下补写试过了、失败了(那一次「写不进去」被用掉了)
    assert len(_rows(db, FN.SRC_EM)) == 601                       # 只有第 3 页之后那一次写库的
    assert _cov_raw(db, FN.SRC_EM) == [(items[1300][0], items[1300][0], "guessed")]   # 翻过的几页都还没记成取到过
    state["locked"] = 0
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["pages"], r["added"], r["joined"], r["gaps"]) == (7, 800, True, [])   # 从最新一页重新过一遍(前 3 页都是重复的)
    assert _titles(db, FN.SRC_EM) == {t for _ts, t in items} | {"库里原有0"}       # 顺着翻的最后一页翻过了头: 翻到的都算, 一条不少
    assert _cov(db, FN.SRC_EM) == [(items[1399][0], items[0][0])]


def test_writing_every_few_pages_does_not_hold_the_write_lock_across_the_next_request(db, monkeypatch, chase):
    """每取一页就写一次库的时候也一样: 下一次请求发出去之前写锁必须已经放开(替身接口里用另一个连接往同一个库写)"""
    monkeypatch.setattr(FN, "_FLUSH_EVERY", 1)
    items = _stream("2026-11-30 09:00:00", 500)
    _seed(db, FN.SRC_EM, [items[450][0]])
    wrote = []

    def serve(get, params):
        c = sqlite3.connect(str(db), timeout=0.05)                  # 等锁 50 毫秒: 有人握着写锁就会报 database is locked
        try:
            c.execute("INSERT OR IGNORE INTO news_raw(src,pub_time,title) VALUES('major_news',?,'别的写入方')",
                      (f"2026-10-01 00:{len(wrote) // 60:02d}:{len(wrote) % 60:02d}",))
            c.commit()
        finally:
            c.close()
        wrote.append(params["sortEnd"])
        return _FeedEm(items)(get, params)
    _fake_get(monkeypatch, _EM_URL=serve)
    r = FN.pull_flash(FN.SRC_EM, db)
    assert r["joined"] is True and r["added"] == 500 and len(wrote) == 3 and len(_rows(db, "major_news")) == 3


def test_an_item_dated_in_the_future_does_not_extend_what_counts_as_fetched(db, monkeypatch, chase):
    """接口里混进一条时间在未来(接口时钟不对)的条目: 照常入库, 但「取到过」只记到现在 — 不然它之后的新条目全被当成已经取过"""
    monkeypatch.setattr(FN, "_now", lambda: "2026-11-30 12:00:00")
    items = [("2026-12-31 09:00:00", "来自未来")] + _stream("2026-11-30 11:50:00", 3)
    _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert r["added"] == 4 and _cov(db, FN.SRC_EM) == [("2026-11-30 11:48:00", "2026-11-30 12:00:00")]
    new = items[:1] + [("2026-11-30 12:05:00", "之后来的")] + items[1:]
    _fake_get(monkeypatch, _EM_URL=_FeedEm(new))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["added"], r["pages"], r["joined"]) == (1, 1, True)


def test_a_maintenance_pull_interrupted_by_an_error_goes_on_from_where_it_stopped(db, monkeypatch):
    """补历史空洞(--catch-up)中途接口出错: 已经取到的照常入库、也记成「真取到过」; 再补一次, 那一段还作数,
    从它下面接着补 — 不从头再翻一遍(整个命令的接法见 test_catch_up_command)"""
    em = _stream("2026-11-30 09:00:00", 1000)
    _seed_exact(db, FN.SRC_EM, em[900:])                          # 库里只有最早的 100 条: 从那儿到最新都是空洞
    since, big = em[900][0], FN._CATCH_UP_PAGES

    class Flaky(_FeedEm):
        def __call__(self, get, params):
            if len(get.calls) == 3:
                raise OSError("连接被重置")
            return super().__call__(get, params)
    _fake_get(monkeypatch, _EM_URL=Flaky(em))
    r = FN.pull_flash(FN.SRC_EM, db, since=since, max_pages=big)
    assert (r["pages"], r["added"], r["joined"], r["error"], r["lost"], r["before"]) == (
        2, 400, False, "第 3 页没取到: OSError: 连接被重置", [], since)
    assert r["oldest"] == em[399][0] and r["gaps"] == [(since, None)]
    assert FN._flash_line(FN.SRC_EM, r) == (
        f"东财快讯: +400 行 · ⚠ 往前翻页时出错(第 3 页没取到: OSError: 连接被重置), 只补到 {em[399][0]}, "
        f"与库里原有的 {since} 之间可能还有缺口 · 至 {em[0][0]}", False)
    assert _cov_raw(db, FN.SRC_EM) == [(em[399][0], em[0][0], "ok")]      # 取到的两页记成「真取到过」
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(em))
    r = FN.pull_flash(FN.SRC_EM, db, since=since, max_pages=big)
    assert [p["sortEnd"] for _u, p in get.calls] == [
        "", str(_us(em[399][0]) + 1_000_000), str(_us(em[598][0])), str(_us(em[798][0]))]   # 不把上一次取过的两页再取一遍
    assert (r["pages"], r["added"], r["joined"], r["gaps"], r["lost"], r["reached"]) == (4, 500, True, [], [], since)
    assert r["oldest"] == em[998][0]
    assert FN._flash_line(FN.SRC_EM, r) == (
        f"东财快讯: +500 行 · 往前翻了 3 页, 补到 {em[998][0]}(接上了库里原有的 {since}) · 至 {em[0][0]}", False)
    assert _cov(db, FN.SRC_EM) == [(em[998][0], em[0][0])] and len(_rows(db, FN.SRC_EM)) == 1000   # 覆盖记录只记翻过的页(到 em[998])


def test_a_database_from_before_the_record_existed_is_taken_as_covered_until_a_catch_up(db, monkeypatch, chase, capsys):
    """老库(还没有覆盖记录): 第一次用的时候把已有的行「推定」为取到过的 — 以前留下的空洞藏在里面, 增量拉取不去翻它们
    (只补最新一条之后的); 跑维护命令, 推定的那一段作废、重新取一遍, 空洞就补上了"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_EM, items[:100] + items[300:400] + items[500:])       # 以前每次只取最新一页留下的: 中间两段空洞
    sina, ths = _stream("2026-11-30 08:00:00", 5, tag="新浪"), _stream("2026-11-30 07:00:00", 5, tag="同花顺")
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(items), _SINA_URL=_feed_pages(sina, FN._SINA_URL), _THS_URL=_feed_pages(ths, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["pages"], r["added"], r["joined"], len(get.calls)) == (1, 100, True, 1)   # 只请求一次: 更早的空洞不去碰
    assert _cov_raw(db, FN.SRC_EM) == [(items[599][0], items[0][0], "guessed"), (items[199][0], items[0][0], "ok")]   # 按时间排
    get.calls.clear()
    res = FN.catch_up(items[599][0], db)                                    # 维护命令: 补到库里最早的一条
    assert (res[FN.SRC_EM]["pages"], res[FN.SRC_EM]["added"], res[FN.SRC_EM]["joined"]) == (3, 200, True)
    assert res[FN.SRC_EM]["gaps"] == [] and res[FN.SRC_EM]["lost"] == []
    assert _cov_raw(db, FN.SRC_EM) == [(items[599][0], items[0][0], "ok")]
    assert _titles(db, FN.SRC_EM) == {t for _ts, t in items}
    assert res[FN.SRC_SINA]["added"] == 5 and res[FN.SRC_THS]["added"] == 5
    capsys.readouterr()


def test_the_maintenance_command_without_a_time_refills_back_to_the_oldest_row(db, monkeypatch, capsys):
    """--catch-up 不给时刻: 每一路都补到库里这个来源最早的一条为止(接口还给得出来的都取回来)"""
    em = _stream("2026-11-30 09:00:00", 500)
    sina, ths = _stream("2026-11-30 08:00:00", 60, tag="新浪"), _stream("2026-11-30 07:00:00", 60, tag="同花顺")
    _seed_exact(db, FN.SRC_EM, em[450:])
    _seed_exact(db, FN.SRC_SINA, sina[55:])
    _seed_exact(db, FN.SRC_THS, ths[55:])
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(em), _SINA_URL=_feed_pages(sina, FN._SINA_URL), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.catch_up(None, db)
    assert {s: (res[s]["added"], res[s]["joined"], res[s]["before"], res[s]["reached"], res[s]["pages"]) for s in FN.FLASH} == {
        FN.SRC_EM: (450, True, em[499][0], em[499][0], 3),                       # 库里最早的一条是 em[499]
        FN.SRC_SINA: (55, True, sina[59][0], sina[59][0], 1), FN.SRC_THS: (55, True, ths[59][0], ths[59][0], 1)}
    assert [(u.split("/")[2], p.get("page")) for u, p in get.calls] == [
        ("np-weblist.eastmoney.com", None), ("np-weblist.eastmoney.com", None), ("np-weblist.eastmoney.com", None),
        ("zhibo.sina.com.cn", "1"), ("news.10jqka.com.cn", "1")]
    assert FN.last_pull(db) is not None                                     # 维护命令也是一次拉取


def test_the_maintenance_command_pages_even_with_the_switch_off(db, monkeypatch):
    """关着开关的时候增量只取一页, 但维护命令是明确要补: 照样往前翻(两个用例的库里都没有覆盖记录)"""
    monkeypatch.setattr(FN, "CATCH_UP", False)
    em = _stream("2026-11-30 09:00:00", 500, tag="东财")
    _seed_exact(db, FN.SRC_EM, em[450:])
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(em))
    res = FN.catch_up(None, db)
    assert (res[FN.SRC_EM]["pages"], res[FN.SRC_EM]["added"], res[FN.SRC_EM]["joined"]) == (3, 450, True)
    r = FN.pull_flash(FN.SRC_EM, db)                                  # 增量: 关着开关, 只取最新一页
    em = [u for u, _p in get.calls if "eastmoney" in u]
    assert len(em) == 4, em                                        # 维护命令: 3 页; 增量: 关着开关只取 1 页


def test_a_gap_with_exactly_as_many_rows_above_it_as_the_feed_keeps_is_unreachable(db, monkeypatch, chase):
    """缺口上面积着的行数正好等于接口留着的条数: 接口还给得出来的最早一条就是缺口上沿那一条, 缺口里一条也够不着 —
    和「超过」一样算补不回来, 不去要(要了也是白翻: 翻到的全是已经取到的)"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 200)
    items = _stream("2026-11-30 09:00:00", 400)
    _seed_exact(db, FN.SRC_SINA, items[:200] + items[300:])      # 上面一段正好 200 行; 中间 100 条是缺口
    _set_cov(db, FN.SRC_SINA, [(items[199][0], items[0][0], "ok"), (items[399][0], items[300][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL, keep=200))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert [p["page"] for _u, p in get.calls] == ["1"]           # 只取最新一页; 缺口不去要
    assert (r["joined"], r["lost"], r["gaps"], r["bottom"]) == (True, [(items[300][0], items[199][0])], [], None)
    assert _titles(db, FN.SRC_SINA) == {t for _ts, t in items[:200] + items[300:]}   # 缺口里的一条也没取到(补不回来)
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_SINA) is None               # 没去翻到底: 不记「接口的底」


class _FeedShrinking:
    """新浪接口的替身: 给完第 after 页之后, 接口撤走一条(drop = 那时候这条在接口里的序号; 这一条前面已经给过了)。
    两次请求之间撤了条目, 后面的都往前挪一位, 两页交界处的那一条就被跳过了(12-03 核对生产库时见到的: 新浪 1 万条里漏了 1 条)。
    新条目插进来只是让两页重叠, 不会漏 — 见 test_new_items_arriving_while_paging_by_page_number_do_not_skip_anything"""

    def __init__(self, items, drop, after):
        self.items, self.drop, self.after, self.served = list(items), drop, after, 0

    def __call__(self, get, params):
        self.served += 1
        if self.served == self.after + 1:
            del self.items[self.drop]
        return _feed_pages(self.items, FN._SINA_URL)(get, params)


def test_an_item_withdrawn_between_two_pages_is_skipped_and_a_refetch_gets_it_back(db, monkeypatch, chase):
    """按页号翻的接口: 两次请求之间接口撤掉一条(撤走的那条前面已经给过了), 后面的都往前挪一位, 两页交界处的那一条就被跳过了。
    覆盖记录上看不出来(这一段照样算取到过), 以后的拉取也不会再去要它。把这一段重新取一遍(refetch=True): 交界落在别处,
    漏掉的这条就回来了; 已有的覆盖记录不动(不作废 — 和「先作废再取」结果一样, 中途断了也不会留下缺口)"""
    items = _stream("2026-11-30 09:00:00", 450)                 # 每分钟一条
    _seed_exact(db, FN.SRC_SINA, [items[445]])                  # 库里原有的最新一条: 翻到第 5 页才够得着
    get = _fake_get(monkeypatch, _SINA_URL=_FeedShrinking(items, drop=110, after=2))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert (r["pages"], r["added"], r["joined"], r["error"], r["gaps"]) == (5, len(items) - 2, True, None, [])   # 看上去是齐的: 取到 449 条, 库里原有 1 条
    assert _titles(db, FN.SRC_SINA) == {t for _ts, t in items} - {items[200][1]}   # 只少交界处跳过的那一条
    cov = [(items[449][0], items[0][0], "ok"), (items[445][0], items[445][0], "guessed")]
    assert _cov_raw(db, FN.SRC_SINA) == cov                     # 漏掉的那一条就藏在「取到过」的这一段里
    get.calls.clear()
    assert FN.pull_flash(FN.SRC_SINA, db)["added"] == 0 and [p["page"] for _u, p in get.calls] == ["1"]   # 以后的拉取不会再去要它
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_SINA, db, since=items[445][0], refetch=True)
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3", "4", "5"]      # 从最新一页顺着翻到起点, 不跳
    assert (r["added"], r["pages"], r["joined"], r["error"], r["gaps"]) == (1, 5, True, None, [])
    assert r["before"] == r["reached"] == items[445][0] and FN._refetched(r) is True
    assert _titles(db, FN.SRC_SINA) == {t for _ts, t in items}   # 交界处漏掉的那条回来了: 一条不少
    assert _cov_raw(db, FN.SRC_SINA) == cov                     # 覆盖记录原样


def test_a_refetch_needs_a_starting_time(db, monkeypatch):
    """refetch 不给起点就不知道重取到哪儿为止: 直接报错, 一个接口都不调"""
    get = _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026-11-30 09:00:00", "a")])})
    with pytest.raises(ValueError, match="refetch 要和 since"):
        FN.pull_flash(FN.SRC_SINA, db, refetch=True)
    assert get.calls == [] and not db.exists()                  # 库都还没建


def test_a_refetch_cut_off_halfway_leaves_the_coverage_records_as_they_were(db, monkeypatch, chase):
    """重取中途出错: 已经取到的照常入库, 已有的覆盖记录一条不动(不作废 — 和先作废再取不一样, 断在半路也不留缺口);
    结果不算「做完」(_refetched): 不记「上一次重取」的时刻, 下一次接着重取"""
    items = _stream("2026-11-30 09:00:00", 450)
    _seed_exact(db, FN.SRC_SINA, items[300:])                   # 库里原有的: 只有最早的一段
    feed = _feed_pages(items, FN._SINA_URL)
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "max_pages", 2)
    get = _fake_get(monkeypatch, _SINA_URL=feed)
    assert FN.pull_flash(FN.SRC_SINA, db)["added"] == 200       # 增量翻到页数上限: 最新两段取到了, 中间还空着
    cov = [(items[449][0], items[300][0], "guessed"), (items[199][0], items[0][0], "ok")]   # 推定的那一段 = 库里原有的最早一段
    assert _cov_raw(db, FN.SRC_SINA) == cov
    con = sqlite3.connect(str(db))
    con.execute("DELETE FROM news_raw WHERE title=?", (items[50][1],))       # 最新一段里交界处漏掉的那一条
    con.commit()
    con.close()

    def serve(get, params):
        if int(params["page"]) == 3:
            raise RuntimeError("连接超时")
        return feed(get, params)
    get = _fake_get(monkeypatch, _SINA_URL=serve)
    r = FN.pull_flash(FN.SRC_SINA, db, since=items[445][0], max_pages=10, refetch=True)
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3"]
    assert (r["added"], r["pages"], r["error"], r["joined"], r["bottom"]) == (
        1, 2, "第 3 页没取到: RuntimeError: 连接超时", False, None)      # pages 只数取到了的
    assert FN._refetched(r) is False
    assert _cov_raw(db, FN.SRC_SINA) == cov                     # 一条没动: 推定的那一条没作废, 也没有多出一段
    assert _titles(db, FN.SRC_SINA) == {t for _ts, t in items[:200] + items[300:]}   # 前两页取到的(含补回来的那一条)都在


def test_the_maintenance_command_can_refetch_and_remembers_when_it_did(db, monkeypatch):
    """--catch-up … --refetch: 不作废已有的覆盖记录, 把那个时刻之后的重新取一遍(以前的拉取在两页交界处漏掉的条目这样
    补回来)。做完的那几路记下「上一次重取」的时刻 — 定期复查从这次算起; 没做完的不记, 再跑一遍就是"""
    em = _stream("2026-11-30 09:00:00", 450, tag="东财")
    sina, ths = _stream("2026-11-30 08:00:00", 60, tag="新浪"), _stream("2026-11-30 07:00:00", 60, tag="同花顺")
    _seed_exact(db, FN.SRC_EM, em)                              # 东财: 都在库里
    _seed_exact(db, FN.SRC_SINA, [x for x in sina if x[1] != sina[10][1]])    # 新浪: 以前漏了一条
    _seed_exact(db, FN.SRC_THS, ths[10:])
    # 新浪那一段是「推定」的(老库里留下的): 平常的维护命令会把它作废再取; 重取不作废
    for src, span, kind in ((FN.SRC_EM, (em[449], em[0]), "ok"), (FN.SRC_SINA, (sina[59], sina[0]), "guessed"),
                            (FN.SRC_THS, (ths[59], ths[10]), "ok")):
        _set_cov(db, src, [(span[0][0], span[1][0], kind)])
    before = {src: _cov_raw(db, src) for src in FN.FLASH}
    _fake_get(monkeypatch, _EM_URL=_FeedEm(em), _SINA_URL=_feed_pages(sina, FN._SINA_URL),
              _THS_URL={1: RuntimeError("连接超时")})
    monkeypatch.setattr(FN, "_now", lambda: _NOW)
    res = FN.catch_up("2026-11-29 00:00:00", db, refetch=True)
    # 东财 / 新浪都翻到了接口的底(比要重取的起点还早): 这个底只见过这一次, 还不算做完(见 _set_floor); 同花顺出错
    assert {s: (res[s]["added"], res[s]["error"], FN._refetched(res[s])) for s in FN.FLASH} == {
        FN.SRC_EM: (0, None, False), FN.SRC_SINA: (1, None, False), FN.SRC_THS: (0, "RuntimeError: 连接超时", False)}
    # 覆盖记录: 一条没作废。新浪推定的那一笔留着, 重取的这一段另记成「真取到过」(两笔的时间一样)
    assert {src: _cov_raw(db, src) for src in FN.FLASH} == {
        **before, FN.SRC_SINA: before[FN.SRC_SINA] + [(sina[59][0], sina[0][0], "ok")]}
    assert _titles(db, FN.SRC_SINA) == {t for _ts, t in sina}
    # 一天以后: 三路都还没记「上一次重取」的时刻
    assert {src: FN._rescan_window(src, _ago(1), db) for src in FN.FLASH} == {
        FN.SRC_EM: _ago(8), FN.SRC_SINA: _ago(6), FN.SRC_THS: _ago(8)}
    res = FN.catch_up("2026-11-29 00:00:00", db, refetch=True)      # 再跑一遍: 东财 / 新浪又翻到了同一个底 → 做完了, 这才记时刻
    assert {s: (res[s]["added"], res[s]["error"], FN._refetched(res[s])) for s in FN.FLASH} == {
        FN.SRC_EM: (0, None, True), FN.SRC_SINA: (0, None, True), FN.SRC_THS: (0, "RuntimeError: 连接超时", False)}
    assert {src: FN._rescan_window(src, _NOW, db) for src in FN.FLASH} == {
        FN.SRC_EM: None, FN.SRC_SINA: None, FN.SRC_THS: _ago(7)}


def test_a_manual_refetch_that_does_not_reach_back_to_the_last_rescan_does_not_reset_the_clock(db, monkeypatch):
    """手动重取一段很近的(起点比上一次重取的时刻还晚): 「上一次重取 ~ 这次起点」之间那一段还没重取过, 时刻不能记成现在 —
    记了的话那一段就再也不会被重取(评审发现)。起点接得上上一次重取(不晚于它)的才把时刻往前挪"""
    items = _stream("2026-11-30 09:00:00", 1500, step=300)       # 每 5 分钟一条, 约五天
    em, ths = _stream("2026-11-30 08:00:00", 1, tag="东财"), _stream("2026-11-30 07:00:00", 1, tag="同花顺")
    _seed_exact(db, FN.SRC_SINA, items)
    _set_cov(db, FN.SRC_SINA, [(items[1499][0], items[0][0], "ok")])
    _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL), _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    now, last = "2026-12-05 02:03:04", "2026-12-01 02:03:04"
    monkeypatch.setattr(FN, "_now", lambda: now)
    _rescanned(db, last)
    res = FN.catch_up("2026-12-04 02:03:04", db, refetch=True)                   # 只重取最近一天
    assert {s: (res[s]["added"], FN._refetched(res[s])) for s in FN.FLASH} == {
        FN.SRC_SINA: (0, True), FN.SRC_EM: (len(em), True), FN.SRC_THS: (len(ths), True)}   # 东财 / 同花顺库里原来是空的
    assert {src: FN._rescan_window(src, now, db) for src in FN.FLASH} == {
        FN.SRC_SINA: "2026-11-30 02:03:04", FN.SRC_EM: None, FN.SRC_THS: None}   # 时刻没动: 新浪到期了, 还是从上一次重取的时刻起(东财 / 同花顺还没到)
    res = FN.catch_up("2026-11-29 02:03:04", db, refetch=True)                   # 起点比上一次重取还早: 接得上, 时刻才往前挪
    assert res[FN.SRC_SINA]["pages"] == 4 and FN._refetched(res[FN.SRC_SINA]) is True
    assert {src: FN._rescan_window(src, now, db) for src in FN.FLASH} == {src: None for src in FN.FLASH}


def test_the_refetch_switch_on_the_command_line(db, monkeypatch, capsys):
    """命令行: --refetch 要和 --catch-up 一起用(先说从哪个时刻起重新取); 单给 --refetch 直接报用法错误, 什么都不做"""
    calls, real = [], FN.catch_up
    monkeypatch.setattr(FN, "catch_up", lambda since=None, path=None, refetch=False: calls.append((since, refetch)) or {})
    monkeypatch.setattr(sys, "argv", ["fetch_news.py", "--catch-up", "2026-11-29 00:00:00", "--refetch"])
    assert FN.main() == 0 and calls == [("2026-11-29 00:00:00", True)]
    monkeypatch.setattr(FN, "run", lambda *a, **k: pytest.fail("单给 --refetch 不该走到回补"))
    monkeypatch.setattr(sys, "argv", ["fetch_news.py", "--refetch"])
    with pytest.raises(SystemExit) as e:
        FN.main()
    assert e.value.code == 2 and calls == [("2026-11-29 00:00:00", True)]
    assert "--refetch 要和 --catch-up 一起用" in capsys.readouterr().err
    # --catch-up 给的时刻不对(日历上没有的 2 月 30 日): 像用法错误一样报出来(用法 + 原因, 退出码 2), 不抛一屏回溯
    monkeypatch.setattr(FN, "catch_up", real)
    monkeypatch.setattr(sys, "argv", ["fetch_news.py", "--catch-up", "2026-02-30 10:00:00"])
    with pytest.raises(SystemExit) as e:
        FN.main()
    assert e.value.code == 2 and "since 应为 YYYY-MM-DD HH:MM:SS, 收到 '2026-02-30 10:00:00'" in capsys.readouterr().err


def test_a_source_with_nothing_in_the_database_is_not_counted_as_refetched(db, monkeypatch):
    """--catch-up --refetch 不给时刻: 库里一条都没有的来源只取最新一页(没什么可重取的), 不能把「上一次重取」记成现在 —
    记了的话这一路接下来的定期复查要晚好几天(评审发现)"""
    items = _stream("2026-11-30 09:00:00", 450)
    _seed_exact(db, FN.SRC_SINA, items[400:])
    _set_cov(db, FN.SRC_SINA, [(items[449][0], items[400][0], "ok")])
    em, ths = _stream("2026-11-30 08:00:00", 1, tag="东财"), _stream("2026-11-30 07:00:00", 1, tag="同花顺")
    now = "2026-12-03 02:03:04"
    monkeypatch.setattr(FN, "_now", lambda: now)
    _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL), _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.catch_up(None, db, refetch=True)
    assert FN._refetched(res[FN.SRC_SINA]) is True and res[FN.SRC_EM]["pages"] == 1 and res[FN.SRC_THS]["pages"] == 1
    assert FN._rescan_window(FN.SRC_SINA, now, db) is None                       # 这一路重取到底了: 时刻记上了
    assert all(FN._rescan_window(src, now, db) is not None for src in (FN.SRC_EM, FN.SRC_THS))   # 库里原来是空的: 没什么可重取, 不记


def test_ths_is_paged_to_its_real_end_however_many_items_it_keeps(db, monkeypatch, chase):
    """同花顺留的是「最近三十天」, 条数随行情冷热变(12-03 实测 12,654 条, 比 12-02 量出来的 12,600 多): 翻到接口回空页才算到底,
    不按一个写死的条数提前收工 — 不然排在后面的那几百条明明取得到, 却被说成「补不回来」(评审提出)"""
    assert "keep" not in FN.FEEDS[FN.SRC_THS], "同花顺按时间留条目, 条数不固定: 不设「接口留着的条数」"
    items = _stream("2026-11-30 09:00:00", 13050)
    _seed_exact(db, FN.SRC_THS, items[:12650] + items[12700:])      # 缺口 items[12650:12700]: 它上面已经积着 12,650 行
    _set_cov(db, FN.SRC_THS, [(items[12649][0], items[0][0], "ok"), (items[13049][0], items[12700][0], "ok")])
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db, max_pages=200)
    assert [p["page"] for _u, p in get.calls] == ["1", "127", "128"]
    assert (r["added"], r["joined"], r["lost"], r["gaps"], r["bottom"]) == (50, True, [], [], None)
    assert _titles(db, FN.SRC_THS) == {t for _ts, t in items}
    _set_cov(db, FN.SRC_THS, [(items[12649][0], items[0][0], "ok")])          # 再往下的那一段库里没有: 一路翻到接口回空页为止
    con = sqlite3.connect(str(db))
    con.execute("DELETE FROM news_raw WHERE pub_time <= ?", (items[12649][0],))
    con.commit()
    con.close()
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_THS, db, max_pages=200, since="2026-11-01 00:00:00")
    assert [p["page"] for _u, p in get.calls] == ["1"] + [str(k) for k in range(126, 133)] + ["132"]   # 一直翻到接口回空页(第 132 页), 再要一次确认
    assert (r["added"], r["joined"], r["lost"], r["gaps"], r["below"], r["bottom"]) == (
        len(items) - 12649, False, [], [], ("2026-11-01 00:00:00", items[13049][0]), items[13049][0])   # 比原先写死的 12,600 条多出来的那 401 条也取到了; 再往前的够不着 — 不过这个底只见过一次, 先不说「补不回来」(要再确认一次, 见后面的用例)
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None


def _pages_down(items, since, size):
    """从最新一页顺着翻到 since 为止要几页(页长 size): 第一条不晚于 since 的条目在第几页"""
    return next(i for i, (ts, _t) in enumerate(items) if ts <= since) // size + 1


def test_an_empty_page_where_a_seek_landed_steps_back_page_by_page(db, monkeypatch, chase):
    """跳到缺口那儿, 落点那一页是空的: 页号是按缺口上沿之后的行数估的, 库里的行比接口现在的排名多出好几页(接口撤掉过很多条)
    才会估过了头 — 缺口其实还在前面的页里。要往新一页页退回去找到它(退的时候不用一页确认两次: 空页上不记任何东西),
    也不能拿这一页当「接口的底」记下来(它比真正的底新, 比它早的缺口从此全被当成补不回来)。
    评审第二轮提出: 先前的写法是每一回都白跳一次、缺口永远补不上"""
    items = _stream("2026-11-30 09:00:00", 260)                 # 接口一共 3 页
    extra = [(f"2026-11-30 07:{i // 60:02d}:{i % 60:02d}", f"接口早就撤走的{i:03d}") for i in range(400)]   # 缺口上面那一段里接口撤走的 400 条: 库里有, 排名里没有
    _seed_exact(db, FN.SRC_THS, items[:150] + items[250:] + extra)       # 中间 items[150:250] 是缺口
    _set_cov(db, FN.SRC_THS, [(items[149][0], items[0][0], "ok"), (items[259][0], items[250][0], "ok")])
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db)                     # 缺口上沿之后有 150 + 400 = 550 行 → 估在第 6 页
    assert [p["page"] for _u, p in get.calls] == ["1", "6", "5", "4", "3", "2", "3"]   # 落点落空 → 一页页往新退; 第 3 页整页比缺口上沿还早 → 再退一页; 从第 2 页往下翻到接上
    assert (r["added"], r["joined"], r["error"], r["gaps"], r["lost"], r["bottom"]) == (100, True, None, [], [], None)
    assert _titles(db, FN.SRC_THS) == {t for _ts, t in items} | {t for _ts, t in extra}
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None                # 没记「接口的底」


def test_a_seek_that_lands_past_the_end_of_the_feed_steps_back_and_finds_the_real_end(db, monkeypatch, chase):
    """同上, 但要补的那一段比接口给的还早(维护命令): 退回去找到接口真正的底, 记的底是真正的底 —
    不是手里上面几页的「最早一条」(评审第一轮提出: 记成底的话比它早的缺口从此全被当成补不回来)。
    这个底第一次只记下、不下结论; 再跑一遍又翻到了同一个底, 才说「补不回来」"""
    items = _stream("2026-11-30 09:00:00", 300)                 # 接口一共 3 页
    since = "2026-11-29 00:00:00"                                  # 比接口给的还早
    extra = [(f"2026-11-30 06:{i // 60:02d}:{i % 60:02d}", f"接口早就不给的{i:03d}") for i in range(400)]   # 缺口上面那段里接口早就不给的 400 行
    _seed_exact(db, FN.SRC_SINA, items[:200] + extra)
    _set_cov(db, FN.SRC_SINA, [(items[199][0], items[0][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL))
    r = FN.pull_flash(FN.SRC_SINA, db, since=since)               # 缺口上沿之后有 200 + 400 = 600 行 → 估在第 6 页
    assert [p["page"] for _u, p in get.calls] == ["1", "6", "5", "4", "3", "2", "3", "4", "4"]   # 退到第 2 页往下翻过第 3 页, 第 4 页空(再要一次确认)才是底
    assert (r["added"], r["joined"], r["bottom"], r["lost"], r["gaps"], r["below"]) == (
        100, False, items[299][0], [], [], (since, items[299][0]))     # 第一次翻到真正的底: 先不说补不回来, 还要再确认一次
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_SINA) is None
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_SINA, db, since=since)               # 再跑一遍: 又翻到了同一个底 → 确认(上沿之后有 300 + 400 = 700 行 → 估在第 7 页)
    assert [p["page"] for _u, p in get.calls] == ["1", "7", "6", "5", "4", "3", "4", "4"]
    assert (r["added"], r["joined"], r["bottom"], r["lost"], r["gaps"], r["below"]) == (
        0, False, items[299][0], [(since, items[299][0])], [], None)
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_SINA) == items[299][0]       # 接口真正的底
    assert FN._flash_line(FN.SRC_SINA, r) == (
        f"新浪快讯: +0 行 · ⚠ 1 段比接口留着的还早({since} ~ {items[299][0]}), 补不回来 · 至 {items[0][0]}", False)


def test_a_feed_that_goes_dark_midway_does_not_lose_the_rest_of_the_gap_for_good(db, monkeypatch, chase):
    """往前补缺口补到一半, 接口一阵抽风、连着回两个空页: 从返回上看和「到底了」一模一样。只凭这一次就把缺口下面那段
    判成「补不回来」的话, 接口恢复以后也再不会去要它 — 底只往新的方向挪, 记错了改不回来。所以第一次见到底只记下、
    不算确认: 这一段留在缺口里, 下一次拉取接着要, 接口好了就补上(评审发现)"""
    items = _stream("2026-11-30 09:00:00", 450)
    _seed_exact(db, FN.SRC_THS, items[400:])                      # 库里只有最早的一段: 从 items[399] 往上到最新都是缺口
    _set_cov(db, FN.SRC_THS, [(items[449][0], items[400][0], "ok")])
    dark, seen = {"from": 3}, []
    real = _feed_pages(items, FN._THS_URL)

    def serve(get, params):
        seen.append(int(params["page"]))
        return _ths([]) if len(seen) >= dark["from"] else real(get, params)
    get = _fake_get(monkeypatch, _THS_URL=serve)
    r = FN.pull_flash(FN.SRC_THS, db)
    assert seen == [1, 2, 3, 3] and r["bottom"] == items[199][0]   # 两页之后接口黑了: 第 3 页空, 再要一次还是空
    assert (r["added"], r["joined"], r["error"], r["lost"], r["gaps"]) == (200, False, None, [], [(items[400][0], None)])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None                 # 这个「底」不算数
    dark["from"], seen = 10 ** 9, []                              # 接口恢复了
    r = FN.pull_flash(FN.SRC_THS, db)
    assert seen == [1, 2, 3, 4, 5] and (r["added"], r["joined"], r["error"], r["lost"], r["gaps"]) == (200, True, None, [], [])
    assert _titles(db, FN.SRC_THS) == {t for _ts, t in items}     # 缺口补齐了, 一条不少


def test_a_transient_empty_cursor_does_not_make_the_rest_of_the_gap_unreachable(db, monkeypatch, chase):
    """东财: 接口给了一页有内容的, 游标却是空的(一时的毛病, 平时空游标 = 到头了): 只见过这一次同样不算到底"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_EM, items[500:])
    _set_cov(db, FN.SRC_EM, [(items[599][0], items[500][0], "ok")])
    dark = {"on": True}
    real = _FeedEm(items)

    def serve(get, params):
        page = real(get, params)
        if dark["on"] and params["sortEnd"] != "":
            page["data"]["sortEnd"] = ""                            # 有内容, 游标却是空的
        return page
    _fake_get(monkeypatch, _EM_URL=serve)
    r = FN.pull_flash(FN.SRC_EM, db)
    assert r["bottom"] == items[399][0] and (r["added"], r["joined"], r["error"], r["lost"], r["gaps"]) == (
        400, False, None, [], [(items[500][0], None)])            # 两页都取到了(第二页的游标是空的): 从这一页的最早一条往下算「到底了」
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_EM) is None
    dark["on"] = False
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["added"], r["joined"], r["error"], r["lost"], r["gaps"]) == (100, True, None, [], [])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_EM) is None
    assert _titles(db, FN.SRC_EM) == {t for _ts, t in items}


def test_the_unreachable_part_of_a_gap_is_written_as_the_part_that_is_still_missing(db, monkeypatch, chase):
    """正在补的那一段翻到了接口的底(新浪封顶)、底又比这一段的上沿还新 — 库里那一段的尾巴接口已经不留了:
    「补不回来」的范围是这一段还空着的部分, 不伸进库里已有的那一段; 同一段也不能同时出现在「还补得回来」里
    (评审 skill 两次指出)。跨来源去重让库里的行数比接口的排名少: 封顶线附近的缺口排计划时够得着、翻的时候才够不着"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 300)
    items = _stream("2026-11-30 09:00:00", 900)
    _seed_exact(db, FN.SRC_SINA, items[250:320] + items[500:560])
    _set_cov(db, FN.SRC_SINA, [(items[319][0], items[250][0], "ok"), (items[559][0], items[500][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL, keep=300))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3"]        # 第 3 页接上库里原有的; 再往后的页号接口不给(封顶)
    assert (r["joined"], r["error"], r["bottom"], r["lost"], r["gaps"], r["below"]) == (
        False, None, items[299][0], [(items[500][0], items[319][0])], [], None)
    line = FN._flash_line(FN.SRC_SINA, r)[0]
    assert f"⚠ 1 段比接口留着的还早({items[500][0]} ~ {items[319][0]}), 补不回来" in line, line
    assert "没取到" not in line and "可能还有缺口" not in line, line


def test_gaps_older_than_the_one_where_the_feed_ended_are_unreachable_too(db, monkeypatch, chase):
    """翻到了接口的底: 正在补的那一段够不着, 比它更早、这一趟没轮到的几段同样够不着(底比它们都新)。底要两次才算 —
    这一次正好是第二次(上一次见过一回), 所以一并写进「补不回来」, 不留到下一次拉取才改口(评审 skill 指出)"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_THS, items[:100] + items[200:260] + items[320:400] + items[450:500])
    _set_cov(db, FN.SRC_THS, [(items[99][0], items[0][0], "ok"), (items[259][0], items[200][0], "ok"),
                              (items[399][0], items[320][0], "ok"), (items[499][0], items[450][0], "ok")])
    con = FN._conn(db)
    FN._set_floor(con, FN.SRC_THS, items[279][0])                      # 这个底上一次见过一回(待确认)
    con.commit()
    con.close()
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items[:280], FN._THS_URL))   # 接口到 items[279] 为止
    r = FN.pull_flash(FN.SRC_THS, db)
    assert (r["joined"], r["error"], r["bottom"]) == (False, None, items[279][0])
    assert r["lost"] == [(items[450][0], items[399][0]), (items[320][0], items[279][0])]
    assert r["gaps"] == []
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) == items[279][0]
    line = FN._flash_line(FN.SRC_THS, r)[0]
    assert f"⚠ 2 段比接口留着的还早({items[450][0]} ~ {items[279][0]}), 补不回来" in line, line
    assert "没取到" not in line and "可能还有缺口" not in line and "再确认" not in line, line


def test_a_refetch_does_not_call_an_old_gap_below_the_feed_floor_still_fillable(db, monkeypatch, chase):
    """重取(--refetch / 定期复查)不去补中段的老缺口: 比接口的底还早的那种要照实说「补不回来」,
    不能列进「还补得回来, 下一次接着补」(评审 skill 指出)。这里的老缺口跨在 since 上: 它比底还早, 可重取只翻到接口的底"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_THS, items[:100] + items[150:200] + items[400:450])
    _set_cov(db, FN.SRC_THS, [(items[99][0], items[0][0], "ok"), (items[199][0], items[150][0], "ok"),
                              (items[449][0], items[400][0], "ok")])
    con = FN._conn(db)
    FN._set_floor(con, FN.SRC_THS, items[149][0], certain=True)        # 接口到 items[149] 为止(确认过的)
    con.commit()
    con.close()
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items[:150], FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db, since=items[300][0], refetch=True)
    assert (r["joined"], r["error"], r["bottom"], len(get.calls)) == (False, None, items[149][0], 4)   # 两页 + 空页要了两次
    assert (r["lost"], r["gaps"], r["below"]) == ([(items[400][0], items[199][0]), (items[300][0], items[149][0])], [], None)
    line = FN._flash_line(FN.SRC_THS, r)[0]
    assert "补不回来" in line and "没取到" not in line and "没补到" not in line, line


def test_a_refetch_does_not_report_old_gaps_older_than_its_start(db, monkeypatch, chase):
    """重取(--refetch / 定期复查)只管起点之后的那一段: 库里比起点还早的老缺口(够得着的)它不去补, 也不在它的结果里报成
    「还补得回来, 下一次接着补」— 那是平时拉取的事, 报在重取的结果里会和「做完了」混在一起看不懂"""
    items = _stream("2026-11-30 09:00:00", 900)
    _seed_exact(db, FN.SRC_THS, items[:200] + items[400:500] + items[700:])      # 两道老缺口: items[200:400]、items[500:700]
    _set_cov(db, FN.SRC_THS, [(items[99][0], items[0][0], "ok"), (items[499][0], items[400][0], "ok"),
                              (items[899][0], items[700][0], "ok")])
    _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    since = items[50][0]
    r = FN.pull_flash(FN.SRC_THS, db, since=since, refetch=True, max_pages=1)     # 第一页就翻过了起点
    assert (r["joined"], r["error"], r["gaps"], r["lost"], r["below"]) == (True, None, [], [], None)
    assert FN._refetched(r) is True and "没取到" not in FN._flash_line(FN.SRC_THS, r)[0]
    r = FN.pull_flash(FN.SRC_THS, db)                                   # 平时的拉取照旧管这两道缺口: 接着补上(补的就是那两道, 400 条)
    assert (r["joined"], r["added"], r["gaps"]) == (True, 200 + 200, [])


def test_an_old_gap_already_inside_the_unreachable_stretch_is_not_counted_twice(db, monkeypatch, chase):
    """重取的时候 since 比接口的底还早: 「since ~ 底」整块已经写进「补不回来」, 夹在里面的老缺口不再各记一段
    (任务日志里会写成「2 段」), 也不列进「还补得回来」"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_THS, items[:100] + items[200:260])
    _set_cov(db, FN.SRC_THS, [(items[259][0], items[200][0], "ok"), (items[99][0], items[0][0], "ok")])
    con = FN._conn(db)
    FN._set_floor(con, FN.SRC_THS, items[149][0], certain=True)        # 接口到 items[149] 为止(确认过的)
    con.commit()
    con.close()
    _fake_get(monkeypatch, _THS_URL=_feed_pages(items[:150], FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db, since=items[300][0], refetch=True)
    assert (r["lost"], r["gaps"], r["below"]) == ([(items[300][0], items[149][0])], [], None)
    assert "⚠ 1 段比接口留着的还早" in FN._flash_line(FN.SRC_THS, r)[0]


def test_the_last_stretch_of_a_maintenance_pull_is_unreachable_when_the_feed_ends_above_it(db, monkeypatch, chase):
    """维护命令要补到 since 为止, 可接口的底比 since 还新: 「since ~ 补到的那一条」是补不回来, 不是「还没补到、再跑一遍」
    (原先写进 below, 再跑多少遍都一样)"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 300)
    items = _stream("2026-11-30 09:00:00", 900)
    _seed_exact(db, FN.SRC_SINA, items[:100])
    _set_cov(db, FN.SRC_SINA, [(items[99][0], items[0][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL, keep=300))
    r = FN.pull_flash(FN.SRC_SINA, db, since=items[600][0], max_pages=50)
    assert (r["joined"], r["error"], r["bottom"]) == (False, None, items[299][0])
    assert (r["lost"], r["gaps"], r["below"]) == ([(items[600][0], items[299][0])], [], None)
    line = FN._flash_line(FN.SRC_SINA, r)[0]
    assert "补不回来" in line and "没补到" not in line, line


def test_a_maintenance_pull_reports_a_gap_older_than_since_that_it_did_not_manage_to_fill(db, monkeypatch, chase):
    """维护命令要把缺口补到 since 为止: 比 since 还早的中段缺口也在它的计划里(往下翻要经过), 这一趟没补完的照实报出来 —
    原先只报比 since 晚的, 结果「没接上」却什么都不报(评审 skill 指出)"""
    items = _stream("2026-11-30 09:00:00", 700)
    _seed_exact(db, FN.SRC_THS, items[:100] + items[300:360] + items[600:])      # 缺口 1 = items[100:300], 缺口 2 = items[360:600]
    _set_cov(db, FN.SRC_THS, [(items[99][0], items[0][0], "ok"), (items[359][0], items[300][0], "ok"),
                              (items[699][0], items[600][0], "ok")])
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db, since=items[300][0], max_pages=5)   # 5 页: 补完缺口 1, 缺口 2(比 since 早)翻进一页就到上限
    assert (r["joined"], r["error"], r["gaps"], r["lost"], r["below"]) == (False, None, [(items[600][0], items[499][0])], [], None)
    line = FN._flash_line(FN.SRC_THS, r)[0]
    assert f"⚠ 库里中段还有 1 段没取到(最晚的一段到 {items[499][0]}), 下一次拉取接着补" in line, line


def test_the_latest_block_is_still_reported_when_only_an_old_gap_is_known_to_be_unreachable(db, monkeypatch, chase):
    """重取的时候: 库里有一道比接口的底还早的老缺口, 它的下沿正好是 since; 这一趟没翻到接口的底(页数用完)。
    「since 之后」这一块没补完要照报 — 原先只要「补不回来」里有一段的起点等于它, 就不报了(评审 skill 指出)"""
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_THS, items[150:200] + items[300:350])
    _set_cov(db, FN.SRC_THS, [(items[349][0], items[300][0], "ok"), (items[199][0], items[150][0], "ok")])
    con = FN._conn(db)
    FN._set_floor(con, FN.SRC_THS, items[199][0], certain=True)        # 接口到 items[199] 为止(确认过的)
    con.commit()
    con.close()
    _fake_get(monkeypatch, _THS_URL=_feed_pages(items[:200], FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db, since=items[300][0], refetch=True, max_pages=2)
    assert (r["joined"], r["error"], r["bottom"], r["lost"], r["gaps"], r["below"]) == (
        False, None, None, [(items[300][0], items[199][0])], [(items[300][0], None)], None)
    assert f"与库里原有的 {items[300][0]} 之间可能还有缺口" in FN._flash_line(FN.SRC_THS, r)[0]


def test_the_feed_floor_is_only_trusted_once_a_second_pull_has_seen_it_too(db):
    """「接口还给得出来的最早一条」(floor 那一笔): lo = 确认过的底, hi = 只见过一次、还没确认的底(没有的那一头空着)。
    第一次见到底、和底比确认过的往新的方向挪, 都要两次拉取都翻到了才算数"""
    con = FN._conn(db)

    def row(src):
        return con.execute("SELECT lo, hi FROM news_cov WHERE src=? AND kind='floor'", (src,)).fetchone()
    try:
        FN._set_floor(con, FN.SRC_SINA, "2026-11-26 21:46:01")
        assert row(FN.SRC_SINA) == ("", "2026-11-26 21:46:01") and FN._floor(con, FN.SRC_SINA) is None   # 只见过一次: 不算
        FN._set_floor(con, FN.SRC_SINA, "2026-11-26 22:07:48")      # 下一次拉取又翻到了(接口往前留, 底挪新了一点)
        assert row(FN.SRC_SINA) == ("2026-11-26 22:07:48", "") and FN._floor(con, FN.SRC_SINA) == "2026-11-26 22:07:48"
        FN._set_floor(con, FN.SRC_SINA, "2026-11-27 08:00:00")      # 比确认过的底新: 第一次只记下, 底不挪
        assert row(FN.SRC_SINA) == ("2026-11-26 22:07:48", "2026-11-27 08:00:00")
        assert FN._floor(con, FN.SRC_SINA) == "2026-11-26 22:07:48"
        FN._set_floor(con, FN.SRC_SINA, "2026-11-27 07:30:00")      # 待确认的那一回之后见到一个不那么新的(但还是比较确认过的底新): 以它为准, 还是待确认
        assert row(FN.SRC_SINA) == ("2026-11-26 22:07:48", "2026-11-27 07:30:00")
        FN._set_floor(con, FN.SRC_SINA, "2026-11-27 08:30:00")      # 第二次也翻到了(不早于待确认的那个): 这才挪
        assert row(FN.SRC_SINA) == ("2026-11-27 08:30:00", "") and FN._floor(con, FN.SRC_SINA) == "2026-11-27 08:30:00"
        FN._set_floor(con, FN.SRC_SINA, "2026-11-20 08:00:00")      # 比确认过的底早: 不采信
        assert row(FN.SRC_SINA) == ("2026-11-27 08:30:00", "")
        assert FN._cov_rows(con, FN.SRC_SINA) == []                      # 底不算「取到过」
        FN._set_floor(con, FN.SRC_THS, "2026-12-01 08:00:00")
        FN._set_floor(con, FN.SRC_THS, "2026-11-30 08:00:00")      # 第二次见到的底比第一次还早: 第一次多半是一时的毛病, 以第二次为准(还是不算确认)
        assert row(FN.SRC_THS) == ("", "2026-11-30 08:00:00") and FN._floor(con, FN.SRC_THS) is None
        FN._set_floor(con, FN.SRC_THS, "2026-11-30 09:00:00")
        assert row(FN.SRC_THS) == ("2026-11-30 09:00:00", "") and FN._floor(con, FN.SRC_THS) == "2026-11-30 09:00:00"
        # 封顶那种按接口留着的条数算出来的底是确定的: 一次就确认, 待确认的那个也一并清掉
        FN._set_floor(con, FN.SRC_EM, "2026-11-20 08:00:00", certain=True)
        assert row(FN.SRC_EM) == ("2026-11-20 08:00:00", "") and FN._floor(con, FN.SRC_EM) == "2026-11-20 08:00:00"
        FN._set_floor(con, FN.SRC_THS, "2026-12-01 08:00:00")      # 待确认: 比确认过的(11-30 09:00)新
        assert row(FN.SRC_THS) == ("2026-11-30 09:00:00", "2026-12-01 08:00:00")
        FN._set_floor(con, FN.SRC_THS, "2026-12-01 12:00:00", certain=True)
        assert row(FN.SRC_THS) == ("2026-12-01 12:00:00", "")
        FN._set_floor(con, FN.SRC_THS, "2026-12-05 08:00:00", certain=True)     # 确定的底又往新的方向挪: 照挪
        assert row(FN.SRC_THS) == ("2026-12-05 08:00:00", "")
        FN._set_floor(con, FN.SRC_THS, "2026-11-29 08:00:00", certain=True)    # 确定的底比确认过的早(不该发生): 底不往回挪
        assert row(FN.SRC_THS) == ("2026-12-05 08:00:00", "")
        assert con.execute("SELECT COUNT(*) FROM news_cov WHERE kind='floor'").fetchone()[0] == 3   # 每个来源一笔, 不重复
        # 这张表之前记下的底都是 lo = hi(那时逐条核对过接口): 就是确认过的、没有待确认的 — 之后只见过一次的底不能把它挪走
        con.execute("DELETE FROM news_cov WHERE src=? AND kind='floor'", (FN.SRC_SINA,))
        con.execute("INSERT INTO news_cov(src, lo, hi, kind) VALUES(?,?,?,'floor')",
                    (FN.SRC_SINA, "2026-11-26 21:46:01", "2026-11-26 21:46:01"))
        assert FN._floor(con, FN.SRC_SINA) == "2026-11-26 21:46:01"
        FN._set_floor(con, FN.SRC_SINA, "2026-11-27 08:00:00")
        assert row(FN.SRC_SINA) == ("2026-11-26 21:46:01", "2026-11-27 08:00:00")
    finally:
        con.close()


def test_a_transient_end_does_not_move_a_confirmed_floor(db, monkeypatch, chase):
    """底已经确认过(生产库里新浪、同花顺的底就是: 12-03 逐条核对过), 之后往前补缺口的时候接口一阵抽风、连着回两个空页:
    底不能被这一次就往新挪 — 挪了的话, 比这个假的底早的缺口从此全被判成补不回来。也要两次拉取都翻到了才挪。
    (评审第六轮: 两次确认只保护了第一次见到底的情形, 生产上的底都是确认过的)"""
    items = _stream("2026-11-30 09:00:00", 450)
    _seed_exact(db, FN.SRC_THS, items[400:])
    _set_cov(db, FN.SRC_THS, [(items[449][0], items[400][0], "ok")])
    con = FN._conn(db)
    FN._set_floor(con, FN.SRC_THS, items[449][0], certain=True)   # 底确认过: 库里最早的一条就是接口的底
    con.commit()
    con.close()
    dark, seen = {"from": 3}, []
    real = _feed_pages(items, FN._THS_URL)

    def serve(get, params):
        seen.append(int(params["page"]))
        return _ths([]) if len(seen) >= dark["from"] else real(get, params)
    get = _fake_get(monkeypatch, _THS_URL=serve)
    r = FN.pull_flash(FN.SRC_THS, db)
    assert seen == [1, 2, 3, 3] and r["bottom"] == items[199][0]
    assert (r["added"], r["joined"], r["error"], r["lost"], r["gaps"]) == (200, False, None, [], [(items[400][0], None)])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) == items[449][0]        # 底没被这一次挪走
    dark["from"], seen = 10 ** 9, []                              # 接口恢复了
    r = FN.pull_flash(FN.SRC_THS, db)
    assert seen == [1, 2, 3, 4, 5] and (r["added"], r["joined"], r["error"], r["lost"], r["gaps"]) == (200, True, None, [], [])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) == items[449][0]        # 还在原处
    assert _titles(db, FN.SRC_THS) == {t for _ts, t in items}     # 缺口补齐了, 一条不少


def test_a_pending_floor_is_dropped_once_a_later_pull_fetches_past_it(db, monkeypatch, chase):
    """第一次见到的底(待确认)后来被证明是假的 — 下一次拉取取到了比它还早的条目: 这个待确认的底要划掉。
    不划掉的话它一直留着, 隔一阵接口再抽风一次、见到的底不早于它, 两次「见到」就凑成了一次确认(评审发现)"""
    items = _stream("2026-11-30 09:00:00", 450)
    _seed_exact(db, FN.SRC_THS, items[400:])
    _set_cov(db, FN.SRC_THS, [(items[449][0], items[400][0], "ok")])
    dark, seen = {"from": 3}, []
    real = _feed_pages(items, FN._THS_URL)

    def serve(get, params):
        seen.append(int(params["page"]))
        return _ths([]) if len(seen) >= dark["from"] else real(get, params)
    get = _fake_get(monkeypatch, _THS_URL=serve)
    r = FN.pull_flash(FN.SRC_THS, db)                              # 补到一半接口黑了: 见到一个「底」
    with _closing(_cov_con(db)) as con:
        assert con.execute("SELECT lo, hi FROM news_cov WHERE src=? AND kind='floor'", (FN.SRC_THS,)).fetchone() == ("", items[199][0])
    dark["from"], seen = 10 ** 9, []
    r = FN.pull_flash(FN.SRC_THS, db)                              # 接口恢复: 取到了比那个「底」早得多的条目 → 它是假的, 划掉
    assert r["joined"] is True
    with _closing(_cov_con(db)) as con:
        assert con.execute("SELECT lo, hi FROM news_cov WHERE src=? AND kind='floor'", (FN.SRC_THS,)).fetchone() == ("", "")
    dark["from"], seen = 3, []                                     # 隔一阵接口又抽风一次, 见到的底不早于上一次那个
    r = FN.pull_flash(FN.SRC_THS, db, since="2026-11-01 00:00:00", refetch=True)
    assert r["bottom"] == items[199][0] and r["lost"] == [] and r["gaps"] == [("2026-11-01 00:00:00", None)]
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None                  # 上一次那个已经划掉: 这只是又一次「见过一次」, 凑不成确认
        assert con.execute("SELECT lo, hi FROM news_cov WHERE src=? AND kind='floor'", (FN.SRC_THS,)).fetchone() == ("", items[199][0])


def test_a_pending_floor_is_dropped_by_a_pull_that_gets_interrupted_too(db, monkeypatch, chase):
    """被中断的那一趟同样算: 中断之前已经取到了比待确认的底早的条目 — 划掉那个底和写行在同一个事务里
    (只在中断之前划不行: 中断之后再也不划, 那个假底就又留着了)"""
    items = _stream("2026-11-30 09:00:00", 450)
    _seed_exact(db, FN.SRC_THS, items[400:])
    _set_cov(db, FN.SRC_THS, [(items[449][0], items[400][0], "ok")])
    real = _feed_pages(items, FN._THS_URL)
    seen = []

    def dark(get, params):
        seen.append(int(params["page"]))
        return _ths([]) if len(seen) >= 3 else real(get, params)
    _fake_get(monkeypatch, _THS_URL=dark)
    FN.pull_flash(FN.SRC_THS, db)                                  # 补到一半接口黑了: 见到一个「底」(待确认)

    def cut(get, params):                                          # 接口恢复, 可翻到第 4 页的时候任务被中断
        if int(params["page"]) == 4:
            raise KeyboardInterrupt
        return real(get, params)
    _fake_get(monkeypatch, _THS_URL=cut)
    with pytest.raises(KeyboardInterrupt):
        FN.pull_flash(FN.SRC_THS, db)
    with _closing(_cov_con(db)) as con:
        assert con.execute("SELECT lo, hi FROM news_cov WHERE src=? AND kind='floor'", (FN.SRC_THS,)).fetchone() == ("", "")
        assert _cov(db, FN.SRC_THS) == [(items[449][0], items[400][0]), (items[299][0], items[0][0])]   # 中断之前翻过的三页照常入库
    _fake_get(monkeypatch, _THS_URL=real)
    assert FN.pull_flash(FN.SRC_THS, db)["joined"] is True


def test_a_confirmed_floor_is_withdrawn_when_a_later_pull_fetches_past_it(db, monkeypatch, chase):
    """确认过的底也可能是两次抽风凑出来的。之后重取(定期复查)取到了比它还早的条目 — 铁证: 这个底撤掉, 重新两次才算;
    不撤的话比它早的缺口一直被判成补不回来, 可库里明明有比它早的行"""
    items = _stream("2026-11-30 09:00:00", 450)
    _seed_exact(db, FN.SRC_THS, items)
    _set_cov(db, FN.SRC_THS, [(items[449][0], items[0][0], "ok")])
    con = FN._conn(db)
    FN._set_floor(con, FN.SRC_THS, items[199][0], certain=True)   # 一个假底(两次抽风凑成的)
    con.commit()
    con.close()
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db, since="2026-11-01 00:00:00", refetch=True)   # 定期复查: 从最新一页重取到比它早的时刻
    assert (r["error"], r["bottom"], len(get.calls)) == (None, items[449][0], 7)   # 5 页 + 空页要了两次: 接口真到底了
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None                   # 那个假底撤了; 这一次见到的真底只算「见过一次」
        assert con.execute("SELECT lo, hi FROM news_cov WHERE src=? AND kind='floor'", (FN.SRC_THS,)).fetchone() == ("", items[449][0])
    FN.pull_flash(FN.SRC_THS, db, since="2026-11-01 00:00:00", refetch=True)      # 再取一次, 又见到同一个底
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) == items[449][0]


@pytest.mark.parametrize("budget", [3, 10])
def test_the_feed_cap_is_noticed_even_when_the_page_budget_runs_out_at_the_same_time(db, monkeypatch, chase, budget):
    """新浪留 1 万条、一次最多翻 100 页: 正好翻满的时候缺口还没接上 — 「封顶了」要在最后那一页之后就看出来(底、补不回来),
    不能等下一轮循环(页数用完了进不去), 把够不着的缺口说成还补得回来(评审发现)。页数还宽裕的时候也不去要封顶之后的那一页。
    这里把条数上限和页数上限都缩小: 接口只留 3 页"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 300)
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "max_pages", budget)
    items = _stream("2026-11-30 09:00:00", 900)
    _seed_exact(db, FN.SRC_SINA, items[600:])
    _set_cov(db, FN.SRC_SINA, [(items[899][0], items[600][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL, keep=300))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3"]        # 三页正好是接口留着的全部: 第 4 页不去要
    assert (r["added"], r["pages"], r["joined"], r["error"], r["lost"], r["gaps"], r["bottom"]) == (
        300, 3, False, None, [(items[600][0], items[299][0])], [], items[299][0])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_SINA) == items[299][0]


def test_a_seek_that_would_go_back_over_pages_just_fetched_is_not_taken(db, monkeypatch, chase):
    """估页号只数库里的行: 最新那一两页的行刚取到、还没入库, 估出来的页号可能比手里正翻到的那页还新。跳过去等于回过头把刚取过的
    几页再取一遍(白花页数上限、白花时间, 评审发现): 估的页号不比正翻到的页更旧的时候不跳, 顺着往下翻"""
    items = _stream("2026-11-30 09:00:00", 1200)
    _seed_exact(db, FN.SRC_THS, items[300:540] + items[1040:])             # 库里: 第 4 ~ 6 页那一段(240 条)和最老的两页; 中间 500 条是缺口
    _set_cov(db, FN.SRC_THS, [(items[539][0], items[300][0], "ok"), (items[1199][0], items[1040][0], "ok")])
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db)            # 上面 3 页新的 → 第 4 页接上; 缺口的页号估成第 2 页(库里它上面只数出 240 行), 可第 2 ~ 4 页刚取过
    assert [p["page"] for _u, p in get.calls] == [str(i) for i in range(1, 12)]      # 从第 5 页顺着翻到第 11 页, 不回头
    assert (r["joined"], r["error"], r["added"], r["reached"]) == (True, None, 800, items[1040][0])
    assert _cov(db, FN.SRC_THS) == [(items[1199][0], items[0][0])]


def test_only_rows_above_a_gap_count_toward_where_it_is_in_the_feed(db, monkeypatch, chase):
    """缺口里面也有以前写进去、却没记覆盖的行(作废推定记录之后就是这样): 判「补得回来补不回来」和估页号只数缺口上沿之上的行 —
    缺口里面的行多半早就不在接口的排名里, 算进去会把够得着的缺口判成补不回来、落点也偏旧(评审发现)"""
    monkeypatch.setitem(FN.FEEDS[FN.SRC_SINA], "keep", 140)
    items = _stream("2026-11-30 09:00:00", 600)
    _seed_exact(db, FN.SRC_SINA, items[:100] + items[150:500])          # 上面一段 100 行; 中间 items[100:150] 是缺口; 下面一段 350 行
    _set_cov(db, FN.SRC_SINA, [(items[99][0], items[0][0], "ok"), (items[499][0], items[150][0], "ok")])
    con = FN._conn(db)                                                  # 缺口里面另有 40 行(以前写进去的, 没记覆盖)
    con.executemany("INSERT INTO news_raw(src,pub_time,title) VALUES(?,?,?)", [(FN.SRC_SINA, items[i][0], items[i][1]) for i in range(110, 150)])
    con.commit()
    con.close()                                                         # 连缺口下沿一起数是 140 行 ≥ 140: 会被判成补不回来; 只数上沿之上的是 100 行
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL))
    r = FN.pull_flash(FN.SRC_SINA, db)
    assert [p["page"] for _u, p in get.calls] == ["1", "2"]            # 上沿之后 100 行 → 不用跳, 顺着翻一页就到
    assert (r["added"], r["joined"], r["error"], r["lost"], r["gaps"]) == (10, True, None, [], [])
    assert _titles(db, FN.SRC_SINA) == {t for _ts, t in items[:500]}


def test_one_page_that_crosses_several_small_gaps_counts_them_all_as_reached(db, monkeypatch, chase):
    """几道很小的缺口挤在同一页里: 这一页的最早一条已经早于它们的下沿, 就都算接上了 — 不用再各翻一页
    (评审发现: 以前只认一道, 多翻的那一页到了接口的底, 还会把「接上了」说成没接上、多记一个底)"""
    items = _stream("2026-11-30 09:00:00", 150)
    _seed_exact(db, FN.SRC_THS, [x for i, x in enumerate(items) if i not in (100, 105)])     # items[100]、items[105] 两条是缺口
    _set_cov(db, FN.SRC_THS, [(items[99][0], items[0][0], "ok"), (items[104][0], items[101][0], "ok"),
                              (items[149][0], items[106][0], "ok")])
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db)
    assert [p["page"] for _u, p in get.calls] == ["1", "2"]
    assert (r["added"], r["joined"], r["error"], r["gaps"], r["lost"], r["bottom"], r["reached"]) == (
        2, True, None, [], [], None, items[106][0])                   # 两道缺口都接上了: 记的是最深那道的下沿
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None                      # 没有为了多余的一页翻到接口的底


def test_a_gap_known_to_be_unreachable_after_the_last_reachable_one_is_skipped_even_on_the_final_page(db, monkeypatch, chase):
    """最后够得着的那道缺口正好在页数上限的最后一页接上, 它下面(更早)跟着一段本来就知道补不回来的: 那一段也照样算处理过 —
    「接上了」不说成没接上(评审发现)。最后一页只伸进两道缺口之间那一段的一半(没碰到补不回来的那一段), 所以必须靠「本来就知道
    补不回来的那几段一并跳过」才算数"""
    items = _stream("2026-11-30 09:00:00", 600)
    monkeypatch.setitem(FN.FEEDS[FN.SRC_THS], "max_pages", 4)
    _seed_exact(db, FN.SRC_THS, items[:100] + items[350:450] + items[500:560])
    _set_cov(db, FN.SRC_THS, [(items[99][0], items[0][0], "ok"), (items[449][0], items[350][0], "ok"),
                              (items[559][0], items[500][0], "ok")])
    con = FN._conn(db)
    FN._set_floor(con, FN.SRC_THS, items[350][0], certain=True)       # 确认过的底: items[350]之下那一段缺口补不回来
    con.commit()
    con.close()
    get = _fake_get(monkeypatch, _THS_URL=_feed_pages(items, FN._THS_URL))
    r = FN.pull_flash(FN.SRC_THS, db)
    assert [p["page"] for _u, p in get.calls] == ["1", "2", "3", "4"]  # 第 4 页(页数上限的最后一页)正好接上够得着的那道缺口
    assert (r["added"], r["joined"], r["error"], r["gaps"], r["lost"], r["reached"]) == (
        250, True, None, [], [(items[500][0], items[449][0])], items[350][0])


def test_the_maintenance_command_only_invalidates_the_guessed_records(db):
    """维护命令作废的是「推定」的那一笔: 时间范围一模一样的「真取到过」的记录不跟着作废(评审发现)"""
    con = FN._conn(db)
    con.executemany("INSERT INTO news_cov(src, lo, hi, kind) VALUES(?,?,?,?)", [
        (FN.SRC_SINA, "2026-11-20 00:00:00", "2026-11-29 00:00:00", "guessed"),
        (FN.SRC_SINA, "2026-11-20 00:00:00", "2026-11-29 00:00:00", "ok"),
        (FN.SRC_SINA, "2026-11-20 00:00:00", "2026-11-25 00:00:00", "ok")])
    con.commit()
    FN._cov_unguess(con, FN.SRC_SINA, "2026-11-22 00:00:00")
    con.commit()
    assert sorted(_cov_raw(db, FN.SRC_SINA)) == [
        ("2026-11-20 00:00:00", "2026-11-22 00:00:00", "guessed"),      # 只有推定的那笔被截短
        ("2026-11-20 00:00:00", "2026-11-25 00:00:00", "ok"), ("2026-11-20 00:00:00", "2026-11-29 00:00:00", "ok")]
    con.executemany("INSERT INTO news_cov(src, lo, hi, kind) VALUES(?,?,?,?)", [
        (FN.SRC_SINA, "2026-11-23 00:00:00", "2026-11-25 00:00:00", "guessed"),
        (FN.SRC_SINA, "2026-11-23 00:00:00", "2026-11-25 00:00:00", "ok")])
    con.commit()
    FN._cov_unguess(con, FN.SRC_SINA, "2026-11-22 00:00:00")             # 推定的那一段整个在 since 之后: 只删它, 同范围的「真取到过」不动
    con.commit()
    assert sorted(_cov_raw(db, FN.SRC_SINA)) == [
        ("2026-11-20 00:00:00", "2026-11-22 00:00:00", "guessed"),
        ("2026-11-20 00:00:00", "2026-11-25 00:00:00", "ok"), ("2026-11-20 00:00:00", "2026-11-29 00:00:00", "ok"),
        ("2026-11-23 00:00:00", "2026-11-25 00:00:00", "ok")]
    con.close()


def test_a_feed_that_goes_dark_right_where_a_seek_landed_gets_no_floor_recorded(db, monkeypatch, chase):
    """跳到缺口那儿, 接口正好一阵抽风、连着两次回空页: 这时候手里的「最早一条」是上面几页的, 不能当接口的底记下来 —
    底只往新的方向挪, 记错了改不回来: 比它早的缺口从此全被当成补不回来。东财按游标跳, 落点空两次就停;
    同花顺往新一页页退, 接口这会儿整个是黑的, 一直退到第 1 页还是空的。接口恢复之后那一次拉取照常把缺口补上。
    (评审第三轮: 落点落空「往新退」的写法把上一轮的这道保护去掉了)"""
    dark = {"on": True}
    em = _stream("2026-11-30 09:00:00", 400)
    _seed_exact(db, FN.SRC_EM, em[:300] + em[350:])                  # 中间 em[300:350] 是缺口, 在第一页(200 条)够得着的范围之下
    _set_cov(db, FN.SRC_EM, [(em[299][0], em[0][0], "ok"), (em[399][0], em[350][0], "ok")])
    real = _FeedEm(em)

    def em_serve(get, params):
        return _em([], "") if dark["on"] and params["sortEnd"] != "" else real(get, params)
    get = _fake_get(monkeypatch, _EM_URL=em_serve)
    r = FN.pull_flash(FN.SRC_EM, db)
    assert [p["sortEnd"] == "" for _u, p in get.calls] == [True, False, False]     # 最新一页; 跳到缺口那儿: 空, 再要一次: 还是空
    assert (r["bottom"], r["lost"], r["joined"], r["gaps"]) == (None, [], False, [(em[350][0], em[299][0])])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_EM) is None
    dark["on"] = False
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_EM, db)
    assert (r["added"], r["joined"], r["lost"], r["gaps"]) == (50, True, [], [])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_EM) is None                  # 没翻到接口的底: 不记


def test_a_feed_that_is_dark_while_stepping_back_from_an_empty_landing_gets_no_floor_recorded(db, monkeypatch, chase):
    """同上, 同花顺: 落点落空往新一页页退的时候接口整个是黑的, 退到第 1 页还是空的 — 也不能拿第一页的「最早一条」当底"""
    dark = {"on": True}
    items = _stream("2026-11-30 09:00:00", 260)
    extra = [(f"2026-11-30 07:{i // 60:02d}:{i % 60:02d}", f"接口早就撤走的{i:03d}") for i in range(400)]
    _seed_exact(db, FN.SRC_THS, items[:150] + items[250:] + extra)
    _set_cov(db, FN.SRC_THS, [(items[149][0], items[0][0], "ok"), (items[259][0], items[250][0], "ok")])
    real, seen = _feed_pages(items, FN._THS_URL), []

    def ths_serve(get, params):
        seen.append(int(params["page"]))
        return _ths([]) if dark["on"] and len(seen) > 1 else real(get, params)
    _fake_get(monkeypatch, _THS_URL=ths_serve)
    r = FN.pull_flash(FN.SRC_THS, db)                     # 缺口上沿之后有 550 行 → 估在第 6 页; 接口一共 3 页
    assert seen == [1, 6, 5, 4, 3, 2, 1, 1]
    assert (r["bottom"], r["lost"], r["joined"], r["gaps"]) == (None, [], False, [(items[250][0], items[149][0])])
    with _closing(_cov_con(db)) as con:
        assert FN._floor(con, FN.SRC_THS) is None
    dark["on"] = False
    seen.clear()
    r = FN.pull_flash(FN.SRC_THS, db)
    assert seen == [1, 6, 5, 4, 3, 2, 3] and (r["added"], r["joined"], r["lost"]) == (100, True, [])


def test_a_write_that_fails_at_the_periodic_flush_is_not_tried_again_right_away(db, monkeypatch, chase):
    """定时写库那一下就失败了(库被占着, 等了 30 秒才放弃): 走到中断处理里不再试第二遍 — 同一把锁, 又得等到超时。
    照旧把这个错误报出去; 取到的行和覆盖记录都没记上, 下一次从上次写库的地方重新取(评审第二轮提出)"""
    items = _stream("2026-11-30 09:00:00", 2600)
    _seed(db, FN.SRC_EM, [items[2500][0]])                        # 要翻 13 页才够得着: 第 10 页之后那一次定时写库会先发生
    real, calls = FN._write_pages, []

    def locked(*a, **k):
        calls.append(len(a[2]))
        if len(calls) == 1:                                 # 第一次写库(第 10 页之后的那一次)就失败
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(FN, "_write_pages", locked)
    _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        FN.pull_flash(FN.SRC_EM, db, max_pages=12)
    assert calls == [2000], "只试了一次"
    assert _rows(db, FN.SRC_EM) == [(items[2500][0], "库里原有0", None, None)]   # 什么都没记上


def test_the_part_below_the_oldest_stored_rows_is_reported_when_a_maintenance_pull_stops_short(db, monkeypatch):
    """维护命令要把 since 之后的全补上。since 比库里最早的一条还早的时候, 「since ~ 库里最早的一条」是要补的最后一段;
    这一段没补完(到了页数上限 / 出错)要在结果和日志里说出来 — 它不在「已取过的各段之间的空档」里, 以前没人报"""
    items = _stream("2026-11-30 09:00:00", 2700)
    since = items[2599][0]                                         # 比库里最早的一条(items[1599])还早, 接口还给得出来
    _seed_exact(db, FN.SRC_EM, items[:1600])
    _set_cov(db, FN.SRC_EM, [(items[1599][0], items[0][0], "ok")])
    get = _fake_get(monkeypatch, _EM_URL=_FeedEm(items))
    r = FN.pull_flash(FN.SRC_EM, db, since=since, max_pages=3)
    assert [p["sortEnd"] for _u, p in get.calls] == ["", str(_us(items[1599][0]) + 1_000_000), str(_us(items[1798][0]))]
    assert (r["pages"], r["added"], r["joined"], r["error"], r["lost"], r["gaps"], r["below"]) == (
        3, 399, False, None, [], [], (since, items[1998][0]))     # 第一页库里都有了; 跳过去两页 400 条里有一条(落点那一条)是重叠的
    assert FN._flash_line(FN.SRC_EM, r) == (
        f"东财快讯: +399 行 · ⚠ 还有 {since} ~ {items[1998][0]} 没补到, 再跑一次维护命令接着补 · 至 {items[0][0]}", False)
    get.calls.clear()
    r = FN.pull_flash(FN.SRC_EM, db, since=since, max_pages=100)      # 再跑一次: 接着补到 since
    assert (r["added"], r["joined"], r["below"], r["reached"]) == (len(items) - 1999, True, None, since)
    assert [p["sortEnd"] for _u, p in get.calls][:2] == ["", str(_us(items[1998][0]) + 1_000_000)]   # 不把上一次取过的再取一遍


def test_log_line_writes_the_unreachable_range_oldest_first(db):
    """「比接口留着的还早」的时间范围: 从最早一段的起点到最晚一段的终点(评审发现: 不止一段的时候首尾写反了,
    起点比终点还晚; 只有一段时恰好正确, 原来的用例看不出来)"""
    two = _res(pages=1, latest="2026-12-03 10:00:00",
               lost=[("2026-11-01 00:00:00", "2026-11-03 00:00:00"), ("2026-11-10 00:00:00", "2026-11-12 00:00:00")])
    assert FN._flash_line(FN.SRC_SINA, two) == (
        "新浪快讯: +0 行 · ⚠ 2 段比接口留着的还早(2026-11-01 00:00:00 ~ 2026-11-12 00:00:00), 补不回来 · 至 2026-12-03 10:00:00", False)


def test_task_log_lines_tell_a_gap_in_the_middle_from_one_at_the_top(db):
    """任务日志里的那一行: 最新一段之后没补完的说「接没接上」; 已取过的两段之间还空着的只说哪一段空着(不谎称没接上)"""
    inner = _res(added=12, fetched=12, pages=3, oldest="2026-11-29 08:00:00", before="2026-11-30 09:00:00",
                 reached="2026-11-30 09:00:00", latest="2026-11-30 10:00:00", joined=False,
                 gaps=[("2026-11-27 12:00:00", "2026-11-28 08:00:00"), ("2026-11-25 00:00:00", "2026-11-26 00:00:00")])
    assert FN._flash_line(FN.SRC_THS, inner) == (
        "同花顺快讯: +12 行 · ⚠ 库里中段还有 2 段没取到(最晚的一段到 2026-11-28 08:00:00), 下一次拉取接着补 · 至 2026-11-30 10:00:00",
        False)
    lost = _res(pages=1, latest="2026-11-30 10:00:00", lost=[("2026-11-01 00:00:00", "2026-11-03 00:00:00")])
    assert FN._flash_line(FN.SRC_SINA, lost) == (
        "新浪快讯: +0 行 · ⚠ 1 段比接口留着的还早(2026-11-01 00:00:00 ~ 2026-11-03 00:00:00), 补不回来 · 至 2026-11-30 10:00:00",
        False)
    lines, failed = FN.summary_lines({"latest": {}, "major_news": {}, FN.SRC_SINA: lost})
    assert failed == [] and "补不回来" in lines[2]
    # 只请求了最新一页就没接着翻(页数上限是 1 之类)、没接上: 只说取到哪儿, 不猜原因(评审发现: 原先写成「接口没有更早的了」)
    one = _res(pages=1, oldest="2026-11-30 08:00:00", before="2026-11-29 09:00:00", latest="2026-11-30 09:00:00",
               joined=False, gaps=[("2026-11-29 09:00:00", None)])
    assert FN._flash_line(FN.SRC_EM, one) == (
        "东财快讯: +0 行 · ⚠ 只取到 2026-11-30 08:00:00, 与库里原有的 2026-11-29 09:00:00 之间可能还有缺口 · 至 2026-11-30 09:00:00", False)


# ════════════ ④ refresh(): 每个来源一项的结果 ════════════

def test_new_items_arriving_while_paging_by_page_number_do_not_skip_anything(db, monkeypatch, chase):
    """评审提出: 新浪 / 同花顺按页号往前翻, 翻页期间新条目不断插到最前面, 页与页的交界处会不会漏条?
    不会 — 新条目把旧条目往后挤(不是往前): 后一页因此和前一页重叠几条(入库时去重), 原先排在前一页末尾的条目顺延到后一页。
    这里用一个「每翻一页之前最前面又来 2 条」的替身接口把这件事固定下来: 翻完之后原来的条目一条不少"""
    base = dt.datetime(2026, 11, 30, 23, 59, 0)
    feed = [((base - dt.timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"), f"旧{i:03d}") for i in range(260)]   # 0 = 最新
    came = {"n": 0}

    def serve(get, params):
        page, size = int(params["page"]), int(params["page_size"])
        if page > 1:
            for _ in range(2):
                came["n"] += 1
                feed.insert(0, ((base + dt.timedelta(seconds=came["n"])).strftime("%Y-%m-%d %H:%M:%S"), f"新{came['n']:03d}"))
        return _sina(feed[(page - 1) * size: page * size])
    get = _fake_get(monkeypatch, _SINA_URL=serve)
    r = FN.pull_flash(FN.SRC_SINA, db, since="2026-11-30 00:00:00")
    titles = {t for _p, t, _u, _c in _rows(db, FN.SRC_SINA)}
    assert r["pages"] == 4 and came["n"] == 8 and r["error"] is None, (r, came)     # 3 页取完 260 条; 第 4 页是空的(再要一次确认到底, 第一次落空的不计页数)
    assert {f"旧{i:03d}" for i in range(260)} <= titles, sorted({f"旧{i:03d}" for i in range(260)} - titles)[:5]
    assert len(titles) == 260 and not any(t.startswith("新") for t in titles)         # 翻页期间来的新条目都在第 1 页之前, 不在取过的范围里


def test_cli_paths_print_flash_failures(db, monkeypatch, chase, capsys):
    """run() 的轮尾与 run_rounds() 的收尾调的是 refresh_em 这些旧的调用面: 取不到要打印一行原因。
    原先经 akshare 的时候有「[news] em增量失败: …」, 改成直接请求接口后只剩一个没人看的 -1(评审发现)。
    打印的就是任务日志里那一行"""
    down = {"": RuntimeError("连接超时")}
    _fake_get(monkeypatch, _EM_URL=down, _SINA_URL={1: RuntimeError("连接超时")}, _THS_URL={1: RuntimeError("连接超时")})
    monkeypatch.setattr(FN.T, "has_token", lambda: True)
    monkeypatch.setattr(FN, "fetch_day", lambda d, path=None, with_content=False: 0)
    monkeypatch.setattr(FN, "_summary", lambda path=None: None)
    monkeypatch.setattr("time.sleep", lambda s: None)
    FN.run("20260105", "20260105", db)                                # tail=True: 轮尾会调 refresh_em
    out = capsys.readouterr().out
    assert "[news] ✗ 东财快讯: 没取到 — RuntimeError: 连接超时" in out, out
    for fn, name in ((FN.refresh_sina, "新浪快讯"), (FN.refresh_ths, "同花顺快讯")):
        assert fn(db) == -1
        assert f"[news] ✗ {name}: 没取到 — RuntimeError: 连接超时" in capsys.readouterr().out
    # 翻页中途出错的也一样说(已经取到的不算失败)
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    _fake_get(monkeypatch, _EM_URL={"": _em([("2026-11-28 22:01:00", "a", ""), ("2026-11-28 07:57:21", "b", "")], "游标1"),
                                    "游标1": ValueError("Expecting value")})
    assert FN.refresh_em(db) == 2
    out = capsys.readouterr().out
    assert "[news] 东财快讯: 第 2 页没取到: ValueError: Expecting value" in out, out


def test_old_call_surface_treats_an_empty_page_as_a_failure_too(db, monkeypatch, capsys):
    """旧的调用面(refresh_em 这些, 回补驱动的轮尾 / 收尾在用)遇到「接口回空页」「给了条目却一条都用不了」:
    和任务日志那几行是同一个口径 — 打印一行 ✗、返回 -1(353b0a2 之后的评审发现: 「空页算失败」只加在了任务日志
    那一边, 这里的 refresh_em 遇到空页是静默返回 0, 这一路悄悄停更也没有一行日志)"""
    _fake_get(monkeypatch, _EM_URL={"": _em([], "")})
    assert FN.refresh_em(db) == -1
    assert "[news] ✗ 东财快讯: 接口回的是空页" in capsys.readouterr().out
    _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026/11/30 09:00", "时间格式变了")])})
    assert FN.refresh_sina(db) == -1
    assert "[news] ✗ 新浪快讯: 接口返回的 1 条一条都用不了" in capsys.readouterr().out


def test_an_odd_item_costs_only_that_item(db, monkeypatch):
    """列表里混进一条不是对象的条目(占位 / 灰度): 只丢这一条, 同一页里其余的照常入库, 日志里写明丢了几条;
    整页都是这种条目才算这一路失败(353b0a2 把它定成了「整页结构变了」: 东财一页 200 条会连坐 199 条, 而每次只取
    最新一页, 丢掉的这一页再也补不回来 — 评审发现)"""
    t9 = int(dt.datetime(2026, 11, 30, 9, 0).timestamp())

    def page(src, good):
        """这一路接口的一页: 一条好条目 + 一条不是对象的。各路的标题不同 — 入库时跨来源按标题去重"""
        title = f"条目还在·{src}"
        if src == FN.SRC_EM:
            return {"data": {"fastNewsList": [dict(good, title=title, showTime="2026-11-30 09:00:00", summary="摘要",
                                                   code="2026113000"), "x"], "sortEnd": ""}}
        if src == FN.SRC_SINA:
            return {"result": {"data": {"feed": {"list": ["x", dict(good, rich_text=title, create_time="2026-11-30 09:00:00")]}}}}
        return {"data": {"list": [None, dict(good, title=title, rtime=t9)]}}

    feeds = ((FN.SRC_EM, "_EM_URL"), (FN.SRC_SINA, "_SINA_URL"), (FN.SRC_THS, "_THS_URL"))
    for src, attr in feeds:
        _fake_get(monkeypatch, **{attr: (lambda get, params, body=page(src, {}): body)})
        res = FN.pull_flash(src, db)
        assert (res["raw"], res["fetched"], res["added"], res["error"], res["latest"]) == (
            2, 1, 1, None, "2026-11-30 09:00:00"), (src, res)
        assert FN._flash_line(src, res) == (
            f"{FN.NAME[src]}: +1 行 · ⚠ 1 条没有标题或时间认不出, 没有入库 · 至 2026-11-30 09:00:00", False), src
        assert [r[:2] for r in _rows(db, src)] == [("2026-11-30 09:00:00", f"条目还在·{src}")], src
    # 整页都是这种条目: 和「给了条目却一条都用不了」一样, 算这一路失败
    for src, attr, body in ((FN.SRC_EM, "_EM_URL", {"data": {"fastNewsList": ["x"], "sortEnd": ""}}),
                            (FN.SRC_SINA, "_SINA_URL", {"result": {"data": {"feed": {"list": ["x"]}}}}),
                            (FN.SRC_THS, "_THS_URL", {"data": {"list": [None]}})):
        _fake_get(monkeypatch, **{attr: (lambda get, params, body=body: body)})
        res = FN.pull_flash(src, db)
        assert (res["raw"], res["fetched"], res["error"]) == (1, 0, None), (src, res)
        assert FN._flash_line(src, res) == (f"✗ {FN.NAME[src]}: 接口返回的 1 条一条都用不了(没有标题, 或时间的格式认不出)", True), src


def test_summary_lines_when_a_feed_gives_nothing_usable(db, monkeypatch, chase):
    """接口回了一页但一条可用的都没有(空页 / 时间格式变了): 结果里不能写「只补到 None」(评审发现);
    这三路接口平时一直有新条目, 回空页、或者给了条目却一条都用不了, 都是这一路取失败了 — 不能再记成功
    (独立评审: 新浪哪天把时间改成 ISO 格式, 每次都是「+0 行」而任务中心一直是 ✓; 复核: 空页只给提示的话,
    东财返回的结构变了(被解析成空列表)照样报成功)"""
    _seed(db, FN.SRC_SINA, ["2026-11-29 22:00:00"])
    _fake_get(monkeypatch, _SINA_URL={1: _sina([]), 2: _sina([])})
    res = FN.pull_flash(FN.SRC_SINA, db, since="2026-11-29 21:00:00")
    assert (res["raw"], res["oldest"], res["joined"], res["error"], res["added"]) == (0, None, False, None, 0)
    assert FN._flash_line(FN.SRC_SINA, res) == ("✗ 新浪快讯: 接口回的是空页(这个接口平时一直有新条目, 多半是返回格式变了)", True)
    lines, failed = FN.summary_lines({"latest": {}, "major_news": {}, FN.SRC_SINA: res})
    assert lines == ["官方宏观: 近 3 日 +0 行 · 至 --", "东财快讯: +0 行 · 至 --",
                     "✗ 新浪快讯: 接口回的是空页(这个接口平时一直有新条目, 多半是返回格式变了)",
                     "同花顺快讯: +0 行 · 至 --", "增量拉取完成, 但有来源没取到: 新浪快讯(见上)"], lines
    assert failed == ["新浪快讯"]
    # 翻页翻到后面才是空页: 说明接口没有更早的了(不是失败), 但要和「接上了」区分开(空的那一页再要一次确认)
    _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026-11-30 09:00:00", "a")]), 2: _sina([])})
    res = FN.pull_flash(FN.SRC_SINA, db, since="2026-11-29 21:00:00")
    assert (res["pages"], res["joined"], res["error"]) == (2, False, None)
    assert FN._flash_line(FN.SRC_SINA, res)[1] is False
    # 接口给了 2 条, 时间的格式都认不出(默认不往前翻时也一样)
    _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026/11/30 09:00", "时间格式变了"), ("", "没有时间")]), 2: _sina([])})
    for since in (None, "2026-11-29 21:00:00"):
        res = FN.pull_flash(FN.SRC_SINA, db, since=since)
        assert (res["raw"], res["added"], res["oldest"], res["error"]) == (2, 0, None, None)
        assert FN._flash_line(FN.SRC_SINA, res) == ("✗ 新浪快讯: 接口返回的 2 条一条都用不了(没有标题, 或时间的格式认不出)", True)
        lines, failed = FN.summary_lines({"latest": {}, "major_news": {}, FN.SRC_SINA: res})
        assert failed == ["新浪快讯"] and lines[-1] == "增量拉取完成, 但有来源没取到: 新浪快讯(见上)"
    # 只丢了一部分: 照常入库, 但要说丢了几条(最早的一条早于库里原有的最新一条: 这一页就接上了)
    _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026-11-30 09:00:00", "可用A"), ("x", "时间认不出"),
                                                  ("2026-11-30 08:00:00", "可用B"), ("2026-11-29 21:00:00", "可用C")])})
    res = FN.pull_flash(FN.SRC_SINA, db)
    assert (res["raw"], res["fetched"], res["added"], res["joined"]) == (4, 3, 3, True)
    assert FN._flash_line(FN.SRC_SINA, res) == (
        "新浪快讯: +3 行 · ⚠ 1 条没有标题或时间认不出, 没有入库 · 至 2026-11-30 09:00:00", False)


def test_a_changed_response_shape_is_a_failure_for_every_feed(db, monkeypatch):
    """接口是 200, 但返回的结构变了(字段改名 / 回了一个错误对象 / 类型不对): 三路都要当成这一路取失败。
    (复核发现: 新浪 / 同花顺会 KeyError 被记成失败, 东财的解析却把认不出的结构悄悄变成了空列表 —
    修「空页算失败」之前, 它是「+0 行、成功」)。报错要指对方向: 字段不在和类型不对是两句话 —
    类型不对也写「没有 x」的话, 排查的人会去查字段名(353b0a2 之后的评审发现)。
    条目不是对象是另一回事, 见 test_an_odd_item_costs_only_that_item"""
    cases = ((FN.SRC_EM, "_EM_URL", {"data": {"other": []}}, "没有 data.fastNewsList"),      # 字段改名
             (FN.SRC_EM, "_EM_URL", {"code": 500, "message": "系统异常"}, "没有 data"),       # 200 但回的是错误对象
             (FN.SRC_SINA, "_SINA_URL", {"result": {"code": -1, "message": "拒绝"}}, "没有 result.data"),
             (FN.SRC_THS, "_THS_URL", {"data": {"list": None}}, "data.list 的类型变了(要 list, 得到 NoneType)"),
             (FN.SRC_THS, "_THS_URL", [], "没有 data"))                                     # 整个返回都不是对象
    for src, attr, body, what in cases:
        _fake_get(monkeypatch, **{attr: (lambda get, params, body=body: body)})
        res = FN.pull_flash(src, db)
        assert (res["pages"], res["raw"], res["error"]) == (0, 0, f"RuntimeError: 接口返回的结构变了({what})"), (src, res)
        assert FN._flash_line(src, res) == (f"✗ {FN.NAME[src]}: 没取到 — RuntimeError: 接口返回的结构变了({what})", True), src
        assert _rows(db, src) == [], f"{src}: 结构变了的时候一条都不入库"


def test_em_cursor_is_only_needed_when_paging(db, monkeypatch):
    """东财翻页用的游标(data.sortEnd)只在往前翻页时用得到: 接口没回它(或者类型不对)时, 不往前翻就照常把这一页入库;
    要往前翻、又还没接上, 才翻不下去, 如实报一句(这一页已经接上了就不多这一句)。353b0a2 把它定成了必需字段:
    游标一改名, 已经解析好的 200 条也跟着丢掉(独立评审的意见)"""
    def page(i, extra):
        return {"data": dict({"fastNewsList": [{"title": f"条目还在{i}", "showTime": "2026-11-30 09:00:00",
                                                "summary": "摘要", "code": f"202611300{i}"}]}, **extra)}

    for i, extra in enumerate(({}, {"sortEnd": {"a": 1}}, {"sortEnd": ["x"]})):      # 没回游标 / 类型不对
        body = page(i, extra)
        get = _fake_get(monkeypatch, _EM_URL={"": body})
        res = FN.pull_flash(FN.SRC_EM, db)                         # 不往前翻: 照常入库
        assert (res["pages"], res["raw"], res["added"], res["error"], res["joined"]) == (1, 1, 1, None, True), res
        assert len(get.calls) == 1
        # 维护命令给了时刻, 要往前翻: 这一页照常入库, 但翻不下去 — 说是因为没有游标, 不是「接口没有更早的了」。
        # 每次都从「库里有行、还没有覆盖记录」起步, 从第一页顺着翻(这个替身的游标不是按时间算的, 跳转那条路见后面的用例)
        _no_coverage(db)
        _fake_get(monkeypatch, _EM_URL={"": body})
        res = FN.pull_flash(FN.SRC_EM, db, since="2026-11-29 00:00:00")
        assert (res["pages"], res["raw"], res["error"], res["joined"]) == (
            1, 1, "接口没有回翻页用的游标(data.sortEnd)", False), res
        assert FN._flash_line(FN.SRC_EM, res) == (
            "东财快讯: +0 行 · ⚠ 往前翻页时出错(接口没有回翻页用的游标(data.sortEnd)), 只补到 2026-11-30 09:00:00, "
            "与库里原有的 2026-11-29 00:00:00 之间可能还有缺口 · 至 2026-11-30 09:00:00", False), res
        # 这一页已经接上了(最早的一条不晚于要接上的时刻): 本来就不用再翻, 没有游标也不算事
        _no_coverage(db)
        _fake_get(monkeypatch, _EM_URL={"": body})
        res = FN.pull_flash(FN.SRC_EM, db, since="2026-11-30 10:00:00")
        assert (res["pages"], res["error"], res["joined"]) == (1, None, True), res
        assert FN._flash_line(FN.SRC_EM, res) == ("东财快讯: +0 行 · 至 2026-11-30 09:00:00", False), res
    # 接口回了空的游标(0 / null / "")= 到头了: 不再翻页, 也不算出错
    for i, extra in enumerate(({"sortEnd": 0}, {"sortEnd": None}, {"sortEnd": ""})):
        _no_coverage(db)
        get = _fake_get(monkeypatch, _EM_URL={"": page(10 + i, extra)})
        res = FN.pull_flash(FN.SRC_EM, db, since="2026-11-29 00:00:00")
        assert (res["pages"], res["added"], res["error"]) == (1, 1, None), (extra, res)
        assert len(get.calls) == 1, f"{extra}: 空的游标是「到头了」, 不能拿它当游标再去翻一页"


def test_em_end_of_feed_cursor_stops_the_paging_on_any_page(db, monkeypatch):
    """东财回「到头了」的游标(0 / 空 / null / 字符串 "0"): 不管翻到第几页都到此为止。只在第一页认它的话, 第二页起的空游标会被当成
    「再从第一页取」, 第一页 / 第二页来回请求到页数上限(第五轮评审用探针抓到: 10 次请求, 本该 2 次)"""
    for end in (0, None, "", "0"):
        _no_coverage(db)                                        # 每次都从第一页顺着翻(上一次取到的记录不留到下一次)
        get = _fake_get(monkeypatch, _EM_URL={
            "": _em([("2026-11-28 22:01:00", "a", ""), ("2026-11-28 07:57:21", "b", "")], "游标1"),
            "游标1": {"data": {"fastNewsList": [{"title": "c", "summary": "", "showTime": "2026-11-27 16:00:00",
                                                 "code": "2026112700"}], "sortEnd": end}}})
        res = FN.pull_flash(FN.SRC_EM, db, since="2026-11-27 00:00:00")   # 要往前翻, 而且一直接不上
        assert (res["pages"], res["error"]) == (2, None), (end, res)
        assert [p["sortEnd"] for _u, p in get.calls] == ["", "游标1"], (end, [p["sortEnd"] for _u, p in get.calls])


def test_times_with_a_fractional_or_offset_suffix_are_still_accepted(db, monkeypatch):
    """带毫秒 / 时区后缀的时间照收(只要前 19 位是合法的): 改版前截到 19 位就是这样; 只认不出的(ISO 的 T 分隔)才算脏行
    (复核发现: 补秒的那次修改把截断去掉了, 接口哪天带上毫秒就会整页判成认不出)"""
    _fake_get(monkeypatch, _SINA_URL={1: _sina([
        ("2026-11-30 09:00:00.000", "毫秒"), ("2026-11-30 08:00:00+08:00", "时区"),
        ("2026-11-30 07:00:00.123456+08:00", "都有"), ("2026-11-30 06:00:00Z", "UTC"),
        ("2026-11-30T05:00:00", "T 分隔"), ("2026-11-30 04:00:00 明天", "不是后缀"),
        ("2026/11/30 03:00:00.000", "后缀对但前 19 位就不对")])})
    res = FN.pull_flash(FN.SRC_SINA, db)
    assert (res["raw"], res["fetched"], res["added"]) == (7, 4, 4)
    assert [x[0] for x in _rows(db, FN.SRC_SINA)] == ["2026-11-30 06:00:00", "2026-11-30 07:00:00",
                                                     "2026-11-30 08:00:00", "2026-11-30 09:00:00"]


def test_times_that_do_not_exist_on_the_calendar_are_rejected(db, monkeypatch, capsys):
    """时间格式对、日历上却没有的(13 月 45 日 / 25:99:59 / 平年 2 月 29 日): 和「格式认不出」一样算脏行, 不入库;
    --catch-up 给了这样的时刻直接报错(原先只校验格式, 这样的时间一路走下去会把「接上了」判错)"""
    for s in ("2026-13-45 25:99:59", "2026-02-30 10:00:00", "2026-02-29 10:00", "2026-11-31 10:00:00",
              "2026-11-30 24:00:00", "2026-02-29 10:00:00.000+08:00", "0000-00-00 00:00:00"):
        assert FN._norm_time(s) is None, s
    for s, want in (("2024-02-29 10:00", "2024-02-29 10:00:00"), ("2026-12-31 23:59:59", "2026-12-31 23:59:59"),
                    ("2024-02-29 10:00:00.5Z", "2024-02-29 10:00:00")):
        assert FN._norm_time(s) == want, s
    get = _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026-13-45 25:99:59", "不存在的时刻"), ("2026-11-30 09:00:00", "好的")])})
    res = FN.pull_flash(FN.SRC_SINA, db)
    assert (res["raw"], res["fetched"], res["added"]) == (2, 1, 1)
    assert FN._flash_line(FN.SRC_SINA, res) == (
        "新浪快讯: +1 行 · ⚠ 1 条没有标题或时间认不出, 没有入库 · 至 2026-11-30 09:00:00", False)
    n = len(get.calls)
    with pytest.raises(ValueError, match="since 应为"):
        FN.catch_up("2026-02-30 10:00:00", db)
    assert capsys.readouterr().out == "" and len(get.calls) == n      # 时刻不对: 这一次一个接口都不调


def test_a_failed_stamp_does_not_fail_a_completed_pull(db, monkeypatch, capsys):
    """「最近拉取」的时刻写不进库(库被锁 / 磁盘满): 只是卡片上少一项, 不能让一次已经完成的拉取变成失败,
    更不能让它挡住更新链后面的 AI 分析(复核发现: 改之前这一步没有兜底)"""
    _fake_refresh(monkeypatch, {s: _res(added=1, fetched=1, pages=1, latest="2026-12-01 04:00:00") for s in FN.FLASH},
                  {0: 2, 1: 0, 2: 0})

    def locked(con, *a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(FN, "_stamp_pull", locked)
    res = FN.refresh(db, backfill=False)                 # 不抛: 拉取本身已经完成
    assert res["major_news"]["added"] == 2 and res["latest"][FN.SRC_EM] == "2026-12-01 04:00:00"
    assert "[news] 记「最近拉取」的时刻失败: database is locked" in capsys.readouterr().out
    assert FN.last_pull(db) is None
    monkeypatch.setattr(FN, "pull_flash", lambda src, path=None, since=None, **kw: dict(_res(added=1, fetched=1, pages=1)))
    FN.catch_up("2026-11-27 12:00:00", db)                # 维护命令一样: 数据已经补进去了, 不为记时刻这一步报错
    assert "记「最近拉取」的时刻失败" in capsys.readouterr().out and FN.last_pull(db) is None


def test_every_timestamp_comes_from_one_clock(db, monkeypatch):
    """入库时间(fetched_at)和「最近拉取」的时刻都从 _now() 取: 各写一份时间格式的话, 一改就对不上 —
    卡片上「最近拉取 / 最近入库」正是拿这两个比较的(复核发现)"""
    import pandas as pd
    monkeypatch.setattr(FN, "_now", lambda: "2026-12-01 05:06:07")
    monkeypatch.setattr(FN.T, "call", lambda api, fields="", **kw: pd.DataFrame(
        [("标题", "2026-11-30 09:00:00", "新华网", None)], columns=["title", "pub_time", "src", "url"]))
    _fake_get(monkeypatch, _SINA_URL={1: _sina([("2026-11-30 09:00:00", "新浪")])})
    assert FN.fetch_day("20261130", db) == 1 and FN.pull_flash(FN.SRC_SINA, db)["added"] == 1
    con = sqlite3.connect(str(db))
    assert sorted({r[0] for r in con.execute("SELECT fetched_at FROM news_raw")}) == ["2026-12-01 05:06:07"]
    con.close()
    src = Path(FN.__file__).read_text(encoding="utf-8")
    assert src.count('strftime("%Y-%m-%d %H:%M:%S")') == 1, "时间格式只写在 _now() 里"


def test_times_given_to_the_minute_are_normalised(db, monkeypatch, chase):
    """接口或 --catch-up 给的时刻只到分钟: 补上秒再比较(按字符串比的话 '…08:00:00' <= '…08:00' 为假, 会多翻一页;
    独立评审发现)"""
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    get = _fake_get(monkeypatch, _EM_URL={
        "": _em([("2026-11-28 22:01", "到分钟为止的时间", ""), ("2026-11-27 17:00:00", "b", "")], "游标1"),
        "游标1": _em([("2026-11-27 12:00", "正好等于 since", "")], "游标2"),     # 这一条正好等于 since: 到它为止就接上了
    })
    r = FN.pull_flash(FN.SRC_EM, db, since="2026-11-27 12:00")
    assert r["before"] == "2026-11-27 12:00:00" and [p["sortEnd"] for _u, p in get.calls] == ["", "游标1"]
    assert r["joined"] is True and r["oldest"] == "2026-11-27 12:00:00"
    assert [x[0] for x in _rows(db, FN.SRC_EM) if x[1] == "到分钟为止的时间"] == ["2026-11-28 22:01:00"]   # 入库也是 19 位


def test_refresh_stamps_when_the_last_pull_happened(db, monkeypatch):
    """「最近拉取」的时间: refresh() 走完就在库里记一笔(news_meta.last_pull) — 不能拿 MAX(fetched_at) 当它:
    那是「最近一次有新行入库的时间」, 一次全是 +0 行的成功拉取不会让它变(独立评审发现, 正是用户反馈的观感)"""
    monkeypatch.setattr(FN, "_now", lambda: "2026-12-01 10:30:00")
    assert FN.last_pull(db) is None                           # 还没拉过
    _fake_refresh(monkeypatch, {s: _res(added=0, fetched=0, pages=1) for s in FN.FLASH}, {0: 0, 1: 0, 2: 0})
    FN.refresh(db, backfill=False)                            # 一行都没新增
    assert FN.last_pull(db) == "2026-12-01 10:30:00"
    monkeypatch.setattr(FN, "_now", lambda: "2026-12-01 14:00:00")
    FN.refresh(db, backfill=False)
    assert FN.last_pull(db) == "2026-12-01 14:00:00"           # 每次拉取都覆盖
    assert _rows(db, FN.SRC_EM) == [] and FN.last_pull(db.parent / "other.db") is None   # 别的库不受影响


def _rescanned(db, at, srcs=FN.FLASH):
    """把这几路快讯「上一次重取」的时刻直接记成 at('YYYY-MM-DD HH:MM:SS') — 用例里摆出「重取过 / 没重取过」的样子"""
    con = FN._conn(db)
    con.executemany("INSERT INTO news_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    [(f"last_rescan:{src}", at) for src in srcs])
    con.commit()
    con.close()


def _refresh_setup(monkeypatch):
    """refresh() 里官方宏观那一路、库存汇总换成替身; 三路快讯走真的 pull_flash(接口由调用方的 _fake_get 替身给)"""
    monkeypatch.setattr(FN, "fetch_day", lambda d, path=None, with_content=False: 0)
    monkeypatch.setattr(FN, "days_done", lambda src, path=None: set())
    monkeypatch.setattr(FN, "_summary", lambda path=None: None)
    monkeypatch.setattr("time.sleep", lambda s: None)


def _fake_refresh(monkeypatch, pulls, day_results):
    """refresh() 会调到的东西全换成替身; day_results: {距今天数: fetch_day 的返回值}, 其余日期回 0。
    这里的用例说的是平时那一次拉取: 把三路都记成「刚重取过」, 定期复查不参合(它自己的用例在后面)"""
    today = dt.date.today()
    monkeypatch.setattr(FN, "fetch_day", lambda d, path=None, with_content=False: (
        day_results.get((today - dt.date(int(d[:4]), int(d[4:6]), int(d[6:8]))).days, 0)))
    monkeypatch.setattr(FN, "days_done", lambda src, path=None: set())
    monkeypatch.setattr(FN, "pull_flash", lambda src, path=None, **kw: dict(pulls[src]))
    _rescanned(FN.MACRO_DB, FN._now())
    monkeypatch.setattr(FN, "_summary", lambda path=None: None)
    monkeypatch.setattr("time.sleep", lambda s: None)


def test_refresh_returns_a_result_per_source(db, monkeypatch, capsys):
    """近 3 日 + 渐进回补 + 三路快讯: 每一步的新增行数与失败都在返回值里; 链路日志仍是「库存 / 本次增量」两段"""
    _fake_refresh(monkeypatch,
                  {FN.SRC_EM: _res(added=3, fetched=3, pages=1, latest="2026-11-29 23:26:38"),
                   FN.SRC_SINA: _res(added=17, fetched=17, pages=1, latest="2026-11-29 23:39:14"),
                   FN.SRC_THS: _res(added=0, fetched=0, pages=1)},
                  {0: -2, 1: 2, 2: -1, 4: 0, 5: 3, 6: 0})
    res = FN.refresh(db, backfill=True)
    mn = res["major_news"]
    assert (mn["added"], mn["recent"]) == (5, [(_days_ago(0), -2), (_days_ago(1), 2), (_days_ago(2), -1)])
    assert (mn["backfill"], mn["backfilled"], mn["backfill_added"], mn["limited"]) == (True, 10, 3, False)
    assert res[FN.SRC_EM]["added"] == 3 and res[FN.SRC_SINA]["added"] == 17
    # 各来源的「最新一条」: 三路快讯取自各自的拉取结果, 官方宏观单独查一次库(这里库里没有它的行)
    assert res["latest"] == {FN.SRC_MN: None, FN.SRC_EM: "2026-11-29 23:26:38", FN.SRC_SINA: "2026-11-29 23:39:14", FN.SRC_THS: None}
    out = capsys.readouterr().out
    assert "本次增量: major_news +5行 · em +3 · sina +17 · ths +0" in out


def test_refresh_increment_line_never_shows_minus_one(db, monkeypatch, capsys):
    """refresh() 打给服务日志的「本次增量」那一行: 某一路取失败时 _count 回 -1, 行里要写 +0, 不能写成「+-1」
    (「空页算失败」统一口径之后, 空页也会走到这里; 第一页就没取到的情形以前就会打出「+-1」)"""
    _fake_refresh(monkeypatch,
                  {FN.SRC_EM: _res(added=2, fetched=2, raw=2, pages=1),
                   FN.SRC_SINA: _res(added=0, fetched=0, raw=0, pages=1),            # 回空页: 这一路取失败
                   FN.SRC_THS: _res(error="RuntimeError: 连接超时", joined=False)},   # 第一页就没取到
                  {0: 1, 1: 0, 2: 0})
    FN.refresh(db, backfill=False)
    out = capsys.readouterr().out
    assert "[news] ✗ 新浪快讯: 接口回的是空页" in out and "[news] ✗ 同花顺快讯: 没取到 — RuntimeError: 连接超时" in out, out
    assert [ln for ln in out.splitlines() if "本次增量" in ln] == ["[news] 本次增量: major_news +1行 · em +2 · sina +0 · ths +0"], out


def test_refresh_backfill_false_reports_rate_limit(db, monkeypatch):
    """修复链用的 backfill=False: 不回补; 近 3 日里哪天限频、哪天失败都在结果里(原先一律当成 0 行)"""
    _fake_refresh(monkeypatch, {s: _res(added=1, fetched=1, pages=1) for s in FN.FLASH}, {0: -2, 1: -2, 2: -1})
    res = FN.refresh(db, backfill=False)
    assert res["major_news"]["backfill"] is False and res["major_news"]["added"] == 0
    assert [n for _d, n in res["major_news"]["recent"]] == [-2, -2, -1]


def test_refresh_backfill_stops_when_rate_limited(db, monkeypatch):
    _fake_refresh(monkeypatch, {s: _res() for s in FN.FLASH}, {4: 0, 5: -2, 6: 0})
    mn = FN.refresh(db, backfill=True)["major_news"]
    assert (mn["backfilled"], mn["backfill_added"], mn["limited"]) == (1, 0, True)     # 限频那一天的后面不再取


# ════════════ ④b 定期复查: 每隔几天把最近的快讯重新取一遍(补回按页号翻页时交界处漏掉的条目) ════════════

_NOW = "2026-12-03 02:03:04"


def _shift(ts, days):
    return (dt.datetime.strptime(ts, _FMT) + dt.timedelta(days=days)).strftime(_FMT)


def _ago(days):
    return _shift(_NOW, -days)


@pytest.mark.parametrize("last, due", [
    ("never", {FN.SRC_EM: _ago(7), FN.SRC_SINA: _ago(5), FN.SRC_THS: _ago(7)}),      # 没重取过: 最近 7 天(新浪只留约六天: 5 天)
    (_ago(3), {}),                                                                  # 前天才重取过: 三路都还没到
    (_ago(4), {FN.SRC_SINA: _ago(5)}),                                              # 新浪每 4 天一次, 东财 / 同花顺每 6 天一次
    (_ago(6), {FN.SRC_EM: _ago(7), FN.SRC_SINA: _ago(6), FN.SRC_THS: _ago(7)}),      # 都到了: 东财 / 同花顺还是最近 7 天, 新浪从上一次的时刻起
    (_ago(10), {src: _ago(10) for src in FN.FLASH}),                                # 隔得太久(电脑一直休眠): 从上一次的时刻起
    (_ago(45), {src: _ago(30) for src in FN.FLASH}),                                # 但最多往回 30 天(同花顺也只留三十天)
    ("昨天", {FN.SRC_EM: _ago(7), FN.SRC_SINA: _ago(5), FN.SRC_THS: _ago(7)}),       # 记的时刻不是 19 位(不该有): 当作没重取过
    (_ago(-1), {}),                                                                 # 记的时刻比现在还晚(时钟往回拨过): 当作刚重取过
])
def test_when_each_feed_is_rescanned_and_how_far_back(db, last, due):
    """到了时候 → 从哪个时刻起重取(重取到 now 为止); 还没到 → None。每一路隔「重取的天数 − 1」天一次: 比范围短一天,
    前后两趟的范围才有重叠 — 哪一条都至少被重取过一遍"""
    if last != "never":
        _rescanned(db, last)
    got = {src: FN._rescan_window(src, _NOW, db) for src in FN.FLASH}
    assert {src: v for src, v in got.items() if v is not None} == due


def _long(n, tag, newest="2026-12-02 09:00:00"):
    """跨八天多的快讯(每 5 分钟一条): 定期复查的范围(新浪 5 天、东财 / 同花顺 7 天)落在接口给的中间"""
    return _stream(newest, n, step=300, tag=tag)


def test_the_rescan_is_off_with_the_catch_up_switch(db, monkeypatch, capsys):
    """开关关着(CATCH_UP = False)就是不补缺口: 定期复查也不做 — 它是补缺口的一部分(从最新一页重取到 since 为止)。
    原先只管了平时那一次拉取, 复查看都不看开关, 照样往回翻(评审发现)"""
    _refresh_setup(monkeypatch)
    monkeypatch.setattr(FN, "CATCH_UP", False)
    monkeypatch.setattr(FN, "_now", lambda: _NOW)
    feeds = {FN.SRC_SINA: _long(2500, "新浪"), FN.SRC_EM: _long(2500, "东财"), FN.SRC_THS: _long(2500, "同花顺")}
    for src, feed in feeds.items():
        _seed_exact(db, src, feed)
        _set_cov(db, src, [(feed[-1][0], feed[0][0], "ok")])
    get = _fake_get(monkeypatch, _SINA_URL=_feed_pages(feeds[FN.SRC_SINA], FN._SINA_URL, keep=10000), _EM_URL=_FeedEm(feeds[FN.SRC_EM]),
                    _THS_URL=_feed_pages(feeds[FN.SRC_THS], FN._THS_URL))
    res = FN.refresh(db, backfill=False)
    assert "rescan" not in res and "定期复查" not in capsys.readouterr().out
    assert [(u.split("/")[2], p.get("page")) for u, p in get.calls] == [
        ("np-weblist.eastmoney.com", None), ("zhibo.sina.com.cn", "1"), ("news.10jqka.com.cn", "1")]      # 每路只取最新一页
    assert all(FN._rescan_window(src, _NOW, db) is not None for src in FN.FLASH)   # 没做就不记: 下一次(开关打开之后)照做


def test_refresh_rescans_when_it_is_time_and_gets_back_what_a_page_junction_skipped(db, monkeypatch, capsys):
    """定期复查走 refresh()(更新链、页面上的「增量拉取」都从这里进): 到了时候的来源把最近的快讯重新取一遍, 任务日志里
    写一行, 补回来的行算进「共新增」。平时那一次拉取漏在两页交界处的条目(覆盖记录上看不出来), 紧接着的复查就把它补回来"""
    _refresh_setup(monkeypatch)
    monkeypatch.setattr(FN, "_now", lambda: _NOW)
    items, em, ths = _long(2500, "新浪"), _long(2500, "东财"), _long(2500, "同花顺")
    anchor = items[1300]                                          # 库里原有的最新一条: 平时那一次要翻 13 页才够得着
    _seed_exact(db, FN.SRC_SINA, [anchor])
    for src, feed in ((FN.SRC_EM, em), (FN.SRC_THS, ths)):       # 另外两路库里都是齐的: 重取只是过一遍, 不新增
        _seed_exact(db, src, feed)
        _set_cov(db, src, [(feed[-1][0], feed[0][0], "ok")])
    shrinking = _FeedShrinking(items, drop=110, after=2)
    get = _fake_get(monkeypatch, _SINA_URL=shrinking, _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.refresh(db, backfill=False)
    # 平时那一次: 翻到够得着库里原有的一条为止(落点之后接口撤走过一条, 后面的页都往前挪了一位: 按撤走之后的排名算);
    # 取到的条数减去库里原有的那一条(交界处跳过的那一条本来就不在取到的里面)
    first = _pages_down(shrinking.items, anchor[0], 100) * 100 - 1
    assert first == 1299 and res[FN.SRC_SINA]["added"] == first and res[FN.SRC_SINA]["gaps"] == []   # 看不出漏了一条
    sina = res["rescan"][FN.SRC_SINA]
    pages = {"sina": _pages_down(shrinking.items, _ago(5), 100), "em": _pages_down(em, _ago(7), 200),
             "ths": _pages_down(ths, _ago(7), 100)}               # 各路从最新一页翻到各自的起点要几页
    assert pages == {"sina": 13, "em": 10, "ths": 19}
    assert set(res["rescan"]) == set(FN.FLASH)
    assert (sina["added"], sina["pages"], sina["joined"], sina["error"], sina["before"]) == (1, pages["sina"], True, None, _ago(5))
    assert _titles(db, FN.SRC_SINA) == {t for _ts, t in items[:1301]}   # 交界处漏掉的那条回来了: 库里原有的一条(含)到最新, 一条不少
    assert {src: FN._rescan_window(src, _NOW, db) for src in FN.FLASH} == {src: None for src in FN.FLASH}   # 记下了时刻: 刚重取过
    assert f"本次增量: major_news +0行 · em +0 · sina +{first} · ths +0 · 定期复查补回 +1行" in capsys.readouterr().out
    lines, failed = FN.summary_lines(res)
    assert lines[4:] == [f"定期复查: 重新取了最近的快讯(东财快讯 {_ago(7)[:10]} 起 {pages['em']} 页、新浪快讯 {_ago(5)[:10]} 起 {pages['sina']} 页、"
                         f"同花顺快讯 {_ago(7)[:10]} 起 {pages['ths']} 页), 补回 1 行",
                         f"增量拉取完成: 共新增 {first + 1} 行"]
    assert failed == []
    get.calls.clear()
    res = FN.refresh(db, backfill=False)                         # 没到下一次重取的时候: 三路各一次请求, 不重取
    assert "rescan" not in res and len(get.calls) == 3 and not any("定期复查" in ln for ln in FN.summary_lines(res)[0])


def test_a_rescan_that_stops_at_an_end_seen_only_once_is_not_marked_done(db, monkeypatch):
    """重取翻到接口回空就停了(重取的范围比接口给的还长): 这个底只见过一次, 可能只是接口一时的毛病 — 不算做完,
    不记时刻, 下一次拉取接着重取; 第二次又翻到了同一个底才算做完(评审发现: 只见过一次的底原先也算「接口没有更早的了」)"""
    _refresh_setup(monkeypatch)
    clock = {"now": _NOW}
    monkeypatch.setattr(FN, "_now", lambda: clock["now"])
    items = _stream("2026-11-30 09:00:00", 30)                   # 只有 30 条: 比重取的范围(5 天)短得多, 每一回都翻到接口的底
    _seed_exact(db, FN.SRC_SINA, items)
    _set_cov(db, FN.SRC_SINA, [(items[29][0], items[0][0], "ok")])
    _rescanned(db, _ago(1), (FN.SRC_EM, FN.SRC_THS))            # 另外两路昨天才重取过: 这儿只看新浪
    em, ths = _stream("2026-11-30 08:00:00", 1, tag="东财"), _stream("2026-11-30 07:00:00", 1, tag="同花顺")
    _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL), _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.refresh(db, backfill=False)
    sina = res["rescan"][FN.SRC_SINA]
    assert set(res["rescan"]) == {FN.SRC_SINA}
    assert (sina["added"], sina["pages"], sina["joined"], sina["error"], sina["bottom"], sina["lost"]) == (0, 2, False, None, items[29][0], [])
    assert FN._refetched(sina) is False and FN._rescan_window(FN.SRC_SINA, _NOW, db) == _ago(5)     # 没做完: 不记时刻
    lines, failed = FN.summary_lines(res)
    assert failed == [] and lines[-2] == ("定期复查: ⚠ 没做完: 新浪快讯(翻到接口回空就停了, 这个底只见过这一次(可能只是一时的毛病), 下一次再确认), "
                                         "下一次拉取接着做")
    later = _shift(_NOW, 0.04)                                   # 约一小时以后再拉
    clock["now"] = later
    res = FN.refresh(db, backfill=False)                          # 又翻到了同一个底 → 这回做完
    sina = res["rescan"][FN.SRC_SINA]
    assert (sina["pages"], sina["joined"], sina["bottom"], sina["lost"]) == (
        2, False, items[29][0], [(_shift(later, -5), items[29][0])])
    assert FN._refetched(sina) is True and FN._rescan_window(FN.SRC_SINA, later, db) is None     # 做完了: 记下时刻


def test_a_rescan_that_did_not_finish_is_not_stamped_and_the_next_pull_tries_again(db, monkeypatch):
    """复查中途出错: 不记「上一次重取」的时刻(下一次拉取接着重取, 不用等下一个周期), 任务日志里用 ⚠ 写明 —
    不算这次拉取失败(该取的, 平时那一次已经取到)。翻到起点、没出错的才算做完"""
    _refresh_setup(monkeypatch)
    items = _stream("2026-11-30 09:00:00", 1500, step=300)       # 每 5 分钟一条, 约五天: 起点落在接口给的中间
    em, ths = _long(2500, "东财"), _long(2500, "同花顺")           # 这两路的重取都翻到各自的起点: 做完(库里原本都有: 重取不新增)
    _seed_exact(db, FN.SRC_EM, em)
    _set_cov(db, FN.SRC_EM, [(em[-1][0], em[0][0], "ok")])
    _seed_exact(db, FN.SRC_THS, ths)
    _set_cov(db, FN.SRC_THS, [(ths[-1][0], ths[0][0], "ok")])
    feed, fail = _feed_pages(items, FN._SINA_URL), {"page": 4}

    def serve(get, params):
        if int(params["page"]) == fail["page"]:
            raise RuntimeError("连接超时")
        return feed(get, params)
    clock = {"now": _NOW}
    monkeypatch.setattr(FN, "_now", lambda: clock["now"])
    get = _fake_get(monkeypatch, _SINA_URL=serve, _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.refresh(db, backfill=False)
    assert [p["page"] for u, p in get.calls if "sina" in u] == ["1", "1", "2", "3", "4"]    # 平时那一次只取最新一页(库里一条都没有); 复查翻到第 4 页出错
    assert res[FN.SRC_SINA]["added"] == 100 and res[FN.SRC_SINA]["joined"] is True
    r = res["rescan"][FN.SRC_SINA]
    assert (r["added"], r["pages"], r["error"], r["joined"], r["bottom"]) == (
        200, 3, "第 4 页没取到: RuntimeError: 连接超时", False, None)
    lines, failed = FN.summary_lines(res)
    assert failed == []
    p_em, p_ths = _pages_down(em, _ago(7), 200), _pages_down(ths, _ago(7), 100)
    assert (p_em, p_ths) == (10, 19)
    assert lines[-2] == (f"定期复查: 重新取了最近的快讯(东财快讯 {_ago(7)[:10]} 起 {p_em} 页、同花顺快讯 {_ago(7)[:10]} 起 {p_ths} 页), 补回 200 行"
                         " · ⚠ 没做完: 新浪快讯(第 4 页没取到: RuntimeError: 连接超时), 下一次拉取接着做")   # 没做完的这一路已经补回的 200 行也算: 和服务日志那一行对得上
    later = "2026-12-03 03:03:04"                                # 约一小时以后再拉
    assert FN._rescan_window(FN.SRC_SINA, later, db) == _shift(later, -5)     # 没做完的不记时刻: 下一次还要重取
    fail["page"], clock["now"] = -1, later
    get.calls.clear()
    res = FN.refresh(db, backfill=False)
    assert [p["page"] for u, p in get.calls if "sina" in u] == ["1", "1", "2", "3", "4", "5", "6", "7"]    # 复查从最新一页翻到起点(第 7 页)
    r = res["rescan"][FN.SRC_SINA]
    assert set(res["rescan"]) == {FN.SRC_SINA}                   # 东财 / 同花顺上一回做完了: 这回不用重取
    assert (r["added"], r["pages"], r["error"], r["joined"], r["bottom"]) == (400, 7, None, True, None)
    assert r["before"] == _shift(later, -5) and FN._refetched(r) is True
    assert FN._rescan_window(FN.SRC_SINA, later, db) is None     # 做完了: 记下时刻
    assert FN.summary_lines(res)[0][-2] == f"定期复查: 重新取了最近的快讯(新浪快讯 {_shift(later, -5)[:10]} 起 7 页), 补回 400 行"


def test_a_rescan_stopped_by_the_page_cap_is_not_done_either(db, monkeypatch):
    """复查翻到页数上限还没到起点: 同样不算做完 — 不记时刻, 日志里写明原因"""
    _refresh_setup(monkeypatch)
    monkeypatch.setattr(FN, "_now", lambda: _NOW)
    monkeypatch.setattr(FN, "_CATCH_UP_PAGES", 2)
    items = _stream("2026-11-30 09:00:00", 1500, step=300)
    em, ths = _stream("2026-11-30 08:00:00", 1, tag="东财"), _stream("2026-11-30 07:00:00", 1, tag="同花顺")
    _seed_exact(db, FN.SRC_SINA, items)
    _set_cov(db, FN.SRC_SINA, [(items[1499][0], items[0][0], "ok")])
    _rescanned(db, _NOW, (FN.SRC_EM, FN.SRC_THS))
    _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL), _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.refresh(db, backfill=False)
    r = res["rescan"][FN.SRC_SINA]
    assert set(res["rescan"]) == {FN.SRC_SINA} and (r["pages"], r["error"], r["joined"], r["bottom"]) == (2, None, False, None)
    assert FN._refetched(r) is False and FN._rescan_window(FN.SRC_SINA, _NOW, db) == _ago(5)
    lines, failed = FN.summary_lines(res)
    assert failed == [] and lines[-2] == "定期复查: ⚠ 没做完: 新浪快讯(到了页数上限), 下一次拉取接着做"


def test_a_rescan_whose_time_cannot_be_recorded_does_not_fail_the_pull(db, monkeypatch, capsys):
    """复查做完了、「上一次重取」的时刻却记不进库(库被占着): 拉取照样算完成 — 代价只是下一次拉取再重取一遍"""
    _refresh_setup(monkeypatch)
    monkeypatch.setattr(FN, "_now", lambda: _NOW)
    items = _stream("2026-11-30 09:00:00", 1500, step=300)       # 约五天: 重取翻到起点(5 天前)为止, 做完
    em, ths = _stream("2026-11-30 08:00:00", 1, tag="东财"), _stream("2026-11-30 07:00:00", 1, tag="同花顺")
    _seed_exact(db, FN.SRC_SINA, items)
    _set_cov(db, FN.SRC_SINA, [(items[1499][0], items[0][0], "ok")])
    _rescanned(db, _NOW, (FN.SRC_EM, FN.SRC_THS))

    def locked(con, *a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(FN, "_stamp_pull", locked)
    _fake_get(monkeypatch, _SINA_URL=_feed_pages(items, FN._SINA_URL), _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.refresh(db, backfill=False)
    assert set(res["rescan"]) == {FN.SRC_SINA} and FN._refetched(res["rescan"][FN.SRC_SINA]) is True
    out = capsys.readouterr().out
    assert out.count("database is locked") == 2, out            # 「最近拉取」和「新浪快讯上次重取」这两个时刻都没记上
    assert "[news] 记「新浪快讯上次重取」的时刻失败: database is locked" in out
    assert FN._rescan_window(FN.SRC_SINA, _NOW, db) == _ago(5)  # 没记上: 下一次拉取还要重取
    lines, failed = FN.summary_lines(res)
    assert failed == [] and "没做完" not in lines[-2]            # 时刻没记上不算复查没做完


def test_the_rescan_is_stamped_with_the_moment_its_window_was_computed_from(db, monkeypatch):
    """记下的「上一次重取」的时刻必须是算重取范围用的那个时刻, 不能是走完的时刻: 重取要翻好几分钟, 这几分钟里发布的条目
    这一趟没重取到 — 记成走完的时刻的话, 下一趟从那个时刻起, 它们就再也没机会重取了"""
    _refresh_setup(monkeypatch)
    items = _stream("2026-11-30 09:00:00", 1500, step=300)       # 每 5 分钟一条, 约五天: 起点落在接口给的中间
    em, ths = _stream("2026-11-30 08:00:00", 1, tag="东财"), _stream("2026-11-30 07:00:00", 1, tag="同花顺")
    _seed_exact(db, FN.SRC_SINA, items)
    _set_cov(db, FN.SRC_SINA, [(items[1499][0], items[0][0], "ok")])
    _rescanned(db, _ago(10), (FN.SRC_EM, FN.SRC_THS))            # 只有新浪到了重取的时候
    feed, clock = _feed_pages(items, FN._SINA_URL), {"now": _NOW}

    def serve(get, params):
        clock["now"] = _shift(clock["now"], 0.01)                # 接口每给一页, 时间过去十几分钟
        return feed(get, params)
    monkeypatch.setattr(FN, "_now", lambda: clock["now"])
    _fake_get(monkeypatch, _SINA_URL=serve, _EM_URL=_FeedEm(em), _THS_URL=_feed_pages(ths, FN._THS_URL))
    res = FN.refresh(db, backfill=False)
    r = res["rescan"][FN.SRC_SINA]
    at = _shift(_NOW, 0.01)                                       # 平时那一次拉取(一次请求)走完、要开始重取时的时刻
    assert (r["before"], r["pages"], r["joined"], r["error"]) == (_shift(at, -5), 7, True, None)   # 范围从 at − 5 天起
    assert clock["now"] > at                                      # 重取走完的时候, 时间又过去一个多小时
    con = sqlite3.connect(str(db))
    stamp = con.execute("SELECT value FROM news_meta WHERE key='last_rescan:sina_flash'").fetchone()[0]
    con.close()
    assert stamp == at and FN.last_pull(db) == clock["now"]       # 重取记的是算范围用的那个时刻; 「最近拉取」才是走完的时刻


def test_summary_lines_report_the_rescan(monkeypatch):
    """任务日志: 做了复查才多一行; 没做完的用 ⚠ 写明是哪一路、为什么 — 但不算这次拉取失败"""
    res = {"latest": {}, "major_news": {"added": 0, "recent": [("20261202", 0), ("20261201", 0), ("20261130", 0)], "backfill": False},
           FN.SRC_EM: _res(added=2, pages=1, latest="2026-12-03 01:15:16"), FN.SRC_SINA: _res(added=0, pages=1, latest="2026-12-03 01:30:15"),
           FN.SRC_THS: _res(added=0, pages=1, latest="2026-12-03 01:21:51")}
    lines, failed = FN.summary_lines(res)
    assert len(lines) == 5 and lines[-1] == "增量拉取完成: 共新增 2 行" and not any("复查" in ln for ln in lines)
    done = {FN.SRC_EM: _res(added=0, pages=23, before="2026-11-26 02:03:04"),
            FN.SRC_THS: _res(added=1, pages=20, before="2026-11-26 02:03:04")}
    lines, failed = FN.summary_lines({**res, "rescan": done})
    assert lines[-2:] == ["定期复查: 重新取了最近的快讯(东财快讯 2026-11-26 起 23 页、同花顺快讯 2026-11-26 起 20 页), 补回 1 行",
                          "增量拉取完成: 共新增 3 行"]
    assert failed == []
    half = {**done, FN.SRC_SINA: _res(added=30, pages=3, before="2026-11-28 02:03:04", joined=False,
                                      error="第 4 页没取到: RuntimeError: 连接超时")}
    lines, failed = FN.summary_lines({**res, "rescan": half})
    assert lines[-2:] == ["定期复查: 重新取了最近的快讯(东财快讯 2026-11-26 起 23 页、同花顺快讯 2026-11-26 起 20 页), 补回 31 行"
                          " · ⚠ 没做完: 新浪快讯(第 4 页没取到: RuntimeError: 连接超时), 下一次拉取接着做",
                          "增量拉取完成: 共新增 33 行"]                  # 没做完的那一路翻到的 30 行也在库里: 「补回」里也算上, 和「共新增」对得上
    assert failed == []
    # 没做完、也没出错: 一种是翻到了页数上限, 一种是接口不往前给了(东财的游标不动 / 按页号翻的回来同一页 — pull_flash 不记 error): 分开说
    lines, failed = FN.summary_lines({**res, "rescan": {FN.SRC_SINA: _res(pages=10, joined=False)}})
    assert lines[-2] == "定期复查: ⚠ 没做完: 新浪快讯(接口不往前给了(游标不动 / 回来同一页), 没出错), 下一次拉取接着做"
    assert failed == []
    # 翻到接口回空就停了: 这个底只见过一次(可能只是接口一时的毛病)不算做完; 确认过的(在 lost 里)才算
    seen_once = _res(pages=2, joined=False, before="2026-11-28 02:03:04", bottom="2026-11-30 09:00:00")
    assert FN._refetched(seen_once) is False
    lines, failed = FN.summary_lines({**res, "rescan": {FN.SRC_SINA: seen_once}})
    assert lines[-2] == ("定期复查: ⚠ 没做完: 新浪快讯(翻到接口回空就停了, 这个底只见过这一次(可能只是一时的毛病), 下一次再确认), "
                         "下一次拉取接着做")
    assert failed == []
    assert FN._refetched(_res(pages=2, joined=False, bottom="2026-11-30 09:00:00",
                             lost=[("2026-11-28 02:03:04", "2026-11-30 09:00:00")])) is True
    lines, failed = FN.summary_lines({**res, "rescan": {FN.SRC_SINA: _res(added=0, pages=2, joined=False, before="2026-11-28 02:03:04",
                                                                           bottom="2026-11-30 09:00:00",
                                                                           lost=[("2026-11-28 02:03:04", "2026-11-30 09:00:00")])}})
    assert lines[-2].startswith("定期复查: 重新取了最近的快讯(新浪快讯 2026-11-28 起 2 页), 补回 0 行") and failed == []
    monkeypatch.setattr(FN, "_CATCH_UP_PAGES", 5)
    lines, failed = FN.summary_lines({**res, "rescan": {FN.SRC_SINA: _res(pages=5, joined=False)}})
    assert lines[-2:] == ["定期复查: ⚠ 没做完: 新浪快讯(到了页数上限), 下一次拉取接着做", "增量拉取完成: 共新增 2 行"]
    assert failed == []


# ════════════ ⑤ 任务日志里的几行 ════════════

def test_summary_lines_tell_what_was_added_and_what_failed(db):
    res = {"latest": {FN.SRC_MN: "2026-11-29 00:00:00"},
          "major_news": {"added": 2, "recent": [("20261129", -2), ("20261128", 2), ("20261127", -1)],
                         "backfill": True, "backfilled": 10, "backfill_added": 0, "limited": True},
          FN.SRC_EM: _res(added=8, fetched=8, pages=4, oldest="2026-11-27 16:45:00", latest="2026-11-28 22:01:00",
                          before="2026-11-27 16:39:52"),
          FN.SRC_SINA: _res(added=20, fetched=20, pages=3, oldest="2026-11-29 08:12:12", latest="2026-11-30 08:53:35",
                            before="2026-11-27 16:39:52", joined=False),
          FN.SRC_THS: _res(error="RuntimeError: 连接超时", joined=False)}
    lines, failed = FN.summary_lines(res)
    assert lines == [
        "官方宏观: 近 3 日 +2 行 · 渐进回补 10 日 +0 行 · 至 2026-11-29 · ⚠ 近 3 日里有 2 天没取到(限频 1 / 失败 1), 下一次增量会再取 · ⚠ 渐进回补中途限频",
        "东财快讯: +8 行 · 往前翻了 3 页, 补到 2026-11-27 16:45:00(接上了库里原有的 2026-11-27 16:39:52) · 至 2026-11-28 22:01:00",
        "新浪快讯: +20 行 · ⚠ 往前翻了 2 页只补到 2026-11-29 08:12:12, 与库里原有的 2026-11-27 16:39:52 之间可能还有缺口 · 至 2026-11-30 08:53:35",
        "✗ 同花顺快讯: 没取到 — RuntimeError: 连接超时",
        "增量拉取完成, 但有来源没取到: 同花顺快讯(见上)",
    ]
    assert failed == ["同花顺快讯"]


def test_summary_lines_all_good():
    res = {"latest": {FN.SRC_MN: "2026-11-30 00:00:00"},
          "major_news": {"added": 4, "recent": [("20261130", 4), ("20261129", 0), ("20261128", 0)],
                         "backfill": False, "backfilled": 0, "backfill_added": 0, "limited": False},
          FN.SRC_EM: _res(added=13, pages=1, latest="2026-11-30 01:52:21"),
          FN.SRC_SINA: _res(added=19, pages=1, latest="2026-11-30 02:18:29"),
          FN.SRC_THS: _res(added=0, pages=1, latest="2026-11-29 22:27:50")}
    lines, failed = FN.summary_lines(res)
    assert lines == [
        "官方宏观: 近 3 日 +4 行 · 至 2026-11-30",
        "东财快讯: +13 行 · 至 2026-11-30 01:52:21",
        "新浪快讯: +19 行 · 至 2026-11-30 02:18:29",
        "同花顺快讯: +0 行 · 至 2026-11-29 22:27:50",
        "增量拉取完成: 共新增 36 行",
    ]
    assert failed == []


def test_summary_lines_when_major_news_is_entirely_unavailable():
    res = {"latest": {}, "major_news": {"added": 0, "recent": [("20261130", -2), ("20261129", -2), ("20261128", -2)],
                                        "backfill": True, "backfilled": 0, "backfill_added": 0, "limited": True},
           **{s: _res(added=1, pages=1) for s in FN.FLASH}}
    lines, failed = FN.summary_lines(res)
    assert lines[0].startswith("✗ 官方宏观: 近 3 日都没取到(限频 3)") and lines[0].endswith("· ⚠ 渐进回补中途限频")
    assert failed == ["官方宏观"] and lines[-1] == "增量拉取完成, 但有来源没取到: 官方宏观(见上)"


def test_summary_lines_of_paging_failure():
    res = {"latest": {}, "major_news": {"added": 0, "recent": [], "backfill": False, "backfilled": 0, "backfill_added": 0, "limited": False},
           **{s: _res() for s in FN.FLASH}}
    res[FN.SRC_THS] = _res(added=2, pages=1, oldest="2026-11-30 07:46:32", before="2026-11-29 22:27:50",
                           error="第 2 页没取到: ConnectionError: 远程主机强迫关闭", joined=False)
    _lines, failed = FN.summary_lines(res)
    line = FN.summary_lines(res)[0][3]
    assert line == ("同花顺快讯: +2 行 · ⚠ 往前翻页时出错(第 2 页没取到: ConnectionError: 远程主机强迫关闭), "
                    "只补到 2026-11-30 07:46:32, 与库里原有的 2026-11-29 22:27:50 之间可能还有缺口 · 至 --")


def test_summary_lines_tolerate_the_old_return_value():
    """更新链等处的替身仍可能回 True / None: 不崩, 写一句没有明细的完成行"""
    assert FN.summary_lines(True) == (["增量拉取完成: 近3日 major_news + 三路快讯 + 渐进回补 10 日(这次没有明细)"], [])
    assert FN.summary_lines(None)[1] == []


def test_sync_map_carries_display_names(db):
    _seed(db, FN.SRC_EM, ["2026-11-29 15:00:00"])
    assert FN.sync_map(db)[FN.SRC_EM]["name"] == "东财快讯"


# ════════════ ⑥ 接口 ════════════

def test_news_task_writes_each_source_into_the_job_log(server_app, monkeypatch):
    """点「增量拉取」入队的那个任务: 每个来源一行(新增多少、到哪天、哪里失败)写进任务日志 —
    原先只有一句没有任何数字的「增量拉取完成」, 抓取过程的打印全进了服务日志; 有来源没取到 → 任务记为失败"""
    from server import jobs as J
    c = server_app["client"]
    good = {"latest": {FN.SRC_MN: "2026-11-30 00:00:00"},
            "major_news": {"added": 4, "recent": [("20261130", 4), ("20261129", 0), ("20261128", 0)],
                           "backfill": True, "backfilled": 0, "backfill_added": 0, "limited": False},
            **{s: _res(added=1, pages=1, latest="2026-11-30 02:00:00") for s in FN.FLASH}}
    monkeypatch.setattr(FN, "refresh", lambda path=None, backfill=True: good)
    assert c.post("/admin/api/macro/news/fetch", json={"mode": "incremental"}).status_code == 200
    logs = []
    item = J._q.get_nowait()
    assert item["kind"] == "news_inc" and item["fn"](logs.append) == 0
    assert logs == [
        "官方宏观: 近 3 日 +4 行 · 渐进回补 0 日 +0 行 · 至 2026-11-30",
        "东财快讯: +1 行 · 至 2026-11-30 02:00:00", "新浪快讯: +1 行 · 至 2026-11-30 02:00:00",
        "同花顺快讯: +1 行 · 至 2026-11-30 02:00:00", "增量拉取完成: 共新增 7 行"]
    for e in J._queue_log:
        if e.get("state") == "queued" and e["kind"] == "news_inc":
            e["state"] = "done"

    bad = dict(good, **{FN.SRC_THS: _res(error="RuntimeError: 连接超时", joined=False)})
    monkeypatch.setattr(FN, "refresh", lambda path=None, backfill=True: bad)
    assert c.post("/admin/api/macro/news/fetch", json={"mode": "incremental"}).status_code == 200
    logs = []
    item = J._q.get_nowait()
    assert item["fn"](logs.append) == 1                  # 同花顺没取到: 任务记为失败(原先照样报成功)
    assert [ln for ln in logs if "同花顺" in ln] == ["✗ 同花顺快讯: 没取到 — RuntimeError: 连接超时",
                                                    "增量拉取完成, 但有来源没取到: 同花顺快讯(见上)"]
    for e in J._queue_log:
        if e.get("state") == "queued" and e["kind"] == "news_inc":
            e["state"] = "done"


def test_news_stats_include_the_last_pull(server_app, db):
    """/admin/api/macro/news/stats: 各来源的最新日期之外, 再带最近一次抓取的时间和最近一次增量任务的结果
    (任务日志里去掉「开始 / 结束」两行); 没拉取过时都是空"""
    from server import db as _db
    from server.models import Job
    c = server_app["client"]
    r = c.get("/admin/api/macro/news/stats").get_json()
    assert r == {"sources": [], "total": 0, "last_fetch": None, "last_pull": None, "last_run": None}
    with server_app["app"].app_context():
        _db.session.add(Job(kind="news_inc", target="宏观新闻·增量", trigger="manual", status="done", rc=0, duration_s=28.3,
                            started_at=dt.datetime(2026, 11, 30, 2, 26, 28),
                            log="[2026-11-30 02:26:28] 开始: news_inc 宏观新闻·增量\n"
                                "官方宏观: 近 3 日 +4 行 · 至 2026-11-30\n东财快讯: +13 行 · 至 2026-11-30 01:52:21\n"
                                "[2026-11-30 02:26:56] 结束: 成功 (28.3s)"))
        _db.session.add(Job(kind="update", target="", trigger="schedule", status="fail", rc=1,
                            started_at=dt.datetime(2026, 11, 30, 8, 0, 0), log="别的任务"))     # 别的任务不算
        _db.session.commit()
    r = c.get("/admin/api/macro/news/stats").get_json()
    assert r["last_run"]["status"] == "done" and r["last_run"]["rc"] == 0
    assert (r["last_run"]["at"], r["last_run"]["duration"]) == ("2026-11-30 02:26", 28.3)
    assert r["last_run"]["detail"] == ["官方宏观: 近 3 日 +4 行 · 至 2026-11-30", "东财快讯: +13 行 · 至 2026-11-30 01:52:21"]
    assert isinstance(r["last_run"]["id"], int)


def _ok_refresh(path=None, backfill=True):
    return {"latest": {FN.SRC_MN: "2026-12-01 00:00:00"},
            "major_news": {"added": 0, "recent": [], "backfill": False, "backfilled": 0, "backfill_added": 0, "limited": False},
            **{s: _res(added=0, pages=1) for s in FN.FLASH}}


def test_news_fetch_returns_a_ticket_and_stats_say_what_became_of_it(server_app, monkeypatch):
    """点「增量拉取」的接口回一个凭据 seq(本进程的标识-入队序号); 之后查状态时带上它(?seq=), 接口回「这一个任务
    现在的状态」ticket: "queued" 还在排队 / "running" 在跑 / "done" "fail" 跑完了 / 空 = 这个序号在本进程里既没在排队
    也没跑过(多半是服务重启过 — 排队的任务是内存里的)。页面靠它认「哪一个任务才是这次点击的」, 不用页面记的编号、
    不拿钟去比(353b0a2 之后的评审意见)"""
    from server import jobs as J
    monkeypatch.setattr(FN, "refresh", _ok_refresh)
    c = server_app["client"]
    stats = "/admin/api/macro/news/stats"
    seq = c.post("/admin/api/macro/news/fetch", json={"mode": "incremental"}).get_json().get("seq")
    assert isinstance(seq, str) and re.fullmatch(r"[0-9a-f]+-\d+", seq), seq
    assert c.get(f"{stats}?seq={seq}").get_json()["ticket"] == "queued"
    assert "ticket" not in c.get(stats).get_json()                # 没带序号: 不多这一项
    # 入队被拒(同一个任务已经在排队 / 在跑): 响应里带着拒我的那一个任务的凭据 — 和第一次入队拿到的是同一个。页面拿着它
    # 接着等那一个任务的结果, 走的是和「入队成功」同一条精确的路。不再让页面拿「任务表里最新的一行 + 这一类任务此刻在不在跑」
    # 去推断: 那两样是分开读的, 任务正好在两次读之间结束时会回「在跑 + 已结束」, 页面就等一条再也不会更新的记录(第十二轮评审)
    again = c.post("/admin/api/macro/news/fetch", json={"mode": "incremental"})
    assert again.status_code == 409 and "排队" in again.get_json()["msg"], again.get_json()
    assert again.get_json().get("seq") == seq, f"被拒时要带上拒我的那一个任务的凭据: {again.get_json()}"
    J._set_log_state("news_inc", "宏观新闻·增量", "queued", "running")     # 工作线程取走了它, 任务表里还没建行
    J._seq_jobs[int(seq.partition("-")[2])] = None                      # (起跑时的登记: 任务体跑之前先记下「起跑了」)
    again = c.post("/admin/api/macro/news/fetch", json={"mode": "incremental"})
    assert again.status_code == 409 and "运行" in again.get_json()["msg"] and again.get_json().get("seq") == seq, again.get_json()
    assert c.get(f"{stats}?seq={seq}").get_json()["ticket"] == "running"
    other = f"0-{seq.partition('-')[2]}"                          # 别的进程发的、同号的凭据: 不认
    assert c.get(f"{stats}?seq={other}").get_json()["ticket"] is None
    assert "live" not in c.get(stats).get_json()                   # 状态接口不再回「这一类任务此刻在不在跑」: 页面不靠它推断

    def run_queued():                                             # 工作线程取走它、跑完
        with server_app["app"].app_context():
            J._execute(J._q.get_nowait())
    run_queued()
    assert c.get(f"{stats}?seq={seq}").get_json()["ticket"] == "done"
    with monkeypatch.context() as m:                               # 队列满了之类的别的拒绝: 手里没有可等的任务, 不带凭据(页面就不等)
        m.setattr(J, "QUEUE_CAP", 0)
        full = c.post("/admin/api/macro/news/fetch", json={"mode": "incremental"})
    assert full.status_code == 409 and "已满" in full.get_json()["msg"] and "seq" not in full.get_json(), full.get_json()

    def boom(path=None, backfill=True):
        raise RuntimeError("模拟: 断网")
    monkeypatch.setattr(FN, "refresh", boom)
    seq2 = c.post("/admin/api/macro/news/fetch", json={"mode": "incremental"}).get_json()["seq"]
    run_queued()
    assert c.get(f"{stats}?seq={seq2}").get_json()["ticket"] == "fail"
    never = f"{J._BOOT}-{int(seq2.partition('-')[2]) + 1000}"
    assert c.get(f"{stats}?seq={never}").get_json()["ticket"] is None      # 从没入过队的序号
    assert c.get(f"{stats}?seq=abc").get_json()["ticket"] is None         # 不像一个凭据的: 也是空
    r = c.get(f"{stats}?seq={J._BOOT}-%C2%B2")                             # 上标数字「²」: isdigit() 为真, int() 会抛
    assert r.status_code == 200 and r.get_json()["ticket"] is None, "不像凭据的凭据不能让接口 500"
    r = c.get(f"{stats}?seq={J._BOOT}-" + "9" * 4301)                       # 超长的序号: int() 有位数上限(4300 位)
    assert r.status_code == 200 and r.get_json()["ticket"] is None, "超长的序号不能让接口 500"


def test_a_credential_from_the_previous_process_is_not_mistaken_for_a_new_job(server_app, monkeypatch):
    """服务重启之后入队序号从头数: 页面手里上一个进程发的凭据, 不能被新进程里同号的任务冒认
    (独立评审指出的边界: 同一段等待里重启了两次, 新进程启动补跑又正好发到同一个号, 页面会跟着别人的任务等下去)"""
    import itertools
    from server import jobs as J
    old, new = [], []
    J.enqueue("news_inc", lambda append: 0, target="宏观新闻·增量", seq_out=old)
    monkeypatch.setattr(J, "_BOOT", J._BOOT + "d")                # 模拟服务重启: 新进程, 内存里的登记都是空的
    monkeypatch.setattr(J, "_q_seq", itertools.count(int(old[0].partition("-")[2])))   # 新进程里序号正好又发到同一个号
    while not J._q.empty():
        J._q.get_nowait()
    J._queue_log.clear()
    J._seq_jobs.clear()
    J._unrecorded.clear()
    J.enqueue("news_inc", lambda append: 0, target="宏观新闻·增量", seq_out=new)
    assert new[0] != old[0] and new[0].partition("-")[2] == old[0].partition("-")[2], (old, new)   # 同一个号, 不同的进程
    assert J.ticket(new[0]) == "queued"
    assert J.ticket(old[0]) is None, "上一个进程发的凭据: 这个进程里没有它, 不能被同号的新任务冒认"


def test_ticket_of_a_job(server_app, monkeypatch, capsys):
    """jobs.enqueue(…, seq_out=[…]) 把凭据(本进程的标识-入队序号)交给调用方; jobs.ticket(凭据) 在任务的整个生命周期里
    都说得准: 排队中 → 在跑(任务体执行期间查也是「在跑」, 不是「没这个任务」) → 跑完(成功 / 失败)。
    任务行没建成、任务收尾没落进库(库出错)之后不能永远说它在跑; 服务重启过(内存里的队列和登记都没了)是空;
    请求线程查状态的两步之间任务恰好从排队变成在跑、或者序号被挤出登记, 也不能回成「没跑」、不能抛异常。
    收尾落库失败既有用替身演的, 也有用真实的写锁演的(会话停在「要回滚」的状态时去碰任务对象会抛异常)"""
    import collections
    import sqlite3 as _sq
    from sqlalchemy import text as _text
    from sqlalchemy.orm import Session
    from server import jobs as J
    from server import db as _db
    from server.models import Job
    monkeypatch.setattr(J, "_TAIL_RETRY_WAIT", 0)      # 收尾失败后隔一下再重记: 用例里不等(真实值见下面那一段)
    seq_out, seen = [], []

    def fn(append):
        seen.append(J.ticket(seq_out[0]))                          # 任务体执行期间: 这个序号是「在跑」
        append("做完了")
        return 0
    ok, _msg = J.enqueue("news_inc", fn, target="宏观新闻·增量", seq_out=seq_out)
    seq = int(seq_out[0].partition("-")[2])                        # 凭据里的入队序号(登记簿 / 登记表用的是它)
    assert ok and seq_out[0] == f"{J._BOOT}-{seq}" and J.ticket(seq_out[0]) == "queued"

    def run():
        with server_app["app"].app_context():
            J._execute(J._q.get_nowait())
    run()
    with server_app["app"].app_context():                        # 任务跑完之后 ticket() 要查任务表, 得有应用上下文(接口里本来就有)
        jid = J._seq_jobs[seq]
        row = _db.session.get(Job, jid)
        assert (row.kind, row.status, seen, J.ticket(seq_out[0])) == ("news_inc", "done", ["running"], "done")
        shown_ = server_app["client"].get("/admin/api/macro/news/stats").get_json()["last_run"]
        assert (shown_["status"], shown_["unrecorded"]) == ("done", False), f"正常记下来的任务不带「没收尾」的标注: {shown_}"
    # 起跑了、任务表里的行还没建成的那一下(几毫秒的窗口): 页面正好在这时查, 不能说它「没跑」
    J._seq_jobs[seq] = None
    with server_app["app"].app_context():
        assert J.ticket(seq_out[0]) == "running", "刚起跑、行还没建成: 要说它在跑"

    out2 = []
    J.enqueue("news_inc", fn, target="宏观新闻·增量", seq_out=out2)

    class Broken:
        def __init__(self, *a, **k):
            raise RuntimeError("建不出任务行")
    with monkeypatch.context() as m:                              # 只在这一段里让「建任务行」失败
        m.setattr("server.models.Job", Broken)
        run()
    assert J.ticket(out2[0]) is None, "任务行没建成: 这个序号查出来必须是空, 不能永远「在跑」"

    # 任务收尾没落进库(任务表里的那一行会一直停在「运行中」): 不能让页面照着它一直等
    late, fail_now = [], {"on": False}
    real_commit = Session.commit

    def commit(self):
        if fail_now["on"]:
            raise RuntimeError("disk I/O error")
        real_commit(self)

    def fn_late(append):
        append("做完了")
        fail_now["on"] = True                                     # 从这以后的提交都会失败(收尾那一次就是)
        return 0
    peeked = []

    class PeekOnWrite(dict):
        """登记表每写一笔, 请求线程恰好这会儿来查一次状态"""
        def __setitem__(self, key, value):
            dict.__setitem__(self, key, value)
            if value == -1:
                peeked.append(J.ticket(late[0]))
    J.enqueue("news_inc", fn_late, target="宏观新闻·增量", seq_out=late)
    with monkeypatch.context() as m:
        m.setattr(Session, "commit", commit)
        m.setattr(J, "_seq_jobs", PeekOnWrite(J._seq_jobs))
        run()
    with server_app["app"].app_context():
        stuck = Job.query.order_by(Job.id.desc()).first()
    assert stuck.status == "running", f"前提: 任务表里的那一行停在了「运行中」(实际 {stuck.status})"
    assert J.ticket(late[0]) == "unrecorded", "任务跑完了、只是收尾没落进库: 要和「没有跑」分开说, 页面不能叫用户再点一次"
    assert peeked == ["unrecorded"], "登记表写「没跑成」的那一刻来查, 也必须已经说得出「跑完了只是没收尾」(两笔登记的先后)"
    r = server_app["client"].get(f"/admin/api/macro/news/stats?seq={late[0]}").get_json()
    assert (r["ticket"], r["last_run"]["status"], r["last_run"]["unrecorded"]) == ("unrecorded", "running", True), r
    assert J.unrecorded_ids() == {stuck.id}
    # 库能写了之后这一行会被补记上(下一个任务起跑之前 / 调度器同步的时候, 见
    # test_a_row_whose_result_could_not_be_written_is_closed_as_soon_as_the_database_lets_us)。这里先补上:
    # 后面几段从干净的状态起步, 不被「起跑前先补记」搅到
    with server_app["app"].app_context():
        assert J._close_pending() == 1 and J.ticket(late[0]) == "done" and J.unrecorded_ids() == set()
    capsys.readouterr()

    # 任务体根本没跑的两种情形(库被占着): 任务表的行就没建起来 / 行建起来了、但紧接着的提交就失败了 —
    # 都要说「没跑成」, 不能说成「跑完了只是没收尾」(第六轮评审查出来: 第五轮的修复把这两种情形也说成了跑完了)
    seen2 = []

    def fn2(append):
        seen2.append(1)
        return 0
    for allow_first in (False, True):                    # 第一次提交(建任务行)允不允许成功
        out_n, budget = [], {"left": 1 if allow_first else 0}

        def commit2(self):
            if budget["left"] <= 0:
                raise RuntimeError("database is locked")
            budget["left"] -= 1
            real_commit(self)
        J.enqueue("news_inc", fn2, target=f"没跑成{allow_first}", seq_out=out_n)
        capsys.readouterr()                            # 只看这一次执行打印的
        with monkeypatch.context() as m:
            m.setattr(Session, "commit", commit2)
            run()
        out_log = capsys.readouterr().out
        assert seen2 == [], "任务体不该被执行"
        assert J.ticket(out_n[0]) is None, f"任务体没跑(建行的提交{'成功' if allow_first else '失败'}): 要说没跑成, 不能说成跑完了"
        assert "第二次才记进去" not in out_log, "任务体没跑成: 服务日志不能报告「第二次才记进去」"
        assert ("任务收尾落库失败" in out_log) is allow_first, (
            "任务表的行就没建起来时没有那一行可收尾: 不该去碰收尾 — 更不能重记一遍什么都没写、却说记进去了")
        assert len(J._pending_close) == (1 if allow_first else 0)      # 行建起来了、结果没记进去的那一个等着补记
        if allow_first:
            with server_app["app"].app_context():
                assert J._close_pending() == 1                        # 补记成失败(任务体没跑成); 查状态还是「没跑成」
                assert Job.query.filter_by(target="没跑成True").one().status == "fail" and J.ticket(out_n[0]) is None

    # 真的库被占着(另一个写入方拿着 app.db 的写锁): 收尾那一次提交是真的失败, 会话停在「要回滚」的状态。
    # 上面那几段用替身在提交之前就抛了异常、会话还是好的, 测不到这一点 — 这时候去读任务对象的属性会抛
    # PendingRollbackError, 冲出 _execute, 什么都没登记(第八轮评审用真实的写锁复现了)
    app_db = str(server_app["tmp"] / "data" / "app.db")

    def held_fn(sink):
        def fn(append):                               # 任务体: 另一个写入方从这里开始占着 app.db 的写锁(到 sink 里的连接被关掉为止)
            h = _sq.connect(app_db, isolation_level=None)
            h.execute("BEGIN IMMEDIATE")
            sink.append(h)
            return 0
        return fn

    def run_busy():
        with server_app["app"].app_context():
            _db.session.execute(_text("PRAGMA busy_timeout=200"))   # 收尾的提交等 0.2 秒就放弃(默认要等 5 秒)
            J._execute(J._q.get_nowait())

    def release(holder):                                # 放开占着写锁的连接(没占上 / 已经放开过也不要紧)
        if holder:
            holder[0].close()

    locked, sink = [], []
    J.enqueue("news_inc", held_fn(sink), target="宏观新闻·增量", seq_out=locked)
    recorded = J.unrecorded_ids()                      # 先记下登记里已经有的(前面替身演的那一个), 再执行
    capsys.readouterr()                                # 只看这一次执行打印的
    try:
        run_busy()                                    # 不抛: 抛了的话异常会冲出 _execute, 什么都登记不上
        with server_app["app"].app_context():
            stuck = Job.query.order_by(Job.id.desc()).first()
        assert stuck.status == "running", f"前提: 一直占着, 那一行停在「运行中」(实际 {stuck.status})"
        assert J.ticket(locked[0]) == "unrecorded" and J.unrecorded_ids() == recorded | {stuck.id}, "真的库被占着: 也要说得出「跑完了只是没收尾」"
        assert stuck.id not in recorded and "第二次还是没记进去" in capsys.readouterr().out
    finally:
        release(sink)                                 # 断言没过也要放开: 不然占着写锁的连接会拖累后面的用例
    with server_app["app"].app_context():             # 库放开之后补记上(下一个任务起跑之前会自动做, 这里先做掉)
        assert J._close_pending() == 1 and J.ticket(locked[0]) == "done" and J.unrecorded_ids() == set()
    capsys.readouterr()
    # 只占一小会儿(库被占着多半是转瞬的事): 第一次提交失败了, 回滚之后重记的那一次成功 → 任务表里的那一行正常关掉,
    # 任务中心不会因为它一直显示「运行中」。写锁在「重记之前的那一下等待」被调用时才放开 — 不靠定时器掐时间,
    # 所以第一次提交一定是失败了的(第一版用定时器 0.3 秒放开、指望第一次提交 0.2 秒先超时: 两个时间靠得太近, 30 次里 7 次锁先放开)
    retried, sink2 = [], []
    J.enqueue("news_inc", held_fn(sink2), target="宏观新闻·增量", seq_out=retried)
    capsys.readouterr()
    try:
        with monkeypatch.context() as m:
            released = []

            def release_then_go(seconds):              # _close_row_again 在回滚之后、重记之前调的就是 time.sleep
                if not released:                       # 这个替换是全局的 time.sleep: 写锁只放一次
                    released.append(1)
                    release(sink2)
            m.setattr(J.time, "sleep", release_then_go)
            run_busy()
        with server_app["app"].app_context():
            closed = Job.query.order_by(Job.id.desc()).first()
            assert (closed.status, closed.finished_at is not None, "结束: 成功" in closed.log) == ("done", True, True), closed.log
            # 用时在任务体一跑完时就定下来了(「结束」那一行日志里的数): 重记时不把第一次提交等锁的那 0.2 秒算进去 —
            # 否则任务表里的用时比日志里的大, 卡片上「成功(N 秒)」也跟着偏大(第十二轮评审; 端到端里 0 秒的任务显示成 11 秒)
            logged = float(re.search(r"结束: 成功 \((\d+\.\d)s\)", closed.log).group(1))
            assert (closed.duration_s, round((closed.finished_at - closed.started_at).total_seconds(), 1)) == (logged, logged), (
                closed.duration_s, closed.finished_at - closed.started_at, closed.log)
            assert J.ticket(retried[0]) == "done" and J.unrecorded_ids() == set() and not J._pending_close   # 重记成功的不再算「没收尾」
        out_log = capsys.readouterr().out
        assert "任务收尾第二次才记进去" in out_log, "前提: 第一次真的失败了, 是重记的那一次成功的"
        assert "第二次还是没记进去" not in out_log, out_log
    finally:
        release(sink2)

    # 请求线程查状态的两步之间, 工作线程恰好把这个任务从排队改成在跑(先登记「起跑了」, 再改登记簿): 不能回成「没跑」
    out4 = []
    J.enqueue("news_inc", fn, target="宏观新闻·增量", seq_out=out4)
    seq4 = int(out4[0].partition("-")[2])

    class FlipOnScan(collections.deque):
        """请求线程一开始扫登记簿, 工作线程就动手"""
        def __iter__(self):
            J._seq_jobs[seq4] = None
            for e in collections.deque.__iter__(self):
                if e.get("seq") == seq4:
                    e["state"] = "running"
            return collections.deque.__iter__(self)
    with monkeypatch.context() as m:
        m.setattr(J, "_queue_log", FlipOnScan(J._queue_log))
        assert J.ticket(out4[0]) == "running", "任务已经起跑了, 不能说它「没跑」"

    # 请求线程刚要查登记, 工作线程恰好把这个序号挤出去了: 查状态这一下回空就行, 不能抛异常
    class EvictOnScan(dict):
        """「查的这一刻被挤出去」: 先查在不在、再取值的写法走 __contains__(查的时候还在, 查完就被挤出去了 →
        接着取值会 KeyError); 一步取值的写法走 get(取的时候已经没了 → 回默认值)"""
        def __contains__(self, key):
            dict.pop(self, key, None)
            return True
        def get(self, key, default=None):
            dict.pop(self, key, None)
            return default
    with monkeypatch.context() as m:
        m.setattr(J, "_seq_jobs", EvictOnScan(J._seq_jobs))
        assert J.ticket(out4[0]) is None, "查的这一刻被挤出去: 回空, 不抛异常"
    # 「跑完了只是没收尾」的登记也设上限: 每次收尾失败多一笔, 不设上限的话服务跑上几周会一直涨
    for i in range(105):
        J._note_unrecorded(i, i)
    assert len(J._unrecorded) == 100 and 0 not in J._unrecorded and 104 in J._unrecorded
    J._unrecorded.clear()
    J._seq_jobs.clear()
    # 不带凭据的普通任务(定时 / 手动的更新、补全都是这样): 收尾照常。第九轮的修复曾把「建行后记编号」写进了
    # 「带凭据才记」的分支里 — 不带凭据的任务从此永远不收尾, 任务表里的行永远停在「运行中」; 变异验证只跑了几个文件、
    # 没覆盖到, 是全套里一个旧的用例(tests/test_d110_u.py)抓到的。离出事的地方最近也钉一条
    while not J._q.empty():                                        # 上面 FlipOnScan 那一个只入队没执行: 先清掉
        J._q.get_nowait()
    J.enqueue("repair", lambda append: 0, target="不带凭据")
    run()
    with server_app["app"].app_context():
        plain = Job.query.filter_by(target="不带凭据").one()
        assert (plain.status, plain.finished_at is not None, "结束: 成功" in plain.log) == ("done", True, True), plain.status
    J._queue_log.clear()                                          # 服务重启: 内存里的队列和登记都没了
    J._seq_jobs.clear()
    J._unrecorded.clear()
    J._pending_close.clear()
    assert J.ticket(seq_out[0]) is None and J.ticket(out2[0]) is None and J.ticket(late[0]) is None


def test_a_row_whose_result_could_not_be_written_is_closed_as_soon_as_the_database_lets_us(server_app, monkeypatch, capsys):
    """收尾两次都没能记进任务表的那一行: 库能写了之后要自动补记上 — 下一个任务起跑之前, 或者调度器每 5 分钟同步的时候。
    不补的话它在任务中心里一直显示「运行中」、更新 / 补全按钮被禁用, 直到服务重启(评审提过四次; 用户 12-02 决定优化)。
    补记之前任务中心也不把它当成在跑(任务体早就结束了)。真的写锁: 第二个连接占着 app.db"""
    import sqlite3 as _sq
    from sqlalchemy import text as _text
    from sqlalchemy.orm import Session
    from server import db as _db, jobs as J
    from server.models import Job
    c, ctx = server_app["client"], server_app["app"].app_context
    app_db = str(server_app["tmp"] / "data" / "app.db")

    def held_fn(sink):
        def fn(append):                               # 任务体: 另一个写入方从这里开始占着 app.db 的写锁
            h = _sq.connect(app_db, isolation_level=None)
            h.execute("BEGIN IMMEDIATE")
            sink.append(h)
            return 0
        return fn

    def run_busy():
        with ctx():
            _db.session.execute(_text("PRAGMA busy_timeout=200"))   # 收尾的提交等 0.2 秒就放弃
            J._execute(J._q.get_nowait())

    def release(holder):
        if holder:
            holder[0].close()

    def latest():
        with ctx():
            r = Job.query.order_by(Job.id.desc()).first()
            return r.id, r.status, r.rc, r.duration_s, r.finished_at, r.started_at, r.log

    def stuck_job(target):
        """入队并执行一个「收尾两次都失败」的任务 → (凭据, 任务表编号)"""
        out, sink = [], []
        J.enqueue("news_inc", held_fn(sink), target=target, seq_out=out)
        capsys.readouterr()
        try:
            run_busy()
        finally:
            release(sink)
        assert latest()[1] == "running" and J.ticket(out[0]) == "unrecorded", latest()
        return out[0], latest()[0]

    J._pending_close.clear()
    out, sink = [], []
    J.enqueue("news_inc", held_fn(sink), target="宏观新闻·增量", seq_out=out)
    capsys.readouterr()
    try:
        run_busy()                                    # 一直占着: 收尾两次都失败
        jid = latest()[0]
        assert latest()[1] == "running" and J.ticket(out[0]) == "unrecorded"
        assert c.get("/admin/api/jobpoll").get_json()["running"] is None, (
            "任务体早就结束了: 任务中心不该还把它当成在跑(更新 / 补全按钮因此被禁用)")
        with ctx():
            assert J._close_pending() == 0            # 库还被占着: 补不了, 不抛, 下次再试
        assert latest()[1] == "running" and "补记任务结果还是不行" in capsys.readouterr().out
        assert J.ticket(out[0]) == "unrecorded"       # 还是如实说「跑完了只是没收尾」
    finally:
        release(sink)                                 # 断言没过也要放开: 不然占着写锁的连接会拖累后面的用例
    with ctx():
        assert J._close_pending() == 1
    assert latest()[:3] == (jid, "done", 0)
    logged = float(re.search(r"结束: 成功 \((\d+\.\d)s\)", latest()[6]).group(1))
    assert (latest()[3], round((latest()[4] - latest()[5]).total_seconds(), 1)) == (logged, logged)   # 用时还是任务体跑完那一刻的
    assert latest()[6].rstrip().endswith("⚠ 收尾当时没能记进任务表(库被占着), 这一行是事后补记的")
    with ctx():
        assert J.ticket(out[0]) == "done" and J.unrecorded_ids() == set() and not J._pending_close   # 结果记进去了: 查状态照任务表说
    assert "任务收尾事后补记进去" in capsys.readouterr().out
    jp = c.get("/admin/api/jobpoll").get_json()
    assert jp["running"] is None and [(r["id"], r["status"]) for r in jp["recent"]] == [(jid, "done")]
    st = c.get("/admin/api/macro/news/stats").get_json()
    assert st["last_run"]["id"] == jid and st["last_run"]["status"] == "done" and st["last_run"]["unrecorded"] is False
    with ctx():
        assert J._close_pending() == 0                # 没有要补的了

    # 任务体没跑成的那一种(任务行建起来了、记第一行日志时库就被占着 → 没跑; 收尾也没记进去): 补记成失败
    real_commit, out2, budget = Session.commit, [], {"left": 1}

    def commit2(self):                                # 只允许第一次提交(建任务行)成功
        if budget["left"] <= 0:
            raise RuntimeError("database is locked")
        budget["left"] -= 1
        real_commit(self)
    J.enqueue("news_inc", lambda append: 0, target="没跑成的", seq_out=out2)
    capsys.readouterr()
    with monkeypatch.context() as m:
        m.setattr(Session, "commit", commit2)
        with ctx():
            J._execute(J._q.get_nowait())
    assert J.ticket(out2[0]) is None and latest()[1] == "running" and len(J._pending_close) == 1
    with ctx():
        assert J._close_pending() == 1
    assert latest()[1:3] == ("fail", 1) and latest()[6].rstrip().endswith("这一行是事后补记的")
    assert J.ticket(out2[0]) is None                  # 任务体没跑过: 补记之后查状态还是「没跑成」

    # 下一个任务起跑之前自动补记(不用等调度器的 5 分钟)
    cred, jid3 = stuck_job("又要没收尾的")
    J.enqueue("news_inc", lambda append: 0, target="后一个任务")
    run_busy()
    with ctx():
        assert J.ticket(cred) == "done" and not J._pending_close
        assert Job.query.get(jid3).status == "done" and Job.query.filter_by(target="后一个任务").one().status == "done"
    assert "任务收尾事后补记进去" in capsys.readouterr().out

    # 调度器每 5 分钟的同步也会补记
    class _Sched:
        def get_job(self, jid):
            return None

        def remove_job(self, jid):
            pass

        def add_job(self, fn, trigger, id=None, **kw):
            pass
    monkeypatch.setattr(J, "_scheduler", _Sched())
    J._caught_up.clear()
    cred4, jid4 = stuck_job("等调度器的")
    J._safe_sync(server_app["app"])
    with ctx():
        assert J.ticket(cred4) == "done" and Job.query.get(jid4).status == "done"
    assert not J._pending_close
    J._pending_close.clear()


def test_every_page_agrees_that_a_row_waiting_for_its_result_is_not_running(server_app):
    """结果没能记进任务表、等着补记的那一行(任务表里还停在「运行中」): 任务运行中心、宏观页的「抓取中」、历史列表、
    补全进度、任务栏的轮询、数据管理页的新闻卡 — 每一处都照「已经结束」说。评审发现: 之前只有任务栏的轮询一处不把它
    当成在跑, 别的几处照着任务表写成「运行中」, 两个页面对同一件事说的不一样"""
    from server import db as _db, jobs as J
    from server.models import Job
    c, ctx = server_app["client"], server_app["app"].app_context
    with ctx():
        rows = [Job(kind="news_inc", target="宏观新闻·增量", status="running", started_at=J._now(), log="做完了"),
                Job(kind="backfill", target="补全·指数日线", status="running", started_at=J._now(), log="[3/10] 回补中"),
                Job(kind="update", target=None, status="running", started_at=J._now(), log="[5/20] 更新中")]   # 在跑的更新任务比它新: 补全进度不看别的种类
        _db.session.add_all(rows)
        _db.session.commit()
        done, failed, live = [r.id for r in rows]
    J._pending_close.clear()
    J._pending_close[done] = ("done", 0, (1.0, J._now()), "日志")
    J._pending_close[failed] = ("fail", 1, (2.0, J._now()), "日志")
    assert (J.finished_as(done), J.finished_as(failed), J.finished_as(live)) == ("done", "fail", None)
    assert [r["id"] for r in c.get("/admin/api/jobs/center").get_json()["running"]] == [live]      # 任务运行中心
    assert c.get("/admin/api/macro/news/running").get_json() == {"running": {"update": [""]}}      # 宏观页的「抓取中 / AI 分析中」
    assert c.get("/admin/api/backfill/logs").get_json()["running"] is None                         # 数据管理页的补全进度
    assert c.get("/admin/api/jobpoll").get_json()["running"]["id"] == live                         # 任务栏的轮询
    hist = {j["id"]: j["status"] for j in c.get("/admin/api/jobs").get_json()["jobs"]}
    assert hist == {done: "done", failed: "fail", live: "running"}                                # 历史列表照真实结果说
    st = c.get("/admin/api/macro/news/stats").get_json()["last_run"]
    assert (st["id"], st["status"], st["unrecorded"]) == (done, "running", True)   # 新闻卡凭这一项写成「已结束(结果没记进任务表)」
    J._pending_close.clear()                                       # 这几笔登记不在了(服务重启之后): 各处照任务表说
    assert {j["id"]: j["status"] for j in c.get("/admin/api/jobs").get_json()["jobs"]} == {
        done: "running", failed: "running", live: "running"}


def test_ticket_never_says_dropped_while_a_finished_result_is_being_written_in(server_app, monkeypatch):
    """补记成功之后, 登记从「跑完了只是没收尾」换成「照任务表说」要动两处: 先改登记表、再去掉前一笔。
    反过来的话, 夹在中间来查的那一下两头都查不到, 会说「没跑成」— 页面叫用户再点一次(评审用注入的交错复现)"""
    from server import db as _db, jobs as J
    from server.models import Job
    ctx = server_app["app"].app_context
    with ctx():
        row = Job(kind="news_inc", target="没收尾的", status="running", started_at=J._now())
        _db.session.add(row)
        _db.session.commit()
        jid = row.id
    J._pending_close.clear()
    J._pending_close[jid] = ("done", 0, (1.0, J._now()), "日志")
    J._unrecorded.clear()
    J._seq_jobs.clear()
    J._note_unrecorded(77, jid)
    J._seq_jobs[77] = -1                                     # 起跑 → 收尾两次都失败之后登记表里的样子
    seen = []

    class PeekOnPop(collections.OrderedDict):
        """「跑完了只是没收尾」那一笔刚被去掉的那一刻, 请求线程来查一次状态"""
        def pop(self, key, default=None):
            out = collections.OrderedDict.pop(self, key, default)
            seen.append(J.ticket(f"{J._BOOT}-{key}"))
            return out
    monkeypatch.setattr(J, "_unrecorded", PeekOnPop(J._unrecorded))
    with ctx():
        assert J._close_pending() == 1
    assert seen == ["done"], "夹在中间查: 任务其实跑完了, 不能说成没跑成(None)"
    with ctx():
        assert J.ticket(f"{J._BOOT}-77") == "done" and not J._unrecorded and not J._pending_close
    J._seq_jobs.clear()


def test_closing_pending_results_goes_on_when_another_thread_took_one_row_first(server_app, monkeypatch, capsys):
    """调度器和工作线程都会补记(不在同一把锁里): 这一线程刚抄下要补记的编号, 另一个线程已经把其中一行补记完、从表里拿走了。
    这一线程再来取那一笔不能炸 — 炸了会被当成「库还被占着」: 这一趟剩下的行全都不补, 还多打一行误导人的日志(评审发现)"""
    from server import db as _db, jobs as J
    from server.models import Job
    ctx = server_app["app"].app_context
    with ctx():
        rows = [Job(kind="news_inc", target=f"没收尾{i}", status="running", started_at=J._now()) for i in range(2)]
        _db.session.add_all(rows)
        _db.session.commit()
        first, second = [r.id for r in rows]
    J._pending_close.clear()
    for jid in (first, second):
        J._pending_close[jid] = ("done", 0, (1.0, J._now()), "日志")

    gone = object()

    class TakenMeantime(collections.OrderedDict):
        """来取 first 那一笔的时候, 它已经被另一个线程补记完、拿走了 — 取值的新写法(get)回默认值;
        老写法([])和真的字典一样抛 KeyError(那一笔确实不在了)"""
        def get(self, key, default=None):
            if key == first:
                collections.OrderedDict.pop(self, key, None)
                return default
            return collections.OrderedDict.get(self, key, default)

        def __getitem__(self, key):
            got = self.get(key, gone)
            if got is gone:
                raise KeyError(key)
            return got
    with monkeypatch.context() as m:
        m.setattr(J, "_pending_close", TakenMeantime(J._pending_close))
        capsys.readouterr()
        with ctx():
            assert J._close_pending() == 1                          # first 是「另一个线程」补的; second 这一线程照常补上
        assert "补记任务结果还是不行" not in capsys.readouterr().out
        assert dict(J._pending_close) == {}
    with ctx():
        assert Job.query.get(second).status == "done" and Job.query.get(first).status == "running"   # first 在这个用例里只是演的
    J._pending_close.clear()


def test_a_failure_while_closing_earlier_results_does_not_strand_the_next_job(server_app, monkeypatch, capsys):
    """起跑之前先补记前面任务的结果: 这一步万一炸了(它里面碰库的都兜着, 本不该走到这儿), 这一个任务也得照常跑完、
    登记簿里的那一条也得照常了结 — 残留的「排队中」会让同一种任务从此入不了队, 到重启为止(_execute 的结构约束; 评审提醒)"""
    from server import jobs as J
    from server.models import Job
    ctx = server_app["app"].app_context

    def boom():
        raise RuntimeError("补记的时候出了岔子")
    monkeypatch.setattr(J, "_close_pending", boom)
    J._pending_close.clear()
    J._pending_close[999999] = ("done", 0, (1.0, J._now()), "日志")       # 有要补记的, _execute 才会去调它
    J.enqueue("news_inc", lambda append: 0, target="照常跑")
    capsys.readouterr()
    with ctx():
        J._execute(J._q.get_nowait())                                    # 不抛
        assert Job.query.filter_by(target="照常跑").one().status == "done"
    assert "补记" in capsys.readouterr().out
    ok, msg = J.enqueue("news_inc", lambda append: 0, target="照常跑")    # 登记簿那一条已经了结: 同样的任务还能再入队
    assert ok, msg
    while not J._q.empty():
        J._q.get_nowait()
    J._pending_close.clear()
    J._queue_log.clear()


def test_a_task_that_the_worker_picks_up_before_enqueue_has_logged_it_is_still_closed_in_the_register(server_app, monkeypatch):
    """入队 = 放进队列 + 登记簿上记一笔。工作线程手快的话(刚放进去它就醒了), 任务都起跑了登记簿里还没有那一条:
    「排队 → 在跑」「在跑 → 完成」两条流转都找不到它, 这一笔永远停在「排队」— 同一种任务从此入不了队、页面查状态也一直说在排队,
    到重启为止(评审 skill 指出)。登记要放在放进队列之前(用注入的交错复现)"""
    from server import jobs as J
    J._queue_log.clear()
    real = J._q.put

    def put_then_run_now(item):                     # 刚放进队列, 工作线程就把这条任务跑完了(入队的那一行还没走到登记)
        real(item)
        with server_app["app"].app_context():
            J._execute(J._q.get_nowait())
    monkeypatch.setattr(J._q, "put", put_then_run_now)
    ok, msg = J.enqueue("news_inc", lambda append: 0, target="手快的工作线程")
    assert ok, msg
    assert [(e["kind"], e["state"]) for e in J._log_entries()] == [("news_inc", "done")]
    ok, msg = J.enqueue("news_inc", lambda append: 0, target="手快的工作线程")       # 同一种任务还能再入队
    assert ok, msg and [(e["kind"], e["state"]) for e in J._log_entries()] == [("news_inc", "done")] * 2
    J._queue_log.clear()


def test_a_close_that_lands_between_the_two_registrations_leaves_nothing_behind(server_app, monkeypatch, capsys):
    """工作线程登记「等着补记的那一行」和「跑完了只是没收尾」不是一步: 调度线程(每 5 分钟同步一次)正好夹在中间来补记 —
    它把那一行补完、从表里拿走之后, 工作线程才把后两笔记上: 从此查状态一直说「没收尾」, 可那一行早就补记好了。
    「等着补记」的那一笔要最后记: 它在表里的时候, 另外两笔一定已经在了(评审发现; 用注入的交错复现)。
    真的写锁: 任务体里另一个写入方占着 app.db, 收尾两次都失败; 交错的那一刻才放开"""
    import sqlite3 as _sq
    from sqlalchemy import text as _text
    from server import db as _db, jobs as J
    from server.models import Job
    ctx = server_app["app"].app_context
    app_db = str(server_app["tmp"] / "data" / "app.db")
    sink = []

    def held_fn(append):
        h = _sq.connect(app_db, isolation_level=None)
        h.execute("BEGIN IMMEDIATE")
        sink.append(h)
        return 0

    class ClosedMeantime(collections.OrderedDict):
        """工作线程刚把这一行登记进「等着补记」, 调度线程就来补记了(库也正好能写了)"""
        fired = []

        def __setitem__(self, key, value):
            collections.OrderedDict.__setitem__(self, key, value)
            if not self.fired:
                self.fired.append(key)
                sink[0].close()
                assert J._close_pending() == 1, "夹在中间的那一次补记: 库能写了, 该把这一行补上"
    J._pending_close.clear()
    J._unrecorded.clear()
    J._seq_jobs.clear()
    monkeypatch.setattr(J, "_pending_close", ClosedMeantime())
    out = []
    J.enqueue("news_inc", held_fn, target="夹在中间被补记", seq_out=out)
    capsys.readouterr()
    try:
        with ctx():
            _db.session.execute(_text("PRAGMA busy_timeout=200"))   # 收尾的提交等 0.2 秒就放弃
            J._execute(J._q.get_nowait())
    finally:
        if sink and sink[0] is not None:
            try:
                sink[0].close()
            except Exception:                                        # noqa: BLE001
                pass
    with ctx():
        row = Job.query.order_by(Job.id.desc()).first()
        assert ClosedMeantime.fired == [row.id], "「夹在中间来补记」那一下没演到"
        assert (row.status, row.rc) == ("done", 0)
        assert row.log.rstrip().endswith("⚠ 收尾当时没能记进任务表(库被占着), 这一行是事后补记的")
        assert J.ticket(out[0]) == "done", "那一行已经补记好了: 查状态照任务表说, 不再是「跑完了只是没收尾」"
        assert J.unrecorded_ids() == set() and not J._unrecorded and not J._pending_close
        assert J._seq_jobs[int(out[0].rsplit("-", 1)[1])] == row.id       # 登记表也照任务表说(编号), 不再是「没跑成」
    J._seq_jobs.clear()


def test_a_failed_attempt_to_log_the_exception_does_not_cost_the_first_try_at_closing_the_row(server_app, monkeypatch, capsys):
    """任务体抛了异常, 紧接着记「! 异常」那一行的提交又失败了(库还被占着): 会话又停在「要回滚」的状态 —
    不先回滚的话, 下面的收尾第一次提交连库都不碰就直接抛, 只能靠第二次(隔一秒再记), 日志里多两行吓人的话(评审发现)。
    真的写锁: 任务体里另一个写入方占着 app.db; 记「! 异常」那一行的提交超时失败之后才放开"""
    import sqlite3 as _sq
    from sqlalchemy import text as _text
    from server import db as _db, jobs as J
    from server.models import Job
    ctx = server_app["app"].app_context
    app_db = str(server_app["tmp"] / "data" / "app.db")
    sink, commits, real = [], [], _db.session.commit

    def body(append):                              # 任务体: 另一个写入方从这里开始占着 app.db 的写锁, 然后任务体出错了
        h = _sq.connect(app_db, isolation_level=None)
        h.execute("BEGIN IMMEDIATE")
        sink.append(h)
        raise ValueError("任务体出错了")

    def commit_then_maybe_release():               # 只是数到第几次提交(建行 / 开始 / 「! 异常」): 那一次真的失败了才放开写锁
        try:
            real()
        finally:
            commits.append(1)
            if len(commits) == 3 and sink:
                sink[0].close()
    monkeypatch.setattr(_db.session, "commit", commit_then_maybe_release)
    J.enqueue("news_inc", body, target="出错的")
    capsys.readouterr()
    try:
        with ctx():
            _db.session.execute(_text("PRAGMA busy_timeout=200"))   # 提交等 0.2 秒就放弃
            J._execute(J._q.get_nowait())              # 不抛
    finally:
        if sink:
            try:
                sink[0].close()
            except Exception:                                        # noqa: BLE001
                pass
    assert len(commits) >= 4, commits                # 建行 / 开始 / 「! 异常」(失败) / 收尾
    out = capsys.readouterr().out
    assert "任务收尾落库失败" not in out and "第二次才记进去" not in out, out
    with ctx():
        row = Job.query.filter_by(target="出错的").one()
        assert (row.status, row.rc) == ("fail", 1)
        assert "! 异常: ValueError: 任务体出错了" in row.log and "结束: 失败" in row.log, row.log
    J._pending_close.clear()
    J._queue_log.clear()


def _queue_log_violations(tree):
    """一份语法树里「读了登记簿 _queue_log、却没走 _log_entries()」的行号。
    算正当的只有三种: _log_entries() 自己的 list(_queue_log)、_queue_log.append(...)、_queue_log.clear()"""
    import ast
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def enclosing(node):
        while node in parent:
            node = parent[node]
            if isinstance(node, ast.FunctionDef):
                return node.name
        return None
    bad = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Name) and node.id == "_queue_log" and isinstance(node.ctx, ast.Load)):
            continue
        p = parent[node]
        copied = (isinstance(p, ast.Call) and isinstance(p.func, ast.Name) and p.func.id == "list"
                  and p.args == [node] and enclosing(p) == "_log_entries")
        written = (isinstance(p, ast.Attribute) and p.value is node and p.attr in ("append", "clear")
                   and isinstance(parent.get(p), ast.Call))
        if not (copied or written):
            bad.append(node.lineno)
    return bad


def test_the_queue_log_is_only_read_through_a_copy():
    """守门: server/jobs.py 里凡是「读」登记簿 _queue_log 的地方只能走 _log_entries()(它先一步拷完)。
    直接 for / 推导式遍历它的写法, 在别的线程追加时会抛异常(见上一条用例; 在工作线程里抛的话任务会被丢掉)—
    上一轮是顺着把五处各改了一遍, 没有拦着下一个人再写一处(第五轮评审意见)。按语法树查, 注释里的字不算"""
    import ast
    bad = _queue_log_violations(ast.parse((REPO / "server" / "jobs.py").read_text(encoding="utf-8")))
    assert bad == [], f"读登记簿只能走 _log_entries(), 这几行没走: {bad}"
    # 检查本身: 违规的写法要认得出, 正当的写法不能误报
    for code in ("for e in _queue_log:\n    pass", "x = [e for e in _queue_log if e]", "any(e for e in _queue_log)",
                 "x = list(_queue_log)", "def f():\n    return _queue_log", "x = _queue_log[0]", "x = len(_queue_log)"):
        assert _queue_log_violations(ast.parse(code)) == [2 if code.startswith("def") else 1], code
    for code in ("def _log_entries():\n    return list(_queue_log)", "_queue_log.append({})\n_queue_log.clear()",
                 "_queue_log = collections.deque(maxlen=40)"):
        assert _queue_log_violations(ast.parse(code)) == [], code


def test_queue_log_is_read_from_a_copy_while_other_threads_append(server_app, monkeypatch):
    """请求线程和工作线程读登记簿(任务中心的轮询、页面查任务状态走 queue_snapshot; 入队去重、调度器的排队判断、
    工作线程起跑 / 收尾时改登记条目也都要扫一遍)时, 别的线程正在往里追加: 不能抛「deque mutated during iteration」—
    在工作线程里抛的话这个任务会被丢掉、它的登记条目永远停在「排队中」。逐个取的写法会抛(探针实测: 一个线程不停追加,
    旧写法在第 1300 ~ 2600 轮之间抛, 110 次试验无一例外); 先 list() 一步拷完再筛就不会。
    这里是行为上的佐证(等追加线程开始追加之后跑够 3000 轮, 每轮把几种读法各读一遍); 确定性的守门是下一条静态检查"""
    import collections
    import threading
    from server import jobs as J
    log = collections.deque(maxlen=40)
    monkeypatch.setattr(J, "_queue_log", log)
    stop, started = threading.Event(), threading.Event()

    def appender():
        i = 0
        while not stop.is_set():
            i += 1
            log.append({"seq": i, "kind": "noop", "target": "t", "state": "queued"})
            if i == 1:
                started.set()
    t = threading.Thread(target=appender, daemon=True)
    t.start()
    try:
        assert started.wait(10), "追加线程没起来"                       # 放在 try 里: 等不到也要把线程停掉、把队列排空
        for calls in range(1, 3001):                                # 按轮数跑够, 不卡时间: 机器再忙也只是慢, 不会误报
            assert len(J.queue_snapshot()) == 40, "登记簿一直是满的: 筛出来应当是 40 条"
            J.enqueue("noop", lambda append: 0, target=f"x{calls}")     # 队列满了之后它在去重那一步就返回, 照样要扫一遍登记簿
            J._set_log_state("none", "t", "queued", "running")          # 工作线程起跑 / 收尾时改登记簿里的那一条
            assert J._waiting_in_queue(["none"]) is False               # 调度器判断某类任务是不是已经排着
    finally:
        stop.set()
        t.join()
        while not J._q.empty():
            J._q.get_nowait()


def test_stats_reads_the_job_state_before_the_numbers(server_app, db, monkeypatch):
    """状态接口先读「这一个任务现在的状态」、再读卡片的数字。反过来的话, 请求正好跨在任务收尾的那几十毫秒上 —
    数字是任务最后一次提交之前的、任务状态已经是「成功」— 页面会拿着旧数字显示「✓ 数字已刷新」
    (第四轮评审发现)"""
    from server import jobs as J
    from server import db as _db
    from server.models import Job
    FN.ensure_db(db)                                               # 库要在, 接口才会去读各来源的数字
    with server_app["app"].app_context():
        job = Job(kind="news_inc", target="宏观新闻·增量", trigger="manual", status="done", rc=0,
                  started_at=dt.datetime(2026, 12, 1, 10, 30))
        _db.session.add(job)
        _db.session.commit()
        J._seq_jobs[7] = job.id
    order = []
    real_ticket, real_sync = J.ticket, FN.sync_map
    monkeypatch.setattr(J, "ticket", lambda seq: (order.append("任务状态"), real_ticket(seq))[1])
    monkeypatch.setattr(FN, "sync_map", lambda path=None, con=None: (order.append("卡片数字"), real_sync(con=con))[1])
    r = server_app["client"].get(f"/admin/api/macro/news/stats?seq={J._BOOT}-7").get_json()
    assert order == ["任务状态", "卡片数字"] and r["ticket"] == "done", order


def test_news_stats_read_last_pull_even_when_the_row_counts_fail(server_app, db, monkeypatch):
    """last_pull 读的是另一张表(news_meta): 行数那一组查询出错, 不能把它一起吞掉 — 各读各的, 读到多少给多少
    (原来几条在同一个 try 里: 前面哪一条出错, 后面的就不执行了)"""
    FN.ensure_db(db)
    con = sqlite3.connect(str(db))
    con.execute("INSERT INTO news_meta(key, value) VALUES('last_pull', '2026-12-01 10:30:00')")
    con.commit()
    con.close()

    def broken(*a, **k):
        raise sqlite3.OperationalError("database disk image is malformed")
    monkeypatch.setattr(FN, "sync_map", broken)
    r = server_app["client"].get("/admin/api/macro/news/stats").get_json()
    assert (r["last_pull"], r["sources"], r["total"]) == ("2026-12-01 10:30:00", [], 0), r


def test_news_stats_show_last_fetch_time_and_names(server_app, db, monkeypatch):
    """卡片要靠「最近拉取 / 最近入库」分辨「显示没刷新」和「数据没更新」; 来源是带中文名的列表, 顺序就是卡片上的顺序
    (给成对象的话 jsonify 会按代码排序, 官方宏观就排不到最前面 — 真实浏览器里看到的)"""
    _seed(db, FN.SRC_EM, ["2026-11-29 14:30:00", "2026-11-29 15:00:00"])
    _seed(db, FN.SRC_MN, ["2026-11-29 00:00:00"], title="官方")
    con = sqlite3.connect(str(db))
    con.executemany("UPDATE news_raw SET fetched_at=? WHERE pub_time=?", [
        ("2026-11-29 23:39:23", "2026-11-29 14:30:00"), ("2026-11-30 02:26:45", "2026-11-29 15:00:00"),
        ("2026-11-30 02:26:29", "2026-11-29 00:00:00")])          # 各行入库的时间各不相同
    con.commit()
    con.close()
    _fake_refresh(monkeypatch, {s: _res(added=0, fetched=0, pages=1) for s in FN.FLASH}, {0: 0, 1: 0, 2: 0})
    monkeypatch.setattr(FN, "_now", lambda: "2026-12-01 10:30:00")
    FN.refresh(db, backfill=False)                                 # 之后又拉过一次, 一行都没新增
    r = server_app["client"].get("/admin/api/macro/news/stats").get_json()
    assert r["total"] == 3 and r["last_run"] is None
    assert r["last_pull"] == "2026-12-01 10:30:00"                 # 最近一次拉取: 与有没有新行无关
    assert r["last_fetch"] == "2026-11-30 02:26:45"                # 最近一次有新行入库
    assert r["sources"] == [
        {"code": "major_news", "rows": 1, "days": 1, "first": "2026-11-29", "last": "2026-11-29", "name": "官方宏观"},
        {"code": "em_flash", "rows": 2, "days": 1, "first": "2026-11-29", "last": "2026-11-29", "name": "东财快讯"}]
    raw = server_app["client"].get("/admin/api/macro/news/stats").get_data(as_text=True)
    assert raw.index("官方宏观") < raw.index("东财快讯")     # 序列化之后的顺序也要对(jsonify 默认给对象的键排序)


def test_news_stats_before_any_pull_record(server_app, db):
    """库里还没有 news_meta 表 / 没记过(升级之后第一次拉取之前): last_pull 是空, 别的照常"""
    _seed(db, FN.SRC_EM, ["2026-11-29 15:00:00"])
    con = sqlite3.connect(str(db))
    con.execute("DROP TABLE news_meta")                            # 老库: 没有这张表
    con.commit()
    con.close()
    r = server_app["client"].get("/admin/api/macro/news/stats").get_json()
    assert r["last_pull"] is None and r["total"] == 1 and [s["code"] for s in r["sources"]] == ["em_flash"]


# ════════════ ⑦ 数据管理页的新闻卡 ════════════

def test_news_card_waits_for_the_job_and_shows_its_result():
    """页面脚本 × 沙箱: 点「增量拉取」后等任务真的结束再刷新卡片(不再是点击后固定 20 秒刷新一次),
    并把最近一次拉取的结果(新增多少、到哪天、哪里失败)显示出来"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用")
    r = subprocess.run([node, str(REPO / "tests" / "data_news_card.js")], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=180, cwd=str(REPO))
    out = (r.stdout or "") + (r.stderr or "")
    assert r.returncode == 0, "新闻卡的行为测试失败:\n" + out[-3000:]
    n = len(re.findall(r"(?m)^\s+test\(", (REPO / "tests" / "data_news_card.js").read_text(encoding="utf-8")))
    # 条数写死(不是只卡下限): 删掉用例时这里先发现
    assert n == 31 and f"ALL TESTS PASS passed {n} failed 0" in out, out[-600:]
