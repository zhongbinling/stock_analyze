# -*- coding: utf-8 -*-
"""宏观新闻「增量拉取」: core/fetch_news.py 的 pull_flash / refresh / summary_lines,
/admin/api/macro/news 的两个接口, 数据管理页的新闻卡(tests/data_news_card.js)。

起因(2026-11-30 用户反馈): 周六晚上点了「增量拉取」, 卡片上的日期还停在 11-27。
取证(data/service.log、jobs 表、macro.db 的 fetched_at): 那次任务其实拉到了 — 26.5 秒后三路快讯都写到了 11-28;
页面却在点击后第 20 秒刷新了一次卡片(那时三路快讯还没写库), 之后不再刷新; 任务日志里也没有任何数字。
另外两处: 三路快讯的接口只回「最新一页」, 两次拉取之间超过一页的条数会漏掉(11-27 东财快讯 9~12 点、17 点到
次日 7 点是空洞); 任一来源失败时任务照样报成功。

不碰任何生产库: 一律用临时库; 三个快讯接口全部走替身(FN._get_json)。"""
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


# ════════════ ① 默认: 每次只取最新一页(和以前一样) ════════════

def test_default_is_one_page_per_pull_with_the_old_page_sizes(db, monkeypatch):
    """默认不往前翻: 即使最新一页接不上库里原有的(两次拉取之间超过一页), 也只请求一次, 页长和以前一样
    (东财 200, 新浪 / 同花顺 20); 结果里不报「缺口」(没有去接, 就不该说接没接上)"""
    assert FN.CATCH_UP is False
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
    assert set(r) == {"added", "fetched", "raw", "pages", "oldest", "before", "latest", "error", "joined"}, set(r)   # 只带说明过的那几项
    assert (r["added"], r["fetched"], r["raw"], r["pages"], r["joined"], r["error"]) == (2, 2, 4, 1, True, None)
    assert r["before"] == "2026-11-29 15:00:00"      # 这次之前库里最新的一条
    assert r["oldest"] == "2026-11-29 14:20:00" and r["latest"] == "2026-11-29 15:10:00"
    assert len(get.calls) == 1 and get.calls[0][1]["sortEnd"] == "" and get.calls[0][1]["pageSize"] == "200"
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
    assert r["pages"] == 2 and r["joined"] is False and r["error"] is None and r["added"] == 1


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
    assert (r["pages"], r["joined"], r["error"], r["added"]) == (2, False, None, 2), r


def test_page_sizes_when_paging(db, monkeypatch, chase):
    """往前翻的时候页长按实测的上限要(东财固定 200, 新浪 / 同花顺 100): 新浪每小时 50 ~ 140 条, 页长 20 的时候
    翻 15 页才 300 条, 12-01 实跑接不上; 页数上限也按页长配(东财 2000 条 / 新浪 3000 条 / 同花顺 2000 条)"""
    assert {s: FN.FEEDS[s]["max_pages"] for s in FN.FLASH} == {FN.SRC_EM: 10, FN.SRC_SINA: 30, FN.SRC_THS: 20}
    assert all(set(FN.FEEDS[s]) == {"max_pages"} for s in FN.FLASH), "FEEDS 只放页数上限: 地址在各自的取页函数里, 别放一份没人读的"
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
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "[news] 东财快讯: +2 行 · 往前翻了 1 页, 补到 2026-11-27 12:00:00(接上了库里原有的 2026-11-27 12:00:00) · 至 2026-11-30 09:00:00",
        "[news] 新浪快讯: +2 行 · 至 2026-11-30 09:00:00",
        "[news] 同花顺快讯: +1 行 · ⚠ 往前翻了 1 页只补到 2026-11-30 09:00:00, 与库里原有的 2026-11-27 12:00:00 之间可能还有缺口 · 至 2026-11-30 09:00:00",
    ]
    with pytest.raises(ValueError, match="since 应为"):
        FN.catch_up("2026-11-27", db)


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
    assert r["pages"] == 4 and came["n"] == 6 and r["error"] is None, (r, came)     # 3 页取完 260 条, 第 4 页是空的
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
    # 翻页翻到后面才是空页: 说明接口没有更早的了(不是失败), 但要和「接上了」区分开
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
        res = FN.pull_flash(FN.SRC_EM, db)                         # 默认不往前翻: 照常入库
        assert (res["pages"], res["raw"], res["added"], res["error"], res["joined"]) == (1, 1, 1, None, True), res
        assert len(get.calls) == 1
        # 维护命令给了时刻, 要往前翻: 这一页照常入库, 但翻不下去 — 说是因为没有游标, 不是「接口没有更早的了」
        _fake_get(monkeypatch, _EM_URL={"": body})
        res = FN.pull_flash(FN.SRC_EM, db, since="2026-11-29 00:00:00")
        assert (res["pages"], res["raw"], res["error"], res["joined"]) == (
            1, 1, "接口没有回翻页用的游标(data.sortEnd)", False), res
        assert FN._flash_line(FN.SRC_EM, res) == (
            "东财快讯: +0 行 · ⚠ 往前翻页时出错(接口没有回翻页用的游标(data.sortEnd)), 只补到 2026-11-30 09:00:00, "
            "与库里原有的 2026-11-29 00:00:00 之间可能还有缺口 · 至 2026-11-30 09:00:00", False), res
        # 这一页已经接上了(最早的一条不晚于要接上的时刻): 本来就不用再翻, 没有游标也不算事
        _fake_get(monkeypatch, _EM_URL={"": body})
        res = FN.pull_flash(FN.SRC_EM, db, since="2026-11-30 10:00:00")
        assert (res["pages"], res["error"], res["joined"]) == (1, None, True), res
        assert FN._flash_line(FN.SRC_EM, res) == ("东财快讯: +0 行 · 至 2026-11-30 09:00:00", False), res
    # 接口回了空的游标(0 / null / "")= 到头了: 不再翻页, 也不算出错
    for i, extra in enumerate(({"sortEnd": 0}, {"sortEnd": None}, {"sortEnd": ""})):
        get = _fake_get(monkeypatch, _EM_URL={"": page(10 + i, extra)})
        res = FN.pull_flash(FN.SRC_EM, db, since="2026-11-29 00:00:00")
        assert (res["pages"], res["added"], res["error"]) == (1, 1, None), (extra, res)
        assert len(get.calls) == 1, f"{extra}: 空的游标是「到头了」, 不能拿它当游标再去翻一页"


