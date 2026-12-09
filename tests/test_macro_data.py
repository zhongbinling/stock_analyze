# -*- coding: utf-8 -*-
"""宏观策略页 · 数据层(core/macro_defs.py + core/fetch_macro.py, docs/开发计划-宏观策略页.md 第 3.1 节)

① 登记表自身是自洽的(每个序列恰好属于一个数据源, 起点与频率对得上), 环比上限不拦真实的最大变化;
② 日期 / 期间换算、GDP 采用哪个季度、健康度;
③ GDP: 累计值 → 单季 → 连续四季之和;
④ 入库前的两道闸: 值域、环比(毛刺丢掉、新水平被证实后整体放行、不留空洞);
⑤ 采集: 各数据源的解析、日增从哪里取起、停更后日增与全量结果一致、单个数据源失败互不影响、不写坏数据、限频重试。
全部用替身接口与临时库, 不调真实接口、不碰生产的 macro.db。期望值都由假数据按公式独立算出来。"""
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))

import fetch_macro as FM  # noqa: E402
import macro_defs as MD  # noqa: E402

TODAY = "2026-11-29"                       # 周日


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """临时库; 默认路径也指过去(命令行入口用的是它)"""
    path = tmp_path / "macro.db"
    monkeypatch.setattr(FM, "DB_PATH", path)
    return path


# ════════════ ① 登记表 ════════════

def test_registry_is_self_consistent():
    codes = list(MD.SERIES)
    assert len(codes) == len(set(codes)) == 31
    assert sorted(MD.SOURCE_OF) == sorted(codes)                 # 每个序列恰好属于一个数据源
    for code, key in MD.SOURCE_OF.items():
        assert code in MD.SOURCES[key][1] and MD.SOURCES[key][0]
    for s in MD.SERIES.values():
        assert s.freq in (MD.D, MD.M, MD.Q) and s.name and s.short and s.source
        assert s.lo < s.hi and 0 <= s.decimals <= 4
        if s.freq == MD.D:
            assert MD.ymd_to_iso(s.since.replace("-", "")) == s.since
        elif s.freq == MD.M:
            assert MD.month_end(s.since)
        else:
            assert MD.parse_quarter(s.since)
        assert 0 < s.jump < 1 or s.jump == 0
        assert len(s.stale) in (0, 2)
    assert set(MD.MONTHLY_SOURCES) <= set(MD.SOURCES)
    for key in MD.MONTHLY_SOURCES:                               # 「月频数据源」里确实都是月频序列
        assert all(MD.SERIES[c].freq == MD.M for c in MD.SOURCES[key][1])
    assert set(FM.FETCH) == set(MD.SOURCES)                      # 每个数据源都有取数函数


def test_jump_limits_are_above_the_largest_real_changes():
    """环比上限要留出余量: 实测过的几个大数(中国 2 年期单日 22%、中国 30 年期单日 22.7%、美国 2 年期在 0.96% 的低位
    单日 +37.5%、沪金 13.2%、INE 原油 16.1%、单季 GDP 三季度 → 四季度 +34%)都不能被自己的上限拦下"""
    big = {"cn2y": (2.2521, 2.7493), "cn30y": (2.7685, 3.3964), "cn5y": (1.8825, 2.0919), "gold": (1161.42, 1008.6),
           "crude": (664.8, 771.8), "gdp_q": (6.4102, 8.5709), "shibor_1y": (4.0874, 3.3213), "usdcnh": (6.2145, 6.3866),
           "cn10y": (4.7165, 5.2506), "us2y": (0.96, 1.32), "us10y": (0.54, 0.76)}
    for code, (a, b) in big.items():
        ok, bad, _m = MD.check_rows(MD.SERIES[code], [("2026-11-26", a), ("2026-11-27", b)], None, TODAY)
        assert bad == [] and len(ok) == 2, (code, bad)


def test_jump_guard_is_effective_at_current_rate_levels():
    """环比闸在现在的利率水平上也要管用: 中国 10 年期在 1.2%, 单日 +0.40 个百分点(33%)要拦下等证实。
    绝对下限是 0.5 个百分点的话这一天会被放过(下限是给美国国债在 0.1% ~ 1% 的低位用的, 那里单日 +40% 是常事)"""
    cn = MD.SERIES["cn10y"]
    assert cn.jump == 0.3 and cn.jump_abs == 0.3 and MD.SERIES["us2y"].jump_abs == 0.5
    ok, bad, _m = MD.check_rows(cn, [("2026-11-26", 1.2), ("2026-11-27", 1.6)], None, TODAY)
    assert ok == [("2026-11-26", 1.2)] and bad == [("2026-11-27", 1.6, "环比跳变")]
    ok, bad, _m = MD.check_rows(MD.SERIES["us2y"], [("2026-11-26", 0.12), ("2026-11-27", 0.17)], None, TODAY)
    assert len(ok) == 2 and bad == []                            # 美国 2 年期 +42%: 才 0.05 个百分点, 不算跳变


# ════════════ ② 日期 / 期间 / 健康度 ════════════

def test_date_helpers():
    assert MD.ymd_to_iso("20261127") == "2026-11-27"
    assert MD.ymd_to_iso("20261132") is None and MD.ymd_to_iso("2026-11-27") is None
    assert MD.ymd_to_iso(None) is None and MD.ymd_to_iso("") is None
    assert MD.month_end("202402") == "2024-02-29" and MD.month_end("202602") == "2026-02-28"
    assert MD.month_end("202612") == "2026-12-31"
    assert MD.month_end("202613") is None and MD.month_end("2026") is None and MD.month_end(None) is None
    assert MD.month_shift("202601", -2) == "202511" and MD.month_shift("202612", 1) == "202701"
    assert MD.month_shift("202501", -12) == "202401"
    assert MD.months_between("202611", "202610") == 1 and MD.months_between("202701", "202611") == 2
    assert MD.quarter_end(2026, 3) == "2026-09-30" and MD.quarter_end(2024, 1) == "2024-03-31"
    assert MD.parse_quarter("2026Q3") == (2026, 3) and MD.parse_quarter("2026Q5") is None
    assert MD.parse_quarter("20263") is None and MD.parse_quarter(None) is None
    assert MD.days_between("2026-11-29", "2026-11-27") == 2 and MD.days_between("x", "2026-11-27") is None
    assert MD.shift_iso("2026-11-17", 10) == "2026-11-27" and MD.shift_iso("2026-03-01", -1) == "2026-02-28"


@pytest.mark.parametrize("day, want", [
    ("2026-01-10", (2025, 3)), ("2026-01-24", (2025, 3)),       # 年度数据 1 月中下旬才公布
    ("2026-01-25", (2025, 4)), ("2026-04-24", (2025, 4)),
    ("2026-04-25", (2026, 1)), ("2026-07-24", (2026, 1)),
    ("2026-07-25", (2026, 2)), ("2026-10-24", (2026, 2)),
    ("2026-10-25", (2026, 3)), ("2026-12-31", (2026, 3)),
])
def test_usable_gdp_quarter(day, want):
    assert MD.usable_gdp_quarter(day) == want


