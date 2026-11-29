# -*- coding: utf-8 -*-
"""宏观策略页 · 接口层(server/macro.py 的 GDP / 巴菲特指标 / 总览, docs/开发计划-宏观策略页.md 第 3.2 节)

① 滚动 4 季 GDP 读 macro.db, 页面请求不再调接口; 采用哪个季度按公布时间算;
② 巴菲特指标: 输出结构不变(简报、行为因子在用), 分母换成滚动四季 GDP, 库里没有时回落手填年度值;
③ 总览: 序列清单、时间窗口、最新值 / 上一期 / 分位、派生序列(中美利差 / 股债利差 / M1−M2 / 社融存量同比)、
   全A估值的单位换算、没有数据时的样子;
④ 接口: 参数校验、库不存在也正常返回。
全部用临时库; ① 里把 tushare 客户端换成「一调用就失败」的桩。"""
import sqlite3
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))

import fetch_macro as FM  # noqa: E402
import macro_defs as MD  # noqa: E402
import tushare_api as T  # noqa: E402
from server import macro as MC  # noqa: E402

TODAY = "2026-11-29"
DAYS = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-02", "2026-11-27")]
N = len(DAYS)
US_MISSING = DAYS[-2]                               # 美国休市、A 股开市的一天
MONTHS = [d.strftime("%Y-%m-%d") for d in pd.date_range("2023-01-31", "2026-10-31", freq="ME")]
NM = len(MONTHS)
CN10Y = [(d, round(3.0 - i * 0.001, 4)) for i, d in enumerate(DAYS)]          # 一路下行到约 1.6
US10Y = [(d, round(4.0 - i * 0.0005, 4)) for i, d in enumerate(DAYS) if d != US_MISSING]
M1 = [(d, round(4.0 - k * 0.01, 2)) for k, d in enumerate(MONTHS)]
M2 = [(d, 7.0) for d in MONTHS]
SF = [(d, 100.0 + k) for k, d in enumerate(MONTHS)]                            # 社融存量(万亿元)
GDP_TTM = [(MD.quarter_end(2024, q), 120.0 + 2 * (q - 1)) for q in (1, 2, 3, 4)] + [
    (MD.quarter_end(2025, q), 128.0 + 2 * (q - 1)) for q in (1, 2, 3, 4)] + [
    (MD.quarter_end(2026, q), 146.0 + 2 * (q - 1)) for q in (1, 2, 3)]
PE = [(d, round(15.0 - i * 0.001, 4)) for i, d in enumerate(DAYS)]
MV = [(d, 1_000_000.0 + i * 100) for i, d in enumerate(DAYS)]                  # 亿元


@pytest.fixture()
def no_api(monkeypatch):
    """tushare 客户端一调用就失败: 这些函数都只该读库"""
    def boom(*a, **k):
        raise AssertionError("不该调接口")
    monkeypatch.setattr(T, "call", boom)
    monkeypatch.setattr(T, "has_token", boom)


@pytest.fixture()
def mdb(tmp_path):
    """临时宏观库: 表已建, 没有数据"""
    return tmp_path / "macro.db"


def _fill_macro(path, series):
    con = FM.connect(path)
    con.executemany("INSERT INTO macro_data VALUES(?,?,?)",
                    [(c, d, v) for c, pts in series.items() for d, v in pts])
    con.commit()
    con.close()
    return path


def _fill_sent(tmp_path):
    """临时行情库: 只有全A估值表"""
    path = tmp_path / "sentiment.db"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE mkt_val_daily(date TEXT PRIMARY KEY, alla_pe REAL, alla_pb REAL, pe300 REAL, mv_total REAL)")
    con.executemany("INSERT INTO mkt_val_daily VALUES(?,?,?,?,?)",
                    [(d, pe, 1.5, 12.0, mv) for (d, pe), (_d, mv) in zip(PE, MV)])
    con.commit()
    con.close()
    return path


def _share(values, v):
    """v 在 values 里「小于等于它的占比」(%), 用最朴素的数数法"""
    return round(sum(1 for x in values if x <= v) / len(values) * 100, 1)


# ════════════ ① 滚动四季 GDP: 读库、采用哪个季度 ════════════

