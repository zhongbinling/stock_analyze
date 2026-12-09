# -*- coding: utf-8 -*-
"""P4 技术债: SCAN_DS单点/ETF并行/GDP TTM/float_date分片"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))


# ── ① SCAN_DS服务端单点 ──

def test_repair_ds_authoritative():
    """_REPAIR_DS含calendar(完整), data_page注入repair_ds_json"""
    from server import market
    assert "calendar" in market._REPAIR_DS
    src = (REPO / "server" / "routes_admin.py").read_text(encoding="utf-8")
    assert "repair_ds_json" in src
    html = (REPO / "server" / "templates" / "admin" / "data.html").read_text(encoding="utf-8")
    assert "repair_ds_json | safe" in html  # P4①r: |safe必须(防auto-escape)
    assert "BF_ROWS.forEach(r => { if (r.asset) SCAN_DS[r.asset] = r.ds; });" not in html


def test_data_page_injects_scan_ds(server_app):
    r = server_app["client"].get("/admin/data")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'const SCAN_DS = {' in body
    assert '"calendar"' in body or "'calendar'" in body


# ── ③ ETF昨日曲线并行化 ──

def test_yday_etf_parallel(tmp_path, monkeypatch):
    """并行拉取后曲线正确(锚定+单调)。前一交易日没有存档才走这条路; 行情库是临时目录里自己建的(以前读的是生产库)。
    前一交易日由行情库的交易日历给(10-31 是周六, 它的前一交易日是 10-30)"""
    from server import rt
    from fetch_etf import ETF_INDEXES
    import sqlite3
    codes = tuple(sorted(f"{c[-2:].lower()}{c[:6]}" for c in ETF_INDEXES))
    core = tmp_path / "c"
    (core / "data").mkdir(parents=True)
    monkeypatch.setattr(rt, "CORE", core)
    c = sqlite3.connect(str(core / "data" / "sentiment.db"))
    c.execute("CREATE TABLE etf_daily(code TEXT, date TEXT, amount REAL)")
    c.executemany("INSERT INTO etf_daily VALUES(?,'2026-10-30', 5.0e6)", [(x,) for x in ETF_INDEXES])
    c.execute("CREATE TABLE calendar(cal_date TEXT PRIMARY KEY, is_open INTEGER, pretrade_date TEXT)")
    c.executemany("INSERT INTO calendar VALUES(?, 1, ?)", [("20261029", "20261028"), ("20261030", "20261029"), ("20261102", "20261030")])
    c.commit(); c.close()
    monkeypatch.setattr(rt, "RT_DB", tmp_path / "rt.db")
    monkeypatch.setattr(rt, "_yday_etf_curve_cache", {})
    # mkline格式: bars = [[YYYYMMDDHHMM, open, close, high, low, vol], ...]
    bars = [["202610300930", "1", "1", "1", "1", "100"],
            ["202610300931", "1", "1", "1", "1", "200"],
            ["202610301500", "1", "1", "1", "1", "300"]]
    body = json.dumps({"data": {code: {"m1": bars} for code in codes}})
    monkeypatch.setattr(rt, "_mkline", lambda code="sh000001", n=640:
                        json.loads(body)["data"].get(code, {}).get("m1", []))
    monkeypatch.setattr(rt, "_mkline_cache", {})
    r = rt._yday_etf_curve("2026-10-31")
    assert r is not None and r["src"] == "mkline" and r["anchor"] == "official" and r["total_yi"] == 400.0   # 8 只 × 50 亿
    vals = list(r["points"].values())
    assert vals == sorted(vals)


# ── ④ GDP TTM ──

def test_gdp_ttm_from_database(server_app, tmp_path):
    """滚动 4 季 GDP 读 macro.db 的 gdp_ttm 序列(更新链每天维护), 不在页面请求里调接口 —
    原先 _load_gdp_ttm() 现调 tushare, 本机连不上 tushare.pro 时页面要等接口超时。哪些日期用哪个季度、
    回落手填年度值, 见 tests/test_macro_server.py"""
    from server import macro
    import sqlite3
    assert macro._load_gdp_ttm(tmp_path / "none.db") == {}
    db = tmp_path / "macro.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE macro_data(code TEXT, date TEXT, value REAL)")
    con.executemany("INSERT INTO macro_data VALUES('gdp_ttm', ?, ?)",
                    [("2025-09-30", 138.75), ("2025-12-31", 140.19), ("2026-09-30", 145.9)])
    con.commit()
    con.close()
    ttm = macro._load_gdp_ttm(db)
    assert ttm == {(2025, 3): 138.75, (2025, 4): 140.19, (2026, 3): 145.9}
    assert macro._gdp_ttm_for("2026-10-30", ttm) == 145.9     # 10 月 25 日起用三季度
    assert macro._gdp_ttm_for("2026-05-06", ttm) == 140.19    # 2026Q1 库里没有: 往前找到上年四季度
    assert macro._gdp_ttm_for("2026-10-30", macro._load_gdp_ttm(tmp_path / "none.db")) is None  # 没有数据 → 回落 GDP_ANNUAL


def test_buffett_uses_ttm():
    """buffett()源码含TTM优先调用"""
    src = (REPO / "server" / "macro.py").read_text(encoding="utf-8")
    assert "_gdp_ttm_for(d, ttm) or _gdp_for" in src
    assert "T.call(" not in src and "import tushare_api" not in src   # 只读库, 不在请求里调接口


# ── ② float_date分片 ──

def test_float_date_split_function_exists():
    """float_date分片函数存在且被极端日调用"""
    src = (CORE / "fetch_float.py").read_text(encoding="utf-8")
    assert "_pull_by_float_date" in src
    assert "float_date分片" in src