def test_staleness():
    s = MD.SERIES
    # 日频: 距最新一期 10 天以内正常, 30 天以内落后, 再久异常; 库里没有数据是 none
    assert MD.staleness(s["cn10y"], "2026-11-27", TODAY) == "ok"
    assert MD.staleness(s["cn10y"], "2026-11-19", TODAY) == "ok"      # 10 天
    assert MD.staleness(s["cn10y"], "2026-11-18", TODAY) == "warn"
    assert MD.staleness(s["cn10y"], "2026-10-30", TODAY) == "warn"   # 30 天
    assert MD.staleness(s["cn10y"], "2026-10-29", TODAY) == "bad"
    assert MD.staleness(s["cn10y"], None, TODAY) == "none"
    assert MD.staleness(s["cn10y"], "不是日期", TODAY) == "bad"
    # LPR 每月 20 日发布: 9 天前的那期就是最新的, 到月底(隔了一个月)也不能报落后
    assert MD.staleness(s["lpr_1y"], "2026-11-20", TODAY) == "ok"
    assert MD.staleness(s["lpr_1y"], "2026-10-20", TODAY) == "ok"     # 40 天
    assert MD.staleness(s["lpr_5y"], "2026-10-19", TODAY) == "warn"   # 41 天
    assert MD.staleness(s["lpr_5y"], "2026-08-19", TODAY) == "bad"    # 102 天
    # 月频: 10 月的数据 11 月 16 日起必须有; 11 月 1 ~ 15 日有 9 月的就算跟上
    assert MD.staleness(s["pmi"], "2026-10-31", TODAY) == "ok"
    assert MD.staleness(s["pmi"], "2026-09-30", TODAY) == "warn"      # 11-29 还没有 10 月的
    assert MD.staleness(s["pmi"], "2026-08-31", TODAY) == "bad"
    assert MD.staleness(s["pmi"], "2026-09-30", "2026-11-15") == "ok"
    assert MD.staleness(s["pmi"], "2026-09-30", "2026-11-16") == "warn"
    assert MD.staleness(s["pmi"], "2026-10-31", "2026-12-05") == "ok"   # 12 月上旬: 11 月的还没有也行
    assert MD.staleness(s["pmi"], "2026-09-30", "2026-12-05") == "warn"  # 到 12 月上旬还只有 9 月的: 落后两个月
    assert MD.staleness(s["sf_stock"], "2026-09-30", "2026-11-02") == "ok"
    # 季频(GDP): 10 月 25 日起要有三季度的; 再缺一季异常
    assert MD.staleness(s["gdp_ttm"], "2026-09-30", TODAY) == "ok"
    assert MD.staleness(s["gdp_ttm"], "2026-06-30", "2026-11-05") == "warn"
    assert MD.staleness(s["gdp_ttm"], "2026-06-30", "2026-10-24") == "ok"
    assert MD.staleness(s["gdp_ttm"], "2026-03-31", "2026-11-05") == "bad"
    assert MD.staleness(s["gdp_q"], None, TODAY) == "none"


# ════════════ ③ GDP ════════════

CUM = {  # (年, 季): 累计 GDP(亿元), 官方累计同比
    (2024, 1): (290000.0, 5.1), (2024, 2): (630000.0, 5.0), (2024, 3): (920000.0, 4.8), (2024, 4): (1340000.0, 5.0),
    (2025, 1): (318000.0, 5.4), (2025, 2): (660000.0, 5.3), (2025, 3): (1014000.0, 5.2),
}
GDP_Q = [("2024-03-31", 29.0), ("2024-06-30", 34.0), ("2024-09-30", 29.0), ("2024-12-31", 42.0),
         ("2025-03-31", 31.8), ("2025-06-30", 34.2), ("2025-09-30", 35.4)]           # 万亿
GDP_TTM = [("2024-12-31", 134.0), ("2025-03-31", 136.8), ("2025-06-30", 137.0), ("2025-09-30", 143.4)]
GDP_YOY = [5.1, 5.0, 4.8, 5.0, 5.4, 5.3, 5.2]


def _gdp_rows(cum):
    return [(f"{y}Q{q}", g, yoy) for (y, q), (g, yoy) in cum.items()]


def test_gdp_cumulative_to_single_quarter_and_ttm():
    """cn_gdp 给的是累计值: 先差分成单季, 再取连续 4 个单季之和。行是乱序给进来的"""
    out = MD.gdp_series(list(reversed(_gdp_rows(CUM))), since="2024Q1")
    assert out["gdp_q"] == GDP_Q                              # Q2 = 63 − 29 万亿, Q3 = 92 − 63 …
    assert out["gdp_ttm"] == GDP_TTM                          # 滚动四季: 2024Q4 起才有连续的四季
    assert out["gdp_yoy"] == [(d, v) for (d, _v), v in zip(GDP_Q, GDP_YOY)]


def test_gdp_missing_quarter_and_odd_rows():
    """缺了一季的累计值: 那一季的单季算不出来, 之后三季的滚动四季也不出; 累计同比有数的季度都出;
    只有 Q4 的年份(早年)不出单季; 认不出的季度、空值都各自处理; since 之前的不要"""
    cum = {(2023, 4): (1290000.0, 5.2), (2024, 1): (290000.0, 5.1), (2024, 3): (920000.0, 4.8),
           (2024, 4): (1340000.0, 5.0), (2025, 1): (318000.0, None)}
    out = MD.gdp_series(_gdp_rows(cum) + [("2025Q2", None, 5.0), ("abcd", 1.0, None)])
    assert out["gdp_q"] == [("2024-03-31", 29.0), ("2024-12-31", 42.0), ("2025-03-31", 31.8)]
    assert out["gdp_ttm"] == []                               # 中间缺 2024Q2: 凑不出连续四季
    assert out["gdp_yoy"] == [("2023-12-31", 5.2), ("2024-03-31", 5.1), ("2024-09-30", 4.8), ("2024-12-31", 5.0)]
    assert MD.gdp_series([]) == {"gdp_q": [], "gdp_ttm": [], "gdp_yoy": []}
    only_q4 = MD.gdp_series([("1991Q4", 900.0, 9.0), ("1992Q4", 1000.0, None)])
    assert only_q4 == {"gdp_q": [], "gdp_ttm": [], "gdp_yoy": []}  # 早于 2000Q1 的一律不要
    since = MD.gdp_series(_gdp_rows(CUM), since="2025Q1")
    assert since["gdp_q"] == GDP_Q[4:] and since["gdp_ttm"] == GDP_TTM[1:]
    assert since["gdp_yoy"] == [(d, v) for (d, _v), v in zip(GDP_Q, GDP_YOY)][4:]


def test_gdp_single_quarter_must_be_positive():
    """累计值修订后倒挂(下一季的累计值反而比上一季小): 那一季的单季值不可信, 不出; 滚动四季也绕不开它"""
    cum = dict(CUM)
    cum[(2025, 2)] = (300000.0, 5.3)
    out = MD.gdp_series(_gdp_rows(cum))
    assert out["gdp_q"] == GDP_Q[:5] + [("2025-09-30", 71.4)]       # 2025Q2 = 30 − 31.8 万亿 < 0, 不出;
    #                                                               三季度 = 101.4 − 30 万亿(差分的基准变了, 数大得离谱)
    assert out["gdp_ttm"] == GDP_TTM[:2] and len(out["gdp_yoy"]) == 7


# ════════════ ④ 入库前的检查 ════════════

def test_check_rows_drops_invalid_values():
    s = MD.SERIES["cn10y"]
    rows = [("2026-11-26", 1.5972), ("2026-11-25", "1.65"), ("2026-11-24", None), ("2026-11-23", float("nan")),
            ("2026-11-20", "abc"), ("2026-11-30", 1.7), ("20261127", 1.7), ("2026-02-30", 1.7),
            ("2026-11-19", 9.5), ("2026-11-27", 1.60)]
    ok, bad, moved = MD.check_rows(s, rows, None, TODAY)
    assert ok == [("2026-11-25", 1.65), ("2026-11-26", 1.5972), ("2026-11-27", 1.60)]   # 同一天留最后出现的
    assert [(d, why) for d, _v, why in bad] == [("2026-11-24", "空值"), ("2026-11-23", "空值"),
                                                ("2026-11-20", "空值"),           # 认不出的文字
                                                ("2026-11-30", "未来的日期"),
                                                ("20261127", "日期不对"), ("2026-02-30", "日期不对"),
                                                ("2026-11-19", "超出合理值域")]
    assert moved == 0
    assert MD.check_rows(s, [], None, TODAY) == ([], [], 0)


def _days(n, start="2026-10-01"):
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start, periods=n)]


