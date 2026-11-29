# -*- coding: utf-8 -*-
"""写库时不得拿着写锁去调接口; 行情库与个股日线库的等锁时间要够长。

起因(2026-11-28 22:27 实测): 回测页打开时按需拉取 ETF 份额(core/fetch_etf_flow.refresh), 第一条 executemany
之后 sqlite3 就取得了行情库的写锁, 接着循环 9 只 ETF 逐个调接口, 约 15 秒后才 commit — 同一时刻在跑的
"修复"任务在它第一步 fetch_index 写指数日线时 database is locked 中止(10-16 那次更新失败是同一个签名)。
Python 的 sqlite3 默认在第一条写语句(INSERT / UPDATE / DELETE / REPLACE / executemany)之前隐式 BEGIN 并取得
写锁, 到 commit 才释放: 中间只要去调接口, 别的写入方就被挡住; 等锁的一方默认只等 5 秒。

① 行为: 各个用例在"假接口"里用另一个连接试着写同一个库 — 写得进去, 说明调接口的时候没人拿着写锁;
② 等锁时间: db.connect() / raw_daily.raw_connect() 从 5 秒改成 30 秒(与 macro / stock / realtime 各库一致):
   另一个连接握着写锁超过 5 秒时, 写入方等得起, 不再直接报错;
③ 静态检查: core/ 与 server/ 里不再有"写了没提交就去调接口"的函数(按语法树扫, 新写的代码也受这一条约束)。
   第一版只认字面上的写语句, 漏了"写在辅助函数里"的写法 — 提交后独立评审找出 sectors.update_daily,
   检查改强后又扫出三处(refresh_fundflow 的东财兜底、backfill_tushare、新闻 AI 分析的两批), 都在①里有行为用例。
全部跑在临时库上, 不调真实接口。"""
import ast
import sqlite3
import sys
import threading
import time
import types
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))

import db as DB                    # noqa: E402
import tushare_api as TA           # noqa: E402


@pytest.fixture()
def dbs(tmp_path, monkeypatch):
    """行情库指向临时库: sentiment.db 没有默认隔离, 会调 connect() 的用例必须带这个夹具"""
    import raw_daily as RD
    monkeypatch.setattr(DB, "DB_PATH", tmp_path / "sentiment.db")
    monkeypatch.setattr(RD, "RAW_DB", tmp_path / "raw.db")
    return {"sent": tmp_path / "sentiment.db", "raw": tmp_path / "raw.db"}

def writable(path, timeout=0.3) -> bool:
    """此刻另一个连接能不能写 path 这个库 — 写锁没被别人握着才能"""
    con = sqlite3.connect(str(path), timeout=timeout)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS _lock_probe(k INTEGER)")
        con.execute("INSERT INTO _lock_probe VALUES(1)")
        con.commit()
        return True
    except sqlite3.OperationalError as e:
        if "locked" not in str(e):
            raise
        return False
    finally:
        con.close()


def _count(path, sql):
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql).fetchone()[0]
    finally:
        con.close()


# ════════════ ① 行为 ════════════

def test_etf_flow_refresh_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """按需拉取(回测页)与日增链走的都是它: 9 只 ETF 逐个调接口, 接口调用期间行情库必须写得进去"""
    import fetch_etf_flow as EF
    path = tmp_path / "sentiment.db"
    seen = []

    def fake_call(api, fields, **kw):
        seen.append(writable(path))
        return pd.DataFrame({"trade_date": ["202611%02d" % d for d in range(1, 23)],
                             "fd_share": [1e6 + d for d in range(22)]})
    monkeypatch.setattr(EF.T, "call", fake_call)
    monkeypatch.setattr(EF.T, "has_token", lambda: True)
    assert EF.refresh(path=path) == len(EF.ETF_ALL) * 22
    assert len(EF.ETF_ALL) == 9 and seen == [True] * 9, seen       # 第 2 ~ 9 次接口调用期间, 前面的写入已经提交
    assert _count(path, "SELECT COUNT(*) FROM etf_share") == 198
    # 某一只的接口失败: 其余的照常入库(与原来的容错一致)
    seen.clear()

    def flaky(api, fields, **kw):
        if kw["ts_code"] == "510500.SH":
            raise RuntimeError("限频")
        return fake_call(api, fields, **kw)
    monkeypatch.setattr(EF.T, "call", flaky)
    assert EF.refresh(path=path) == 8 * 22 and seen == [True] * 8
    assert _count(path, "SELECT COUNT(*) FROM etf_share") == 198


