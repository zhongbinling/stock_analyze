# -*- coding: utf-8 -*-
"""宏观策略页 · 更新链与数据管理的接入(docs/开发计划-宏观策略页.md 第 3.4 节)

① 补全清单: macro_hist 登记在统一补全入口里, 计数与快照都落在 macro.db, 补全后不连带重算评分;
② 更新链: 「抓取」这一步里日增宏观序列, 它是软步骤(出错只记日志, 不挡后面的步骤), 日志里报它的增量;
③ 数据管理页: 宏观序列那一行(各频率的最新期、健康度、落后的序列点名、没采集时的样子);
全部用替身接口与临时库(行情库、宏观库、个股库、备份目录都由夹具指到临时目录)。"""
import sqlite3
import sys
import types
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))

import db as DB                     # noqa: E402
import fetch_daily as FD            # noqa: E402
import fetch_macro as FM            # noqa: E402
import macro_defs as MD             # noqa: E402
import raw_daily as RD              # noqa: E402
from server import jobs as J        # noqa: E402
from server import market           # noqa: E402

TODAY = "2026-11-29"


@pytest.fixture()
def dbs(tmp_path, monkeypatch):
    """行情库 / 个股日线库 / 宏观库 / 备份都指向临时目录(行情库建成空库: 数据管理页的统计读它)"""
    sent = tmp_path / "sentiment.db"
    monkeypatch.setattr(DB, "DB_PATH", sent)
    monkeypatch.setattr(DB, "DATA_DIR", tmp_path)
    monkeypatch.setattr(RD, "RAW_DB", tmp_path / "raw.db")
    monkeypatch.setattr(FM, "DB_PATH", tmp_path / "macro.db")
    monkeypatch.setattr(market, "SENT_DB", sent)
    monkeypatch.setattr(market, "MACRO_DB", tmp_path / "macro.db")
    DB.connect().close()
    return {"sent": sent, "macro": tmp_path / "macro.db"}


def _count(path):
    con = sqlite3.connect(str(path))
    try:
        return con.execute("SELECT COUNT(*) FROM macro_data").fetchone()[0]
    finally:
        con.close()


def _fake_api(monkeypatch, cols):
    """替身接口: 每次调用回 3 行(日频 11-25 ~ 11-27 / 月频 2026-08 ~ 10 / 季度三季); cols 里没有的列回 None"""
    seen = []
    close = {"AU.SHF": 800.0, "SC.INE": 600.0}                  # 期货与指数共用 close 列: 各自在合理值域内

    def call(api, fields="", **kw):
        seen.append(api)
        base = dict(cols, close=close.get(kw.get("ts_code"), 20000.0))
        if "start_date" in kw or api in ("shibor_lpr", "fx_daily", "fut_daily", "index_global", "us_tycr", "shibor"):
            out = [dict(base, date=d, trade_date=d) for d in ("20261125", "20261126", "20261127")]
        elif "start_m" in kw or api in ("cn_pmi", "cn_cpi", "cn_ppi", "cn_m", "sf_month"):
            out = [dict(base, month=m) for m in ("202608", "202609", "202610")]
        elif api == "cn_gdp":
            out = [dict(base, quarter="2026Q1", gdp=300000.0), dict(base, quarter="2026Q2", gdp=640000.0),
                   dict(base, quarter="2026Q3", gdp=1010000.0)]
        else:
            out = [base]
        return pd.DataFrame([{c: row.get(c) for c in fields.split(",")} for row in out])

    monkeypatch.setattr(FM.T, "call", call)
    monkeypatch.setattr(FM.T, "has_token", lambda: True)
    em = [{"SOLAR_DATE": d + " 00:00:00", "EMM00588704": 1.2, "EMM00166462": 1.3, "EMM00166466": 1.6, "EMM00166469": 2.0}
          for d in ("2026-11-25", "2026-11-26", "2026-11-27")]
    monkeypatch.setattr(FM.em_api, "treasury_yield_page", lambda page=1: em)
    return seen