def test_check_rows_jump_guard_drops_spikes():
    """单日毛刺丢掉, 序列照常接上; 两个连着的毛刺也丢; 与上一个值的间隔太长时不拦; 接近 0 的收益率看绝对变化"""
    s = MD.SERIES["cn10y"]
    ds = _days(6)
    ok, bad, moved = MD.check_rows(s, list(zip(ds, [1.60, 1.61, 4.90, 1.62, 1.63, 1.64])), None, TODAY)
    assert ok == [(ds[0], 1.60), (ds[1], 1.61), (ds[3], 1.62), (ds[4], 1.63), (ds[5], 1.64)]
    assert bad == [(ds[2], 4.90, "环比跳变")] and moved == 0
    ok, bad, moved = MD.check_rows(s, list(zip(ds, [1.60, 4.90, 5.10, 1.62, 1.63, 1.64])), None, TODAY)
    assert ok == [(ds[0], 1.60), (ds[3], 1.62), (ds[4], 1.63), (ds[5], 1.64)]       # 两个连着的毛刺, 第三天回到原水平
    assert bad == [(ds[1], 4.90, "环比跳变"), (ds[2], 5.10, "环比跳变")]
    # 批次的最后一个值是毛刺: 后面还没有值能证实它, 先不写(明天的日增会重拉这十天)
    ok, bad, moved = MD.check_rows(s, list(zip(ds, [1.60, 1.61, 1.62, 1.63, 1.64, 6.0])), None, TODAY)
    assert ok == [(d, v) for d, v in zip(ds[:5], [1.60, 1.61, 1.62, 1.63, 1.64])]
    assert bad == [(ds[5], 6.0, "环比跳变")]
    # 间隔超过 35 天: 新值和旧值差得远是应该的, 不拦
    assert MD.check_rows(s, [("2026-09-01", 1.60), ("2026-11-27", 4.90)], None, TODAY) == (
        [("2026-09-01", 1.60), ("2026-11-27", 4.90)], [], 0)
    # 环比闸从库里的最后一个值比起
    ok, bad, moved = MD.check_rows(s, [("2026-11-26", 1.61), ("2026-11-27", 1.62)], ("2026-11-25", 1.60), TODAY)
    assert ok == [("2026-11-26", 1.61), ("2026-11-27", 1.62)] and bad == []
    ok, bad, moved = MD.check_rows(s, [("2026-11-26", 1.61), ("2026-11-27", 1.62)], ("2026-11-25", 4.9), TODAY)
    assert ok == [] and len(bad) == 2 and moved == 0             # 库里那个值离得远, 两个新值还不够证实新水平
    # 库里最新那一天的值重拉回来变成了面目全非的数(源端的毛刺): 同样要等后面的值证实, 不然不覆盖原来的好值
    assert MD.check_rows(s, [("2026-11-27", 4.9)], ("2026-11-27", 1.6), TODAY) == ([], [("2026-11-27", 4.9, "环比跳变")], 0)
    assert MD.check_rows(s, [("2026-11-27", 1.61)], ("2026-11-27", 1.6), TODAY) == ([("2026-11-27", 1.61)], [], 0)
    # 美国 2 年期在 0.09 的低位涨到 0.15(+67%): 没超过 0.5 个百分点的绝对下限, 不算跳变
    assert MD.check_rows(MD.SERIES["us2y"], [("2021-08-02", 0.09), ("2021-08-03", 0.15)], None, TODAY)[1] == []
    # 没设环比上限的序列(隔夜 Shibor 年末从 0.44 跳到 1.96 是常事)只看值域
    assert MD.check_rows(MD.SERIES["shibor_on"], [("2022-12-29", 0.441), ("2022-12-30", 1.957)], None, TODAY)[1] == []


def test_check_rows_confirms_a_new_level_without_leaving_a_hole():
    """源端换了口径(实测: 社融存量 2017-01 一个月涨 18%; 30 年期国债 2003-11 由 2.75 跳到 4.29):
    新水平被后面连着几个彼此一致的值证实后整体放行, 中间不留空洞"""
    s = MD.SERIES["sf_stock"]                                         # 月频, 上限 15%, 证实要 2 个
    rows = [("2016-11-30", 154.35), ("2016-12-31", 155.99), ("2017-01-31", 184.14), ("2017-02-28", 185.25),
            ("2017-03-31", 187.79), ("2017-04-30", 189.71)]
    assert MD.check_rows(s, rows, ("2016-10-31", 152.43), TODAY) == (rows, [], 2)
    assert MD.check_rows(s, rows[2:3], ("2016-12-31", 155.99), TODAY) == (
        [], [("2017-01-31", 184.14, "环比跳变")], 0)               # 只有一个新值: 还不够证实
    s = MD.SERIES["cn10y"]                                            # 日频, 上限 30%, 证实要 3 个
    ds = _days(5)
    ok, bad, moved = MD.check_rows(s, list(zip(ds, [4.90, 5.00, 5.10, 5.20, 5.30])),
                                   ("2026-09-29", 1.60), TODAY)
    assert ok == [(d, v) for d, v in zip(ds, [4.90, 5.00, 5.10, 5.20, 5.30])]
    assert bad == [] and moved == 3
    ok, bad, moved = MD.check_rows(s, list(zip(ds[:2], [4.90, 5.00])), ("2026-09-29", 1.60), TODAY)
    assert ok == [] and len(bad) == 2 and moved == 0                 # 两个新值还不够: 先都不写


def test_check_rows_first_value_needs_confirmation_too():
    """库里还没有上一个值(全新序列): 这批的第一个值也要被后面的值证实 — 实测 30 年期国债 2005-01-04 的 2.06
    是脏数据, 第二天起一直在 4.9 上下"""
    s = MD.SERIES["cn10y"]                                            # 日频, 证实要 3 个
    ds = _days(5)
    ok, bad, moved = MD.check_rows(s, list(zip(ds, [2.06, 4.97, 4.95, 4.96, 4.94])), None, TODAY)
    assert ok == [(d, v) for d, v in zip(ds[1:], [4.97, 4.95, 4.96, 4.94])]
    assert bad == [(ds[0], 2.06, "环比跳变")] and moved == 3
    # 后面的值回到第一个值附近: 第一个值站得住; 中间那两个是毛刺
    ok, bad, moved = MD.check_rows(s, list(zip(ds, [1.60, 4.90, 5.10, 1.62, 1.63])), None, TODAY)
    assert ok == [(ds[0], 1.60), (ds[3], 1.62), (ds[4], 1.63)] and moved == 0
    assert bad == [(ds[1], 4.90, "环比跳变"), (ds[2], 5.10, "环比跳变")]
    # 一串乱跳的脏值里凑出了三个「彼此一致」的: 只放行最后那三个, 前面的丢掉
    ok, bad, moved = MD.check_rows(s, list(zip(ds, [1.60, 4.90, 7.50, 7.60, 7.70])), None, TODAY)
    assert ok == [(ds[2], 7.50), (ds[3], 7.60), (ds[4], 7.70)] and moved == 3
    assert sorted(bad) == [(ds[0], 1.60, "环比跳变"), (ds[1], 4.90, "环比跳变")]
    # 季频要 2 个一致的新值
    q = MD.SERIES["gdp_ttm"]
    rows = [("2025-12-31", 100.0), ("2026-03-31", 130.0), ("2026-06-30", 133.0)]
    assert MD.check_rows(q, rows, ("2025-09-30", 99.0), TODAY) == (rows, [], 2)
    assert MD.check_rows(q, rows[:2], ("2025-09-30", 99.0), TODAY) == (
        rows[:1], [("2026-03-31", 130.0, "环比跳变")], 0)
    # 季频的间隔按天算: 库里最后一期在一年多以前(长时间停更)时不拦
    assert MD.check_rows(q, [("2026-09-30", 130.0)], ("2024-03-31", 100.0), TODAY) == (
        [("2026-09-30", 130.0)], [], 0)


# ════════════ ⑤ 采集 ════════════

# ── 假数据: 工作日 2005-01-03 ~ 2026-11-27; 月频 2005-01 ~ 2026-10 ──
BDAYS = pd.bdate_range("2005-01-03", "2026-11-27")
ISO = [d.strftime("%Y-%m-%d") for d in BDAYS]
YMD = [d.strftime("%Y%m%d") for d in BDAYS]
IDX = {d: n for n, d in enumerate(ISO)}                              # 第几个工作日
MONTHS = [f"{y:04d}{m:02d}" for y in range(2005, 2027) for m in range(1, 13) if (y, m) <= (2026, 10)]
FDAYS = [d.strftime("%Y%m%d") for d in pd.date_range("2012-02-18", "2026-11-28", freq="D")]   # 日历日(含周末)
LPR = [d for d in YMD if d >= "20131025" and d[6:] == "20"]           # 每月 20 日
MONTHLY_APIS = ("cn_pmi", "cn_cpi", "cn_ppi", "cn_m", "sf_month")