def test_macro_refresh_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """宏观策略页的数据源(利率 / 汇率 / 货币 / 物价 / 景气度 / GDP / 海外市场), 更新链每轮 17 次取数:
    取数期间宏观库要写得进去 — 页面上编辑舆情事件、新闻抓取、AI 分析写的都是这个库"""
    import fetch_macro as FM
    import macro_defs as MD
    path = tmp_path / "macro.db"
    monkeypatch.setattr(FM, "DB_PATH", path)
    seen, cols = [], {"date": "20261127", "trade_date": "20261127", "y10": 4.0, "y2": 3.5, "3m": 2.0, "1y": 2.4,
                      "on": 1.5, "5y": 4.5, "bid_close": 6.5, "ask_close": 6.7, "month": "202610",
                      "pmi010000": 50.0, "pmi010400": 51.0, "pmi010500": 49.5, "pmi020100": 54.0, "pmi030000": 52.0,
                      "nt_yoy": 2.0, "ppi_yoy": 0.5, "m1_yoy": 4.4, "m2_yoy": 7.1, "inc_month": 11429.0,
                      "stk_endval": 469.16, "quarter": "2026Q3", "gdp": 1071071.0, "gdp_yoy": 4.6}
    close = {"AU.SHF": 800.0, "SC.INE": 600.0}               # 期货与指数共用 close 列: 各自在合理值域内

    def fake_call(api, fields="", **kw):
        seen.append(writable(path))
        row = {c: cols.get(c) for c in fields.split(",")}
        if "close" in row:
            row["close"] = close.get(kw.get("ts_code"), 20000.0)
        return pd.DataFrame([row])

    def fake_page(page=1):
        seen.append(writable(path))
        return [{"SOLAR_DATE": "2026-11-27 00:00:00", "EMM00588704": 1.2, "EMM00166462": 1.3,
                 "EMM00166466": 1.6, "EMM00166469": 2.0}]
    monkeypatch.setattr(FM.T, "call", fake_call)
    monkeypatch.setattr(FM.T, "has_token", lambda: True)
    monkeypatch.setattr(FM.em_api, "treasury_yield_page", fake_page)
    res = FM.refresh(path=path, today="2026-11-29")
    assert res["sources"] == 12 and res["failed"] == {} and res["rejected"] == 0, res
    # 库是空的, 这次每个数据源都做全量, 调用次数比平时的日增(17 次)多: 不管多少次, 每一次取数期间库里都没有没提交的写
    assert len(seen) >= 17 and seen == [True] * len(seen), seen
    con = sqlite3.connect(str(path))
    codes = sorted(r[0] for r in con.execute("SELECT DISTINCT code FROM macro_data"))
    con.close()
    # 31 个序列里只差单季 GDP 与滚动四季 GDP: 假数据只给了一季的累计值, 差分不出单季
    assert codes == sorted(set(MD.SERIES) - {"gdp_q", "gdp_ttm"}), codes


def test_sectors_refresh_lists_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """更新链每轮都走: 写完行业清单再去取概念清单 — 取的时候行业那一批已经提交"""
    import sectors as SE
    path = tmp_path / "sentiment.db"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE sectors(code TEXT PRIMARY KEY, name TEXT, kind TEXT, enabled INTEGER, "
                "first_date TEXT, last_date TEXT, updated_at TEXT)")
    seen = []

    def fake_list(kind):
        seen.append(writable(path))
        return [{"f12": "BK0001", "f14": "板块一", "f104": 10, "f105": 5},
                {"f12": "BK0002", "f14": "板块二", "f104": 1, "f105": 2}]
    monkeypatch.setattr(SE.em_api, "sector_list", fake_list)
    assert SE.refresh_lists(con) == {"BK0001": (10, 5), "BK0002": (1, 2)}
    con.close()
    assert seen == [True, True], seen
    assert _count(path, "SELECT COUNT(*) FROM sectors") == 2


def test_sw_components_build_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """全量构建(约 500 次接口调用): 原先每 40 个指数才提交一次, 写锁横跨其间每一次接口调用"""
    import sw_components as SWC
    path = tmp_path / "sentiment.db"
    monkeypatch.setattr(SWC, "connect", lambda: sqlite3.connect(str(path)))
    seen = []

    def fake_call(api, fields, **kw):
        if api == "index_classify":
            return pd.DataFrame({"index_code": ["801001.SI", "801002.SI", "801003.SI"],
                                 "industry_name": ["一", "二", "三"]})
        seen.append(writable(path))                              # index_member: 每个指数一次
        return pd.DataFrame({"con_code": ["000001.SZ"], "in_date": ["20200101"],
                             "out_date": [None], "is_new": ["Y"]})
    monkeypatch.setattr(SWC.T, "call", fake_call)
    SWC.build(levels=("L1",))
    assert seen == [True, True, True], seen
    assert _count(path, "SELECT COUNT(*) FROM sw_components") == 3


def test_sw_pool_overlay_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """官方涨停结构的覆盖回补: 原先每 50 天才提交一次"""
    import raw_daily as RD
    import sw_pool as SWP
    spath, rpath = tmp_path / "sentiment.db", tmp_path / "raw.db"
    monkeypatch.setattr(SWP, "connect", lambda: sqlite3.connect(str(spath)))
    monkeypatch.setattr(RD, "RAW_DB", rpath)
    monkeypatch.setattr(SWP, "members_on", lambda d, conn=None: {"801010.SI": ["000001.SZ"]})
    con = sqlite3.connect(str(spath))
    con.executescript("""
      CREATE TABLE sw_pool(level TEXT, index_code TEXT, industry_name TEXT, date TEXT, zt_count INTEGER,
        dt_count INTEGER, zb_count INTEGER, lb_max INTEGER, lb2_count INTEGER, source TEXT,
        PRIMARY KEY(level, index_code, date));
      CREATE TABLE sw_components(index_code TEXT, level TEXT, industry_name TEXT, con_code TEXT,
        in_date TEXT, out_date TEXT, is_new TEXT, PRIMARY KEY(index_code, con_code, in_date));
      INSERT INTO sw_components VALUES('801010.SI', 'L1', '一', '000001.SZ', '20200101', NULL, 'Y');""")
    con.commit()
    con.close()
    raw = RD.raw_connect()
    raw.executemany("INSERT INTO daily VALUES(?,?,?,?,?,?,?,?,?,?,?)", [
        ("000001.SZ", d, 10, 11, 10, 11, 10, 1, 10.0, 1, 1) for d in ("20260105", "20260106", "20260107")])
    raw.commit()
    raw.close()
    seen = []

    def fake_limit(d):
        seen.append(writable(spath))
        return pd.DataFrame({"ts_code": ["000001.SZ"], "limit": ["U"], "limit_times": [1]})
    monkeypatch.setattr(SWP.T, "limit_list_d", fake_limit)
    assert SWP.overlay("20260101") is True
    assert seen == [True, True, True], seen
    assert _count(spath, "SELECT COUNT(*) FROM sw_pool WHERE source='official'") == 3