COLS = {"y10": 4.0, "y2": 3.5, "3m": 2.0, "1y": 2.4, "on": 1.5, "5y": 4.5, "bid_close": 6.5, "ask_close": 6.7,
        "close": 800.0, "pmi010000": 50.0, "pmi010400": 51.0, "pmi010500": 49.5, "pmi020100": 54.0, "pmi030000": 52.0,
        "nt_yoy": 2.0, "ppi_yoy": 0.5, "m1_yoy": 4.4, "m2_yoy": 7.1, "inc_month": 11429.0, "stk_endval": 469.16,
        "gdp_yoy": 4.6}
# 替身一次全量能写进去的行数: 日频 17 条序列各 3 行、月频 11 条各 3 行、GDP 三个季度(单季 3 行 + 累计同比 3 行;
# 滚动四季要连续四季才出, 这里凑不满)
N_ROWS = 17 * 3 + 11 * 3 + 3 + 3


# ════════════ ① 补全清单 ════════════

def test_backfill_dataset_is_registered():
    label, targets, fn, start = FD.BACKFILLS["macro_hist"]
    assert targets == [("macro_data", None, "date", "macro")] and start == "20050101"
    assert "宏观" in label and "2005" in label and fn is not None
    assert "macro_hist" in J.BACKFILL_DATASETS and J.BACKFILL_DATASETS["macro_hist"] == label
    assert J.BACKFILL_DEFAULT_START["macro_hist"] == "20050101"
    assert "macro_hist" in J.NO_RECALC_DATASETS            # 宏观序列不是评分的输入: 补全后不连带重算
    assert FD._PRE_BACKFILL_ASSETS["macro_hist"] == ("macro",)
    html = (REPO / "server" / "templates" / "admin" / "data.html").read_text(encoding="utf-8")
    assert "ds: 'macro_hist', label: '宏观数据" in html and "asset: 'macro'" in html
    assert "macro" not in str(market._ASSET_DATE_TABLES)   # 不走 A 股交易日历: 不进缺口体检
    assert market._REPAIR_DS["macro"] == "macro_hist"      # 但补全行要靠这条映射找到数据集(页面上有这道门禁)


def test_run_backfill_counts_in_macro_db_and_snapshots_only_that(dbs, monkeypatch):
    """补全入口: 行数在 macro.db 里数、回填前只给 macro.db 留快照(不为数据没变的行情库做 1.4GB 的快照)、重跑幂等"""
    import backup as BK
    snaps = []
    monkeypatch.setattr(BK, "snapshot", lambda asset, btype="manual": snaps.append((asset, btype)))
    _fake_api(monkeypatch, COLS)
    res = FD.run_backfill("macro_hist", "20200101")
    assert res["status"] == "ok" and res["error"] is None and res["label"] == FD.BACKFILLS["macro_hist"][0]
    assert res["rows_written"] == N_ROWS == _count(dbs["macro"])
    assert res["date_from"] == "2026-03-31" and res["date_to"] == "2026-11-27"      # 最早的是季度数据, 最晚的是日频
    assert res["days"][:3] == [{"date": "2026-03-31", "rows": 2}, {"date": "2026-06-30", "rows": 2},
                               {"date": "2026-08-31", "rows": 11}]                    # 季末 2 条 GDP, 月末 11 条月频
    assert res["days"][-1] == {"date": "2026-11-27", "rows": 17} and len(res["days"]) == 8
    assert snaps == [("macro", "pre-backfill")]
    # 「扫描日数」: 宏观序列不走 A 股交易日历(国债收益率周末也有数), 窗口 [起点, 数据末日] 按自然日数算
    import pandas as pd
    assert res["scanned"] == len(pd.date_range("2020-01-01", "2026-11-27")) == 2523, res["scanned"]
    # 起点晚于数据末日不算成负数; 形似日期的非法起点(接口上只校验形状, 月 13、日 45 能过)不能让回执丢掉 —
    # 「扫描日数」算不出来就记 0, 与别的数据集一样(限时复核 N1: 这一段原先没有兜底, 补全跑完之后在这里抛异常)
    for start in ("20990101", "2026-13-45", "20261345"):
        odd = FD.run_backfill("macro_hist", start)
        assert odd["status"] == "ok" and odd["scanned"] == 0, odd
    again = FD.run_backfill("macro_hist", "20200101")
    assert again["rows_written"] == 0 and again["days"] == [] and again["status"] == "ok"   # 重跑: 没有新增
    assert again["date_from"] == again["date_to"] == "2020-01-01"


