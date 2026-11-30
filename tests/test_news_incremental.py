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
    assert (r["added"], r["fetched"], r["pages"], r["joined"], r["error"]) == (2, 2, 1, True, None)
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
    """接口不认游标(回的还是同一页): 不能拿同一个游标一直请求下去"""
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    get = _fake_get(monkeypatch, _EM_URL={"": _em([("2026-11-28 22:01:00", "a", "")], "")})
    r = FN.pull_flash(FN.SRC_EM, db)
    assert r["pages"] == 1 and r["joined"] is False and len(get.calls) == 1 and r["added"] == 1


def test_page_sizes_when_paging(db, monkeypatch, chase):
    """往前翻的时候页长按实测的上限要(东财固定 200, 新浪 / 同花顺 100): 新浪每小时 50 ~ 140 条, 页长 20 的时候
    翻 15 页才 300 条, 12-01 实跑接不上; 页数上限也按页长配(东财 2000 条 / 新浪 3000 条 / 同花顺 2000 条)"""
    assert {s: FN.FEEDS[s]["max_pages"] for s in FN.FLASH} == {FN.SRC_EM: 10, FN.SRC_SINA: 30, FN.SRC_THS: 20}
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
    out = capsys.readouterr().out
    assert "本次增量: major_news +5行 · em +3 · sina +17 · ths +0" in out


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
    assert r == {"sources": [], "total": 0, "last_fetch": None, "last_run": None}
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


def test_news_stats_show_last_fetch_time_and_names(server_app, db):
    """卡片要靠「最近抓取时间」分辨「显示没刷新」和「数据没更新」; 来源是带中文名的列表, 顺序就是卡片上的顺序
    (给成对象的话 jsonify 会按代码排序, 官方宏观就排不到最前面 — 真实浏览器里看到的)"""
    _seed(db, FN.SRC_EM, ["2026-11-29 14:30:00", "2026-11-29 15:00:00"])
    _seed(db, FN.SRC_MN, ["2026-11-29 00:00:00"], title="官方")
    con = sqlite3.connect(str(db))
    con.execute("UPDATE news_raw SET fetched_at='2026-11-29 23:39:23'")
    con.commit()
    con.close()
    r = server_app["client"].get("/admin/api/macro/news/stats").get_json()
    assert r["total"] == 3 and r["last_fetch"] == "2026-11-29 23:39:23" and r["last_run"] is None
    assert r["sources"] == [
        {"code": "major_news", "rows": 1, "days": 1, "first": "2026-11-29", "last": "2026-11-29", "name": "官方宏观"},
        {"code": "em_flash", "rows": 2, "days": 1, "first": "2026-11-29", "last": "2026-11-29", "name": "东财快讯"}]
    raw = server_app["client"].get("/admin/api/macro/news/stats").get_data(as_text=True)
    assert raw.index("官方宏观") < raw.index("东财快讯")     # 序列化之后的顺序也要对(jsonify 默认给对象的键排序)


# ════════════ ⑦ 数据管理页的新闻卡 ════════════

def test_news_card_waits_for_the_job_and_shows_its_result():
    """页面脚本 × 沙箱: 点「增量拉取」后等任务真的结束再刷新卡片(不再是点击后固定 20 秒刷新一次),
    并把最近一次拉取的结果(新增多少、到哪天、哪里失败)显示出来"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用")
    r = subprocess.run([node, str(REPO / "tests" / "data_news_card.js")], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120, cwd=str(REPO))
    out = (r.stdout or "") + (r.stderr or "")
    assert r.returncode == 0, "新闻卡的行为测试失败:\n" + out[-3000:]
    n = len(re.findall(r"(?m)^\s+test\(", (REPO / "tests" / "data_news_card.js").read_text(encoding="utf-8")))
    assert n >= 8 and f"ALL TESTS PASS passed {n} failed 0" in out, out[-600:]