def test_gdp_ttm_is_read_from_the_database_without_calling_the_api(mdb, tmp_path, no_api):
    assert MC._load_gdp_ttm(tmp_path / "none.db") == {}          # 库不存在
    assert MC._load_gdp_ttm(mdb) == {}                           # 表还没有数据
    _fill_macro(mdb, {"gdp_ttm": GDP_TTM + [("不是日期", 1.0)]})
    assert MC._load_gdp_ttm(mdb) == TTM_OF
    # 库里有表但没有这一列(别的库): 当作没有
    other = tmp_path / "other.db"
    sqlite3.connect(str(other)).close()
    assert MC._load_gdp_ttm(other) == {}


TTM_OF = {MD.parse_quarter(f"{d[:4]}Q{(int(d[5:7]) - 1) // 3 + 1}"): v for d, v in GDP_TTM}   # (年, 季) → 滚动 GDP


@pytest.mark.parametrize("day, want", [
    ("2026-01-10", (2025, 3)), ("2026-01-24", (2025, 3)),        # 2025 年的年度数据 1 月下旬才公布
    ("2026-01-25", (2025, 4)), ("2026-04-24", (2025, 4)),
    ("2026-04-25", (2026, 1)), ("2026-07-25", (2026, 2)),
    ("2026-10-25", (2026, 3)), ("2026-11-27", (2026, 3)),
])
def test_which_gdp_quarter_a_date_uses(mdb, no_api, day, want):
    _fill_macro(mdb, {"gdp_ttm": GDP_TTM})
    yq, v = MC._gdp_ttm_pick(day, MC._load_gdp_ttm(mdb))
    assert yq == want and v == TTM_OF[want]
    assert MC._gdp_ttm_for(day, MC._load_gdp_ttm(mdb)) == v


def test_gdp_quarter_falls_back_to_an_earlier_one(tmp_path, no_api):
    """该用的那一季库里还没有(早年数据缺、或那一季取数失败): 往前找最近一个有数的; 一个都没有返回空"""
    assert MC._gdp_ttm_pick("2026-11-27", {}) == (None, None) and MC._gdp_ttm_for("2026-11-27", {}) is None
    assert MC._gdp_ttm_for("2026-11-27", MC._load_gdp_ttm(tmp_path / "none.db")) is None   # 库不存在
    ttm = {(2025, 2): 130.0, (2024, 1): 120.0}
    assert MC._gdp_ttm_pick("2026-11-27", ttm) == ((2025, 2), 130.0)
    assert MC._gdp_ttm_pick("2028-11-27", ttm) == (None, None)     # 隔了太多季(超过 12 个), 不认
    assert MC._gdp_ttm_pick("2026-12-01", {(2026, 3): 140.0}) == ((2026, 3), 140.0)


# ════════════ ② 巴菲特指标 ════════════

def _sent_with_mv(tmp_path, rows):
    path = tmp_path / "sentiment.db"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE mkt_val_daily(date TEXT PRIMARY KEY, mv_total REAL)")
    con.executemany("INSERT INTO mkt_val_daily VALUES(?,?)", rows)
    con.commit()
    con.close()
    return path


def test_buffett_falls_back_to_the_manual_annual_gdp(tmp_path, mdb, no_api):
    """macro.db 里没有滚动四季 GDP: 分母用手填的上一年度值(原先的行为), latest 里写明是年度口径"""
    sent = _sent_with_mv(tmp_path, [("2026-01-05", 1000000.0), ("2026-06-30", 1250000.0), ("2026-10-27", 1100000.0)])
    r = MC.buffett(path_sentiment=sent, path_macro=mdb)
    assert [(x["date"], x["ratio"], x["gdp_year"]) for x in r["series"]] == [
        ("2026-01-05", 71.4, 2025), ("2026-06-30", 89.3, 2025), ("2026-10-27", 78.6, 2025)]   # ÷ 140 万亿
    assert [x["mv_yi"] for x in r["series"]] == [1000000.0, 1250000.0, 1100000.0]
    L = r["latest"]
    assert L["date"] == "2026-10-27" and L["ratio"] == 78.6 and L["pct_all"] == 66.7 and L["pct_5y"] == 66.7
    assert L["gdp_ttm"] is None and L["gdp_quarter"] is None      # 年度口径: 页面标题里写「对比 2025 年 GDP」
    assert MC.buffett(path_sentiment=tmp_path / "none.db", path_macro=mdb) == {"series": [], "latest": None}