def test_run_backfill_macro_reports_total_failure(dbs, monkeypatch):
    import backup as BK
    monkeypatch.setattr(BK, "snapshot", lambda asset, btype="manual": None)

    def boom(*a, **k):
        raise RuntimeError("token 无效")
    monkeypatch.setattr(FM.T, "call", boom)
    monkeypatch.setattr(FM.T, "has_token", lambda: True)
    monkeypatch.setattr(FM.em_api, "treasury_yield_page", lambda page=1: (_ for _ in ()).throw(RuntimeError("东财不通")))
    res = FD.run_backfill("macro_hist")
    assert res["status"] == "fail" and "全部数据源都失败" in res["error"] and res["rows_written"] == 0


def test_run_backfill_for_sentiment_datasets_still_snapshots_sentiment_first(dbs, monkeypatch):
    """其它数据集的行为不变: 目标在行情库里的, 回填前先给行情库留快照(改动前就这样)"""
    import backup as BK
    snaps = []
    monkeypatch.setattr(BK, "snapshot", lambda asset, btype="manual": snaps.append((asset, btype)))
    monkeypatch.setattr(FD, "BACKFILLS", {"_t": ("试", [("mood_raw", "zt_count", "date")], lambda s: None, "20200101")})
    assert FD.run_backfill("_t", "20260101")["status"] == "ok"
    assert snaps == [("sentiment", "pre-backfill")]


# ════════════ ② 更新链 ════════════

def _stub_chain(monkeypatch, calls, macro_fails=False):
    """把更新链 main() 会走到的东西全换成只记名字的桩: 记下每一步有没有被调到"""
    con = DB.connect()
    con.execute("INSERT INTO index_daily(code,date,open,high,low,close,amount) VALUES('1.000001','2026-11-27',1,1,1,1,1)")
    con.commit()
    con.close()

    def rec(name, ret=None):
        def fn(*a, **k):
            calls.append(name)
            return ret
        return fn
    for name in ("fetch_index", "fetch_index_extra", "fetch_pools", "fetch_breadth_today", "fetch_breadth_today_from_tushare",
                 "fetch_sectors", "fetch_calendar", "fetch_margin", "fetch_tushare_mood_today", "fetch_sw_daily"):
        monkeypatch.setattr(FD, name, rec(name))
    mods = {}
    for name in ("fetch_val", "fetch_etf", "fetch_mktval", "fetch_float", "fetch_etf_flow", "fetch_news",
                 "analyze_news", "board_margin", "index_breadth"):
        m = types.ModuleType(name)
        for attr in ("refresh", "auto_analyze"):
            setattr(m, attr, rec(name + "." + attr))
        mods[name] = m
    mm = types.ModuleType("fetch_macro")

    def refresh(*a, **k):
        calls.append("fetch_macro.refresh")
        if macro_fails:
            raise RuntimeError("macro.db 被锁住了")
        return {"rows": 5}
    mm.refresh = refresh
    mods["fetch_macro"] = mm
    monkeypatch.setitem(sys.modules, "fetch_macro", mm)
    builtins = __import__("builtins")
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name in mods and not fromlist:
            return mods[name]
        return real_import(name, globals, locals, fromlist, level)
    monkeypatch.setattr(builtins, "__import__", fake_import)