def test_stock_refresh_daily_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """自选池日增(每晚 19:30): 原先第一只股票写完要到最后一只才提交, 整轮(约 80 秒)都握着个股库的写锁 —
    这期间页面上往自选池里加股票会报 database is locked"""
    import fetch_stock as FS
    path = tmp_path / "stock.db"
    con = FS._conn(path)
    con.executemany("INSERT INTO stock_pool(ts_code, name) VALUES(?,?)", [("000001.SZ", "甲"), ("000002.SZ", "乙")])
    con.commit()
    con.close()
    seen = []

    def fake_call(api, fields, **kw):
        seen.append(writable(path))
        if api == "daily":
            return pd.DataFrame({"ts_code": [kw["ts_code"]], "trade_date": ["20261126"], "open": [10.0],
                                 "high": [10.5], "low": [9.9], "close": [10.2], "vol": [1.0], "amount": [1.0]})
        return pd.DataFrame({"ts_code": [kw["ts_code"]], "trade_date": ["20261126"], "adj_factor": [1.0]})
    monkeypatch.setattr(FS.T, "has_token", lambda: True)
    monkeypatch.setattr(FS.T, "call", fake_call)
    assert FS.refresh_daily(7, path) == 2
    assert seen == [True] * 4, seen                              # 第 2 只股票的两次接口调用期间, 第 1 只的写入已提交
    assert _count(path, "SELECT COUNT(*) FROM stock_daily") == 2


# 第四轮独立评审在静态检查改强之后又扫出来的四处(同一种写法): 两个在每晚的更新链里, 两个是手动 / 夜间的批处理

def test_sectors_update_daily_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """更新链每晚都走(东财兜底路径): 先落当日的板块涨跌家数快照, 再去刷新资金流 — 快照写完要立刻提交
    (写快照的是辅助函数 _snapshot_updown: 第一版静态检查只认字面上的写语句, 看不见这种写法)"""
    import sectors as SE
    path = tmp_path / "sentiment.db"
    con = sqlite3.connect(str(path))
    con.executescript(DB.SCHEMA)
    con.execute("INSERT INTO sector_daily(code,date) VALUES('BK0001','2026-11-27')")    # 已有历史: 不走首次全量回补
    con.commit()
    seen = []
    monkeypatch.setattr(SE, "refresh_lists", lambda conn: {"BK0001": (10, 5)})
    monkeypatch.setattr(SE, "_update_via_dc", lambda: False)                 # 走东财兜底: 这条路径才落当日快照
    monkeypatch.setattr(SE, "_kline_incremental_em", lambda conn, beg, today: None)
    monkeypatch.setattr(SE, "is_trading_day", lambda conn, iso: True)
    monkeypatch.setattr(SE, "refresh_fundflow", lambda conn, force=False: seen.append(writable(path)))
    monkeypatch.setattr(SE, "remap_pending", lambda conn: 0)
    monkeypatch.setattr(SE, "agg_today", lambda conn: None)
    SE.update_daily(con)
    con.close()
    assert seen == [True], seen                                   # 刷新资金流的时候, 快照那一批已经提交
    assert _count(path, f"SELECT up_count FROM sector_daily WHERE date='{time.strftime('%Y-%m-%d')}'") == 10


def test_sectors_refresh_fundflow_em_path_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """板块资金流的东财兜底路径(逐板块调接口): 原先写完一个板块不提交就去调下一个, 每 100 个才提交一次"""
    import sectors as SE
    path = tmp_path / "sentiment.db"
    con = sqlite3.connect(str(path))
    con.executescript(DB.SCHEMA)
    con.executemany("INSERT INTO sectors(code,name,kind,enabled) VALUES(?,?,'industry',1)",
                    [("BK0001", "一"), ("BK0002", "二"), ("BK0003", "三")])
    con.commit()
    seen = []

    def fake_flow(code):
        seen.append(writable(path))
        return pd.DataFrame({"date": ["2026-11-27"], "main_net": [1.0], "large_net": [2.0], "super_net": [3.0]})
    monkeypatch.setattr(SE.em_api, "sector_fundflow", fake_flow)
    monkeypatch.setattr(SE.time, "sleep", lambda s: None)
    monkeypatch.setitem(sys.modules, "fetch_dc", types.SimpleNamespace(refresh_fflow_dc=lambda conn: False))   # dc 主源没取到
    SE.refresh_fundflow(con)
    con.close()
    assert seen == [True, True, True], seen
    assert _count(path, "SELECT COUNT(*) FROM sector_fundflow") == 3


