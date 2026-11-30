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
    """接口不认游标(回的还是同一页): 不能拿同一个游标一直请求下去"""
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    get = _fake_get(monkeypatch, _EM_URL={"": _em([("2026-11-28 22:01:00", "a", "")], "")})
    r = FN.pull_flash(FN.SRC_EM, db)
    assert r["pages"] == 1 and r["joined"] is False and len(get.calls) == 1 and r["added"] == 1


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
    原先经 akshare 的时候有「[news] em增量失败: …」, 改成直接请求接口后只剩一个没人看的 -1(评审发现)"""
    down = {"": RuntimeError("连接超时")}
    _fake_get(monkeypatch, _EM_URL=down, _SINA_URL={1: RuntimeError("连接超时")}, _THS_URL={1: RuntimeError("连接超时")})
    monkeypatch.setattr(FN.T, "has_token", lambda: True)
    monkeypatch.setattr(FN, "fetch_day", lambda d, path=None, with_content=False: 0)
    monkeypatch.setattr(FN, "_summary", lambda path=None: None)
    monkeypatch.setattr("time.sleep", lambda s: None)
    FN.run("20260105", "20260105", db)                                # tail=True: 轮尾会调 refresh_em
    out = capsys.readouterr().out
    assert "[news] 东财快讯增量失败: RuntimeError: 连接超时" in out, out
    for fn, name in ((FN.refresh_sina, "新浪快讯"), (FN.refresh_ths, "同花顺快讯")):
        assert fn(db) == -1
        assert f"[news] {name}增量失败: RuntimeError: 连接超时" in capsys.readouterr().out
    # 翻页中途出错的也一样说(已经取到的不算失败)
    _seed(db, FN.SRC_EM, ["2026-11-27 16:39:52"])
    _fake_get(monkeypatch, _EM_URL={"": _em([("2026-11-28 22:01:00", "a", ""), ("2026-11-28 07:57:21", "b", "")], "游标1"),
                                    "游标1": ValueError("Expecting value")})
    assert FN.refresh_em(db) == 2
    out = capsys.readouterr().out
    assert "[news] 东财快讯: 第 2 页没取到: ValueError: Expecting value" in out, out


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
    """接口是 200, 但返回的结构变了(字段改名 / 回了一个错误对象 / 条目变了): 三路都要当成这一路取失败。
    (复核发现: 新浪 / 同花顺会 KeyError 被记成失败, 东财的解析却把认不出的结构悄悄变成了空列表 —
    修「空页算失败」之前, 它是「+0 行、成功」。条目不是对象的也算结构变了: 三路一个规矩, 不悄悄丢掉那一条)"""
    cases = ((FN.SRC_EM, "_EM_URL", {"data": {"other": []}}, "没有 data.fastNewsList"),      # 字段改名
             (FN.SRC_EM, "_EM_URL", {"code": 500, "message": "系统异常"}, "没有 data"),       # 200 但回的是错误对象
             (FN.SRC_EM, "_EM_URL", {"data": {"fastNewsList": [{"title": "条目还在", "showTime": "2026-11-30 09:00:00"}, "x"],
                                                    "sortEnd": ""}}, "data.fastNewsList 里有不是对象的条目"),
             (FN.SRC_EM, "_EM_URL", {"data": {"fastNewsList": [], "sortEnd": {"a": 1}}}, "没有 data.sortEnd"),   # 类型不对
             (FN.SRC_SINA, "_SINA_URL", {"result": {"code": -1, "message": "拒绝"}}, "没有 result.data"),
             (FN.SRC_SINA, "_SINA_URL", {"result": {"data": {"feed": {"list": ["x", {"rich_text": "条目还在"}]}}}},
              "result.data.feed.list 里有不是对象的条目"),
             (FN.SRC_THS, "_THS_URL", {"data": {"list": None}}, "没有 data.list"),            # 类型不对
             (FN.SRC_THS, "_THS_URL", {"data": {"list": [None]}}, "data.list 里有不是对象的条目"),
             (FN.SRC_THS, "_THS_URL", [], "没有 data"))                                     # 整个返回都不是对象
    for src, attr, body, what in cases:
        _fake_get(monkeypatch, **{attr: (lambda get, params, body=body: body)})
        res = FN.pull_flash(src, db)
        assert (res["pages"], res["raw"], res["error"]) == (0, 0, f"RuntimeError: 接口返回的结构变了({what})"), (src, res)
        assert FN._flash_line(src, res) == (f"✗ {FN.NAME[src]}: 没取到 — RuntimeError: 接口返回的结构变了({what})", True), src
        assert _rows(db, src) == [], f"{src}: 结构变了的时候一条都不入库"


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


def test_news_stats_give_the_start_time_to_the_microsecond(server_app, db):
    """last_run 再带一个带微秒的开始时间 started: 页面拿它和入队接口给的入队时刻比, 认「哪一个任务才是这次点击的」。
    at 只到分钟(是给页面显示的): 同一分钟里点击之前跑的那个任务, 靠它分不开。带微秒是为了把认错的窗口压到一个时钟
    刻度以内 — 精确到秒的话, 入队的同一秒里、之前点的那一次会被认成这次的结果。微秒要原样过一遍库(存进去再读出来)"""
    from server import db as _db
    from server.models import Job
    c = server_app["client"]
    with server_app["app"].app_context():
        _db.session.add(Job(kind="news_inc", target="宏观新闻·增量", trigger="manual", status="fail", rc=1,
                            started_at=dt.datetime(2026, 11, 30, 2, 26, 28, 123456)))
        _db.session.commit()
    r = c.get("/admin/api/macro/news/stats").get_json()
    assert (r["last_run"]["at"], r["last_run"]["started"]) == ("2026-11-30 02:26", "2026-11-30 02:26:28.123456")


def test_news_fetch_returns_the_enqueue_moment_taken_before_the_job_can_start(server_app, monkeypatch):
    """点「增量拉取」的接口回一个入队时刻 at(服务器的钟, 带微秒): 页面认「开始时间不早于它的任务就是这次点击的」
    (任务都是入队之后才开始的)。它必须在入队之前取 — 取在入队之后的话, 工作线程恰好在这一瞬起跑的任务开始时间
    会比它早, 页面就认不出自己的任务, 白等 15 分钟"""
    from server import jobs as J
    monkeypatch.setattr(FN, "refresh", lambda path=None, backfill=True: {
        "latest": {FN.SRC_MN: "2026-12-01 00:00:00"},
        "major_news": {"added": 0, "recent": [], "backfill": False, "backfilled": 0, "backfill_added": 0, "limited": False},
        **{s: _res(added=0, pages=1) for s in FN.FLASH}})
    clock = [dt.datetime(2026, 12, 1, 10, 30, 5, 400000)]        # 工作线程给任务记开始时间用的就是这个钟
    monkeypatch.setattr(J, "_now", lambda: clock[0])
    real = J.enqueue

    def enqueue_and_the_worker_starts_at_once(*a, **k):
        ok = real(*a, **k)
        with server_app["app"].app_context():                    # 工作线程立刻取走并起跑(还在入队这一刻)
            J._execute(J._q.get_nowait())
        clock[0] += dt.timedelta(seconds=2)                      # 入队这个调用又过了 2 秒才返回
        return ok
    monkeypatch.setattr(J, "enqueue", enqueue_and_the_worker_starts_at_once)
    r = server_app["client"].post("/admin/api/macro/news/fetch", json={"mode": "incremental"})
    at = r.get_json().get("at")
    assert r.status_code == 200 and re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{6}", at or ""), r.get_json()
    last = server_app["client"].get("/admin/api/macro/news/stats").get_json()["last_run"]
    assert (last["started"], last["status"]) == ("2026-12-01 10:30:05.400000", "done"), last
    assert at <= last["started"], f"入队时刻({at})晚于这次任务的开始时间({last['started']}): 页面会认不出它"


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
    assert n == 23 and f"ALL TESTS PASS passed {n} failed 0" in out, out[-600:]