def test_update_chain_runs_the_macro_step_every_day(dbs, monkeypatch):
    """更新链的「抓取」里日增宏观序列; 它排在板块两融 / 成分股广度之前、ETF 份额之后(与谁都不依赖)"""
    calls = []
    _stub_chain(monkeypatch, calls)
    monkeypatch.setattr(sys, "argv", ["fetch_daily.py"])
    FD.main()
    assert calls.count("fetch_macro.refresh") == 1
    assert "fetch_etf_flow.refresh" in calls and "fetch_news.refresh" in calls and "board_margin.refresh" in calls
    assert calls.index("fetch_macro.refresh") < calls.index("fetch_etf_flow.refresh")


def test_macro_step_is_soft(dbs, monkeypatch, capsys):
    """宏观这一步出错: 只记一行日志, 后面的步骤(ETF 份额 / 新闻 / 板块两融…)照常跑, 更新链不算失败"""
    calls = []
    _stub_chain(monkeypatch, calls, macro_fails=True)
    monkeypatch.setattr(sys, "argv", ["fetch_daily.py"])
    FD.main()
    assert "fetch_macro.refresh" in calls and "board_margin.refresh" in calls and "index_breadth.refresh" in calls
    assert "[macro] 挂载异常(跳过): RuntimeError: macro.db 被锁住了" in capsys.readouterr().out


def test_update_step_log_reports_macro_growth(dbs, monkeypatch):
    """更新链日志的增量: 「抓取」这一步前后比 macro_data 的行数, 有新增就写出来"""
    lines = []
    con = FM.connect(dbs["macro"])
    con.executemany("INSERT INTO macro_data VALUES(?,?,?)", [("cn10y", "2026-11-26", 1.59), ("us10y", "2026-11-26", 4.85)])
    con.commit()
    con.close()

    def fake_run(cmd, append):                                      # 四个步骤各调一次; 第一步写入两行, 之后幂等
        con = FM.connect(dbs["macro"])
        con.executemany("INSERT OR REPLACE INTO macro_data VALUES(?,?,?)",
                        [("cn10y", "2026-11-27", 1.60), ("us10y", "2026-11-27", 4.94)])
        con.commit()
        con.close()
        return 0
    monkeypatch.setattr(J, "_run", fake_run)
    assert J.task_update(lines.append) == 0
    line = next(x for x in lines if "[1/4] 抓取 ✓" in x)
    assert "macro +2行(最新 2026-11-27)" in line, line


def test_pipeline_stats_macro(dbs):
    assert "macro" not in market.pipeline_stats()                  # 宏观库还不存在
    con = FM.connect(dbs["macro"])                                 # 库在、表建了、没有数据
    con.close()
    assert market.pipeline_stats()["macro"] == {"rows": 0, "last": None}
    con = FM.connect(dbs["macro"])
    con.executemany("INSERT INTO macro_data VALUES(?,?,?)", [("cn10y", "2026-11-26", 1.59), ("pmi", "2026-10-31", 49.3)])
    con.commit()
    con.close()
    assert market.pipeline_stats()["macro"] == {"rows": 2, "last": "2026-11-26"}
    assert market.pipeline_stats()["index"] == {"rows": 0, "last": None}   # 行情库的统计照旧


# ════════════ ③ 数据管理页 ════════════

def _seed(path, rows):
    con = FM.connect(path)
    con.executemany("INSERT OR REPLACE INTO macro_data VALUES(?,?,?)", rows)
    con.commit()
    con.close()


def _fresh(today=TODAY):
    """每个序列都刚好赶上各自的发布节奏(以 2026-11-29 为今天)"""
    rows = []
    for spec in MD.SERIES.values():
        if spec.freq == MD.D:
            rows.append((spec.code, "2026-11-27", 1.0))
        elif spec.freq == MD.M:
            rows.append((spec.code, "2026-10-31", 2.0))
        else:
            rows.append((spec.code, "2026-09-30", 3.0))
    return rows