def test_buffett_uses_rolling_four_quarter_gdp(tmp_path, mdb, no_api):
    """分母 = 截至该日已公布的最近一个季度的滚动四季 GDP(比上一年度的手填值更贴近当下);
    各用到的季度按公布时间走"""
    _fill_macro(mdb, {"gdp_ttm": GDP_TTM})
    # 总市值(亿) = 滚动 GDP(万亿) × 1e4 × 倍数: 五个日子分别用到 2025Q3 / 2025Q4 / 2026Q1 / 2026Q2 / 2026Q3
    sent = _sent_with_mv(tmp_path, [("2026-01-10", 1320000.0), ("2026-01-25", 1206000.0), ("2026-05-06", 1606000.0),
                                    ("2026-08-03", 1480000.0), ("2026-11-27", 1350000.0)])
    r = MC.buffett(path_sentiment=sent, path_macro=mdb)
    assert [(x["date"], x["ratio"]) for x in r["series"]] == [
        ("2026-01-10", 100.0),        # ÷ 132 万亿(2025Q3); 用上一年度的手填值该是 94.3
        ("2026-01-25", 90.0),         # ÷ 134 万亿(2025Q4); 手填值 86.1
        ("2026-05-06", 110.0),        # ÷ 146 万亿(2026Q1); 手填值 114.7
        ("2026-08-03", 100.0),        # ÷ 148 万亿(2026Q2); 手填值 105.7
        ("2026-11-27", 90.0)]         # ÷ 150 万亿(2026Q3); 手填值 96.4
    assert r["latest"]["gdp_ttm"] == 150.0 and r["latest"]["gdp_quarter"] == "2026Q3"
    assert r["latest"]["pct_all"] == 40.0 and r["latest"]["pct_5y"] == 40.0   # 90 在 100 / 90 / 110 / 100 / 90 里: 2/5 的日子不高于它


def test_buffett_output_shape_is_unchanged(tmp_path, mdb, no_api):
    """简报(core/briefing.py)与行为因子(core/behavior.py)在用这两个返回值: 结构不能变, 只多不少"""
    _fill_macro(mdb, {"gdp_ttm": GDP_TTM})
    sent = _sent_with_mv(tmp_path, [("2026-01-05", 1000000.0), ("2026-11-27", 1100000.0)])
    r = MC.buffett(path_sentiment=sent, path_macro=mdb)
    assert set(r) == {"series", "latest"}
    assert all(set(x) == {"date", "mv_yi", "gdp_year", "ratio"} for x in r["series"])
    assert set(r["latest"]) >= {"date", "mv_yi", "gdp_year", "ratio", "pct_all", "pct_5y"}


# ════════════ ③ 总览 ════════════

def _world(tmp_path):
    macro = _fill_macro(tmp_path / "macro.db", {"cn10y": CN10Y, "us10y": US10Y, "m1_yoy": M1, "m2_yoy": M2,
                                                "sf_stock": SF, "gdp_ttm": GDP_TTM})
    return macro, _fill_sent(tmp_path)