def test_sectors_refresh_fundflow_keeps_going_when_one_sector_fails_to_write(tmp_path, monkeypatch):
    """某个板块的资金流数据缺列(写库时报错): 记为失败、其余板块照常写入 — 与改成"接口全部调完再写"之前
    逐板块容错的语义一致(第四轮评审复核指出: 改完之后写库这一步一度挪到了 try 的外面, 一个板块出错会中断
    整个板块步骤, 连后面的重映射 / 当日聚合都不跑)"""
    import sectors as SE
    path = tmp_path / "sentiment.db"
    con = sqlite3.connect(str(path))
    con.executescript(DB.SCHEMA)
    con.executemany("INSERT INTO sectors(code,name,kind,enabled) VALUES(?,?,'industry',1)",
                    [("BK0001", "一"), ("BK0002", "二"), ("BK0003", "三")])
    con.commit()

    def fake_flow(code):
        cols = {"date": ["2026-11-27"], "large_net": [2.0], "super_net": [3.0]}
        if code != "BK0002":
            cols["main_net"] = [1.0]                              # BK0002 的数据缺一列
        return pd.DataFrame(cols)
    monkeypatch.setattr(SE.em_api, "sector_fundflow", fake_flow)
    monkeypatch.setattr(SE.time, "sleep", lambda s: None)
    monkeypatch.setitem(sys.modules, "fetch_dc", types.SimpleNamespace(refresh_fflow_dc=lambda conn: False))
    SE.refresh_fundflow(con)
    con.close()
    assert _count(path, "SELECT COUNT(*) FROM sector_fundflow") == 2           # 另外两个板块照常写入
    assert _count(path, "SELECT COUNT(*) FROM sector_fundflow WHERE code='BK0002'") == 0


def test_news_db_connection_waits_for_the_lock_like_the_other_dbs(tmp_path):
    """新闻 / 宏观库的连接等锁 30 秒(原先 sqlite3 默认的 5 秒): 第四轮评审复核指出的测试缺口"""
    import analyze_news as AN
    con = AN._connect(tmp_path / "macro.db")
    try:
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        con.close()

def test_backfill_tushare_does_not_hold_the_write_lock_across_api_calls(dbs, monkeypatch):
    """tushare 涨停结构的历史回补(--ts-backfill, 手动): 原先每 30 天才提交一次, 期间逐日调接口"""
    import fetch_daily as FD
    days = ["2026-01-05", "2026-01-06", "2026-01-07"]
    con = DB.connect()
    primary = FD.load_cfg()["index"]["primary"]
    con.executemany("INSERT INTO index_daily(code,date) VALUES(?,?)", [(primary, d) for d in days])
    con.executemany("INSERT INTO mood_raw(date,zt_count) VALUES(?,60)", [(d,) for d in days])   # 涨停结构已有: 每天只写板块聚合
    con.commit()
    con.close()
    seen = []

    def fake_limit(d8):
        seen.append(writable(dbs["sent"]))
        return pd.DataFrame({"limit": ["U", "D", "Z"], "limit_times": [2, None, None], "industry": ["银行", "银行", "化工"]})
    monkeypatch.setattr(TA, "has_token", lambda: True)
    monkeypatch.setattr(TA, "limit_list_d", fake_limit)
    FD.backfill_tushare(days[0])
    assert seen == [True, True, True], seen
    assert _count(dbs["sent"], "SELECT COUNT(*) FROM sector_pool_stat") == 6    # 3 天 × 2 个行业(银行、化工)


def test_news_ai_batches_commit_each_item_before_calling_the_model(tmp_path, monkeypatch):
    """新闻的 AI 分析(本地 / 云端两批): 每分析完一条就提交, 再去调下一条的模型。原先一批(5 ~ 100 条)全写完才提交,
    每条模型调用最长等 90 ~ 120 秒 — 这期间 macro.db 的写锁一直被握着, 别的写入方(新闻抓取、页面上的事件编辑、
    夜间修复链)等 30 秒就 database is locked"""
    import ai_client
    import analyze_news as AN
    path = tmp_path / "macro.db"
    con = sqlite3.connect(str(path))
    AN.ensure_tables(con)
    con.execute("CREATE TABLE news_raw(id INTEGER PRIMARY KEY, src TEXT, pub_time TEXT, title TEXT, url TEXT, "
                "content TEXT, fetched_at TEXT)")
    con.executemany("INSERT INTO news_raw(id, src, pub_time, title, content) VALUES(?,'a',?,?,?)",
                    [(1, "2026-11-27 08:00:00", "新闻一", "内容一"), (2, "2026-11-27 09:00:00", "新闻二", "内容二"),
                     (3, "2026-11-27 10:00:00", "新闻三", "内容三")])
    con.commit()
    con.close()
    seen = []

    def fake_model(*args, timeout=90):
        seen.append(writable(path))
        return {"level": 3, "type": "宏观", "impact": "高", "direction": "偏多"}
    monkeypatch.setattr(AN, "_is_paused", lambda: False)
    monkeypatch.setattr(ai_client, "analyze_news", fake_model)
    monkeypatch.setattr(ai_client, "analyze_news_cloud", fake_model)
    cfg = {"enabled": True, "base_url": "http://x", "model": "m", "api_key": "k"}
    r = AN.analyze_batch(3, db_path=path, cfg=cfg)
    assert (r["analyzed"], seen) == (3, [True, True, True]), (r, seen)
    seen.clear()
    r = AN.analyze_cloud_batch(3, cfg=cfg, db_path=path)
    assert (r["analyzed"], seen) == (3, [True, True, True]), (r, seen)
    assert _count(path, "SELECT COUNT(*) FROM news_local WHERE status='done'") == 3
    assert _count(path, "SELECT COUNT(*) FROM news_cloud WHERE status='done'") == 3


# ════════════ ② 等锁时间 ════════════