def test_em_end_of_feed_cursor_stops_the_paging_on_any_page(db, monkeypatch):
    """东财回「到头了」的游标(0 / 空 / null / 字符串 "0"): 不管翻到第几页都到此为止。只在第一页认它的话, 第二页起的空游标会被当成
    「再从第一页取」, 第一页 / 第二页来回请求到页数上限(第五轮评审用探针抓到: 10 次请求, 本该 2 次)"""
    for end in (0, None, "", "0"):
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


def test_a_failed_stamp_does_not_fail_a_completed_pull(db, monkeypatch, capsys):
    """「最近拉取」的时刻写不进库(库被锁 / 磁盘满): 只是卡片上少一项, 不能让一次已经完成的拉取变成失败,
    更不能让它挡住更新链后面的 AI 分析(复核发现: 改之前这一步没有兜底)"""
    _fake_refresh(monkeypatch, {s: _res(added=1, fetched=1, pages=1, latest="2026-12-01 04:00:00") for s in FN.FLASH},
                  {0: 2, 1: 0, 2: 0})

    def locked(con):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(FN, "_stamp_pull", locked)
    res = FN.refresh(db, backfill=False)                 # 不抛: 拉取本身已经完成
    assert res["major_news"]["added"] == 2 and res["latest"][FN.SRC_EM] == "2026-12-01 04:00:00"
    assert "[news] 记「最近拉取」的时刻失败: database is locked" in capsys.readouterr().out
    assert FN.last_pull(db) is None
    monkeypatch.setattr(FN, "pull_flash", lambda src, path=None, since=None: dict(_res(added=1, fetched=1, pages=1)))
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


def _fake_refresh(monkeypatch, pulls, day_results):
    """refresh() 会调到的东西全换成替身; day_results: {距今天数: fetch_day 的返回值}, 其余日期回 0"""
    today = dt.date.today()
    monkeypatch.setattr(FN, "fetch_day", lambda d, path=None, with_content=False: (
        day_results.get((today - dt.date(int(d[:4]), int(d[4:6]), int(d[6:8]))).days, 0)))
    monkeypatch.setattr(FN, "days_done", lambda src, path=None: set())
    monkeypatch.setattr(FN, "pull_flash", lambda src, path=None: dict(pulls[src]))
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
            assert J.ticket(retried[0]) == "done" and J.unrecorded_ids() == recorded | {stuck.id}   # 重记成功的不再算「没收尾」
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
    assert J.ticket(seq_out[0]) is None and J.ticket(out2[0]) is None and J.ticket(late[0]) is None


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