def _iso(ymd):
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"


def _wk(ymd):
    return date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:])).weekday() < 5


# 每个序列库里应有的全部观测值(与被测代码无关地按公式写出来), 已按各序列的历史起点截掉更早的
def _expected(code):
    spec = MD.SERIES[code]
    raw = _raw(code)
    if spec.freq == MD.D:
        return [(d, v) for d, v in raw if d >= spec.since]
    if spec.freq == MD.M:
        return [(d, v) for d, v in raw if d >= MD.month_end(spec.since)]
    return raw


def _raw(code):
    if code == "us10y":
        return [(d, 4.0 + n * 1e-3) for d, n in IDX.items()]
    if code == "us2y":
        return [(d, 3.0 + n * 1e-3) for d, n in IDX.items()]
    if code == "shibor_3m":
        return [(d, 2.0 + n * 1e-4) for d, n in IDX.items() if d >= "2006-10-08"]
    if code == "shibor_1y":
        return [(d, 2.4 + n * 1e-4) for d, n in IDX.items() if d >= "2006-10-08"]
    if code == "shibor_on":
        return [(d, 1.0 + (n % 7) * 0.1) for d, n in IDX.items() if d >= "2006-10-08"]
    if code == "lpr_1y":
        return [(_iso(d), 4.0 - k * 1e-3) for k, d in enumerate(LPR)]
    if code == "lpr_5y":
        return [(_iso(d), 4.5 - k * 1e-3) for k, d in enumerate(LPR) if d >= "20190820"]
    if code == "usdcnh":
        return [(_iso(d), round((6.5 + k * 1e-4 + 6.7 + k * 1e-4) / 2, 4)) for k, d in enumerate(FDAYS) if _wk(d)]
    if code in ("spx", "hsi", "n225"):
        return [(d, 5000.0 + n * 0.1) for d, n in IDX.items()]
    if code == "gold":
        return [(d, 300.0 + n * 0.1) for d, n in IDX.items() if d >= "2010-01-04"]
    if code == "crude":
        return [(d, 300.0 + n * 0.1) for d, n in IDX.items() if d >= "2018-03-26"]
    if code in ("cn2y", "cn5y", "cn10y", "cn30y"):
        return [(d, {"cn2y": 1.2, "cn5y": 1.3, "cn10y": 1.6, "cn30y": 2.0}[code]) for d in ISO]
    end = {m: MD.month_end(m) for m in MONTHS}
    if code in ("pmi", "pmi_prod", "pmi_order"):
        return [(end[m], {"pmi": 50.0, "pmi_prod": 51.0, "pmi_order": 49.5}[code]) for m in MONTHS]
    if code == "pmi_nm":
        return [(end[m], 54.0) for m in MONTHS if m >= "200701"]
    if code == "pmi_all":
        return [(end[m], 52.0) for m in MONTHS if m >= "201701"]
    if code == "cpi_yoy":
        return [(end[m], 2.0) for m in MONTHS]
    if code == "ppi_yoy":
        return [(end[m], 0.5) for m in MONTHS]
    if code == "m1_yoy":
        return [(end[m], 4.4) for m in MONTHS]
    if code == "m2_yoy":
        return [(end[m], 7.1) for m in MONTHS]
    if code == "sf_inc":
        return [(end[m], 11429.0) for m in MONTHS]
    if code == "sf_stock":
        return []                                                    # 假数据里存量全是空值
    if code == "gdp_q":
        return GDP_Q
    if code == "gdp_ttm":
        return GDP_TTM
    if code == "gdp_yoy":
        return [(d, v) for (d, _v), v in zip(GDP_Q, GDP_YOY)]
    raise AssertionError(code)


def _frame(api, ts_code=None) -> pd.DataFrame:
    """一个接口的全量假数据(列名与真实接口一致, 按日期倒序)"""
    days = YMD[::-1]
    if api == "us_tycr":
        return pd.DataFrame({"date": days, "y10": [4.0 + IDX[_iso(d)] * 1e-3 for d in days],
                             "y2": [3.0 + IDX[_iso(d)] * 1e-3 for d in days]})
    if api == "shibor":
        days = [d for d in days if d >= "20061008"]
        return pd.DataFrame({"date": days, "3m": [2.0 + IDX[_iso(d)] * 1e-4 for d in days],
                             "1y": [2.4 + IDX[_iso(d)] * 1e-4 for d in days],
                             "on": [1.0 + (IDX[_iso(d)] % 7) * 0.1 for d in days]})
    if api == "shibor_lpr":
        return pd.DataFrame({"date": LPR[::-1], "1y": [4.0 - k * 1e-3 for k in reversed(range(len(LPR)))],
                             "5y": [None if d < "20190820" else 4.5 - k * 1e-3
                                    for d, k in zip(reversed(LPR), reversed(range(len(LPR))))]})
    if api == "fx_daily":
        return pd.DataFrame({"ts_code": "USDCNH.FXCM", "trade_date": FDAYS[::-1],
                             "bid_close": [6.5 + k * 1e-4 for k in reversed(range(len(FDAYS)))],
                             "ask_close": [6.7 + k * 1e-4 for k in reversed(range(len(FDAYS)))],
                             "bid_open": [0.0] * len(FDAYS)})
    if api in ("fut_daily", "index_global"):
        lo = {"AU.SHF": "20100104", "SC.INE": "20180326"}.get(ts_code, "")
        days = [d for d in days if d >= lo]
        base = 5000.0 if api == "index_global" else 300.0            # 指数点位的合理值域从 500 / 5000 点起
        return pd.DataFrame({"ts_code": ts_code, "trade_date": days,
                             "close": [base + IDX[_iso(d)] * 0.1 for d in days]})
    if api == "cn_pmi":
        return pd.DataFrame({"month": MONTHS[::-1], "pmi010000": [50.0] * len(MONTHS),
                             "pmi010400": [51.0] * len(MONTHS), "pmi010500": [49.5] * len(MONTHS),
                             "pmi020100": [54.0] * len(MONTHS),
                             "pmi030000": [52.0 if m >= "201701" else None for m in MONTHS[::-1]]})
    if api in ("cn_cpi", "cn_ppi", "cn_m", "sf_month"):
        vals = {"cn_cpi": {"nt_yoy": 2.0}, "cn_ppi": {"ppi_yoy": 0.5}, "cn_m": {"m1_yoy": 4.4, "m2_yoy": 7.1},
                "sf_month": {"inc_month": 11429.0, "stk_endval": None}}[api]
        return pd.DataFrame({"month": MONTHS[::-1], **{c: [v] * len(MONTHS) for c, v in vals.items()}})
    if api == "cn_gdp":
        return pd.DataFrame(sorted(_gdp_rows(CUM), reverse=True), columns=["quarter", "gdp", "gdp_yoy"])
    raise AssertionError(api)


class Fake:
    """替身接口: 按 (接口, 代码) 取全量假数据, 再按调用里的日期窗口筛; 记下每次调用; 可以让某个接口失败"""

    def __init__(self):
        self.calls, self.fail, self.pages = [], {}, []

    def call(self, api, fields="", **kw):
        self.calls.append((api, dict(kw)))
        if api in self.fail:
            raise RuntimeError(self.fail[api])
        df = _frame(api, kw.get("ts_code"))
        if "start_date" in kw:
            df = df[(df["trade_date" if "trade_date" in df else "date"] >= kw["start_date"])
                    & (df["trade_date" if "trade_date" in df else "date"] <= kw["end_date"])]
        elif "start_m" in kw:
            df = df[(df["month"] >= kw["start_m"]) & (df["month"] <= kw["end_m"])]
        return df[fields.split(",")].reset_index(drop=True)

    def page(self, page=1):
        """东财数据中心: 每页 500 行、按日期倒序"""
        self.pages.append(page)
        if "cn_yield" in self.fail:
            raise RuntimeError(self.fail["cn_yield"])
        rows = [{"SOLAR_DATE": f"{d[:4]}-{d[4:6]}-{d[6:]} 00:00:00", "EMM00588704": 1.2, "EMM00166462": 1.3,
                 "EMM00166466": 1.6, "EMM00166469": 2.0, "EMG00001310": 4.94} for d in YMD]
        return rows[::-1][(page - 1) * 500: page * 500]