def test_datasets_macro_row_when_everything_is_fresh(dbs, monkeypatch):
    monkeypatch.setattr(market, "_today", lambda: TODAY)
    _seed(dbs["macro"], _fresh())
    row = next(r for r in market.datasets() if r["code"] == "macro")
    assert row["name"] == "宏观数据·利率/汇率/货币/物价/景气/GDP/海外"
    assert (row["source"], row["db"], row["rows"], row["codes"]) == ("tushare+东财数据中心", "macro.db", 31, 31)
    assert row["first"] == "2026-09-30" and row["last"] == "2026-11-27"    # 最早的是季度数据, 最新的是日频
    assert row["completeness"] is None and row["missing_n"] == 0 and row["missing_recent"] == []
    assert row["health"] == "ok"
    assert row["note"] == "31 个序列 / 共 31 个 · 日频至 2026-11-27 · 月频至 2026-10 · 季频至 2026Q3", row["note"]
    assert sum(1 for r in market.datasets() if r["code"] == "macro") == 1
    assert [a["code"] for a in market.scan_gaps(7)["assets"] if a["code"] == "macro"] == []   # 不进缺口体检


def test_datasets_macro_row_names_the_series_that_are_behind(dbs, monkeypatch):
    """按发布节奏逐个序列判: 美债停在 9 天前(还正常)、中国 10 年期停在 11 天前(落后)、PMI 只有 8 月的(落后两个月 = 异常);
    一个观测值都没有的序列单列出来, 至少标「落后」"""
    monkeypatch.setattr(market, "_today", lambda: TODAY)
    rows = [r for r in _fresh() if r[0] not in ("us10y", "cn10y", "pmi", "lpr_1y", "gold")]
    rows += [("us10y", "2026-11-20", 4.8), ("cn10y", "2026-11-18", 1.6), ("pmi", "2026-08-31", 49.5)]
    _seed(dbs["macro"], rows)
    row = next(r for r in market.datasets() if r["code"] == "macro")
    assert row["health"] == "bad"
    assert row["note"].endswith("日频至 2026-11-27 · 月频至 2026-10 · 季频至 2026Q3 · 未取到: LPR 1年、沪金主力"
                                " · 中国10年至2026-11-18(落后)、制造业PMI至2026-08-31(停更)"), row["note"]
    assert row["codes"] == 29 and "美国10年" not in row["note"]      # 美债 9 天前还在正常范围内
    con = FM.connect(dbs["macro"])                                   # 只有一条序列一个观测值都没有: 至少标「落后」
    con.execute("DELETE FROM macro_data")
    con.commit()
    con.close()
    _seed(dbs["macro"], [r for r in _fresh() if r[0] != "lpr_5y"])
    row = next(r for r in market.datasets() if r["code"] == "macro")
    assert row["health"] == "warn" and row["note"].endswith(" · 未取到: LPR 5年"), row["note"]


def test_datasets_macro_row_before_anything_is_collected(dbs, monkeypatch):
    monkeypatch.setattr(market, "_today", lambda: TODAY)
    before = next(r for r in market.datasets() if r["code"] == "macro")
    con = sqlite3.connect(str(dbs["macro"]))                         # 库在(事件库建过)、序列表还没建
    con.execute("CREATE TABLE macro_events(id INTEGER PRIMARY KEY, title TEXT)")
    con.commit()
    con.close()
    middle = next(r for r in market.datasets() if r["code"] == "macro")
    con = FM.connect(dbs["macro"])                                    # 表建了、没有数据
    con.close()
    empty = next(r for r in market.datasets() if r["code"] == "macro")
    for r in (before, middle, empty):
        assert (r["health"], r["rows"], r["first"], r["last"], r["completeness"]) == ("bad", 0, None, None, None)
        assert "未采集" in r["note"] and "补全" in r["note"]
    assert before["note"] == middle["note"] == empty["note"]