def test_overview_lists_every_series_with_its_latest_value(tmp_path):
    macro, sent = _world(tmp_path)
    o = MC.overview(5, path_macro=macro, path_sentiment=sent, today=TODAY)
    assert (o["years"], o["today"]) == (5, TODAY)
    assert list(o["series"]) == list(MD.SERIES) + list(MC._VAL_COLS) + list(MC._DERIVED)   # 顺序 = 登记表 → 估值 → 派生
    s = o["series"]
    cn = s["cn10y"]
    assert (cn["name"], cn["short"], cn["unit"], cn["decimals"], cn["freq"], cn["source"]) == (
        "中国国债收益率·10年期", "中国10年", "%", 2, "D", "东财数据中心")
    assert cn["n"] == N and cn["points"] == [[d, v] for d, v in CN10Y]                      # 数据从 2024 年起, 全在窗口里
    assert cn["latest"] == {"date": DAYS[-1], "value": CN10Y[-1][1], "prev": CN10Y[-2][1], "prev_date": DAYS[-2],
                            "pct_all": 0.1, "pct_5y": 0.1}                                 # 一路下行: 最新值是全史最低, 分位贴着 0
    assert cn["latest"]["pct_all"] == _share([v for _d, v in CN10Y], CN10Y[-1][1]) == round(100 / N, 1)
    assert s["us10y"]["latest"]["prev_date"] == DAYS[-3]                                   # 美国休市那天没有值
    m1 = s["m1_yoy"]["latest"]
    assert (m1["date"], m1["value"], m1["prev"], m1["prev_date"]) == (MONTHS[-1], M1[-1][1], M1[-2][1], MONTHS[-2])
    assert m1["pct_all"] == _share([v for _d, v in M1], M1[-1][1]) == round(100 / NM, 1)
    assert s["gdp_ttm"]["latest"]["value"] == 150.0 and s["sf_stock"]["latest"]["pct_all"] == 100.0   # 一路上行: 分位贴着 100
    # 全史分位在全部历史上算; 近 5 年只看「以最新一期为基准往前 1826 天」里的观测值(这里近六年, 两口径不同)。
    # 期望值用最朴素的数数法独立算
    vals = [(i * 37) % 199 + 1.0 for i in range(1500)]                   # 互不相同的伪随机序列
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=TODAY, periods=1500)]
    big = _fill_macro(tmp_path / "big.db", {"cn2y": list(zip(dates, vals))})
    for years in (0, 5, 10):
        L = MC.overview(years, path_macro=big, path_sentiment=tmp_path / "none.db", today=TODAY)["series"]["cn2y"]["latest"]
        assert L["value"] == vals[-1] and L["prev"] == vals[-2] and L["date"] == dates[-1]
        assert L["pct_all"] == _share(vals, vals[-1])
        assert L["pct_5y"] == _share([v for d, v in zip(dates, vals) if d >= "2021-11-29"], vals[-1])
    o = MC.overview(5, path_macro=big, path_sentiment=tmp_path / "none.db", today=TODAY)["series"]["cn2y"]
    assert o["n"] == 1500 and o["points"] == [[d, v] for d, v in zip(dates, vals) if d >= "2021-11-29"]


def test_overview_window(tmp_path):
    macro, sent = _world(tmp_path)
    o = MC.overview(2, path_macro=macro, path_sentiment=sent, today=TODAY)
    assert [d for d, _v in o["series"]["cn10y"]["points"]] == [d for d in DAYS if d >= "2024-11-29"]   # 两年 = 730 天
    assert o["series"]["cn10y"]["n"] == N                                                   # n 仍是全史的点数
    assert o["series"]["m1_yoy"]["latest"]["pct_all"] == _share([v for _d, v in M1], M1[-1][1])   # 分位仍按全史算
    assert [d for d, _v in o["series"]["m1_yoy"]["points"]] == MONTHS[-24:]                   # 2024-11 ~ 2026-10
    for years, first in ((3, "2023-11-29"), (5, "2021-11-29"), (10, "2016-11-28"), (0, DAYS[0])):
        o = MC.overview(years, path_macro=macro, path_sentiment=sent, today=TODAY)
        assert (o["series"]["cn10y"]["points"][0][0], len(o["series"]["cn10y"]["points"])) == (
            DAYS[0] if first < DAYS[0] else first, sum(d >= first for d in DAYS)), years


def test_overview_derived_series(tmp_path):
    """派生序列在服务端现算: 两条序列在同一天的差(一边缺的日子不出)、股债利差、月频的同比(第一年出不来)"""
    macro, sent = _world(tmp_path)
    s = MC.overview(5, path_macro=macro, path_sentiment=sent, today=TODAY)["series"]
    us = dict(US10Y)
    assert s["spread10y"]["points"] == [[d, round(v - us[d], 4)] for d, v in CN10Y if d in us]
    assert s["spread10y"]["n"] == N - 1 and US_MISSING not in [p[0] for p in s["spread10y"]["points"]]
    assert s["spread10y"]["latest"]["date"] == DAYS[-1]
    assert (s["spread10y"]["name"], s["spread10y"]["unit"], s["spread10y"]["source"]) == (
        "中美10年期国债利差(中国 − 美国)", "%", "本系统计算")
    us2 = [(d, round(3.0 - i * 0.0007, 4)) for i, d in enumerate(DAYS)]              # 美国 2 年期: 全部日子都有
    _fill_macro(tmp_path / "m2.db", {"us10y": US10Y, "us2y": us2})
    assert MC.overview(5, path_macro=tmp_path / "m2.db", path_sentiment=tmp_path / "none.db",
                       today=TODAY)["series"]["us_term"]["points"] == [
        [d, round(us[d] - u2, 4)] for d, u2 in us2 if d in us]
    cn = dict(CN10Y)
    assert s["erp"]["points"] == [[d, round(100.0 / pe - cn[d], 4)] for d, pe in PE]
    assert s["erp"]["decimals"] == 2 and s["erp"]["freq"] == "D"
    m2 = dict(M2)
    assert s["m1_m2"]["points"] == [[d, round(v - m2[d], 4)] for d, v in M1]
    assert s["m1_m2"]["latest"]["value"] == round(M1[-1][1] - 7.0, 4) and s["m1_m2"]["unit"] == "pp"
    by_m = {d[:7]: v for d, v in SF}
    want = [[d, round((v / by_m[f"{int(d[:4]) - 1}{d[4:7]}"] - 1) * 100, 2)] for d, v in SF if f"{int(d[:4]) - 1}{d[4:7]}" in by_m]
    assert s["sf_stock_yoy"]["points"] == want and len(want) == NM - 12
    assert s["sf_stock_yoy"]["latest"]["value"] == round(((100 + NM - 1) / (100 + NM - 13) - 1) * 100, 2)