def test_db_connect_and_raw_connect_wait_out_a_long_lock_holder(tmp_path, monkeypatch):
    """另一个连接握着写锁 5.6 秒(比 sqlite3 默认的等锁时间 5 秒长): 行情库与个股日线库的写入方要等得到它放开,
    而不是报 database is locked 中止整条链"""
    import db as DB
    import raw_daily as RD
    spath, rpath = tmp_path / "sentiment.db", tmp_path / "raw.db"
    monkeypatch.setattr(DB, "DB_PATH", spath)
    monkeypatch.setattr(DB, "DATA_DIR", tmp_path)
    monkeypatch.setattr(RD, "RAW_DB", rpath)
    con = DB.connect()
    assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 30000     # 秒 → 毫秒
    con.close()
    raw = RD.raw_connect()
    assert raw.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    raw.close()
    HOLD = 5.6
    ready = {}

    def hold(path):
        c = sqlite3.connect(str(path))
        c.execute("BEGIN IMMEDIATE")                       # 取得写锁, 握着
        ready[path].set()
        time.sleep(HOLD)
        c.commit()
        c.close()

    threads = []
    for path in (spath, rpath):
        ready[path] = threading.Event()
        threads.append(threading.Thread(target=hold, args=(path,), daemon=True))
    for th in threads:
        th.start()
    assert all(ready[p].wait(10) for p in (spath, rpath))
    t0 = time.time()
    conn = DB.connect()
    assert DB.upsert_index(conn, "1.000001", "2026-11-27", 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0) == 1
    conn.close()
    raw = RD.raw_connect()
    raw.execute("INSERT INTO daily VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("600001.SH", "20260105", 10, 11, 10, 10.5, 10, 0.5, 5.0, 1, 1))
    raw.commit()
    raw.close()
    assert time.time() - t0 >= HOLD - 0.5                    # 确实等了握锁的那几秒
    for th in threads:
        th.join()


# ════════════ ③ 静态检查 ════════════
# 接口调用怎么认: tushare_api / em_api 两个客户端模块的取数函数(名字对得上就算; 模块别名按文件里的 import 认,
# 含 T.pro.daily 这种属性链和 from tushare_api import call), 以及 requests / urlopen; 调到一个"内部会调接口"
# 的辅助函数也算。写库怎么认: execute / executemany 的 SQL 以 INSERT / UPDATE / DELETE / REPLACE 开头
# (字面量、拼接、f-string、.format() / % 拼接、本函数的局部变量、本模块或 import 进来的常量都认), 或者调到一个
# "写了不提交"的辅助函数(按函数定义逐个分析得出, 不看函数名; 写了之后提前 return / raise 也算留着)。
# 类的方法、嵌套函数各自是一个代码单元, 都扫。
# 启发式, 已知的盲区(现有代码里没有这些写法): 接口函数被起了别名(c = T.call)、SQL 从参数传进一个通用的执行函数、
# with con: 退出时自动提交、self.方法() 之间的调用解析不到、常量定义在这批文件之外的模块里。漏认的代价只是这道
# 检查对新写法不响, 行为用例(①)管着已知的几处。
_TS = ("call", "pull_frames", "trade_cal", "index_daily", "limit_list_d", "margin")
_EM = ("index_kline", "sector_list", "sector_kline", "sector_fundflow", "ths_pool_stats", "topic_pool", "em_pool_stats")
_NET_MODULES = {"tushare_api": _TS, "em_api": _EM}
_DML = ("insert", "update", "delete", "replace")


def _text_of(node, resolve=None):
    """表达式如果是在拼一个 SQL 字符串, 返回它开头的文字; 认不出来返回 None"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return str(node.values[0].value) if node.values and isinstance(node.values[0], ast.Constant) else ""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _text_of(node.left, resolve), _text_of(node.right, resolve)
        return None if a is None or b is None else a + b
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format" and node.args:
        return _text_of(node.func.value, resolve)                # "INSERT INTO {} …".format("t"): 看被 format 的那个串
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _text_of(node.left, resolve)                  # "INSERT INTO %s …" % "t"
    if isinstance(node, ast.IfExp):                              # "INSERT …" if x else "SELECT …": 有写的那一支算
        a, b = _text_of(node.body, resolve), _text_of(node.orelse, resolve)
        return a if _is_dml_text(a) else (b if _is_dml_text(b) else a)
    return resolve(node) if resolve and isinstance(node, (ast.Name, ast.Attribute)) else None


def _is_dml_text(text) -> bool:
    return text is not None and text.lstrip().lower().startswith(_DML)


class _Module:
    """一个 .py 文件: 顶层函数(辅助函数按名字解析到它们)、要扫的代码单元(顶层函数 + 类的方法 + 嵌套函数)、
    模块级的字符串常量、它怎么 import 别的模块"""

    def __init__(self, path: Path, stems: dict):
        self.path, self.key = path, f"{path.parent.name}/{path.stem}"
        self.funcs, self.units, self.consts = {}, {}, {}
        self.mod_alias, self.from_import = {}, {}
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            return

        def collect(fn, prefix):                                  # 嵌套函数记成 "外层.内层", 方法记成 "类.方法"
            self.units[prefix + fn.name] = fn
            if not prefix:
                self.funcs[fn.name] = fn
            for sub in ast.iter_child_nodes(fn):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    collect(sub, prefix + fn.name + ".")

        for node in tree.body:                                    # 顶层: 函数、类、常量
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                collect(node, "")
            elif isinstance(node, ast.ClassDef):
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        collect(sub, node.name + ".")
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                self.consts[node.targets[0].id] = _text_of(node.value)
        for node in ast.walk(tree):                              # 整个文件: import(很多模块在函数里面才 import)
            if isinstance(node, ast.Import):
                for a in node.names:                               # import tushare_api as T → 别名 T
                    top = a.name.split(".")[0]
                    self.mod_alias[a.asname or top] = (stems[top].key if top in stems
                                                       else a.name.replace(".", "/"))
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    name = a.asname or a.name
                    mod = stems.get(a.name)                        # from server import market: market 是这批里的模块
                    if mod is not None:
                        self.mod_alias[name] = mod.key
                    else:                                          # from db import connect / from x import CONST
                        src = stems.get((node.module or "").split(".")[-1])
                        self.from_import[name] = (src.key if src else None, a.name)


class _Scan:
    def __init__(self, modules):
        self.mods = {m.key: m for m in modules}
        self.helpers = {}            # (模块, 代码单元) → (调用它之后写事务可能还开着, 它内部会调接口)
        self.hits = []               # (模块, 行号, 代码单元名, 调用)
        self._locals, self._exits = {}, []

    def resolve(self, mod, fn):
        """→ 函数(node): 这个名字(局部变量 / 模块常量 / import 进来的常量 / 某模块的常量)开头的文字"""
        if id(fn) not in self._locals:
            out = {}
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                    text = _text_of(n.value)
                    if text is not None:
                        out[n.targets[0].id] = text
            self._locals[id(fn)] = out
        loc = self._locals[id(fn)]

        def resolve(node):
            if isinstance(node, ast.Name):
                if node.id in loc:
                    return loc[node.id]
                if node.id in mod.consts:
                    return mod.consts[node.id]
                src, name = mod.from_import.get(node.id, (None, None))
            else:                                                  # 某个模块的常量: mod.CONST
                src = mod.mod_alias.get(node.value.id) if isinstance(node.value, ast.Name) else None
                name = node.attr
            return self.mods[src].consts.get(name) if src in self.mods else None
        return resolve

    def callee(self, mod, unit, call):
        """这个调用落在哪个 (模块, 代码单元) 上; 认不出来返回 None"""
        f = call.func
        if isinstance(f, ast.Name):
            if f.id in mod.funcs:
                return (mod.key, f.id)
            if unit + "." + f.id in mod.units:                   # 外层函数里定义的闭包
                return (mod.key, unit + "." + f.id)
            return mod.from_import.get(f.id)
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            src = mod.mod_alias.get(f.value.id)
            if src in self.mods and f.attr in self.mods[src].funcs:
                return (src, f.attr)
        return None

    def _is_net(self, mod, call) -> bool:
        f = call.func
        names = {n.id for n in ast.walk(f) if isinstance(n, ast.Name)}
        attrs = {a.attr for a in ast.walk(f) if isinstance(a, ast.Attribute)}
        if isinstance(f, ast.Name):
            if f.id == "urlopen":
                return True
            src, name = mod.from_import.get(f.id, (None, None))    # from tushare_api import call (as ts_call)
            if name in _NET_MODULES.get((src or "").rsplit("/", 1)[-1], ()):
                return True
        for base in names:                                         # 模块别名: T.call / TS.pro.daily
            src = (mod.mod_alias.get(base) or "").rsplit("/", 1)[-1]
            if attrs & set(_NET_MODULES.get(src, ())):
                return True
            if src == "tushare_api" and "pro" in attrs:            # T.pro.daily: 客户端没包一层的原始接口
                return True
        if "requests" in names and attrs & {"get", "post", "request"}:
            return True                                            # requests.Session().get(...)
        return "urlopen" in attrs                                  # urllib.request.urlopen(...)

    def _is_dml(self, resolve, call) -> bool:
        f = call.func
        if not isinstance(f, ast.Attribute) or f.attr not in ("execute", "executemany") or not call.args:
            return False
        if f.attr == "executemany":                                # executemany 只用于写; execute 还要看 SQL
            return True
        return _is_dml_text(_text_of(call.args[0], resolve))

    def _walk(self, handle, stmts, is_open):
        for st in stmts:
            if isinstance(st, (ast.Return, ast.Raise)):            # 先看 return / raise 的表达式里的调用, 再记出口
                for node in (getattr(st, "value", None), getattr(st, "exc", None), getattr(st, "cause", None)):
                    is_open = self._calls(handle, node, is_open) if node is not None else is_open
                self._exits.append(("return" if isinstance(st, ast.Return) else "raise", is_open))
                continue
            if isinstance(st, (ast.For, ast.AsyncFor, ast.While)):
                end = self._walk(handle, st.body, is_open)
                if end or is_open:                                 # 第二遍: 带着上一轮留下的未提交写
                    self._walk(handle, st.body, True)
                is_open = is_open or end
                if st.orelse:
                    is_open = self._walk(handle, st.orelse, is_open)
                continue
            if isinstance(st, ast.If):
                a = self._walk(handle, st.body, is_open)           # 两个分支都可能走到: 都走一遍, 结束状态取"或"
                b = self._walk(handle, st.orelse, is_open) if st.orelse else is_open
                is_open = a or b
                continue
            if isinstance(st, ast.Try):
                is_open = self._try(handle, st, is_open)
                continue
            if isinstance(st, (ast.With, ast.AsyncWith)):
                is_open = self._walk(handle, st.body, is_open)
                continue
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue                                           # 嵌套的函数 / 类各自是一个代码单元
            is_open = self._calls(handle, st, is_open)
        return is_open

    def _calls(self, handle, node, is_open):
        """按源码顺序处理 node 里的全部调用"""
        for call in sorted((n for n in ast.walk(node) if isinstance(n, ast.Call)),
                           key=lambda n: (n.lineno, n.col_offset)):
            is_open = handle(is_open, call)
        return is_open

    def _try(self, handle, st, is_open):
        """try / except / else / finally: 每个 except 分支都要走到(不能用 any() 短路), 并且带着 try 里的状态进分支
        (异常可能出在写之后)。try 里 raise 出来的退出: 有 except 的算被接住(分支里再 raise 的那一次才算出口),
        没 except 的走完 finally 再算; try 里 return 的退出同样先走完 finally(finally 里可能提交)"""
        outer, self._exits = self._exits, []                       # 先截住 try 体 / else 里的退出
        a = self._walk(handle, st.body, is_open)
        o = self._walk(handle, st.orelse, a) if st.orelse else a
        body_exits, self._exits = self._exits, []
        h = False
        for hd in st.handlers:
            h = self._walk(handle, hd.body, is_open or a) or h
        handler_exits, self._exits = self._exits, outer
        for kind, state in body_exits:
            if kind == "raise" and st.handlers:
                continue
            self._exits.append((kind, self._walk(handle, st.finalbody, state) if st.finalbody else state))
        for kind, state in handler_exits:
            self._exits.append((kind, self._walk(handle, st.finalbody, state) if st.finalbody else state))
        return self._walk(handle, st.finalbody, o or h) if st.finalbody else (o or h)

    def _unit(self, mod, name, fn, record):
        """→ (调用完这个代码单元写事务可能还开着, 里面出现过写, 里面出现过接口调用)"""
        resolve = self.resolve(mod, fn)
        seen = {"write": False, "net": False}

        def handle(is_open, call):
            helper = self.helpers.get(self.callee(mod, name, call))
            net = self._is_net(mod, call) or bool(helper and helper[1])
            write = self._is_dml(resolve, call) or bool(helper and helper[0])
            seen["write"], seen["net"] = seen["write"] or write, seen["net"] or net
            if record is not None and is_open and net:
                record.append((mod.key, call.lineno, name, ast.unparse(call.func)))
            if write:
                return True
            f = call.func
            if isinstance(f, ast.Attribute) and f.attr in ("commit", "rollback", "close"):
                return False
            return is_open

        self._exits = []
        end = self._walk(handle, fn.body, False)
        return (end or any(state for _kind, state in self._exits)), seen["write"], seen["net"]   # 走到末尾, 或从某个出口退出

    def run(self):
        """辅助函数的属性要迭代着算(它调到的辅助函数可能自己又调接口 / 留着没提交的写), 三轮够用"""
        for _ in range(3):
            helpers = {}
            for mod in self.mods.values():
                for name, fn in mod.units.items():
                    ends_open, wrote, net = self._unit(mod, name, fn, None)
                    helpers[(mod.key, name)] = (ends_open and wrote, net)
            self.helpers = helpers
        self.hits = []
        for mod in self.mods.values():
            for name, fn in mod.units.items():
                self._unit(mod, name, fn, self.hits)


def network_calls_with_uncommitted_write(paths) -> list:
    """按语法树扫: 执行了写语句(或调到"写了不提交"的辅助函数)之后、commit / rollback 之前, 又去调接口的地方。
    paths: 要扫的 .py 文件(同一批里的文件互相 import 时能解析到对方的函数与常量)
    → [(文件, 行号, 函数名, 调用)]"""
    paths = list(paths)
    stems = {}
    for p in paths:
        stems.setdefault(p.stem, _Module(p, {}))               # 同名模块只认第一个
    modules = [_Module(p, stems) for p in paths]
    scan = _Scan(modules)
    scan.run()
    by_key = {m.key: m for m in modules}
    return [(by_key[h[0]].path.name,) + h[1:] for h in scan.hits]

def test_the_scan_itself_catches_the_pattern(tmp_path):
    """静态检查的自检: "拿着写锁调接口"的各种写法都算命中 — 直线 / 循环 / 条件提交; 写在辅助函数里; SQL 在局部变量或
    import 进来的常量里; con.cursor().execute; 各种接口写法(模块别名、属性链、from … import、requests.Session());
    try 的后一个 except 分支。先提交再调、只读不写、辅助函数自己提交的、写在 if 分支而接口在 else 分支的不算"""
    api = "import tushare_api as T\n"

    def scan(src):
        paths = []
        for name, text in (("m.py", src), ("b.py", "UPSERT = 'INSERT INTO t VALUES(?)'"),
                           ("tushare_api.py", "def call(api, fields='', **params):\n    return None\n")):
            p = tmp_path / name
            p.write_text(text, encoding="utf-8")
            paths.append(p)
        return [h[3] for h in network_calls_with_uncommitted_write(paths)]

    bad = [
        (api + "def f(con):\n con.executemany(U, rows)\n df = T.call('a', '')\n con.commit()", ["T.call"]),
        (api + "def f(con):\n for c in codes:\n  df = T.call('a', '')\n  con.executemany(U, rows)\n con.commit()", ["T.call"]),
        (api + "def f(con):\n for i, c in enumerate(codes):\n  df = T.call('a', '')\n  con.executemany(U, rows)\n"
         "  if i % 40 == 0:\n   con.commit()\n con.commit()", ["T.call"]),
        ("import em_api\ndef f(con):\n con.execute(\"INSERT INTO t VALUES(1)\")\n rows = em_api.sector_list('concept')\n con.commit()",
         ["em_api.sector_list"]),
        # 写在辅助函数里: 辅助函数写了不提交, 调用它等于打开了一个写事务
        (api + "def _snap(con, rows):\n for r in rows:\n  con.execute(\"INSERT INTO t VALUES(?)\", (r,))\n"
         "def refresh(con):\n df = T.call('a', '')\n"
         "def main(con):\n _snap(con, [1])\n refresh(con)\n con.commit()", ["refresh"]),
        (api + "def f(con):\n con.cursor().execute(\"INSERT INTO t VALUES(1)\")\n df = T.pro.daily(ts_code='x')\n con.commit()",
         ["T.pro.daily"]),
        ("import tushare_api as TS\ndef f(con):\n sql = \"UPDATE t SET a=1\"\n con.execute(sql)\n df = TS.call('a', '')\n con.commit()",
         ["TS.call"]),
        ("from tushare_api import call as ts_call\nfrom b import UPSERT\ndef f(con, rows):\n con.executemany(UPSERT, rows)\n"
         " df = ts_call('a', '')\n con.commit()", ["ts_call"]),
        ("import requests\ndef f(con):\n con.execute(\"INSERT INTO {} VALUES(1)\".format(\"t\"))\n"
         " r = requests.Session().get(u)\n con.commit()", ["requests.Session().get"]),
        (api + "def f(con):\n try:\n  con.execute(\"INSERT INTO t VALUES(1)\")\n  x = 1 / 0\n"
         " except ZeroDivisionError:\n  pass\n except ValueError:\n  u = T.call('a', '')\n con.commit()", ["T.call"]),
        # 辅助函数写了之后提前 return(没提交)
        (api + "def w(con, flag):\n if flag:\n  con.execute(\"INSERT INTO t VALUES(1)\")\n  return\n con.commit()\n"
         "def main(con):\n w(con, True)\n df = T.call('a', '')", ["T.call"]),
        # 类的方法、外层函数里定义的闭包: 各自是一个代码单元
        (api + "class A:\n def run(self, con):\n  con.execute(\"INSERT INTO t VALUES(1)\")\n"
         "  df = T.call('a', '')\n con.commit()", ["T.call"]),
        (api + "def outer(con):\n con.execute(\"INSERT INTO t VALUES(1)\")\n def job():\n  return T.call('a', '')\n"
         " job()\n con.commit()", ["job"]),
        # % 拼接的 SQL
        (api + "def f(con):\n con.execute(\"INSERT INTO %s VALUES(1)\" % \"t\")\n df = T.call('a', '')\n con.commit()",
         ["T.call"]),
    ]
    for i, (src, want) in enumerate(bad):
        assert scan(src) == want, (i, src, scan(src))
    good = [
        (api + "def f(con):\n con.executemany(U, rows)\n con.commit()\n df = T.call('a', '')", []),
        (api + "def f(con):\n for c in codes:\n  df = T.call('a', '')\n  con.executemany(U, rows)\n  con.commit()", []),
        (api + "def f(con):\n df = T.call('a', '')\n rows = con.execute('SELECT 1').fetchall()\n"
         " con.executemany(U, rows)\n con.commit()", []),
        ("def f(con):\n con.execute('CREATE TABLE IF NOT EXISTS t(x)')\n df = T.call('a', '')", []),
        # 辅助函数自己提交: 调完它之后手里没有没提交的写
        (api + "def up(con, rows):\n con.executemany(U, rows)\n con.commit()\n"
         "def main(con):\n up(con, [1])\n df = T.call('a', '')", []),
        # 写在 if 分支里、接口在 else 分支里: 两者不会先后发生
        (api + "def f(con, flag):\n if flag:\n  con.execute(\"INSERT INTO t VALUES(1)\")\n"
         " else:\n  df = T.call('a', '')", []),
        ("import tushare_api as TS\ndef f(con):\n sql = \"SELECT 1\"\n con.execute(sql)\n df = TS.call('a', '')", []),
        # 守卫写入: 校验不过在写之前 raise; 写完核对不过 → except 里回滚再 raise。都不算留着写事务
        (api + "def w(con, rows):\n if not rows:\n  raise ValueError('x')\n try:\n  cur = con.cursor()\n"
         "  cur.execute(\"BEGIN\")\n  cur.executemany(U, rows)\n  if len(rows) < 3:\n   raise RuntimeError('y')\n"
         "  con.commit()\n  return len(rows)\n except Exception:\n  con.rollback()\n  raise\n"
         "def main(con):\n w(con, [1, 2])\n df = T.call('a', '')", []),
        # try 里 raise, finally 里提交: 走完 finally 再算出口
        (api + "def w(con):\n try:\n  con.execute(\"INSERT INTO t VALUES(1)\")\n  raise ValueError('x')\n"
         " finally:\n  con.commit()\n"
         "def main(con):\n try:\n  w()\n except ValueError:\n  pass\n df = T.call('a', '')", []),
        # 还没写就提前返回
        (api + "def up(con, rows):\n if not rows:\n  return 0\n con.executemany(U, rows)\n con.commit()\n"
         " return len(rows)\ndef main(con):\n up(con, [])\n df = T.call('a', '')", []),
    ]
    for i, (src, want) in enumerate(good):
        assert scan(src) == want, (i, src, scan(src))


def test_no_function_calls_the_api_with_an_uncommitted_write():
    """core/ 与 server/ 的全部模块(放在同一批里扫, 互相 import 的辅助函数与常量才认得出来): 调接口的时候手里不能有
    没提交的写 — 自己直接写的, 或者调了一个"写了不提交"的辅助函数留下的(见文件头的说明)"""
    files = sorted(p for d in ("core", "server") for p in (REPO / d).glob("*.py"))
    hits = network_calls_with_uncommitted_write(files)
    assert hits == [], "\n".join(f"{f}:{ln}  {fn}() 写了没提交(或调了写了不提交的辅助函数)就去调 {call}"
                                 for f, ln, fn, call in hits) + \
        "\n把 commit 挪到下一条接口调用之前(见 tests/test_db_lock_across_io.py 文件头)"