@pytest.fixture()
def fake(db, monkeypatch):
    f = Fake()
    monkeypatch.setattr(FM.T, "call", f.call)
    monkeypatch.setattr(FM.T, "has_token", lambda: True)
    monkeypatch.setattr(FM.em_api, "treasury_yield_page", f.page)
    return f


def _rows(path, code):
    con = sqlite3.connect(str(path))
    try:
        return con.execute("SELECT date, value FROM macro_data WHERE code=? ORDER BY date", (code,)).fetchall()
    finally:
        con.close()


def _count(path, sql="SELECT COUNT(*) FROM macro_data"):
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql).fetchone()[0]
    finally:
        con.close()


def _pages_back_to(since_iso):
    """东财: 翻到某一页的最早一行早于 since 为止, 一共翻几页(每页 500 行)"""
    n = sum(d >= since_iso for d in ISO)
    return list(range(1, n // 500 + 2))


def _window(key):
    """日增时这个数据源的取数起点 → (ISO 日期, 接口参数的写法): 各序列最后日期里最早的那个往前 10 天 / 两个月。
    10 天与 2 个月在这里写死(不用被测模块的常量来算期望): 窗口改窄了这条用例要自己报出来"""
    codes = MD.SOURCES[key][1]
    oldest = min(_expected(c)[-1][0] for c in codes if _expected(c))
    if MD.SERIES[codes[0]].freq == MD.D:
        iso = MD.shift_iso(oldest, -10)
        return iso, iso.replace("-", "")
    ym = MD.month_shift(oldest[:7].replace("-", ""), -2)
    return f"{ym[:4]}-{ym[4:]}-01", ym


def test_date_ranges():
    assert FM.date_ranges("2005-01-04", "2026-11-29") == [
        ("20050104", "20091231"), ("20100101", "20141231"), ("20150101", "20191231"),
        ("20200101", "20241231"), ("20250101", "20261129")]
    assert FM.date_ranges("2024-02-29", "2024-03-05") == [("20240229", "20240305")]
    assert FM.date_ranges("2026-01-01", "2026-11-29", 8) == [("20260101", "20261129")]
    assert FM.date_ranges("2005-01-04", "2021-06-30", 8) == [
        ("20050104", "20121231"), ("20130101", "20201231"), ("20210101", "20210630")]


def _s(got: dict) -> dict:
    """各序列按日期排好序再比(接口是倒序回来的, 解析时不排序, 入库前才排)"""
    return {c: sorted(v) for c, v in got.items()}


def test_parsers(fake):
    """各数据源的解析: 日期转 ISO、空值不要、月末日期、离岸人民币取买卖中间价且周末不要"""
    f = _s(FM.fetch_us_yield("2026-11-20", TODAY))
    assert set(f) == {"us10y", "us2y"} and f["us10y"] == _expected("us10y")[-6:] and f["us2y"] == _expected("us2y")[-6:]
    assert _s(FM.fetch_fx("2026-11-20", TODAY))["usdcnh"] == _expected("usdcnh")[-6:]   # 11-28(周六)的平盘报价不要
    assert _expected("usdcnh")[0][0] == "2012-02-20"                                 # 02-18、02-19 是周末
    assert _s(FM.fetch_lpr("2026-11-01", TODAY)) == {"lpr_1y": _expected("lpr_1y")[-1:],
                                                     "lpr_5y": _expected("lpr_5y")[-1:]}
    assert _s(FM.fetch_fut("2005-01-01", TODAY)) == {"gold": _expected("gold"), "crude": _expected("crude")}
    assert _s(FM.fetch_global("2026-11-20", TODAY)) == {c: _expected(c)[-6:] for c in ("spx", "hsi", "n225")}
    assert _s(FM.fetch_pmi("202608", TODAY)) == {c: _expected(c)[-3:] for c in FM._PMI}
    assert _s(FM.fetch_sf("200501", TODAY)) == {"sf_inc": _expected("sf_inc"), "sf_stock": []}
    assert _s(FM.fetch_price("202609", TODAY)) == {"cpi_yoy": _expected("cpi_yoy")[-2:],
                                                   "ppi_yoy": _expected("ppi_yoy")[-2:]}
    assert _s(FM.fetch_money("200501", TODAY)) == {"m1_yoy": _expected("m1_yoy"), "m2_yoy": _expected("m2_yoy")}
    assert FM.fetch_gdp("", TODAY) == {"gdp_q": GDP_Q, "gdp_ttm": GDP_TTM, "gdp_yoy": _expected("gdp_yoy")}


def test_fetch_cn_yield_pages_back_to_the_start(fake):
    """东财数据中心: 从最新一页往前翻, 翻到某一页的最早一行早于起点为止; 那一页里早于起点的行不要"""
    f = _s(FM.fetch_cn_yield("2026-11-17", TODAY))
    assert fake.pages == [1] and f == {c: _expected(c)[-9:] for c in ("cn2y", "cn5y", "cn10y", "cn30y")}
    fake.pages.clear()
    f = _s(FM.fetch_cn_yield("2005-01-01", TODAY))
    assert fake.pages == _pages_back_to("2005-01-01") and len(fake.pages) == 12
    assert f == {c: _expected(c) for c in ("cn2y", "cn5y", "cn10y", "cn30y")}


def test_treasury_yield_page_builds_the_request_and_surfaces_failures(monkeypatch):
    """东财数据中心的取数函数(em_api.treasury_yield_page): 报表名 / 页码 / 按日期倒序这些请求参数写对;
    接口自己报失败时抛错(由上层记为这个数据源失败), 没有数据时回空列表"""
    import em_api
    seen = []

    def fake_get(url, params, retries=None, headers=None, backoff=None):
        seen.append((url, dict(params), retries))
        if params["pageNumber"] == "3":
            return {"success": False, "message": "系统异常", "result": None}
        if params["pageNumber"] == "2":
            return {"success": True, "result": {"pages": 19, "count": 9398, "data": []}}
        return {"success": True, "result": {"pages": 19, "count": 9398, "data": [
            {"SOLAR_DATE": "2026-11-27 00:00:00", "EMM00588704": "1.2094", "EMM00166462": 1.3322, "EMM00166466": None},
            {"SOLAR_DATE": "2026-11-26 00:00:00", "EMM00588704": None}]}}
    monkeypatch.setattr(em_api, "_get", fake_get)
    rows = em_api.treasury_yield_page()
    assert len(rows) == 2 and rows[0]["EMM00166462"] == 1.3322
    url, params, retries = seen[0]
    assert url == em_api.EM_TREASURY_URL and "datacenter-web.eastmoney.com" in url and "datacenter.eastmoney.com/api/data/get" not in url
    assert params == {"reportName": "RPTA_WEB_TREASURYYIELD", "columns": "ALL", "pageNumber": "1",
                      "pageSize": str(em_api.EM_TREASURY_PAGE), "sortTypes": "-1", "sortColumns": "SOLAR_DATE",
                      "source": "WEB", "client": "WEB"}
    assert em_api.EM_TREASURY_PAGE == 500 and retries == 2                 # 两次重试: 这个接口偶尔回一次空
    assert em_api.treasury_yield_page(2) == []
    with pytest.raises(RuntimeError, match="东财数据中心: 系统异常"):
        em_api.treasury_yield_page(3)
    assert [s[1]["pageNumber"] for s in seen] == ["1", "2", "3"]
    # 字段码 → 期限: 每个登记的序列都有对应的字段, 中国四个期限都在
    assert em_api.EM_TREASURY_FIELDS == {"cn2y": "EMM00588704", "cn5y": "EMM00166462",
                                         "cn10y": "EMM00166466", "cn30y": "EMM00166469"}
    assert all(c in MD.SERIES and MD.SERIES[c].freq == MD.D for c in em_api.EM_TREASURY_FIELDS)


def test_no_token_means_nothing_is_fetched(db, monkeypatch):
    monkeypatch.setattr(FM.T, "has_token", lambda: False)
    assert FM.refresh(path=db, today=TODAY) == {"rows": 0, "sources": 0, "failed": {}, "rejected": 0, "skipped": ["token"]}
    assert not db.exists()


def test_refresh_on_an_empty_db_pulls_everything(db, fake):
    """库里还没有数据: 日增里直接做一次全量(更新链自愈), 每个序列的内容与按公式独立算出来的一致"""
    res = FM.refresh(path=db, today=TODAY)
    assert (res["rows"], res["sources"], res["failed"], res["rejected"], res["skipped"]) == (
        sum(len(_expected(c)) for c in MD.SERIES), 12, {}, 0, [])
    for code in MD.SERIES:
        assert _rows(db, code) == _expected(code), code
    st = {r["code"]: r for r in FM.status(db, TODAY)}
    assert len(st) == len(MD.SERIES) - 1 and "sf_stock" not in st      # 存量在假数据里全是空值: 没入库, 也不出现在状态里
    assert {r["health"] for c, r in st.items() if not c.startswith("gdp")} == {"ok"}
    assert st["gdp_ttm"]["last"] == "2025-09-30" and st["gdp_ttm"]["latest"] == 143.4
    assert all(r["health"] == "bad" for c, r in st.items() if c.startswith("gdp"))   # 假数据里 GDP 只到 2025 年三季度
    assert st["cn10y"]["first"] == "2005-01-03" and st["cn10y"]["rows"] == len(ISO)
    con = sqlite3.connect(str(db))
    assert con.execute("SELECT COUNT(*), SUM(error IS NOT NULL) FROM macro_meta").fetchone() == (12, 0)
    con.close()


def test_a_series_does_not_take_observations_before_its_own_start(db, fake):
    """同一个数据源里各序列的历史起点不一样(PMI: 制造业 2005-01 起, 非制造业商务活动 2007-01 起, 综合 2017-01 起)。
    接口连 2005 ~ 2006 年非制造业的值也给了: 这个序列不收比起点更早的"""
    res = FM.refresh(path=db, today=TODAY)
    assert _frame("cn_pmi")["pmi020100"].notna().sum() == len(MONTHS)       # 接口确实每个月都给了
    assert _rows(db, "pmi_nm") == _expected("pmi_nm") and _rows(db, "pmi_nm")[0][0] == "2007-01-31"
    assert _rows(db, "pmi_all")[0][0] == "2017-01-31" and _rows(db, "pmi")[0][0] == "2005-01-31"
    assert res["rejected"] == 0


def test_incremental_refresh_only_pulls_recent_data(db, fake):
    """日增: 日频从库里最新日期往前 10 天起取(重叠的一段重拉), 月频重拉最近 3 个月, 季频每次全取; 重拉是 upsert"""
    FM.refresh(path=db, today=TODAY)
    total = _count(db)
    fake.calls.clear()
    fake.pages.clear()
    res = FM.refresh(path=db, today=TODAY)
    recent = 0
    for key in MD.SOURCES:                         # 这次重拉会写到的行数: 起点之后的全部观测值(GDP 每次全取)
        lo = _window(key)[0]
        recent += sum(1 for c in MD.SOURCES[key][1] for d, _v in _expected(c) if key == "gdp" or d >= lo)
    assert (res["rows"], res["sources"], res["failed"], res["skipped"]) == (recent, 12, {}, [])
    starts = {api: sorted({kw.get("start_date") or kw.get("start_m") for a, kw in fake.calls if a == api})
              for api in {a for a, _kw in fake.calls}}
    for key, api in (("us_yield", "us_tycr"), ("shibor", "shibor"), ("lpr", "shibor_lpr"), ("fx", "fx_daily"),
                     ("fut", "fut_daily"), ("global", "index_global"), ("pmi", "cn_pmi"), ("price", "cn_cpi"),
                     ("money", "cn_m"), ("sf", "sf_month")):
        assert starts[api] == [_window(key)[1]], api
    assert [kw for a, kw in fake.calls if a == "cn_gdp"] == [{}]   # GDP 每次全取
    assert fake.pages == [1]                                           # 东财: 第一页就早于起点, 不再翻
    assert _count(db) == total
    for code in ("cn10y", "us10y", "pmi", "gdp_ttm"):
        assert _rows(db, code) == _expected(code), code


def test_incremental_refresh_picks_up_revisions_inside_the_overlap(db, fake):
    """日增会重拉最近 10 天 / 3 个月: 源端事后修订了前几天(上个月)的值, 库里要跟着改 —
    只拉最新那一天的话(重叠窗口 0 天), 修订值永远进不来"""
    FM.refresh(path=db, today=TODAY)
    con = FM.connect(db)
    stale = [("cn10y", "2026-11-24"), ("usdcnh", "2026-11-18"), ("gold", "2026-11-17"),
             ("pmi", "2026-09-30"), ("sf_inc", "2026-08-31"), ("gdp_ttm", "2025-09-30")]   # 最后一条: GDP 每次全取
    for code, d in stale:                                   # 库里留着修订前的旧值
        con.execute("UPDATE macro_data SET value=value * 1.01 WHERE code=? AND date=?", (code, d))
    con.execute("UPDATE macro_data SET value=value * 1.01 WHERE code='cn10y' AND date='2026-11-16'")   # 窗口之外
    con.commit()
    con.close()
    res = FM.refresh(path=db, today=TODAY)
    assert res["failed"] == {}
    con = FM.connect(db)
    for code, d in stale:
        v = con.execute("SELECT value FROM macro_data WHERE code=? AND date=?", (code, d)).fetchone()[0]
        assert v == dict(_expected(code))[d], (code, d, v)                 # 跟着源端改成新值
    outside = con.execute("SELECT value FROM macro_data WHERE code='cn10y' AND date='2026-11-16'").fetchone()[0]
    con.close()
    assert outside == pytest.approx(dict(_expected("cn10y"))["2026-11-16"] * 1.01)   # 11 天前: 窗口之外, 没有重拉


def test_global_indices_are_fetched_in_few_enough_calls(db, fake):
    """index_global 限 10 次/分钟: 全量时每段 8 年, 2005 年至今是 3 段 × 3 个指数 = 9 次, 一次全量不超限。
    按 5 年一段是 15 次, 空跑时实测撞限频(整张全球指数图出不来); 其余日频接口仍是 5 年一段"""
    res = FM.refresh(path=db, today=TODAY)
    assert res["failed"] == {}
    calls = [(a, kw) for a, kw in fake.calls if a == "index_global"]
    assert len(calls) == 9 <= 10
    assert [(kw["ts_code"], kw["start_date"], kw["end_date"]) for _a, kw in calls if kw["ts_code"] == "SPX"] == [
        ("SPX", "20050104", "20121231"), ("SPX", "20130101", "20201231"), ("SPX", "20210101", "20261129")]
    for api, span in (("us_tycr", 5), ("shibor", 5), ("shibor_lpr", 5), ("fx_daily", 5), ("fut_daily", 5), ("index_global", 8)):
        for a, kw in fake.calls:
            if a == api:
                assert int(kw["end_date"][:4]) - int(kw["start_date"][:4]) <= span, (api, kw)
    assert FM.RANGE_YEARS == 5 and FM.RANGE_YEARS_BY_API == {"index_global": FM.RANGE_YEARS + 3}


def test_a_spike_never_slips_in_when_it_reaches_the_window_start(db, monkeypatch, capsys):
    """日增窗口的第一行也要过环比闸(独立评审 Z1)。源端有一个一直不修正的毛刺(11-20 的中国 10 年期给成 4.9, 平时 1.6):
    刚出现时它是最后一个点(差得远 → 等证实, 等不到 → 不写); 随后几天它在窗口中段(与前一天比 → 拦下);
    等到「库里最新日期 = 毛刺日 + 10 天」那天, 它成了批次的第一行 — 原先第一行是跟「库里的最后一期」比的
    (日期更早 → 不算差得远), 被无条件写进库, 紧随其后的三个正常值反被当成「新水平」放行。
    正确的做法: 第一行跟库里在它之前的最后一个观测值比。"""
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-11-10", "2026-12-10")]
    spike = "2026-11-20"
    daily = ("us_tycr", "shibor", "shibor_lpr", "fx_daily", "fut_daily", "index_global")
    monthly = {"cn_pmi": ["pmi010000", "pmi010400", "pmi010500", "pmi020100", "pmi030000"], "cn_cpi": ["nt_yoy"],
               "cn_ppi": ["ppi_yoy"], "cn_m": ["m1_yoy", "m2_yoy"], "sf_month": ["inc_month", "stk_endval"]}
    vals = {"y10": 4.0, "y2": 3.5, "3m": 2.0, "1y": 2.4, "on": 1.5, "5y": 4.5, "bid_close": 6.5, "ask_close": 6.7,
            "close": 800.0, "nt_yoy": 2.0, "ppi_yoy": 0.5, "m1_yoy": 4.4, "m2_yoy": 7.1, "inc_month": 11429.0,
            "stk_endval": 469.16, "gdp_yoy": 4.6, **{c: 50.0 for cols in monthly.values() for c in cols}}

    def call(api, fields="", **kw):
        end = kw.get("end_date") or kw.get("end_m") or "20991231"
        if api in daily:
            out = [dict(vals, date=d.replace("-", ""), trade_date=d.replace("-", ""))
                   for d in days if d.replace("-", "") <= end]
        elif api in monthly:
            out = [dict(vals, month=m) for m in ("202609", "202610") if m <= end]
        else:
            out = [dict(vals, quarter="2026Q3", gdp=1010000.0)]
        return pd.DataFrame([{c: row.get(c) for c in fields.split(",")} for row in out])

    monkeypatch.setattr(FM.T, "call", call)
    monkeypatch.setattr(FM.T, "has_token", lambda: True)
    # 东财的接口没有日期参数: 每次都回整段, 比今天晚的行由「未来的日期不写」挡住
    em = [{"SOLAR_DATE": d + " 00:00:00", "EMM00588704": 1.2, "EMM00166462": 1.3, "EMM00166469": 2.0,
           "EMM00166466": 4.9 if d == spike else 1.6} for d in days]
    monkeypatch.setattr(FM.em_api, "treasury_yield_page", lambda page=1: em)
    seen = {}
    for today in days[days.index(spike):days.index("2026-12-10") + 1]:      # 毛刺出现那天起, 每个交易日跑一次日增
        res = FM.refresh(path=db, today=today)
        assert res["failed"] == {}, today
        seen[today] = capsys.readouterr().out
        con = FM.connect(db)
        got = con.execute("SELECT value FROM macro_data WHERE code='cn10y' AND date=?", (spike,)).fetchone()
        con.close()
        assert got is None or got[0] == 1.6, f"{today}: 毛刺写进了库 {got}"
    assert "证实为新水平" not in "".join(seen.values()), "紧随其后的正常值被当成了新水平"
    line = "! cn10y: 拦下 1 个值(环比跳变; 例: 2026-11-20 = 4.9)"
    # 12-01 那次: 库里最新是 11-30, 窗口从 11-20 起 — 毛刺成了批次的第一行, 这也是它最后一次被重拉(之后滑出窗口),
    # 所以这一次必须被拦下; 第二天起不再碰它
    assert line in seen["2026-12-01"], seen["2026-12-01"][-700:]
    after = days[days.index("2026-12-02"):days.index("2026-12-10") + 1]
    assert all(line not in seen[d] for d in after), "窗口滑过毛刺之后不该再重拉它"


def test_store_compares_the_first_row_with_the_stored_value_before_it(db):
    """_store 的环比基准: 库里在这批第一个日期之前的最后一个观测值(不是「库里的最后一期」— 日增的批次比它早)"""
    con = FM.connect(db)
    con.executemany("INSERT INTO macro_data VALUES('us10y', ?, 4.0)",
                    [("2026-11-18",), ("2026-11-19",), ("2026-11-23",), ("2026-11-24",), ("2026-11-27",)])
    # 批次从 11-20 起(库里最新是 11-27): 11-20 的毛刺与库里的 11-19 比 → 拦下; 后面的正常值照写
    rows = [("2026-11-20", 9.0), ("2026-11-23", 4.0), ("2026-11-24", 4.0), ("2026-11-27", 4.0)]
    assert FM._store(con, ("us10y",), {"us10y": rows}, TODAY) == (3, 1)
    assert con.execute("SELECT COUNT(*) FROM macro_data WHERE code='us10y' AND date='2026-11-20'").fetchone()[0] == 0
    # 比库里最早的日期还早的观测值(在这之前库里没有数): 第一个值要被后面的值证实
    rows = [("2026-11-16", 9.0), ("2026-11-17", 4.0), ("2026-11-18", 4.0), ("2026-11-19", 4.0)]
    assert FM._store(con, ("us10y",), {"us10y": rows}, TODAY) == (3, 1)
    assert con.execute("SELECT COUNT(*) FROM macro_data WHERE code='us10y' AND date='2026-11-16'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM macro_data WHERE code='us10y' AND date='2026-11-17'").fetchone()[0] == 1
    # 批次很短(后面只跟着两个回到库里水平的值, 凑不满「三个值证实」): 有了库里的基准, 毛刺照样拦得下
    assert FM._store(con, ("us10y",), {"us10y": [("2026-11-20", 9.0), ("2026-11-23", 4.0), ("2026-11-24", 4.0)]}, TODAY) == (2, 1)
    # 基准是「严格早于批次第一天的最后一个观测值」, 不是批次第一天库里的那一行: 窗口起点那天库里如果是以前混进来的毛刺
    # (源端到现在还这么给), 要与它之前的正常值比, 不能让它自己给自己作证(限时复核 N3)
    con.executemany("INSERT INTO macro_data VALUES('cn10y', ?, ?)",
                    [("2026-11-17", 1.6), ("2026-11-18", 4.9), ("2026-11-19", 1.6), ("2026-11-20", 1.6)])
    con.commit()
    rows = [("2026-11-18", 4.9), ("2026-11-19", 1.6), ("2026-11-20", 1.6), ("2026-11-23", 1.6)]
    assert FM._store(con, ("cn10y",), {"cn10y": rows}, TODAY) == (3, 1)
    # 库里在批次之前有数、但隔得太久(停更后恢复): 新值和旧值差得远是应该的, 不拦
    con.execute("INSERT INTO macro_data VALUES('us2y', '2025-01-02', 0.5)")
    con.commit()
    assert FM._store(con, ("us2y",), {"us2y": [("2026-11-26", 3.5), ("2026-11-27", 3.5)]}, TODAY) == (2, 0)
    # 这批一个点都没有
    assert FM._store(con, ("gold",), {"gold": []}, TODAY) == (0, 0)
    con.close()


def test_monthly_sources_are_skipped_before_the_release_window(db, fake):
    """次月 1 ~ 8 日物价 / 货币 / 社融的数据还没公布: 这几天的日增不去取(省 5 次调用)。PMI 当月最后一天就公布, 不受这个
    限制(2026-10-31 是周六: 11 月的 PMI 要是也等到 9 日才取, 页面上就晚 8 天)。库里的月份落后时都不受这个限制"""
    FM.refresh(path=db, today="2026-10-31")
    for day in ("2026-11-01", "2026-11-05", "2026-11-08"):
        fake.calls.clear()
        res = FM.refresh(path=db, today=day)
        assert set(res["skipped"]) == set(MD.MONTHLY_SOURCES) - {"pmi"} and res["sources"] == 9, day
        assert [a for a, _kw in fake.calls if a in MONTHLY_APIS] == ["cn_pmi"], fake.calls
        assert [kw["start_m"] for a, kw in fake.calls if a == "cn_pmi"] == ["202608"]   # 库里到 10 月: 往前两个月(只多取几行)
    con = sqlite3.connect(str(db))
    con.execute("DELETE FROM macro_data WHERE code='m1_yoy' AND date='2026-10-31'")
    con.commit()
    con.close()
    fake.calls.clear()
    res = FM.refresh(path=db, today="2026-11-05")
    assert set(res["skipped"]) == set(MD.MONTHLY_SOURCES) - {"pmi", "money"}
    assert [kw["start_m"] for a, kw in fake.calls if a == "cn_m"] == ["202607"]   # 落后的那条从它缺的月份起
    assert _rows(db, "m1_yoy") == _expected("m1_yoy")                 # 缺的那个月补回来了
    fake.calls.clear()
    FM.refresh(path=db, today="2026-11-09")
    assert set(MONTHLY_APIS) <= {a for a, _kw in fake.calls}
    assert [kw["start_m"] for a, kw in fake.calls if a == "sf_month"] == ["202608"]


def test_refresh_after_a_long_gap_matches_a_full_pull(db, fake, tmp_path):
    """库里只有很早的一点数据(停更很久): 日增会把中间缺的都补上, 最后与一次全量相同, 不留空洞"""
    other = tmp_path / "other.db"
    con = FM.connect(other)
    con.executemany("INSERT INTO macro_data VALUES(?,?,?)",
                    [(c, d, v) for c in MD.SERIES for d, v in _expected(c)[:3]])
    con.commit()
    con.close()
    FM.refresh(path=other, today=TODAY)
    for code in MD.SERIES:
        assert _rows(other, code) == _expected(code), code
    FM.refresh(path=db, today=TODAY)
    con = sqlite3.connect(str(db))
    con.execute("DELETE FROM macro_data WHERE code='cn10y' AND date > '2016-01-04'")     # 东财只留 2016 年初之前
    con.commit()
    con.close()
    fake.pages.clear()
    FM.refresh(path=db, today=TODAY)
    assert fake.pages == _pages_back_to("2015-12-25")               # 从 2016-01-04 往前 10 天起, 翻到那一页为止
    assert _rows(db, "cn10y") == _expected("cn10y")


def test_one_failing_source_does_not_block_the_others(db, fake):
    """某个数据源失败: 别的数据源照常入库, 失败原因记在 macro_meta, 返回值里带着; 下一次日增补上"""
    fake.fail["shibor"] = "限频"
    fake.fail["cn_yield"] = "东财数据中心: 系统异常"
    res = FM.refresh(path=db, today=TODAY)
    assert res["sources"] == 10 and res["failed"] == {"shibor": "RuntimeError: 限频",
                                                     "cn_yield": "RuntimeError: 东财数据中心: 系统异常"}
    st = {r["code"]: r for r in FM.status(db, TODAY)}                 # 没有数据的序列不在里面
    assert "shibor_3m" not in st and "cn10y" not in st and st["us10y"]["health"] == "ok"
    assert _rows(db, "us10y") == _expected("us10y") and _rows(db, "shibor_on") == []
    con = sqlite3.connect(str(db))
    meta = dict(con.execute("SELECT source, error FROM macro_meta").fetchall())
    assert meta["shibor"] == "RuntimeError: 限频" and meta["cn_yield"] == "RuntimeError: 东财数据中心: 系统异常"
    assert con.execute("SELECT COUNT(*) FROM macro_meta WHERE error IS NULL").fetchone()[0] == 10
    con.close()
    del fake.fail["shibor"]
    fake.calls.clear()
    res = FM.refresh(path=db, today=TODAY)                           # 库里没有它的数据 → 这一次做全量
    assert "shibor" not in res["failed"] and "cn_yield" in res["failed"] and res["sources"] == 11
    shibor_calls = [kw["start_date"] for a, kw in fake.calls if a == "shibor"]
    assert len(shibor_calls) == 5 and shibor_calls[0] == "20061008"
    assert _rows(db, "shibor_on") == _expected("shibor_on")


def test_bad_values_are_not_written(db, fake, capsys):
    """值域外的、环比跳变的、未来的值不写库; 正常的照写; 日志里说明拦了什么"""
    con = FM.connect(db)
    assert FM._store(con, ("us10y",), {"us10y": [
        ("2026-11-20", 4.0), ("2026-11-23", 4.01), ("2026-11-24", 99.0), ("2026-11-25", 9.0),
        ("2026-11-26", 4.03), ("2026-11-30", 4.04)]}, TODAY) == (3, 3)
    con.close()
    assert _rows(db, "us10y") == [("2026-11-20", 4.0), ("2026-11-23", 4.01), ("2026-11-26", 4.03)]
    # 日志里每种原因一行(只打第一种的话, 环比跳变会被「未来的日期」这类挡住看不见)
    out = capsys.readouterr().out
    for line in ("! us10y: 拦下 1 个值(超出合理值域; 例: 2026-11-24 = 99.0)",
                 "! us10y: 拦下 1 个值(环比跳变; 例: 2026-11-25 = 9.0)",
                 "! us10y: 拦下 1 个值(未来的日期; 例: 2026-11-30 = 4.04)"):
        assert line in out, out
    assert out.count("! us10y:") == 3


def test_rate_limit_is_retried(db, fake, monkeypatch):
    """撞上限频: 等一会儿再试, 最多两次; 别的错不重试"""
    waits = []
    monkeypatch.setattr(FM.time, "sleep", lambda s: waits.append(s))
    real, state = fake.call, {"n": 0}

    def flaky(api, fields="", **kw):
        if api == "index_global" and state["n"] < 2:
            state["n"] += 1
            raise RuntimeError("tushare index_global: [40203] 抱歉，您访问接口(index_global)频率超限(10次/分钟)")
        return real(api, fields, **kw)
    monkeypatch.setattr(FM.T, "call", flaky)
    res = FM.refresh(path=db, today=TODAY)
    assert "global" not in res["failed"] and waits == [20, 20]
    assert _rows(db, "spx") == _expected("spx")
    fake.fail["us_tycr"] = "token 无效"
    waits.clear()
    res = FM.refresh(path=db, today=TODAY)
    assert "us_yield" in res["failed"] and waits == []


def test_backfill_is_idempotent_and_reports_failure(db, fake):
    """全量回补重跑一遍库里的内容不变; 全部数据源都失败时抛错(补全任务记为失败)"""
    r1 = FM.backfill(path=db, today=TODAY)
    before = {c: _rows(db, c) for c in MD.SERIES}
    r2 = FM.backfill(start="20200101", path=db, today=TODAY)        # 给了起点: 只重拉起点之后的
    assert r1["sources"] == r2["sources"] == 12 and 0 < r2["rows"] < r1["rows"]
    assert {c: _rows(db, c) for c in MD.SERIES} == before
    fake.fail = {a: "down" for a in ("us_tycr", "shibor", "shibor_lpr", "fx_daily", "fut_daily", "index_global",
                                     "cn_pmi", "cn_cpi", "cn_ppi", "cn_m", "sf_month", "cn_gdp", "cn_yield")}
    with pytest.raises(RuntimeError, match="全部数据源都失败"):
        FM.backfill(path=db, today=TODAY)


def test_cli_status_uses_the_default_path(db, fake, monkeypatch, capsys):
    FM.refresh(path=db, today=TODAY)
    capsys.readouterr()                                             # 只要命令行这一次的输出
    # 命令行入口不看「今天」参数, 按真实时钟判健康度; 库里的数是按 TODAY 灌的, 把时钟也钉在那一天 —
    # 不然这条用例跟着日历变: 2026-12-08 跑就是 warn(数据是 11-29 的, 已经「落后」了)
    pinned = type("PinnedDate", (date,), {"today": staticmethod(lambda: date.fromisoformat(TODAY))})
    monkeypatch.setattr(MD, "date", pinned)
    monkeypatch.setattr(sys, "argv", ["fetch_macro.py", "--status"])
    assert FM.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["code"] for r in out] == [c for c in MD.SERIES if c != "sf_stock"] and out[0]["health"] == "ok"


def test_cli_status_without_data(db, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["fetch_macro.py", "--status"])
    assert FM.main() == 0 and json.loads(capsys.readouterr().out) == []