def test_overview_valuation_series_and_units(tmp_path):
    macro, sent = _world(tmp_path)
    s = MC.overview(5, path_macro=macro, path_sentiment=sent, today=TODAY)["series"]
    assert s["pe_all"]["points"] == [[d, v] for d, v in PE] and s["pe_all"]["source"] == "行情库"
    assert s["pb_all"]["points"] == [[d, 1.5] for d in DAYS] and s["pe300"]["n"] == N
    assert s["mv_total"]["unit"] == "万亿元" and s["mv_total"]["points"][-1] == [DAYS[-1], round(MV[-1][1] * 1e-4, 6)]
    assert s["mv_total"]["latest"]["value"] == round(MV[-1][1] * 1e-4, 6)


def test_overview_without_data(tmp_path):
    """库不存在 / 表是空的: 序列清单照旧, 点是空的、latest 为 None(页面据此显示暂无数据)"""
    for macro in (tmp_path / "none.db", _fill_macro(tmp_path / "empty.db", {})):
        o = MC.overview(5, path_macro=macro, path_sentiment=tmp_path / "none2.db", today=TODAY)
        assert len(o["series"]) == len(MD.SERIES) + len(MC._VAL_COLS) + len(MC._DERIVED) == 40
        assert all(s["points"] == [] and s["latest"] is None and s["n"] == 0 for s in o["series"].values())
        assert o["series"]["cn10y"]["name"] == "中国国债收益率·10年期" and o["series"]["erp"]["unit"] == "%"
        # 派生序列的频率跟着它们的来源走: 页面据此决定「变化」说成基点(日频的利率)还是百分点(同比)
        assert {c: s["freq"] for c, s in o["series"].items() if c in MC._DERIVED} == {
            "spread10y": "D", "us_term": "D", "erp": "D", "m1_m2": "M", "sf_stock_yoy": "M"}
        assert all(s["code"] == c for c, s in o["series"].items())


# ════════════ ④ 接口 ════════════

@pytest.fixture()
def isolated(server_app, tmp_path, monkeypatch, no_api):
    """接口测试用: 宏观库指向临时目录(库不存在), 行情库的目录也指过去(接口不带路径, 按 MC.CORE 找库)"""
    core = tmp_path / "core"
    (core / "data").mkdir(parents=True)
    monkeypatch.setattr(MC, "CORE", core)
    monkeypatch.setattr(MC, "MACRO_DB", core / "data" / "macro.db")
    return server_app["client"]


def test_overview_api(isolated):
    c = isolated
    r = c.get("/admin/api/macro/overview?years=5")                  # 两个库都不存在: 接口照常返回
    assert r.status_code == 200
    j = r.get_json()
    assert j["years"] == 5 and set(j["series"]) == set(MD.SERIES) | set(MC._VAL_COLS) | set(MC._DERIVED)   # 键是排过序的
    assert all(s["points"] == [] and s["latest"] is None for s in j["series"].values())
    assert c.get("/admin/api/macro/overview").get_json()["years"] == 5           # 不带参数 = 近 5 年
    for y in ("3", "10", "0"):
        assert c.get(f"/admin/api/macro/overview?years={y}").get_json()["years"] == int(y)
    for y in ("", "x", "1", "-1", "5.0", "05"):
        assert c.get(f"/admin/api/macro/overview?years={y}").status_code == 400, y


def test_buffett_api_does_not_call_the_api(isolated):
    r = isolated.get("/admin/api/macro/buffett")
    assert r.status_code == 200 and r.get_json() == {"series": [], "latest": None}