def test_macro_dataset_does_not_pull_in_pandas(dbs, monkeypatch):
    """server/market.py 的约定: 只读行情库、不拉起 pandas(启动快), 也不把 core/ 加进模块搜索路径(那里有 db.py、
    backup.py 这类与别处同名的模块)。宏观那一行按文件路径读纯常量的登记表"""
    import subprocess
    code = ("import sys; sys.path.insert(0, r'%s'); import macro_defs; "
            "bad = [m for m in ('pandas', 'tushare_api', 'requests', 'fetch_macro') if m in sys.modules]; "
            "print('BAD' if bad else 'CLEAN', bad)") % str(CORE)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.startswith("CLEAN"), r.stdout + r.stderr      # 登记表本身是纯常量
    _seed(dbs["macro"], _fresh())
    monkeypatch.setattr(market, "_today", lambda: TODAY)
    before = list(sys.path)
    row = market._macro_dataset()
    assert row["health"] == "ok" and row["codes"] == 31
    assert list(sys.path) == before                                 # 没有往模块搜索路径里加东西
    assert market._macro_defs() is MD                               # 与采集模块用的是同一份登记表
    src = (REPO / "server" / "market.py").read_text(encoding="utf-8")
    for banned in ("import fetch_macro", "import tushare_api", "import pandas", "import em_api", "from fetch_macro",
                   "sys.path.insert"):
        assert banned not in src, banned


def test_macro_defs_is_loaded_by_file_path_when_the_data_page_is_first(tmp_path, monkeypatch):
    """_macro_defs() 的「按文件路径加载」那条分支(限时复核 N2: 它原先没有任何用例走到)。服务进程里数据管理页多半是
    第一个要用登记表的 — server/macro.py 要到宏观页的请求里才被导入; 而 pytest 进程里 conftest 早已按名字导入过,
    所以这里先把它从 sys.modules 里拿掉"""
    monkeypatch.delitem(sys.modules, "macro_defs")
    path_before = list(sys.path)
    MD2 = market._macro_defs()
    assert len(MD2.SERIES) == 31 and Path(MD2.__file__).resolve() == (CORE / "macro_defs.py").resolve()
    assert sys.path == path_before and sys.modules["macro_defs"] is MD2      # 不动模块搜索路径; 登记进 sys.modules
    assert market._macro_defs() is MD2 and market._macro_defs() is not MD   # 第二次用已经加载好的; 与按名字导入的不是同一个对象
    # 加载失败(文件损坏、正被改写): 报错, 且不把半成品留在 sys.modules 里 — 下一次重新加载, 不是一直返回坏模块
    monkeypatch.setattr(market, "CORE", tmp_path)
    (tmp_path / "macro_defs.py").write_text("SERIES = {}\nraise ImportError('文件正被改写')\n", encoding="utf-8")
    monkeypatch.delitem(sys.modules, "macro_defs")
    with pytest.raises(ImportError):
        market._macro_defs()
    assert "macro_defs" not in sys.modules
    (tmp_path / "macro_defs.py").write_text("SERIES = {'x': 1}\n", encoding="utf-8")
    assert market._macro_defs().SERIES == {"x": 1}


def test_data_page_lists_the_macro_row(server_app, dbs, monkeypatch):
    """接口层面: /admin/api/datasets 的清单里有宏观那一行(数据管理页按 code 把它接到补全行上)"""
    monkeypatch.setattr(market, "_today", lambda: TODAY)
    _seed(dbs["macro"], _fresh())
    r = server_app["client"].get("/admin/api/datasets")
    assert r.status_code == 200
    row = next(x for x in r.get_json()["datasets"] if x["code"] == "macro")
    assert row["db"] == "macro.db" and row["health"] == "ok"
