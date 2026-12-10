# -*- coding: utf-8 -*-
"""实时行情页改版(2026-12-05, docs/开发计划-实时行情页.md): 采样点多记的字段 / 涨跌家数 / 接口多给的数据 /
指数与外围行情的解析。外部接口一律用替身(probe_rt._curl 按地址回罐头), 库都在临时目录里, 不碰生产库、不联网。"""
import itertools
import json
import shutil
import sqlite3
import sys
import types
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))

import server.rt as _RT                       # noqa: E402  夹具替换之前先留几份真函数(下面有几条用例要测它们本身)
REAL_ETF_CURVE = _RT._yday_etf_curve
REAL_CARRY = _RT._carry_fields

# ── 接口的真话(2026-12-05 周六实测, 显示的是 12-04 收盘) ──
QT_SH = ('v_sh000001="1~上证指数~000001~3618.69~3664.02~3685.62~538890760~0~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~'
         '0.00~0~0.00~0~0.00~0~~20261204161427~-45.33~-1.24~3685.62~3607.62~3618.69/538890760/934160268200~538890760~93416027~'
         '1.11~16.55~~3685.62~3607.62~2.13~569340.28~634650.68~0.00~-1~-1~0.98~0~3644.36~~~~~~93416026.8200~0.0000~0~ ~ZS~-8.82~'
         '0.34~~~~4258.86~3455.04~2.40~-0.84~-8.20~4865852202805~~-13.00~-12.36~4865852202805~~~-6.63~-0.14~~CNY~0~~0.00~0~";\n')
QT_SZ = ('v_sz399001="51~深证成指~399001~10701.06~11035.20~11090.49~710847894~0~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~'
         '0~0.00~0~0.00~0~0.00~0~~20261204161415~-334.14~-3.03~11147.61~10701.06~10701.06/710847894/1089100414192~710847894~'
         '108910041~2.88~33.13~~11147.61~10701.06~4.05~304152.59~357131.41~0.00~-1~-1~1.04~0~10937.08~~~~~~108910041.4192~0.0000~'
         '0~ ~ZS~-20.88~-1.04~~~~16374.02~9979.06~4.34~-4.25~-21.46~2469608057105~~3.69~-25.56~2469608057105~~~-17.73~-0.20~~CNY~'
         '0~~0.00~0~";\n')
QT_BJ = ('v_bj899050="62~北证50~899050~829.12~879.50~882.23~8754290~4377145~4377145~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~'
         '0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~~20261204153337~-50.38~-5.73~888.93~829.12~829.12/8754290/17053099208~8754290~'
         '1705309.92~2.22~36.11~~888.93~829.12~6.80~1765.72~2596.38~0.00~-1~-1~0.90~0~861.97~~~~~~1705309.9208~0.0000~0~ ~ZS~'
         '-42.44~-2.66~~~~1614.08~743.25~9.11~-6.68~-23.85~9668367743~~11.40~-41.25~9668367743~~~-40.23~-0.20~~CNY~0~~0.00~0";\n'
         'v_sz399303="51~国证2000~399303~8017.33~8367.80~8400.79~404509674~0~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~'
         '0~0.00~0~0.00~0~0.00~0~0.00~0~~20261204161424~-350.47~-4.19~8462.07~8017.33~8017.33/404509674/590983375738~404509674~'
         '59098338~3.01~44.28~~8462.07~8017.33~5.31~139161.78~154866.18~0.00~-1~-1~1.01~0~8245.67~~~~~~59098337.5738~0.0000~0~ ~ZS~'
         '-19.47~0.97~~~~11852.15~7222.98~7.89~-6.51~-19.56~1341139246319~~6.86~-26.82~1341139246319~~~-15.06~-0.09~~CNY~0~~0.00~0~";\n')
QT_HSI = ('v_hkHSI="100~恒生指数~HSI~22272.520~22536.620~22461.090~25543141.4984~0~0~22272.520~0~0~0~0~0~0~0~0~0~22272.520~0~0~'
          '0~0~0~0~0~0~0~0.0~2026/12/04 18:31:13~-264.100~-1.17~22590.360~22223.080~22272.520~25543141.4984~25543141.498~0~'
          '0~~0~0~1.63~0~0~Hang Seng Index~0~28056.100~21915.880~0.93~3.60~0~0~0~0~0~0.00~0.00~0.00~0~-13.10~-1.86~ZS~~~-0.62~'
          '-9.02~-11.88~0.00~0.00~0.00~0.000~~-13.79~HKD~1~";\n')
QT_DJI = ('v_usDJI="200~道琼斯~.DJI~50760.79~51156.87~51143.43~639694443~0~0~50534.16~0~0~0~0~0~0~0~0~0~51041.80~0~0~0~0~0~0~0~0~'
          '0~~2026-12-04 16:48:34~-396.08~-0.77~51372.54~50641.45~USD~639694443~32617900733851~~~~~~1.43~~~Dow Jones~~54744.33~'
          '45057.28~0~~~~5.61~-0.03~ZS~~~3.39~-1.48~-2.50~~~1.09~~~50989.81~~~~~";\n')
QT_NONE = 'v_pv_none_match="1";\n'
SINA = (
    'var hq_str_hf_CHA50CFD="12780.060,,12773.000,12775.000,12821.000,12728.000,05:14:55,12734.000,12735.000,983567,10,8,'
    '2026-12-05,富时中国A50期货,83177";\n'
    'var hq_str_fx_susdcnh="06:00:00,6.665000,6.667000,6.665000,153,6.659500,6.673800,6.658500,6.665000,离岸人民币（香港）,'
    '0.080000,0.005500,0.002297,,6.995700,6.642700,,2026-12-05";\n'
    'var hq_str_hf_CL="82.956,,83.060,83.070,84.580,81.650,05:59:58,84.360,84.390,0,7,1,2026-12-05,纽约原油,0";\n'
    'var hq_str_hf_GC="3820.236,,3820.000,3821.100,3821.800,3653.600,05:59:58,3770.900,3759.100,0,8,1,2026-12-05,纽约黄金,0";\n'
    'var hq_str_DINIW="06:06:42,104.9478,104.9478,105.0374,6620,105.0501,105.3102,104.6482,104.9478,美元指数,2026-12-05";\n')
EM_BREADTH = ('{"rc":0,"rt":11,"svr":183119972,"lt":1,"full":1,"dlmkts":"","dsc":"0","data":{"total":2,"diff":['
              '{"f2":3618.69,"f3":-1.24,"f6":934160268199.5,"f12":"000001","f14":"上证指数","f104":236,"f105":2113,"f106":8},'
              '{"f2":10701.06,"f3":-3.03,"f6":1089100414192.45,"f12":"399001","f14":"深证成指","f104":220,"f105":2699,'
              '"f106":21}]}}')
BREADTH = {"up": 236 + 220, "down": 2113 + 2699, "flat": 8 + 21}
NEW_KEYS = ("dt", "zb", "lb", "lbd", "hi", "lo", "amt2", "up", "down", "flat", "c")


class Net:
    """probe_rt._curl 的替身: 按地址片段回罐头((状态码, 正文) 或正文), 记下每一次请求; 没准备的地址回 (0, "")。
    一个地址对上好几个片段时取最长的那个(80.push2.eastmoney.com 对上「push2.eastmoney.com」也对自己的那一段)"""

    def __init__(self):
        self.bodies, self.calls = {}, []

    def __call__(self, url, timeout=8, referer=""):
        self.calls.append(str(url))
        hit = max((k for k in self.bodies if k in str(url)), key=len, default=None)
        if hit is None:
            return 0, ""
        body = self.bodies[hit]
        return body if isinstance(body, tuple) else (200, body)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import server.rt as rt
    import probe_rt
    core = tmp_path / "c"
    (core / "data").mkdir(parents=True)
    shutil.copy(CORE / "config.yaml", core / "config.yaml")
    monkeypatch.setattr(rt, "RT_DB", tmp_path / "realtime.db")
    monkeypatch.setattr(rt, "CORE", core)
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    monkeypatch.setattr(rt, "_state", {"date": None, "samples": [], "updated_at": None})
    monkeypatch.setattr(rt, "_thread", None)
    monkeypatch.setattr(rt, "_gap_cooldown", {"until": None})
    for name in ("_day_cache", "_yday_curve_cache", "_yday_etf_curve_cache", "_yday_anchor_cache", "_mkline_cache",
                 "_prior_cache", "_comps_cache", "_bands_cache", "_etf_list_cache", "_mk_fail", "_prev_amt2_cache"):
        monkeypatch.setattr(rt, name, {}, raising=False)
    monkeypatch.setattr(rt, "_mk_fail_all", {"at": None}, raising=False)              # 分钟线连不上 / 状态码不对的时刻(所有代码一起退避)
    monkeypatch.setattr(rt, "_breadth_last", {"at": None, "v": None, "fail": None}, raising=False)   # fail: 两个域都不通的时刻(45 秒退避)
    monkeypatch.setattr(rt, "_q_cache", {"at": None, "v": None, "fail": []}, raising=False)
    monkeypatch.setattr(rt, "_etf_refill", {"date": None, "tries": 0}, raising=False)   # 盘中部署那一天「重启前那一段」的 ETF 要不要补
    monkeypatch.setattr(rt, "_mem_from", {"date": None, "old": False}, raising=False)   # 内存里的采样是不是从改版前写的那一行读来的
    monkeypatch.setattr(rt, "_flat_cache", {"sig": None, "days": {}}, raising=False)    # 个股日线库里各天的平盘家数
    net = Net()
    monkeypatch.setattr(probe_rt, "_curl", net)
    return {"rt": rt, "mp": monkeypatch, "db": tmp_path / "realtime.db", "core": core, "net": net}


SNAP = {"date": "2026-12-04", "close": 3618.69, "open": 3685.62, "high": 3685.62, "low": 3607.62,
        "volume1": 5.39e8, "amount1": 9.3416e11, "amount2": 1.0891e12,
        "zt_count": 37, "dt_count": 57, "zb_rate": 42.2, "lb_max": 6, "jl_rate": 18.4,
        "lb_dist": {"1": 28, "2": 5, "3": 2, "6": 1}}
COMPS = {"zt_count": -93.2, "rsi_lin": -3.4, "chg": -34.9, "rsi": -12.8}


def _mock_rt_score(mp):
    """rt_score / db 两个模块的替身: 快照带着整套涨停结构, 评分带着分量"""
    mp.setitem(sys.modules, "rt_score", types.SimpleNamespace(
        fetch_snapshot=lambda conn: dict(SNAP),
        compute_rt=lambda conn, s: {"score": -11.0, "v1": -6.4, "stage": "中性偏弱", "comps": dict(COMPS)},
        rt_series=lambda conn, s, minutes: [None] * len(minutes)))
    mp.setitem(sys.modules, "db", types.SimpleNamespace(connect=lambda: sqlite3.connect(":memory:")))


def _weights():
    import score
    return score.load_cfg()["weights"]


def _sentiment_db(core, rows):
    """临时目录里的行情库: rows = {表名: (建表语句, [行, …])}"""
    con = sqlite3.connect(str(core / "data" / "sentiment.db"))
    for name, (sql, data) in rows.items():
        con.execute(sql)
        if data:
            con.executemany(f"INSERT INTO {name} VALUES({','.join('?' * len(data[0]))})", data)
    con.commit()
    con.close()


def _archive(db, date, pts):
    """往临时实时库里放一天的存档: pts = [(时刻, 分数 | None) | (时刻, 分数, 这一采样点多带的键)]"""
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS rt_day(date TEXT PRIMARY KEY, updated_at TEXT, n INTEGER, payload TEXT)")
    samples = []
    for i, pt in enumerate(pts):
        samples.append({"t": pt[0], "close": 3000 + i, "cumvol": i, "cumamt": float(i), "score": pt[1], "v1": pt[1],
                        "stage": "中性", "zt": None, "jl": None, "etf": None, **(pt[2] if len(pt) > 2 else {})})
    con.execute("INSERT OR REPLACE INTO rt_day VALUES(?,?,?,?)",
                (date, "x", len(samples), json.dumps({"samples": samples})))
    con.commit()
    con.close()


# ════════════ 采样点多记的字段 ════════════

def test_a_tick_keeps_the_whole_limit_structure_day_range_and_the_second_market(env):
    """快照里本来就有、以前只存了涨停和接力率的那几项(跌停 / 炸板率 / 最高连板 / 连板梯队 / 日内高低 / 深市成交额),
    加上评分时本来就算了的分量, 现在都进采样点; 页面上的指标卡和分时小图靠它们"""
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 580.9)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: dict(BREADTH))
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 3)) == "ok"
    s = rt._state["samples"][0]
    assert (s["zt"], s["jl"], s["dt"], s["zb"], s["lb"]) == (37, 18.4, 57, 42.2, 6)
    assert s["lbd"] == {"1": 28, "2": 5, "3": 2, "6": 1}                  # 连板梯队: 几板几家
    assert (s["hi"], s["lo"]) == (3685.62, 3607.62)                         # 上证日内最高 / 最低
    assert s["amt2"] == round(SNAP["amount2"] / 1e8, 1)                     # 深市累计成交额(亿)
    assert round(s["cumamt"] + s["amt2"], 1) == round((SNAP["amount1"] + SNAP["amount2"]) / 1e8, 1)   # 两市成交额
    assert (s["up"], s["down"], s["flat"]) == (BREADTH["up"], BREADTH["down"], BREADTH["flat"])
    assert s["c"] == {"zt_count": -93.2, "chg": -34.9, "rsi": -12.8}        # 只留评分用的分量(rsi_lin 只给 V1 对照用, 不存)


def test_a_tick_without_breadth_still_records_the_rest(env):
    """涨跌家数那一路取不到: 别的字段照常记, 涨跌家数留空(不让一个辅助接口拖住整次采样)"""
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 580.9)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: None)
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 3)) == "ok"
    s = rt._state["samples"][0]
    assert (s["up"], s["down"], s["flat"]) == (None, None, None) and s["dt"] == 57


def test_breadth_is_summed_over_both_markets_and_survives_a_short_outage(env):
    """涨跌家数: 东财清单里沪市、深市各一行(f104 / f105 / f106 = 上涨 / 下跌 / 平盘), 合起来是全市场。
    接口一阵不通: 90 秒内沿用上一次的数, 再久就留空(不给页面上一个越来越旧的数)"""
    rt, net = env["rt"], env["net"]
    net.bodies["ulist.np"] = EM_BREADTH
    t0 = datetime(2026, 12, 4, 10, 0, 0)
    assert rt._fetch_breadth(t0) == BREADTH
    del net.bodies["ulist.np"]
    assert rt._fetch_breadth(t0.replace(minute=1)) == BREADTH              # 60 秒后: 沿用
    assert rt._fetch_breadth(t0.replace(minute=1, second=30)) == BREADTH   # 90 秒整: 还沿用
    assert rt._fetch_breadth(t0.replace(minute=1, second=31)) is None      # 过了 90 秒: 留空
    env["mp"].setattr(rt, "_breadth_last", {"at": None, "v": None})
    assert rt._fetch_breadth(t0) is None                                    # 从没成功过: 留空


def test_breadth_falls_back_to_the_mirror_host_and_ignores_a_broken_reply(env):
    rt, net = env["rt"], env["net"]
    net.bodies["push2.eastmoney.com"] = (0, "")
    net.bodies["80.push2.eastmoney.com"] = EM_BREADTH
    assert rt._fetch_breadth(datetime(2026, 12, 4, 10, 0)) == BREADTH
    assert [u.split("//")[1].split("/")[0].split(".eastmoney")[0] for u in net.calls] == ["push2", "80.push2"]
    net.calls.clear()
    net.bodies.clear()
    net.bodies["push2.eastmoney.com"] = (200, '{"data":{"diff":[{"f12":"000001","f104":0,"f105":0,"f106":100}]}}')
    assert rt._fetch_breadth(datetime(2026, 12, 4, 10, 5)) is None          # 上涨 0 家的伪报文不算数; 上一次的数已经过了 90 秒


def test_minute_samples_carry_the_new_keys(env):
    """盘后重建 / 历史回补出来的分钟样本是另起炉灶造的: 也带上这些键(先都是空), 页面不用为一类存档写两种读法"""
    rt, net = env["rt"], env["net"]
    net.bodies["minute/query?code=sh000001"] = json.dumps(
        {"data": {"sh000001": {"data": {"data": ["0930 3680.0 100", "0931 3681.0 200"]}}}})
    out = rt._minute_samples(7.5e11)
    assert [o["t"] for o in out] == ["09:30", "09:31"]
    for k in NEW_KEYS:
        assert k in out[0] and out[0][k] is None and out[1][k] is None, k


def test_rebuilding_a_day_keeps_what_the_ticks_recorded_minute_by_minute(env):
    """盘后重建会把 15 秒一档的原始采样换成分钟线(价格更准), 采样里那些只有盘中才采得到的字段(涨跌家数、连板梯队、
    深市成交额…)要按「这一分钟之前最近一次采样」带过去; 旧档没覆盖到的分钟留空, 不往后编。分量不带(一天只留一份, 见下一条)"""
    ticks = [{"t": "09:30:06", "zt": 11, "jl": 10.3, "etf": 5.4, "dt": 2, "zb": 20.0, "lb": 2, "lbd": {"1": 9, "2": 2},
              "hi": 1.5, "lo": 0.9, "amt2": 100.0, "up": 300, "down": 100, "flat": 5, "c": {"zt_count": -50.0}},
             {"t": "09:31:40", "zt": 14, "jl": 12.6, "etf": 7.5, "dt": 3, "zb": 25.0, "lb": 3, "lbd": {"1": 11, "2": 2, "3": 1},
              "hi": 1.6, "lo": 0.9, "amt2": 210.0, "up": 400, "down": 90, "flat": 6, "c": {"zt_count": -40.0}}]
    fresh = [{"t": t, "zt": None, "jl": None, "etf": None, **dict.fromkeys(NEW_KEYS)} for t in ("09:30", "09:31", "09:32")]
    REAL_CARRY(fresh, ticks)
    assert fresh[0]["t"] == "09:30"
    assert (fresh[0]["up"], fresh[0]["dt"], fresh[0]["lbd"], fresh[0]["amt2"], fresh[0]["c"], fresh[0]["hi"]) == (
        300, 2, {"1": 9, "2": 2}, 100.0, None, 1.5)
    assert fresh[1]["t"] == "09:31"                                        # 09:31:40 落在 09:31 这一分钟
    assert (fresh[1]["up"], fresh[1]["dt"], fresh[1]["lbd"], fresh[1]["c"]) == (400, 3, {"1": 11, "2": 2, "3": 1}, None)
    assert fresh[2]["t"] == "09:32"                                        # 旧档到 09:31 为止: 之后留空
    assert all(fresh[2][k] is None for k in ("zt", "jl", *NEW_KEYS))
    fresh2 = [{"t": "09:30"}]
    REAL_CARRY(fresh2, [{"t": "09:30", "zt": 11, "jl": 10.3}])             # 改版前的存档只有老字段: 照常带老字段
    assert fresh2[0] == {"t": "09:30", "zt": 11, "jl": 10.3}


def test_backfill_after_close_fuses_the_closing_breadth_into_the_last_point(env):
    """收盘后重建: 终值那一点(收盘)带着收盘时的涨停结构、涨跌家数和分量; 前面各分钟从原始采样里带过来"""
    rt, mp, net = env["rt"], env["mp"], env["net"]
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 580.9)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: dict(BREADTH))
    net.bodies["minute/query?code=sh000001"] = json.dumps(
        {"data": {"sh000001": {"data": {"data": ["0930 3680.0 100", "0945 3670.0 2e8", "1500 3618.69 538890760"]}}}})
    rt._state.update(date="2026-12-04", updated_at="x", samples=[{            # 原始采样: 09:45:50 一档, 之后盘中停过机
        "t": "09:45:50", "close": 3664.0, "cumvol": 1e8, "cumamt": 3000.0, "score": -12.0, "v1": -12.0, "stage": "中性偏弱",
        "zt": 32, "jl": 14.9, "etf": 85.1, "dt": 10, "zb": 30.0, "lb": 4, "lbd": {"1": 25, "2": 5, "4": 2},
        "hi": 3690.0, "lo": 3650.0, "amt2": 3300.0, "up": 900, "down": 3000, "flat": 40, "c": {"zt_count": -80.0}}])
    rt._persist_locked()
    assert rt.backfill_today(datetime(2026, 12, 4, 15, 30)) == "ok"
    first, mid, last = rt._state["samples"]
    assert [x["t"] for x in (first, mid, last)] == ["09:30", "09:45", "15:00"]
    assert first["up"] is None and first["zt"] is None and first["cumamt"] == 0.0    # 这一分钟之前还没有采样: 留空
    assert (mid["up"], mid["dt"], mid["lbd"], mid["amt2"], mid["c"]) == (900, 10, {"1": 25, "2": 5, "4": 2}, 3300.0, None)
    assert (last["score"], last["etf"]) == (-11.0, 580.9)                          # 终值融合末点
    assert (last["up"], last["down"], last["flat"]) == (BREADTH["up"], BREADTH["down"], BREADTH["flat"])
    assert last["dt"] == 57 and last["lbd"] == {"1": 28, "2": 5, "3": 2, "6": 1} and last["c"] == {"zt_count": -93.2, "chg": -34.9, "rsi": -12.8}
    assert (first["cumamt"], mid["cumamt"]) == (0.0, round(9341.6 * 2e8 / 538890760, 1))   # 分钟线的累计额按量比从终值倒推


# ════════════ 接口多给的数据 ════════════

IDX_DDL = ("CREATE TABLE index_daily(code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, "
           "volume REAL, amount REAL, pct_chg REAL)")
IDX_ROWS = [
    ("1.000001", "2026-12-03", 3657.99, 3673.76, 3649.47, 3664.02, 4.43e8, 7.2872e11, -0.1),
    ("0.399106", "2026-12-03", 2090.0, 2095.0, 2085.0, 2089.93, 5.0e8, 8.9955e11, -0.02),
    ("1.000001", "2026-12-04", 3685.62, 3685.62, 3607.62, 3618.69, 5.39e8, 9.3416e11, -1.24),
    ("0.399106", "2026-12-04", 2090.0, 2092.0, 2015.0, 2019.98, 7.1e8, 1.0891e12, -3.35),
    ("0.399001", "2026-12-04", 11090.49, 11147.61, 10701.06, 10701.06, 7.1e8, 1.0891e12, -3.03),
    ("0.399006", "2026-12-04", 2483.87, 2502.82, 2354.09, 2354.09, 2.1e8, 5.1807e11, -4.48),
    ("1.000688", "2026-12-04", 1408.16, 1416.28, 1356.61, 1361.08, 1.26e7, 1.2571e11, -1.60),
    ("1.000001", "2026-12-05", 1, 1, 1, 1, 1, 1, 0)]                      # 显示日之后的行不该被取到
MOOD_DDL = ("CREATE TABLE mood_raw(date TEXT, zt_count INTEGER, dt_count INTEGER, zb_count INTEGER, zb_rate REAL, "
            "lb_max INTEGER, lb2_count INTEGER, prev_zt_chg REAL, up_count INTEGER, down_count INTEGER, "
            "jl_rate REAL, yzt_count INTEGER, zt_source TEXT)")
MOOD_ROWS = [
    ("2026-12-03", 87, 15, 27, 23.7, 10, 23, None, 3368, 1690, 27.7, 83, None),
    ("2026-12-04", 37, 57, None, 42.2, 6, 16, None, 460, 5096, 18.4, 87, None)]
ETF_DDL = "CREATE TABLE etf_daily(code TEXT, date TEXT, close REAL, amount REAL, name TEXT, vol REAL)"
NATION = ("159915.SZ", "510050.SH", "510300.SH", "510310.SH", "510330.SH", "510500.SH", "512100.SH", "588000.SH")
OFFICIAL_1203 = round(3.083e7 / 1e5, 1)          # etf_daily 里 12-03 国家队 8 只的合计(亿)
# 12-03: 国家队 8 只各 1/8(合计 308.3 亿 — 合计要 8 只齐才算数), 外加一行不属于国家队口径的深成指ETF(MI-1 另存的): 不进合计
ETF_ROWS = [(c, "2026-12-03", 1.0, 3.083e7 / 8, "x", 1) for c in NATION] + [("159903.SZ", "2026-12-03", 1.0, 9.0e6, "深成指ETF", 1)]
SENT_DDL = "CREATE TABLE sentiment(date TEXT, score REAL, stage TEXT, components TEXT, weights TEXT)"


def _ctx(env):
    _sentiment_db(env["core"], {"index_daily": (IDX_DDL, IDX_ROWS), "mood_raw": (MOOD_DDL, MOOD_ROWS),
                                "etf_daily": (ETF_DDL, ETF_ROWS), "sentiment": (SENT_DDL, [])})


def test_meta_gives_the_display_day_its_own_numbers_and_yesterday_as_the_baseline(env):
    """显示 12-04: 那一天的开高低收 / 涨跌幅、收盘的涨停结构与涨跌家数、库里有的几个指数的收盘, 以及前一天沪市 / 深市的成交额
    (两市成交额「较昨日同时刻」的基准)。显示日之后的行不取"""
    import score
    _ctx(env)
    m = env["rt"]._meta("2026-12-04")
    assert (m["prev_date"], m["prev_close"]) == ("2026-12-03", 3664.02)
    assert (m["prev_amt"], m["prev_amt2"]) == (round(7.2872e11 / 1e8, 1), round(8.9955e11 / 1e8, 1))
    assert m["prev_etf_yi"] == round(3.083e7 / 1e5, 0)
    assert m["day"] == {"open": 3685.62, "high": 3685.62, "low": 3607.62, "close": 3618.69, "pct": -1.24,
                        "amt": round(9.3416e11 / 1e8, 1)}
    assert m["mood"] == {"zt_count": 37, "dt_count": 57, "zb_rate": 42.2, "lb_max": 6, "jl_rate": 18.4,
                         "up_count": 460, "down_count": 5096}
    assert [(x["code"], x["name"], x["close"], x["pct"]) for x in m["idxs"]] == [
        ("sh000001", "上证指数", 3618.69, -1.24), ("sz399001", "深证成指", 10701.06, -3.03),
        ("sz399006", "创业板指", 2354.09, -4.48), ("sh000688", "科创50", 1361.08, -1.60), ("sz399106", "深证综指", 2019.98, -3.35)]   # 代码 = 腾讯那边的写法, 和实时概览对得上
    assert m["idxs"][0]["amt"] == round(9.3416e11 / 1e8, 1)
    th = sorted(score.load_cfg()["thresholds"])                         # 分档线 = 配置里的阈值升序(不把生产的阈值抄在用例里)
    assert m["thresholds"] == th and len(th) == 8 and th == sorted(set(th)) and len(m["labels"]) == len(th) + 1


def test_meta_for_a_day_the_database_does_not_have_leaves_those_parts_empty(env):
    _sentiment_db(env["core"], {"index_daily": (IDX_DDL, []), "mood_raw": (MOOD_DDL, []), "etf_daily": (ETF_DDL, [])})
    m = env["rt"]._meta("2026-12-04")
    assert m["day"] is None and m["mood"] is None and m["idxs"] == []
    assert m["prev_date"] is None and m["prev_close"] is None and "prev_amt" not in m and "prev_amt2" not in m


def test_prior_paths_are_the_earlier_archives_aligned_to_the_minute_grid(env):
    """「近几日路径」: 显示日之前最近的 4 个存档日, 各自的情绪分按分钟对齐成 242 个槽(同分钟取最后一个采样);
    整天都没有分数的存档不列; 实时库被写过之后缓存要作废"""
    rt = env["rt"]
    _archive(env["db"], "2026-11-27", [("10:30:07", -5.0), ("10:30:40", -6.0), ("14:00", -7.0)])
    _archive(env["db"], "2026-11-30", [("09:30", None), ("15:00", None)])           # 没有分数的一天: 不列
    _archive(env["db"], "2026-12-01", [("09:31", 3.5)])
    _archive(env["db"], "2026-12-04", [("09:30", 99.0)])                            # 显示日自己不算
    _archive(env["db"], "2026-12-05", [("09:30", 88.0)])                            # 显示日之后的不算
    prior = rt._prior_scores("2026-12-04")
    assert [p["date"] for p in prior] == ["2026-11-27", "2026-12-01"]              # 旧 → 新
    a, b = prior[0]["pts"], prior[1]["pts"]
    assert len(a) == 242 and len(b) == 242
    assert [i for i, v in enumerate(a) if v is not None] == [rt._tmin("10:30"), rt._tmin("14:00")]
    assert [i for i, v in enumerate(b) if v is not None] == [rt._tmin("09:31")]
    assert a[rt._tmin("10:30")] == -6.0 and a[rt._tmin("14:00")] == -7.0           # 同一分钟两个采样: 取后一个
    assert b[rt._tmin("09:31")] == 3.5
    assert rt._prior_scores("2026-12-04")[0] is prior[0]                           # 第二次读的是缓存
    _archive(env["db"], "2026-12-02", [("09:30", 1.0)])
    rt._persist_locked()                                                           # 实时库被写过: 缓存作废
    assert [p["date"] for p in rt._prior_scores("2026-12-04")] == ["2026-11-27", "2026-12-01", "2026-12-02"]
    assert rt._prior_scores("2026-11-27") == []


def test_components_come_from_the_latest_tick_or_fall_back_to_the_closing_row(env):
    """分量面板的数据: 盘中用最新采样点里的分量(来源 tick); 老存档日没有, 退回库里那一天的收盘分量(来源 close);
    两处都没有就不给。只列评分用的分量, 带上权重和中文名; 「今日合成」= 可用分量按权重归一(平滑之前)"""
    rt = env["rt"]
    w = _weights()
    got = rt._comps("2026-12-04", {"c": {"zt_count": -93.2, "rsi": -12.8, "rsi_lin": -3.4}})
    assert got["source"] == "tick" and got["values"] == {"zt_count": -93.2, "rsi": -12.8}
    assert got["weights"] == w and got["labels"]["zt_count"] == "涨停家数" and got["labels"]["amp"] == "振幅×方向"
    assert got["raw"] == round((-93.2 * w["zt_count"] - 12.8 * w["rsi"]) / (w["zt_count"] + w["rsi"]), 1)
    assert got["stored"] is None
    comps = {"zt_count": -93.2, "rsi_lin": -3.4, "chg": -34.9, "vol_und": -43.4}
    _sentiment_db(env["core"], {"sentiment": (SENT_DDL, [("2026-12-04", -10.1, "中性偏弱", json.dumps(comps), None)])})
    got = rt._comps("2026-12-04", {"score": -11.0})
    assert got["source"] == "close" and got["values"] == {"zt_count": -93.2, "chg": -34.9}
    assert got["raw"] == round((-93.2 * w["zt_count"] - 34.9 * w["chg"]) / (w["zt_count"] + w["chg"]), 1)
    assert got["stored"] == -10.1
    assert rt._comps("2026-12-03", {}) is None


def test_latest_and_day_payloads_carry_health_components_and_prior_paths(env):
    """页面一次请求要的东西都在: 服务器的「现在」、采集健康(距上次采样几秒 / 采集线程在不在)、分量、近几日路径、分档线"""
    import score
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 1.0)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: None)
    _archive(env["db"], "2026-12-03", [("09:30", -3.0)])
    rt.tick(datetime(2026, 12, 4, 10, 0, 3))
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 13), raising=False)
    st = rt.latest()
    assert st["now"] == "2026-12-04 10:00:13" and st["live"] is True
    assert st["health"] == {"age_s": 10, "poller_alive": False}
    assert st["comps"]["source"] == "tick" and st["comps"]["values"]["zt_count"] == -93.2
    assert [p["date"] for p in st["meta"]["prior"]] == ["2026-12-03"]
    th = sorted(score.load_cfg()["thresholds"])
    assert st["meta"]["thresholds"] == th and "中性偏弱" in st["meta"]["labels"]
    d = rt.day("2026-12-04")
    assert d["comps"]["source"] == "tick" and [p["date"] for p in d["meta"]["prior"]] == ["2026-12-03"]
    assert d["health"] == {"age_s": 10, "poller_alive": False} and d["now"] == "2026-12-04 10:00:13"


def test_quotes_are_parsed_cached_and_one_dead_source_does_not_take_the_rest_down(env):
    """指数概览 + 外围行情: 三个接口各取各的, 哪个不通就少哪一块; 盘中 30 秒、休市 120 秒内重复请求不再出网"""
    rt, mp, net = env["rt"], env["mp"], env["net"]
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 0), raising=False)
    net.bodies.update({"q=sh000001": QT_SH + QT_SZ + QT_BJ, "q=hkHSI": QT_HSI + QT_DJI, "hq.sinajs.cn": SINA})
    q = rt.quotes()
    assert q["ts"] == "2026-12-04 10:00:00"
    assert [(x["code"], x["name"], x["price"], x["pct"], x["amt"]) for x in q["idx"]] == [
        ("sh000001", "上证指数", 3618.69, -1.24, round(93416027 / 1e4, 1)),
        ("sz399001", "深证成指", 10701.06, -3.03, round(108910041 / 1e4, 1)),
        ("sz399303", "国证2000", 8017.33, round((8017.33 / 8367.80 - 1) * 100, 2), round(59098338 / 1e4, 1)),
        ("bj899050", "北证50", 829.12, round((829.12 / 879.50 - 1) * 100, 2), round(1705309.92 / 1e4, 1))]   # 北证50 的报文比 A 股指数短一组字段, 也认得
    assert (q["idx"][0]["open"], q["idx"][0]["high"], q["idx"][0]["low"]) == (3685.62, 3685.62, 3607.62)
    assert q["idx"][1]["open"] == 11090.49 and q["idx"][3]["high"] == 888.93 and q["idx"][3]["low"] == 829.12
    assert [(x["code"], x["name"], x["price"], x["pct"]) for x in q["global"]] == [
        ("hkHSI", "恒生指数", 22272.52, -1.17), ("usDJI", "道琼斯", 50760.79, -0.77),
        ("hf_CHA50CFD", "A50期货", 12780.06, round((12780.06 - 12734) / 12734 * 100, 2)),
        ("fx_susdcnh", "美元/离岸人民币", 6.665, round((6.665 - 6.6595) / 6.6595 * 100, 2)),          # 名字里带「美元/」: 涨跌说的是这一对汇率
        ("DINIW", "美元指数", 104.9478, round((104.9478 - 105.0501) / 105.0501 * 100, 2)),
        ("hf_GC", "COMEX黄金", 3820.236, round((3820.236 - 3770.9) / 3770.9 * 100, 2)),
        ("hf_CL", "NYMEX原油", 82.956, round((82.956 - 84.36) / 84.36 * 100, 2))]
    assert q["missing"] == [] and len(net.calls) == 3
    assert [x.get("t") for x in q["global"]] == ["2026/12/04 18:31:13", "2026-12-04 16:48:34", None, None, None, None, None]
    assert (q["idx"][0]["t"], q["idx"][3]["t"]) == ("20261204161427", "20261204153337")
    rt.quotes()                                                     # 盘中 30 秒内: 读缓存(页面 10 秒刷一回, 三回里两回不出网)
    rt.quotes()
    assert len(net.calls) == 3
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 29), raising=False)
    rt.quotes()
    assert len(net.calls) == 3
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 31), raising=False)
    rt.quotes()
    assert len(net.calls) == 6
    net.bodies["hq.sinajs.cn"] = (0, "")                             # 新浪不通: 只少新浪那几项
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 1, 2), raising=False)
    q = rt.quotes()
    assert [x["code"] for x in q["global"]] == ["hkHSI", "usDJI"] and len(q["idx"]) == 4 and q["missing"] == []
    net.bodies["q=sh000001"] = QT_NONE                               # 腾讯说没有这个代码(代码写错了)
    net.bodies["q=hkHSI"] = QT_NONE
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 1, 33), raising=False)
    q = rt.quotes()
    assert (q["idx"], q["global"], q["missing"]) == ([], [], ["idx", "global"])      # 两块都没有: 这个结论只留 10 秒
    assert rt._q_cache["fail"] == ["idx", "global"]
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 1, 42), raising=False)
    rt.quotes()
    assert len(net.calls) == 12
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 1, 43), raising=False)
    rt.quotes()
    assert len(net.calls) == 15
    net.bodies.update({"q=sh000001": QT_SH + QT_SZ + QT_BJ, "q=hkHSI": QT_HSI + QT_DJI})   # 腾讯恢复了(新浪还不通: 只少一块)
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0, 0), raising=False)  # 周六: 过了缓存期, 重新取; 之后 120 秒内读缓存
    assert rt.quotes()["ts"] == "2026-12-05 10:00:00" and len(net.calls) == 18
    rt.quotes()
    assert len(net.calls) == 18
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 1, 59), raising=False)
    rt.quotes()
    assert len(net.calls) == 18
    net.bodies["q=sh000001"] = QT_NONE                               # 指数那一路不通、外围还在: 只少一块
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 4, 1), raising=False)
    q = rt.quotes()
    assert (q["idx"], q["missing"], rt._q_cache["fail"], len(q["global"])) == ([], ["idx"], ["idx"], 2) and len(net.calls) == 21
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 4, 12), raising=False)
    rt.quotes()                                                      # 只少一块不算全失败: 不按 10 秒重取, 照 120 秒的缓存走
    assert len(net.calls) == 21


def test_quotes_with_every_source_dead_are_retried_after_ten_seconds_not_two_minutes(env):
    rt, mp, net = env["rt"], env["mp"], env["net"]
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0, 0))
    q = rt.quotes()
    assert (q["idx"], q["global"], q["missing"]) == ([], [], ["idx", "global"]) and len(net.calls) == 3
    rt.quotes()                                                     # 全空的结论只留 10 秒: 马上再来还是读它
    assert len(net.calls) == 3
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0, 11))
    rt.quotes()
    assert len(net.calls) == 6


def test_bad_numbers_in_a_quote_are_dropped_not_drawn(env):
    """报价里出现「-」这种非数字: 这一条不画, 不能变成 NaN / 0 画到页面上"""
    rt, net = env["rt"], env["net"]
    broken = ('v_sz399001="51~深证成指~399001~-~11035.20~11090.49~710847894~' + "~" * 60
              + '20261204161415~-334.14~-3.03~11147.61~10701.06~";\n')
    net.bodies["q=sh000001"] = broken
    assert rt.quotes()["idx"] == []
    net.bodies["q=sh000001"] = 'v_sz399001="51~深证成指~399001~10701.06~11035.20~11090.49~";\n'   # 字段不够 38 个: 整条不算
    rt._q_cache["at"] = None
    assert rt.quotes()["idx"] == []


def _qt(code, price, prev, mid, tail):
    """拼一条腾讯报文: 开头 6 个固定字段 + 中间的占位(mid) + 时间戳起的那一段(tail)"""
    return f'v_{code}="1~某指数~{code}~{price}~{prev}~100.5~' + "~".join([*mid, *tail]) + '";\n'


def test_a_quote_whose_fields_are_not_where_we_think_is_dropped(env):
    """报文的字段位置和想的不一样: 报文里的涨跌幅和自己按现价、昨收算的对不上 → 整条不要。宁可不画, 不画错。
    成交量也是 14 位数字: 时间戳只在后面一段里找"""
    rt = env["rt"]
    zeros = ["0"] * 24
    wrong = _qt("x1", "100.0", "100.0", zeros, ["20261204150000", "3.0", "3.0", "101.0", "99.0", "p/v/a", "1", "2"])   # 现价 = 昨收, 报文却说 +3%
    assert rt._parse_qt_list(wrong) == {}
    shifted = _qt("x2", "103.0", "100.0", ["12345678901234"] + ["0"] * 23,                      # 前段有个 14 位的成交量
                  ["2026-12-04 15:00:00", "3.0", "3.0", "104.0", "99.5", "p", "1", ""])
    got = rt._parse_qt_list(shifted)["x2"]                                                      # 按真时间戳往下数
    assert (got["pct"], got["high"], got["low"], got["t"]) == (3.0, 104.0, 99.5, "2026-12-04 15:00:00") and got["amt"] is None
    early = _qt("x3", "103.0", "100.0", ["20261204150000"] + ["0"] * 23, ["3.0", "3.0", "104.0", "99.5", "p", "1", "20000", "x"])
    assert rt._parse_qt_list(early) == {}                                                       # 只有前段有一个像时间戳的 14 位数: 不认


def test_quote_fields_that_are_infinite_are_dropped_like_nan(env):
    """腾讯报文里今开 / 最高 / 最低是 inf 的(这三个不拿涨跌幅交叉核对): 当没有, 和 NaN 一样。
    以前只挡 NaN: inf 进了 /rt/quotes 的 JSON(写成 `Infinity`), 浏览器解析不了 — 指数概览和外围行情两块一起显示成「没取到」, 直到缓存过期"""
    rt = env["rt"]
    bad = _qt("x1", "103.0", "100.0", ["0"] * 24, ["20261204150000", "3.0", "3.0", "inf", "-inf", "p/v/a", "1", "20000", "x"])
    f = bad.split("~")                                                       # 今开(第 5 个字段)也改成 inf: _qt 把它写死成 100.5
    f[5] = "inf"
    got = rt._parse_qt_list("~".join(f))["x1"]
    assert (got["open"], got["high"], got["low"]) == (None, None, None) and (got["price"], got["pct"], got["amt"]) == (103.0, 3.0, 2.0)
    json.dumps(got, allow_nan=False)                                         # 整份写得成严格的 JSON
    assert (rt._num("nan"), rt._num("inf"), rt._num("-Infinity"), rt._num(""), rt._num(None), rt._num("-1.5")) == (None, None, None, None, None, -1.5)


def test_yesterday_curve_also_gives_the_price_at_the_same_minute(env, monkeypatch):
    """昨日累计额曲线多带一份「昨日同一时刻的点位」(px): 分时主图画「昨日同时刻」那条虚线用。
    分钟线里收盘价认不出的那些分钟不带(累计额照常有 — 它只用量)"""
    rt = env["rt"]
    bars = [["20261203093000", "3650.0", "3651.0", "3655.0", "3649.0", "100"],
            ["20261203093100", "3651.0", "3653.0", "3654.0", "3650.0", "300"],
            ["20261203093200", "3653.0", "bad", "3654.0", "3650.0", "100"]]
    monkeypatch.setattr(rt, "_mkline", lambda code="sh000001", n=800: bars)
    monkeypatch.setattr(rt, "_yday_amt_anchor", lambda d: 5000.0)
    out = rt._yday_curve("2026-12-04")
    assert out["date"] == "2026-12-03" and out["total_yi"] == 5000
    assert out["px"] == {"09:30": 3651.0, "09:31": 3653.0}
    assert out["points"] == {"09:30": round(5000 * 100 / 500, 1), "09:31": round(5000 * 400 / 500, 1), "09:32": 5000.0}


def test_quotes_endpoint_serves_the_cached_quotes(server_app, monkeypatch):
    from server import rt
    monkeypatch.setattr(rt, "quotes", lambda now=None: {"ts": "2026-12-04 10:00:00", "idx": [], "global": [], "missing": []})
    r = server_app["client"].get("/admin/api/rt/quotes")
    assert r.status_code == 200 and r.get_json()["ts"] == "2026-12-04 10:00:00"


def test_yesterday_etf_curve_is_fetched_once_per_display_day(env, monkeypatch):
    """昨日 ETF 曲线原先每次请求都重拉 8 只 ETF 的分钟线(盘中页面每 10 秒请求一次): 按显示日缓存"""
    rt = env["rt"]
    _sentiment_db(env["core"], {"etf_daily": (ETF_DDL, ETF_ROWS)})
    calls = []

    def mkline(code="sh000001", n=800):
        calls.append(code)
        return [["20261203093000", "1.0", "1.0", "1.0", "1.0", "100"], ["20261203150000", "1.0", "1.0", "1.0", "1.0", "300"]]
    monkeypatch.setattr(rt, "_mkline", mkline)
    a = REAL_ETF_CURVE("2026-12-04")
    b = REAL_ETF_CURVE("2026-12-04")
    assert a is b and calls[0] == "sh000001" and len(calls) == 9      # 上证一次(用例里的行情库没有交易日历: 从它的分钟线里找前一交易日) + 8 只各一次
    assert a["date"] == "2026-12-03" and a["total_yi"] == round(3.083e7 / 1e5, 1)
    assert a["points"] == {"09:30": round(a["total_yi"] * 100 / 400, 1), "15:00": a["total_yi"]}
    REAL_ETF_CURVE("2026-12-04")
    assert len(calls) == 9


# ════════════ 连板梯队来自涨停名单 ════════════

def test_pool_snapshot_counts_the_limit_up_ladder(monkeypatch):
    """tushare 涨停名单里每一行的连板数(limit_times)数一遍 → {几板: 家数}; 跌停 / 炸板的行不计, 涨停行里连板数是空的也不计
    (不当成 0 板, 也不拿它去算最高连板)"""
    import rt_score as RS
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE mood_raw(date TEXT, zt_count INTEGER)")
    conn.execute("INSERT INTO mood_raw VALUES('2026-12-03', 88)")
    df = pd.DataFrame({"limit": ["U", "U", "U", "U", "U", "U", "D", "Z"],
                       "limit_times": [1, 1, 2, 2, 6, None, None, None]})      # 末尾那个 U: 涨停了、连板数缺着
    monkeypatch.setitem(sys.modules, "tushare_api", types.SimpleNamespace(has_token=lambda: True, limit_list_d=lambda d: df))
    snap = RS._pool_snapshot(conn)
    assert snap["lb_dist"] == {"1": 2, "2": 2, "6": 1}
    assert snap["zt_count"] == 6 and snap["dt_count"] == 1 and snap["lb_max"] == 6
    assert snap["zb_rate"] == round(1 / (6 + 1) * 100, 1) and snap["jl_rate"] == round(3 / 88 * 100, 1)


# ════════════ 宽基 ETF 是哪一组 / 昨日曲线读前一交易日的存档 ════════════

# 腾讯 qt 给国家队 8 只的报文原样(2026-12-06 取, 显示的是 12-04 收盘), 每只一段, 顺序 = 清单的顺序
QT_ETF = (
    'v_sh510050="1~上证50ETF华夏~510050~2.891~2.895~2.906~13407111~4639753~8767359~2.890~1901~2.889~998~2.888'
    '~10760~2.887~4084~2.886~2325~2.891~2045~2.892~9705~2.893~219~2.894~216~2.895~1232~~20261204161450~-0'
    '.004~-0.14~2.909~2.877~2.891/13407111/3870947480~13407111~387095~5.39~~~2.909~2.877~1.11~719.55~719.'
    '55~0.00~3.185~2.606~1.61~6651~2.887~~~~~~387094.7480~9.8005~339~   A~ETF~-5.31~-0.65~~~~3.204~2.739~'
    '1.51~1.44~-2.95~24889266800~24889266800~19.86~-3.47~24889266800~-0.02~2.8917~-3.12~-0.17~2.8915~CNY~'
    '0~___D__F__N~2.900~-27920~";\n'
    'v_sh510300="1~沪深300ETF华泰柏瑞~510300~4.080~4.129~4.152~38800066~17162459~21637607~4.080~29227~4.079~237'
    '8~4.078~2274~4.077~1935~4.076~4220~4.081~13577~4.082~854~4.083~581~4.084~134~4.085~3471~~20261204161'
    '450~-0.049~-1.19~4.154~4.069~4.080/38800066/15892235848~38800066~1589224~6.70~~~4.154~4.069~2.06~236'
    '3.72~2363.72~0.00~4.542~3.716~2.01~21417~4.096~~~~~~1589223.5848~489.5592~11999~   A~ETF~-11.88~-1.9'
    '7~~~~5.095~3.952~1.54~-1.07~-11.71~57934387700~57934387700~36.52~-13.08~57934387700~-0.11~4.0845~-10'
    '.01~-0.34~4.0814~CNY~0~___D__F__N~4.090~-25242~";\n'
    'v_sh510310="1~沪深300ETF易方达~510310~3.974~4.011~4.018~18893282~12839932~6053350~3.973~1158~3.972~6136~3'
    '.971~460~3.970~194~3.969~1852~3.974~9450~3.975~2709~3.976~257~3.977~36~3.978~96~~20261204161454~-0.0'
    '37~-0.92~4.039~3.956~3.974/18893282/7513168959~18893282~751317~5.61~~~4.039~3.956~2.07~1338.39~1338.'
    '39~0.00~4.412~3.610~4.23~-2748~3.977~~~~~~751316.8959~25.7118~647~   A~ETF~-11.27~-1.68~~~~4.940~3.8'
    '41~1.69~-0.87~-11.47~33678644000~33678644000~-12.30~-12.52~33678644000~0.09~3.9703~-9.41~-0.15~3.967'
    '7~CNY~0~___D__F__N~3.981~-12536~";\n'
    'v_sh510330="1~沪深300ETF华夏~510330~4.257~4.305~4.315~1006370~461621~544749~4.256~181~4.255~1004~4.254~1'
    '0~4.253~60~4.252~521~4.257~1490~4.258~623~4.259~200~4.260~183~4.261~50~~20261204161459~-0.048~-1.11~'
    '4.329~4.244~4.257/1006370/431119672~1006370~43112~0.43~~~4.329~4.244~1.97~997.99~997.99~0.00~4.736~3'
    '.875~0.51~-770~4.284~~~~~~43111.9672~122.7719~2884~   A~ETF~-11.74~-1.80~~~~5.305~4.121~1.70~-1.11~-'
    '11.66~23443449800~23443449800~-17.82~-12.84~23443449800~-0.07~4.2599~-9.87~-0.16~4.2580~CNY~0~___D__'
    'F__N~4.247~997~";\n'
    'v_sh510500="1~中证500ETF南方~510500~6.445~6.639~6.676~12425915~6553772~5872142~6.444~877~6.443~187~6.442'
    '~77~6.441~370~6.440~1531~6.445~10347~6.446~4991~6.447~193~6.448~81~6.449~343~~20261204161450~-0.194~'
    '-2.92~6.723~6.445~6.445/12425915/8138760242~12425915~813876~8.54~~~6.723~6.445~4.19~938.12~938.12~0.'
    '00~7.303~5.975~1.56~-12913~6.550~~~~~~813876.0242~108.8561~1689~   A~ETF~-12.63~0.64~~~~9.156~5.834~'
    '6.48~-2.78~-17.17~14555768600~14555768600~-67.97~-22.13~14555768600~-0.05~6.4484~-6.78~-0.14~6.4507~'
    'CNY~0~___D__F__N~6.438~1815~";\n'
    'v_sh512100="1~中证1000ETF南方~512100~2.466~2.570~2.585~25702084~11675515~14026569~2.465~8524~2.464~1743~'
    '2.463~2156~2.462~4119~2.461~13855~2.466~18721~2.467~5946~2.468~80098~2.469~11903~2.470~9804~~2026120'
    '4161433~-0.104~-4.05~2.605~2.466~2.466/25702084/6466342103~25702084~646634~7.76~~~2.605~2.466~5.41~8'
    '16.72~816.72~0.00~2.827~2.313~0.73~-96075~2.516~~~~~~646634.2103~398.0864~16143~   A~ETF~-18.83~0.08'
    '~~~~3.615~2.222~7.22~-6.94~-20.09~33119217600~33119217600~-61.25~-26.12~33119217600~-0.06~2.4674~-14'
    '.88~-0.16~2.4694~CNY~0~___D__F__N~2.460~13788~";\n'
    'v_sh588000="1~科创50ETF华夏~588000~1.442~1.459~1.485~88967406~42282850~46684556~1.441~141459~1.440~10069'
    '1~1.439~71416~1.438~92727~1.437~74936~1.442~377946~1.443~15724~1.444~30569~1.445~39275~1.446~31941~~'
    '20261204161458~-0.017~-1.17~1.498~1.435~1.442/88967406/13013321160~88967406~1301332~8.54~~~1.498~1.4'
    '35~4.32~1502.33~1502.33~0.00~1.751~1.167~0.91~-14226~1.463~~~~~~1301332.1160~725.8884~50339~   A~ETF'
    '~1.76~-0.35~~~~2.390~1.197~10.92~8.75~-15.33~104183668200~104183668200~-1.46~-0.96~104183668200~-0.2'
    '8~1.4460~3.44~-0.28~1.4395~CNY~0~___D__F__N~1.435~277439~";\n'
    'v_sz159915="51~创业板ETF易方达~159915~2.370~2.479~2.495~78085896~36583961~41501935~2.369~23828~2.368~34189'
    '~2.367~15365~2.366~27835~2.365~21072~2.370~134983~2.371~143011~2.372~29167~2.373~15934~2.374~9453~~2'
    '0261204161409~-0.109~-4.40~2.519~2.370~2.370/78085896/19024241881~78085896~1902424~13.51~~~2.519~2.3'
    '70~6.01~1370.27~1370.27~0.00~2.975~1.983~1.15~-210259~2.436~~~~~~1902424.1881~1582.1172~66756~   A~E'
    'TF~-25.61~-4.09~~~~4.395~2.170~6.28~-4.44~-28.83~57817454936~57817454936~-46.23~-28.36~57817454936~-'
    '0.10~2.3723~-22.32~-0.25~2.3701~CNY~0~~2.360~42936~";\n')
# 这 8 只各自的成交额(万): 从上面的报文里人工抄的, 和页面用的解析函数各记各的
QT_ETF_AMT = {"510050": 387095, "510300": 1589224, "510310": 751317, "510330": 43112,
              "510500": 813876, "512100": 646634, "588000": 1301332, "159915": 1902424}
CAL_DDL = "CREATE TABLE calendar(cal_date TEXT PRIMARY KEY, is_open INTEGER, pretrade_date TEXT)"
CAL_ROWS = [("20261201", 1, "20261130"), ("20261202", 1, "20261201"), ("20261203", 1, "20261202"),
            ("20261204", 1, "20261203"), ("20261205", 0, "20261204"), ("20261206", 0, "20261204"),
            ("20261207", 1, "20261204")]
SH_1203 = round(7.2872e11 / 1e8, 1)              # index_daily 里 12-03 上证的成交额(亿)


def _hm(i):
    """分钟槽 i 的时刻(09:30 = 0; 上午 121 个, 下午 13:00 起)"""
    m = 9 * 60 + 30 + i if i <= 120 else 13 * 60 + (i - 121)
    return f"{m // 60:02d}:{m % 60:02d}"


NEW_SAMPLE_KEYS = ("amt2", "lbd", "c", "up")   # 改版后的采样点 / 重建的分钟样本才有的键


def _day_archive(db, date, fn, slots=range(242), raw=False, new=True):
    """一整天的存档: slots 里的每个分钟槽一个采样; raw = True 是原始采样的日子(每个槽两档、时刻带秒, 另加盘前 09:15、
    收盘后 15:05 各一档)。fn(i, sec) → 这一刻的采样点(i = 槽号; 盘前 / 收盘后那两档是 -1 / 242; sec 是秒)。
    new = True: 改版后的代码采的(payload 里记着 etf = national, 采样点里带着改版后才有的键);
    False: 改版前采的(payload 里没有记, 只有老字段)"""
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS rt_day(date TEXT PRIMARY KEY, updated_at TEXT, n INTEGER, payload TEXT)")

    def one(i, sec):
        s = dict(fn(i, sec))
        return s if not new else {**dict.fromkeys(NEW_SAMPLE_KEYS), **s}     # 夹具自己给了的键(分量 c 之类)以夹具为准
    samples = []
    if raw:
        samples.append({"t": "09:15:03", **one(-1, "03")})
    for i in slots:
        for sec in (("05", "37") if raw else ("",)):
            samples.append({"t": f"{_hm(i)}:{sec}" if sec else _hm(i), **one(i, sec)})
    if raw:
        samples.append({"t": "15:05:45", **one(242, "45")})
    payload = {"samples": samples, **({"etf": "national"} if new else {})}   # 改版后的代码写存档时在 payload 里记下「ETF 是官方口径那一组」
    con.execute("INSERT OR REPLACE INTO rt_day VALUES(?,?,?,?)",
                (date, "x", len(samples), json.dumps(payload)))
    con.commit()
    con.close()


def _read_day(rt, date):
    """临时实时库里某一天的存档: (payload 这个字典, 样本数); 没有这一天 → (None, 0)"""
    con = sqlite3.connect(str(rt.RT_DB))
    row = con.execute("SELECT n, payload FROM rt_day WHERE date=?", (date,)).fetchone()
    con.close()
    return (json.loads(row[1]), row[0]) if row else (None, 0)


def _basket(final_1204):
    """行情库里 12-04 国家队 8 只的合计 = final_1204 亿(加上 12-03 那两行)"""
    return ETF_ROWS + [(c, "2026-12-04", 1.0, final_1204 * 1e5 / 8, "x", 1) for c in NATION]


def _count_calls(mp, rt, seen):
    """把 rt 的三个函数包一层, 记下每次调用"""
    for name in ("_meta", "_yday_curve", "_yday_etf_curve"):
        real = getattr(rt, name)

        def wrapped(*a, _n=name, _f=real, **k):
            seen.append(_n)
            return _f(*a, **k)
        mp.setattr(rt, name, wrapped)


def _no_network_yesterday(mp, rt):
    """前一交易日的存档可用时不该出网: 腾讯分钟线、tushare 那两条路一走就报错"""
    mp.setattr(rt, "_mkline", lambda *a, **k: pytest.fail("有存档就不该去拉腾讯分钟线"))
    mp.setattr(rt, "_yday_amt_anchor", lambda d: pytest.fail("有存档就不该去问 tushare"))


def _segs():
    """QT_ETF 拆回一段一段(每只一段)"""
    return [s + '";\n' for s in QT_ETF.split('";\n') if s]


def test_the_etf_basket_is_the_quotes_database_s_national_team_list(env):
    """页面上的「宽基 ETF」= 行情库国家队口径那 8 只(core/fetch_etf.ETF_INDEXES), 只从那一处来。
    以前 rt.py 里写死的是另一组(深证100ETF / 嘉实300 / 创业板50 在里面, 易方达300 / 华夏300 / 科创50ETF 不在):
    12-04 当日采到 581 亿(少两成多), 拿去比的「昨日总量」却是这 8 只的合计 — 不是同一组东西"""
    rt, net = env["rt"], env["net"]
    import fetch_etf as FE
    assert NATION == tuple(sorted(FE.ETF_INDEXES)) and len(NATION) == 8
    want = tuple(sorted((f"{c[-2:].lower()}{c[:6]}", c) for c in NATION))
    assert rt._etf_list() == want
    assert {q for q, _d in want} == {"sz159915", "sh510050", "sh510300", "sh510310", "sh510330", "sh510500", "sh512100", "sh588000"}
    net.bodies["qt.gtimg.cn/q="] = QT_ETF
    assert rt._fetch_etf_amount_yi() == round(sum(QT_ETF_AMT.values()) / 1e4, 2) == 743.5   # = etf_daily 12-04 这 8 只的合计
    assert net.calls == ["https://qt.gtimg.cn/q=" + ",".join(q for q, _d in want)]
    assert len(_segs()) == 8 and [s.split("~")[2] for s in _segs()] == list(QT_ETF_AMT)     # 抄的账和报文是同一批(同一个顺序)


def test_the_etf_basket_follows_the_list_wherever_it_changes(env):
    """清单只在 fetch_etf.ETF_INDEXES 一处: 那边换了标的, 采样请求跟着换(不再各处各抄一份)"""
    rt, net, mp = env["rt"], env["net"], env["mp"]
    mp.setattr(rt, "_etf_list_cache", {"v": (("sh510050", "510050.SH"), ("sz159915", "159915.SZ"))})
    net.bodies["qt.gtimg.cn/q="] = "".join(s for s in _segs() if s.split("~")[2] in ("510050", "159915"))
    assert rt._fetch_etf_amount_yi() == round((QT_ETF_AMT["510050"] + QT_ETF_AMT["159915"]) / 1e4, 2)
    assert net.calls == ["https://qt.gtimg.cn/q=sh510050,sz159915"]


def test_without_the_list_no_etf_numbers_are_made_up(env):
    """清单取不到(core 里的模块导不进来): ETF 那几项不给数, 不退回以前写死的那一组"""
    rt, net, mp = env["rt"], env["net"], env["mp"]
    rt._etf_list_cache.clear()
    mp.setitem(sys.modules, "fetch_etf", None)
    assert rt._etf_list() == ()
    assert rt._fetch_etf_amount_yi() is None and rt._minute_etf(5.0) == {} and net.calls == []
    assert rt._etf_total(sqlite3.connect(":memory:"), on="2026-12-03") is None


def test_minute_etf_mapping_asks_for_the_same_eight(env):
    """断块自愈时给补进来的分钟配 ETF 累计额(_minute_etf): 拉的也是这 8 只"""
    rt, mp = env["rt"], env["mp"]
    import probe_rt
    calls = []

    def minute(url, timeout=8, referer=""):
        code = url.split("code=")[1]
        calls.append(code)
        return 200, json.dumps({"data": {code: {"data": {"data": ["0930 1.0 100", "1500 1.0 1000"]}}}})
    mp.setattr(probe_rt, "_curl", minute)
    assert rt._minute_etf(800.0) == {"09:30": 80.0, "15:00": 800.0}
    assert sorted(calls) == [q for q, _d in rt._etf_list()] and len(calls) == 8


def test_yesterday_total_of_the_etfs_counts_only_the_national_team_eight(env):
    """「昨日总量」(meta.prev_etf_yi)只算国家队口径那 8 只: 行情库里跟着一起存的深成指ETF(159903)不进来"""
    rt = env["rt"]
    _sentiment_db(env["core"], {"index_daily": (IDX_DDL, IDX_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    m = rt._meta("2026-12-04")
    assert (m["prev_etf_yi"], m["prev_etf_date"]) == (round(OFFICIAL_1203), "2026-12-03")
    assert round((3.083e7 + 9.0e6) / 1e5) != m["prev_etf_yi"]            # 要是连 159903 一起算了, 是另一个数


def test_a_quotes_database_without_the_etf_table_still_gives_the_rest_of_the_baseline(env):
    """行情库里没有 ETF 表 / 表是老的(没有 code 这一列): 「昨日 ETF 总量」这一项不给, 昨收这些照常"""
    rt = env["rt"]
    _sentiment_db(env["core"], {"index_daily": (IDX_DDL, IDX_ROWS)})
    m = rt._meta("2026-12-04")
    assert "prev_etf_yi" not in m and "prev_etf_date" not in m and m["prev_close"] == 3664.02 and "error" not in m
    _sentiment_db(env["core"], {"etf_daily": ("CREATE TABLE etf_daily(date TEXT, amount REAL)", [("2026-12-03", 3.083e7)])})
    m = rt._meta("2026-12-04")
    assert "prev_etf_yi" not in m and m["prev_close"] == 3664.02 and "error" not in m


def test_yesterday_curves_come_from_the_previous_day_s_archive(env):
    """前一交易日的存档里有每分钟的累计额和点位(采样时接口给的真值): 昨日累计额曲线、昨日同一时刻的点位、昨日 ETF 曲线
    都直接读它, 不出网(以前每次都拉腾讯分钟线 + 8 只 ETF 的分钟线 + 问 tushare 要官方额); 末值拉齐到官方总额"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS),
                                "etf_daily": (ETF_DDL, ETF_ROWS)})
    prev = lambda i, _s: {"close": 3650 + i * 0.5, "cumamt": round(7200.0 * (i + 1) / 242, 1), "etf": OFFICIAL_1203 * (i + 1) / 242}     # noqa: E731
    _day_archive(env["db"], "2026-12-03", prev)
    _no_network_yesterday(mp, rt)
    y = rt._yday_curve("2026-12-04")
    k = SH_1203 / prev(241, "")["cumamt"]                        # 采到的末值 7200 亿 → 拉齐到官方的 7287.2(两边本来就是同一个数, 差不到 1%)
    assert (y["date"], y["src"], y["total_yi"]) == ("2026-12-03", "archive", 7287.0)
    assert y["points"]["09:30"] == round(prev(0, "")["cumamt"] * k, 1) and y["points"]["15:00"] == SH_1203
    assert len(y["points"]) == 242 and list(y["points"]) == [_hm(i) for i in range(242)]      # 按时间先后(13:00 排在 11:30 后)
    assert (y["px"]["09:30"], y["px"]["11:30"], y["px"]["13:00"], y["px"]["15:00"]) == (3650.0, 3710.0, 3710.5, 3770.5)
    e = rt._yday_etf_curve("2026-12-04")
    ke = OFFICIAL_1203 / prev(241, "")["etf"]
    assert (e["date"], e["src"], e["anchor"], e["total_yi"]) == ("2026-12-03", "archive", "official", OFFICIAL_1203)   # 形态读存档, 末值按官方合计
    assert e["points"]["15:00"] == OFFICIAL_1203 and e["points"]["09:30"] == round(prev(0, "")["etf"] * ke, 1)
    assert env["net"].calls == []
    assert rt._yday_curve("2026-12-04") is y and rt._yday_etf_curve("2026-12-04") is e       # 再读是缓存


def test_a_raw_tick_archive_is_aligned_to_minutes_the_way_today_is(env):
    """15 秒一档的原始存档(时刻带秒, 外加盘前 09:15、收盘后 15:05 两档): 每个分钟槽取这一分钟最后一个采样 —
    和页面给今天对齐分钟槽是同一个取法; 盘前 / 收盘后那两档不在 242 个槽里, 不进来"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS),
                                "etf_daily": (ETF_DDL, ETF_ROWS)})

    def raw(i, sec):
        if i == -1:                                              # 盘前那一档: 不在任何分钟槽里
            return {"close": 3599.0, "cumamt": 0.0, "etf": 0.0}
        if i == 242:                                             # 收盘后那一档: ETF 的数和槽里的对不上(抄错了似的), 不该影响「这一天采到多少」
            return {"close": 3841.5, "cumamt": 727.0, "etf": 1.0}
        late = sec == "37"                                       # 每分钟的第二档才是这一分钟的末值
        return {"close": 3600 + i + (0.25 if late else 0.0), "cumamt": round(7200.0 * (i + 1) / 242, 1) + (0.5 if late else 0.0),
                "etf": OFFICIAL_1203 * (i + 1) / 242 + (0.1 if late else 0.0)}
    _day_archive(env["db"], "2026-12-03", raw, raw=True)
    _no_network_yesterday(mp, rt)
    y = rt._yday_curve("2026-12-04")
    k = SH_1203 / raw(241, "37")["cumamt"]
    assert len(y["points"]) == 242 and "09:15" not in y["points"] and "15:05" not in y["points"]
    assert (y["points"]["09:30"], y["points"]["09:31"], y["points"]["15:00"]) == (
        round(raw(0, "37")["cumamt"] * k, 1), round(raw(1, "37")["cumamt"] * k, 1), SH_1203)
    assert (y["px"]["09:30"], y["px"]["15:00"]) == (raw(0, "37")["close"], raw(241, "37")["close"]) == (3600.25, 3841.25)
    e = rt._yday_etf_curve("2026-12-04")
    ke = OFFICIAL_1203 / raw(241, "37")["etf"]
    assert (e["points"]["09:30"], e["points"]["15:00"]) == (round(raw(0, "37")["etf"] * ke, 1), OFFICIAL_1203)
    assert rt._same_etf_basket("2026-12-03") is True                  # 「这一天采到多少」只看 242 个槽里的采样: 收盘后那一档(它的数对不上)不算
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    con.execute("DELETE FROM index_daily WHERE date='2026-12-03'")    # 行情库里还没有前一交易日的官方额(更新链没跑到)
    con.commit()
    con.close()
    y2 = rt._yday_curve("2026-12-04")                                 # 行情库变了 → 缓存作废、重算: 末值就用采样到的原值, 不拉齐也不写 0
    assert y2["total_yi"] == round(raw(241, "37")["cumamt"], 0) and y2["points"]["15:00"] == raw(241, "37")["cumamt"]
    assert y2["points"]["09:30"] == round(raw(0, "37")["cumamt"], 1) and y2["src"] == "archive"


def test_an_archive_with_a_hole_in_it_is_not_used_as_yesterday(env):
    """走完了(首末都在)但中间缺了一大段的存档: 不拿来当昨日(缺的那一段画出来是错的), 改用腾讯分钟线;
    缺得少的(230 个槽以上)照用"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS),
                                "etf_daily": (ETF_DDL, ETF_ROWS)})
    fn = lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 1.0 * (i + 1)}     # noqa: E731
    _day_archive(env["db"], "2026-12-03", fn, slots=list(range(100)) + list(range(200, 242)))   # 142 个槽
    bars = [["20261203093000", "3640.0", "3641.0", "3642.0", "3639.0", "100"], ["20261203150000", "3660.0", "3664.02", "3665.0", "3659.0", "300"]]
    calls = []
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: calls.append(code) or bars)
    mp.setattr(rt, "_yday_amt_anchor", lambda d: SH_1203)
    y = rt._yday_curve("2026-12-04")
    assert y["src"] == "mkline" and y["points"] == {"09:30": round(SH_1203 * 100 / 400, 1), "15:00": SH_1203}
    e = rt._yday_etf_curve("2026-12-04")
    assert (e["src"], e["anchor"], e["points"]["15:00"]) == ("mkline", "official", OFFICIAL_1203)
    assert len(calls) == 1 + 8                                    # 上证 1 次 + ETF 8 只各 1 次
    for n, used in ((229, False), (230, True)):
        _day_archive(env["db"], "2026-12-03", fn, slots=list(range(n - 1)) + [241])
        rt._yday_curve_cache.clear()
        assert (rt._yday_curve("2026-12-04") or {}).get("src") == ("archive" if used else "mkline"), n


def test_without_a_calendar_or_a_usable_archive_the_minute_bars_are_used(env):
    """没有交易日历(查不出前一交易日是哪天) / 前一交易日没有存档: 走腾讯分钟线; 分钟线也没有 → 不给, 且不缓存"""
    rt, mp = env["rt"], env["mp"]
    bars = [["20261203093000", "3640.0", "3641.0", "3642.0", "3639.0", "100"], ["20261203150000", "3660.0", "3664.02", "3665.0", "3659.0", "300"]]
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: bars)
    mp.setattr(rt, "_yday_amt_anchor", lambda d: SH_1203)
    assert rt._prev_open_day("2026-12-04") is None                   # 行情库还没有日历
    assert rt._yday_curve("2026-12-04")["src"] == "mkline"
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS),
                                "etf_daily": (ETF_DDL, ETF_ROWS)})
    assert rt._prev_open_day("2026-12-04") == "2026-12-03" and rt._prev_open_day("2026-12-07") == "2026-12-04"   # 周一的前一交易日是周五
    assert rt._prev_open_day("2026-12-05") == "2026-12-04" and rt._prev_open_day("2026-10-29") is None
    rt._yday_curve_cache.clear()
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: [])
    mp.setattr(rt, "_yday_amt_anchor", lambda d: None)
    assert rt._yday_curve("2026-12-04") is None and rt._yday_curve_cache == {}
    assert rt._yday_curve("2026-12-04") is None and rt._yday_curve(None) is None


def test_an_old_basket_day_is_compared_with_what_was_sampled_the_day_before(env):
    """回看改版前采的那一天(ETF 累计额是另一组 8 只的, 到收盘和官方口径的合计差了两成多): 昨日的线和总量按前一天
    采到的同一组给 — 12-04 采到 581 亿, 该比的是 12-03 采到的 237 亿, 不是官方口径的 308 亿"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS), "etf_daily": (ETF_DDL, _basket(743.5))})
    prev = lambda i, _s: {"close": 3650 + i, "cumamt": round(7200.0 * (i + 1) / 242, 1), "etf": 236.5 * (i + 1) / 242}     # noqa: E731
    old = lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 580.9 * (i + 1) / 242}      # noqa: E731
    _day_archive(env["db"], "2026-12-03", prev, new=False)
    _day_archive(env["db"], "2026-12-04", old, new=False)
    _no_network_yesterday(mp, rt)
    assert rt._same_etf_basket("2026-12-04") is False and rt._same_etf_basket("2026-12-03") is False   # 前一天采的也是那一组
    e = rt._yday_etf_curve("2026-12-04")
    last = prev(241, "")["etf"]                                  # 236.5
    assert (e["src"], e["anchor"], e["total_yi"], e["points"]["15:00"]) == ("archive", "sampled", last, last)
    assert e["points"]["09:30"] == round(prev(0, "")["etf"], 1) and e["points"]["11:30"] == round(prev(120, "")["etf"], 1)
    y = rt._yday_curve("2026-12-04")
    assert y["src"] == "archive" and y["total_yi"] == 7287.0    # 上证那条不受影响: 末值照旧拉齐到官方额


def test_what_counts_as_the_same_etf_basket(env):
    """「这一天采的 ETF 是不是官方口径这一组」: 先看是哪一版代码采的(采样点里带不带改版后才有的键) —
    改版前采的是另一组 8 只, 合计碰巧和官方口径差不多也不算同一组(真实存档 11-20 那天两组合计只差几个点, 光按比例分就分错了);
    新的一组再核数: 采满一天、和官方合计差不到一成 → 是, 差得多(某只整天没回之类) → 不是;
    盘中(这一天还没走完)、官方还没有这一天的数、没有这一天的存档 → 算是(不去猜)"""
    rt = env["rt"]

    def put(final, official, slots=range(242), new=True):
        """12-04 这一天: 采样到收盘是 final 亿; official = 行情库里这一天的官方合计(亿), None = 还没有"""
        (env["core"] / "data" / "sentiment.db").unlink(missing_ok=True)
        rows = ETF_ROWS + ([(c, "2026-12-04", 1.0, official * 1e5 / 8, "x", 1) for c in NATION] if official else [])
        _sentiment_db(env["core"], {"etf_daily": (ETF_DDL, rows)})
        _day_archive(env["db"], "2026-12-04",
                     lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": final * (i + 1) / 242}, slots=slots, new=new)

    for final, official, same in ((743.5, 743.5, True), (683.6, 743.5, True), (580.9, 743.5, False), (580.9, None, True)):
        put(final, official)
        assert rt._same_etf_basket("2026-12-04") is same, (final, official)
    put(743.5, 743.5, new=False)                                 # 改版前采的: 合计和官方口径一模一样也不是同一组
    assert rt._same_etf_basket("2026-12-04") is False
    put(300.0, 743.5, slots=range(60))                           # 只采到 10:30: 盘中, 采到的本来就少, 不比
    assert rt._same_etf_basket("2026-12-04") is True
    assert rt._same_etf_basket("2026-12-03") is True and rt._same_etf_basket(None) is True     # 没有这一天的存档 / 没给日子


def test_the_yesterday_etf_total_decides_the_reference_line_on_the_page(env):
    """页面上 ETF 图的参考线(「昨日总量」)和「达成昨日」用的是 meta.prev_etf_yi: 昨日曲线按哪一组给, 它就是哪一组的数"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS), "etf_daily": (ETF_DDL, _basket(743.5))})
    prev = lambda i, _s: {"close": 3650 + i, "cumamt": round(7200.0 * (i + 1) / 242, 1), "etf": 236.5 * (i + 1) / 242}     # noqa: E731
    _day_archive(env["db"], "2026-12-03", prev, new=False)
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 580.9 * (i + 1) / 242}, new=False)
    _no_network_yesterday(mp, rt)
    d = rt.day("2026-12-04")
    assert (d["meta"]["yday_etf"]["anchor"], d["meta"]["prev_etf_yi"], d["meta"]["prev_etf_date"]) == ("sampled", prev(241, "")["etf"], "2026-12-03")
    # 显示日换成新的一组(采到的合计和官方口径对得上), 前一天也是新的一组(它的形态才用得上)
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": round(7200.0 * (i + 1) / 242, 1), "etf": OFFICIAL_1203 * (i + 1) / 242})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 743.5 * (i + 1) / 242})
    rt._yday_etf_curve_cache.clear()
    d = rt.day("2026-12-04")
    assert (d["meta"]["yday_etf"]["src"], d["meta"]["yday_etf"]["anchor"], d["meta"]["prev_etf_yi"], d["meta"]["prev_etf_date"]) == (
        "archive", "official", OFFICIAL_1203, "2026-12-03")
    assert d["meta"]["yday"]["src"] == "archive" and d["meta"]["yday"]["total_yi"] == 7287.0


def test_latest_falls_back_to_the_archived_day_without_doing_its_work_twice(env):
    """休市时 latest() 回退到最近一个存档日: 以前 day() 算过一遍对比基准和昨日曲线之后 latest() 又算一遍(每 30 秒一次的请求);
    现在直接用 day() 配好的那一份"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    both = lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": OFFICIAL_1203 * (i + 1) / 242,   # noqa: E731
                          "score": -5.0, "c": {"zt_count": -20.0}}
    _day_archive(env["db"], "2026-12-03", both)                   # 前一交易日也有存档: 昨日曲线读它, 不出网
    _day_archive(env["db"], "2026-12-04", both)
    seen = []
    _count_calls(mp, rt, seen)
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 6, 10, 0, 0), raising=False)       # 周日: 今天没有采样
    st = rt.latest()
    assert (st["date"], st["fallback"], st["live"]) == ("2026-12-04", True, False)
    assert seen == ["_meta", "_yday_curve", "_yday_etf_curve"]                            # 各一次(day() 里那一次)
    assert st["comps"]["source"] == "tick" and st["meta"]["prev_etf_yi"] == OFFICIAL_1203
    assert (st["meta"]["yday"]["src"], st["meta"]["yday_etf"]["src"]) == ("archive", "archive")
    assert (st["now"], st["health"]) == ("2026-12-06 10:00:00", {"age_s": None, "poller_alive": False})
    seen.clear()
    tick = {"date": "2026-12-07", "updated_at": "2026-12-07 10:00:03", "samples": [{"t": "10:00:03", "close": 3600.0, "score": -5.0}]}
    mp.setattr(rt, "_state", tick)
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 7, 10, 0, 13), raising=False)      # 周一盘中有采样: 不回退
    st = rt.latest()
    assert st["live"] is True and st["date"] == "2026-12-07" and seen == ["_meta", "_yday_curve", "_yday_etf_curve"]
    assert (st["meta"]["yday"]["date"], st["health"]["age_s"]) == ("2026-12-04", 10)      # 周一的「昨日」= 上周五的存档
    # 「实时」要三个条件都成立: 今天有采样、在交易时段里、内存里的不是回退的(上一个交易日采的)
    mp.setattr(rt, "_state", {"date": "2026-12-04", "updated_at": "2026-12-04 15:00:03", "samples": [{"t": "15:00:03", "close": 3600.0}]})
    st = rt.latest()                                                   # 盘中, 内存里却还是上周五的采样: 回退, 不是实时
    assert (st["live"], st["fallback"], st["date"]) == (False, True, "2026-12-04")
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 7, 20, 0, 13), raising=False)
    mp.setattr(rt, "_state", tick)
    st = rt.latest()                                                   # 今天有采样, 但已经收盘: 也不是实时
    assert (st["live"], st["fallback"], st["health"]["age_s"]) == (False, False, 36010)


def test_rewriting_old_archives_drops_the_cached_yesterday_curves(env):
    """昨日曲线按显示日缓存, 读的是前一交易日的存档: 盘中采样落库(只写今天)不作废; 历史回补重写了以前的存档日才作废"""
    rt, mp = env["rt"], env["mp"]
    mp.setattr(rt, "_yday_curve_cache", {"2026-12-04": {"x": 1}})
    mp.setattr(rt, "_yday_etf_curve_cache", {"2026-12-04": {"x": 2}})
    mp.setattr(rt, "_state", {"date": "2026-12-07", "updated_at": "2026-12-07 10:00:03", "samples": [{"t": "10:00:03", "close": 3600.0}]})
    rt._persist_locked()                                           # 盘中每 15 秒一次的采样落库(只写今天)
    assert rt._yday_curve_cache == {"2026-12-04": {"x": 1}} and rt._yday_etf_curve_cache == {"2026-12-04": {"x": 2}}
    mp.setattr(rt, "_state", {"date": None, "samples": [], "updated_at": None})
    _mock_rt_score(mp)
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-11-06": [("09:30", 3600.0, 100.0, 1.0), ("15:00", 3601.0, 400.0, 4.0)]})
    assert rt.backfill_hist(now=datetime(2026, 11, 7, 16, 0))["filled"] == ["2026-11-06"]   # 历史回补重写了一个存档日
    assert rt._yday_curve_cache == {} and rt._yday_etf_curve_cache == {}
    mp.setattr(rt, "_yday_curve_cache", {"2026-12-04": {"x": 1}})
    assert rt.backfill_hist(now=datetime(2026, 11, 7, 16, 0))["skipped"] == 1               # 没有要补的: 没写库
    assert rt._yday_curve_cache == {"2026-12-04": {"x": 1}}


def test_every_test_runs_against_temporary_realtime_databases():
    """conftest 的默认隔离: server.rt 的实时库和行情库目录在每个用例里都指到临时目录(各测试文件自带的夹具可以再改)"""
    import server.rt as rt
    assert rt.RT_DB.name == "_isolated_realtime.db" and rt.CORE.name == "_isolated_core"
    assert (rt.CORE / "config.yaml").exists() and not (rt.CORE / "data" / "sentiment.db").exists()
    assert rt.RT_DB.parent != Path(rt.__file__).resolve().parent.parent / "core" / "data"


def test_weights_follow_the_config_every_time_and_survive_it_being_unreadable(env, monkeypatch):
    """页面上分量面板的权重每次现读(和算分时同一份): 管理台改了权重, 「今日合成」跟着变;
    配置读不了: 15 个分量的权重记 0, 分量照列, 「今日合成」这一次算不了(不拿旧的权重硬算)"""
    import score
    rt = env["rt"]
    assert rt._score_weights() == score.load_cfg()["weights"]
    now = {k: 0.0 for k in score.load_cfg()["weights"]}
    now.update(zt_count=0.5, rsi=0.5)
    monkeypatch.setattr(score, "load_cfg", lambda: {"weights": now})
    assert rt._score_weights() == now
    got = rt._comps("2026-12-04", {"c": {"zt_count": -40.0, "rsi": 20.0}})
    assert got["values"] == {"zt_count": -40.0, "rsi": 20.0} and got["raw"] == -10.0      # (−40 × 0.5 + 20 × 0.5) / 1
    monkeypatch.setattr(score, "load_cfg", lambda: (_ for _ in ()).throw(OSError("配置读不了")))
    w = rt._score_weights()
    assert set(w) == set(rt._V2_KEYS) and len(w) == 15 and not any(w.values())
    got = rt._comps("2026-12-04", {"c": {"zt_count": -40.0, "rsi": 20.0, "rsi_lin": 3.0}})
    assert got["values"] == {"zt_count": -40.0, "rsi": 20.0} and got["raw"] is None
    s = rt._sample_from("10:00:00", dict(SNAP), {"score": -1.0, "v1": -2.0, "stage": "中性", "comps": COMPS}, 1.0)
    assert s["c"] == {"zt_count": -93.2, "chg": -34.9, "rsi": -12.8}                     # 采样照记: 只留评分用的分量


# ════════════ 第一轮评审(2026-12-06)之后补的 ════════════

def _insert(core, table, rows):
    """往临时行情库里已有的表追加行"""
    con = sqlite3.connect(str(core / "data" / "sentiment.db"))
    con.executemany(f"INSERT INTO {table} VALUES({','.join('?' * len(rows[0]))})", rows)
    con.commit()
    con.close()


def test_a_transport_failure_in_the_side_sources_costs_only_that_source(env):
    """涨跌家数 / ETF 那两路辅助接口传输上出了岔子 — 真 _curl 遇到按本地编码解不开的正文时不回 (0, "")、抛 AttributeError —
    只是这一路这一次没有数。以前异常一路穿到 tick() 的外层: 价格 / 情绪都取到了, 采样点却一个不存(整天零采样)"""
    import probe_rt
    rt, net, mp = env["rt"], env["net"], env["mp"]
    _mock_rt_score(mp)

    def boom(url, timeout=8, referer=""):
        if "ulist.np" in url:
            raise AttributeError("'NoneType' object has no attribute 'rsplit'")
        return net(url, timeout, referer)
    mp.setattr(probe_rt, "_curl", boom)
    net.bodies["qt.gtimg.cn/q="] = QT_ETF
    assert rt._fetch_breadth(datetime(2026, 12, 4, 10, 0, 3)) is None
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 3)) == "ok"
    s = rt._state["samples"][0]
    assert (s["close"], s["etf"], s["zt"]) == (3618.69, 743.5, 37) and (s["up"], s["down"], s["flat"]) == (None, None, None)
    mp.setattr(probe_rt, "_curl", lambda url, timeout=8, referer="": (_ for _ in ()).throw(OSError("curl 起不来")))
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 18)) == "ok"           # ETF、涨跌家数两路的传输都断了: 采样点照存
    s = rt._state["samples"][-1]
    assert (s["etf"], s["up"], s["close"]) == (None, None, 3618.69)
    assert rt._fetch_etf_amount_yi() is None and rt._fetch_breadth(datetime(2026, 12, 4, 10, 0, 19)) is None


def test_a_code_whose_yesterday_is_only_half_in_the_window_is_left_out_of_the_shape(env):
    """腾讯分钟线的窗口头部把某一只的「前一交易日」截掉了: 这一只不算(形态里不少它一整天的量, 也不拿半截来充);
    8 只都只剩半截 → 没有昨日那条线, 只剩参考线"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    full = [["20261203093000", "1", "1", "1", "1", "100"], ["20261203150000", "1", "1", "1", "1", "300"]]
    half = [["20261203134400", "1", "1", "1", "1", "100"], ["20261203150000", "1", "1", "1", "1", "100"]]
    codes = [q for q, _d in rt._etf_list()]
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: half if code == codes[0] else full)
    assert rt._mkline_etf_shape("2026-12-03") == ({"09:30": 700.0, "15:00": 2100.0}, True)   # 7 只 × 100 / × 300
    e = rt._yday_etf_curve("2026-12-04")
    assert (e["src"], e["anchor"], e["points"]) == ("mkline", "official", {"09:30": round(OFFICIAL_1203 * 100 / 400, 1), "15:00": OFFICIAL_1203})
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: half)
    assert rt._mkline_etf_shape("2026-12-03") == (None, True)                                    # 窗口里没有这一天的整段: 不是「暂时取不到」
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 236.5 * (i + 1) / 242}, new=False)
    rt._yday_etf_curve_cache.clear()
    e = rt._yday_etf_curve("2026-12-04")           # 前一天采的是旧的一组(形态不能用), 分钟线又都只剩半截
    assert (e["src"], e["anchor"], e["total_yi"], e["points"]) == (None, "official", OFFICIAL_1203, {})


def test_an_etf_whose_previous_day_in_the_minute_bars_is_a_different_day_is_left_out(env):
    """8 只里有一只的分钟线缺了前一交易日(它那边「上一交易日」是更早的一天): 这一只不混进形态 —
    不然那一天的每一分钟都少它一整天的量, 而且混进了另一天的数"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    full = [["20261203093000", "1", "1", "1", "1", "100"], ["20261203150000", "1", "1", "1", "1", "300"]]
    older = [["20261202093000", "1", "1", "1", "1", "999"], ["20261202150000", "1", "1", "1", "1", "999"]]
    codes = [q for q, _d in rt._etf_list()]
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: older if code == codes[0] else full)
    assert rt._mkline_etf_shape("2026-12-03") == ({"09:30": 700.0, "15:00": 2100.0}, True)   # 7 只 × 100 / × 300


def test_no_comparable_yesterday_total_means_no_reference_line_not_an_older_days_total(env):
    """新的一组的日子, 前一交易日采的是改版前那一组、行情库里又还没有它的官方合计: 没有可比的「昨日总量」 —
    参考线和「达成昨日」都不给。_meta 给的是库里最近一个有合计的日子(可能更早), 不拿它来充"""
    rt, mp = env["rt"], env["mp"]
    rows = ETF_ROWS + [(c, "2026-12-02", 1.0, 48995902.6 / 8, "x", 1) for c in NATION]      # 12-02、12-03 有合计, 12-04 没有
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, rows)})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 580.9 * (i + 1) / 242}, new=False)
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: [])
    mp.setattr(rt, "_state", {"date": "2026-12-07", "updated_at": "2026-12-07 10:00:03", "samples": [{"t": "10:00:03", "close": 3600.0, "score": -5.0, "etf": 120.0}]})
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 7, 10, 0, 13), raising=False)
    st = rt.latest()
    assert st["live"] is True and st["meta"]["yday_etf"] == {"date": "2026-12-04", "total_yi": None, "anchor": None, "src": None, "points": {}}
    assert st["meta"]["prev_etf_yi"] is None and st["meta"]["prev_etf_date"] == "2026-12-04"


def test_a_broken_minute_bars_source_does_not_take_the_page_down(env):
    """前一交易日没有可用的存档、只能走腾讯分钟线那条退路的时候, 分钟线那边传输出了岔子(真 _curl 遇到解不开的正文会抛异常):
    昨日曲线只是不给, 页面数据照常返回 — 以前异常穿出 latest(), 整个接口回 500, 分时和情绪也一起没了"""
    import probe_rt
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "score": -5.0}, slots=[241])   # 只有这一天(前一交易日没有存档)
    mp.setattr(probe_rt, "_curl", lambda url, timeout=8, referer="": (_ for _ in ()).throw(AttributeError("rsplit of None")))
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 6, 10, 0, 0), raising=False)
    st = rt.latest()
    assert st["date"] == "2026-12-04" and len(st["samples"]) == 1 and st["fallback"] is True
    assert st["meta"]["yday"] is None and st["meta"]["yday_etf"] is None and st["meta"]["prev_close"] == 3664.02
    d = rt.day("2026-12-04")
    assert d["meta"]["yday"] is None and d["meta"]["yday_etf"] is None and d["meta"]["prev_close"] == 3664.02   # 回看的接口也一样
    assert rt._yday_curve_cache == {} and rt._yday_etf_curve_cache == {}                 # 没取到的不缓存(下回再试)


def test_backfill_today_survives_a_broken_side_source(env):
    """盘后重建也一样: 涨跌家数那一路抛异常, 重建照常做完(以前异常穿出去, 轮询线程的外层把它吞掉, 当天的自动历史回补也跟着跳过)"""
    import probe_rt
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    mp.setattr(probe_rt, "_curl", lambda url, timeout=8, referer="": (_ for _ in ()).throw(AttributeError("rsplit of None")))
    mp.setattr(rt, "_minute_samples", lambda a: [rt._blank("09:30", close=3680.0), rt._blank("15:00", close=3618.69)])
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: None)
    assert rt.backfill_today(datetime(2026, 12, 4, 23, 0)) == "ok"
    assert len(rt._state["samples"]) == 2 and rt._state["samples"][-1]["up"] is None


def test_quotes_survive_a_broken_transport_and_do_not_hammer(env):
    """/rt/quotes: 三路的传输都抛异常 → 回「两块都没有」(不是 500), 并且这个结论也留 10 秒, 不让页面每 10 秒的刷新把它打成连珠炮"""
    import probe_rt
    rt, mp = env["rt"], env["mp"]
    mp.setattr(probe_rt, "_curl", lambda url, timeout=8, referer="": (_ for _ in ()).throw(AttributeError("rsplit of None")))
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 0), raising=False)
    assert rt.quotes()["missing"] == ["idx", "global"]
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 5), raising=False)
    assert rt.quotes()["missing"] == ["idx", "global"] and rt._q_cache["fail"] == ["idx", "global"]


def test_breadth_answers_in_other_shapes_are_summed_or_refused():
    """东财的清单有时是对象(下标当键)而不是数组; 行不是字典 → 不抛异常(以前抛的是 AttributeError, 调用方只接了 ValueError)"""
    import probe_rt as P
    obj = {"data": {"diff": {"0": {"f12": "000001", "f104": 236, "f105": 2113, "f106": 8},
                             "1": {"f12": "399001", "f104": 220, "f105": 2699, "f106": 21}}}}
    assert P.parse_em_breadth(obj) == {"up": 456, "down": 4812, "flat": 29, "markets": ["000001", "399001"]}
    assert P.parse_em_breadth({"data": {"diff": [{"f104": "-"}, "x", None]}}) == {}
    assert P.parse_em_breadth({"data": {"diff": [{"f104": 0, "f105": 2113, "f106": 8}]}}) == {}      # 涨跌两边缺一边就不算: 哪一边是 0 都一样
    assert P.parse_em_breadth({"data": {"diff": None}}) == {} and P.parse_em_breadth([]) == {} and P.parse_em_breadth(None) == {}


def test_the_closing_score_is_looked_up_even_when_the_latest_tick_carries_components(env):
    """采样点里带着分量(改版之后每一天都这样)时, 库里那一天的收盘评分以前根本不去查 —
    于是「当日收盘评分」「→ 当日评分」以后永远显示不出来, 只有改版前的老存档日才有"""
    rt = env["rt"]
    assert rt._comps("2026-12-04", {"c": {"zt_count": -93.2}})["stored"] is None            # 行情库里还没有那一天的分数
    _sentiment_db(env["core"], {"sentiment": (SENT_DDL, [("2026-12-04", -10.1, "中性偏弱", json.dumps(COMPS), None)])})
    got = rt._comps("2026-12-04", {"c": {"zt_count": -93.2, "rsi": -12.8}})
    assert (got["source"], got["values"], got["stored"]) == ("tick", {"zt_count": -93.2, "rsi": -12.8}, -10.1)


def test_an_old_basket_day_without_a_usable_curve_the_day_before_still_compares_like_for_like(env):
    """回看改版前采的日子, 前一天的存档里 ETF 只有收盘那一个点(没有分时)、或者一个数都没有:
    以前这两处绕过了「同一组才比」的判断, 拿官方口径的总量(另一组)当「昨日总量」。
    现在: 前一天采到的收盘数还在 → 只给参考线(没有昨日那条线); 一个数都没有 → 什么都不给, 不拿另一组来比"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, _basket(743.5))})
    old = lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 580.9 * (i + 1) / 242}      # noqa: E731
    closing_only = lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), **({"etf": 236.5} if i == 241 else {})}     # noqa: E731
    _day_archive(env["db"], "2026-12-04", old, new=False)
    _day_archive(env["db"], "2026-12-03", closing_only, new=False)       # 前一天的存档(盘后重建过的那种): 走完了, 分时里没有 ETF, 只有收盘那个点带着
    mp.setattr(rt, "_mkline", lambda *a, **k: [])          # 分钟线那条退路也没有(更早的日子不在窗口里)
    e = rt._yday_etf_curve("2026-12-04")
    assert (e["anchor"], e["total_yi"], e["points"], e["src"]) == ("sampled", 236.5, {}, None)
    d = rt.day("2026-12-04")
    assert d["meta"]["prev_etf_yi"] == 236.5 and d["meta"]["prev_etf_date"] == "2026-12-03"
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1)}, new=False)   # 一个数都没有
    rt._yday_etf_curve_cache.clear()
    assert rt._yday_etf_curve("2026-12-04")["total_yi"] is None
    d = rt.day("2026-12-04")
    assert d["meta"]["prev_etf_yi"] is None and d["meta"]["yday_etf"]["points"] == {}     # 不拿官方口径的 308 亿来比: 参考线和「达成昨日」都不给
    # 前一天只采到 11:00 就停了机(ETF 倒是每分钟都有): 11:00 的累计额不是「昨日总量」, 分钟线里官方口径那一组的形态也不拿来套
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: [["20261203093000", "1", "1", "1", "1", "100"], ["20261203150000", "1", "1", "1", "1", "300"]])
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 236.5 * (i + 1) / 90}, slots=range(90), new=False)
    rt._yday_etf_curve_cache.clear()
    e = rt._yday_etf_curve("2026-12-04")
    assert (e["anchor"], e["total_yi"], e["points"], e["src"]) == (None, None, {}, None)


def test_the_first_day_on_the_new_basket_takes_yesterday_s_shape_from_the_minute_bars(env):
    """周一(改版后采的第一天, 新的一组)对上周五(旧的一组): 昨日的分钟形态不能拿旧那一组的采样来充 —
    用腾讯分钟线里新这一组的形态, 末值按官方总额"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, _basket(743.5))})
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 236.5 * (i + 1) / 242}, new=False)
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 580.9 * (i + 1) / 242}, new=False)
    bars = [["20261204093000", "1.0", "1.0", "1.0", "1.0", "100"], ["20261204150000", "1.0", "1.0", "1.0", "1.0", "300"]]
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: bars)
    e = rt._yday_etf_curve("2026-12-07")
    assert (e["date"], e["src"], e["anchor"], e["total_yi"]) == ("2026-12-04", "mkline", "official", 743.5)   # 743.5 = etf_daily 里 12-04 这 8 只的合计
    assert e["points"] == {"09:30": round(743.5 * 100 / 400, 1), "15:00": 743.5}
    mp.setattr(rt, "_state", {"date": "2026-12-07", "updated_at": "2026-12-07 10:00:03", "samples": [{"t": "10:00:03", "close": 3600.0, "score": -5.0, "etf": 120.0}]})
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 7, 10, 0, 13), raising=False)
    st = rt.latest()                                                    # 周一盘中的那一份
    assert st["live"] is True and (st["meta"]["yday_etf"]["src"], st["meta"]["yday_etf"]["anchor"]) == ("mkline", "official")


def test_a_quote_answer_short_of_an_etf_is_not_a_total(env):
    """接口少回了一只(或者有一段解析不了): 这一次不给数。以前把在场的几只加起来当成 8 只的当日累计 —
    偏小一两成, 收盘前最后几档要是这样, 「这一天采的是哪一组」都会认错"""
    rt, net = env["rt"], env["net"]
    segs = _segs()
    net.bodies["qt.gtimg.cn/q="] = "".join(segs[:7])
    assert rt._fetch_etf_amount_yi() is None
    net.bodies["qt.gtimg.cn/q="] = "".join(segs[:7]) + 'v_sh588000="x";\n'                # 8 段, 最后一段字段不够
    assert rt._fetch_etf_amount_yi() is None
    net.bodies["qt.gtimg.cn/q="] = QT_ETF
    assert rt._fetch_etf_amount_yi() == round(sum(QT_ETF_AMT.values()) / 1e4, 2)


def test_a_partly_written_etf_day_is_not_taken_as_a_total(env):
    """etf_daily 某一天只写进去几只(某一只那天取数失败): 这一天不算有合计 — 以前拿在场的那几只的和当「昨日总量」"""
    rt = env["rt"]
    rows = [(c, "2026-12-02", 1.0, 48995902.6 / 8, "x", 1) for c in NATION]
    rows += [(c, "2026-12-03", 1.0, 3.083e7 / 8, "x", 1) for c in NATION[:5]] + [("159903.SZ", "2026-12-03", 1.0, 9.0e6, "x", 1)]
    _sentiment_db(env["core"], {"etf_daily": (ETF_DDL, rows)})
    assert rt._etf_day_total("2026-12-03") is None                         # 只有 5 只
    assert rt._etf_day_total("2026-12-02") == round(48995902.6 / 1e5, 1)    # 8 只齐
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    assert rt._etf_total(con, before="2026-12-04") == ("2026-12-02", round(48995902.6 / 1e5, 1))    # 「之前最近的一天」跳过写了一半的那天
    assert rt._etf_total(con, on="2026-12-03") is None and rt._etf_total(con) == ("2026-12-02", round(48995902.6 / 1e5, 1))
    con.close()
    m = rt._meta("2026-12-04")
    assert (m["prev_etf_yi"], m["prev_etf_date"]) == (round(48995902.6 / 1e5), "2026-12-02")


def test_lunch_break_ticks_do_not_land_in_other_minutes_slots(env):
    """采集时段是 09:15~11:35 和 12:55~15:05, 午休两头多出来的那些采样(11:31~11:35、12:55~12:59)不属于 242 个分钟槽。
    以前按「隔着几分钟」算槽号, 12:55 的分数盖到了 11:26 的槽上; 这些键还混进昨日曲线里凑数"""
    rt = env["rt"]
    assert [rt._slot(t) for t in ("09:29", "09:30", "11:30", "11:31", "12:59", "13:00", "15:00", "15:01")] == \
        [None, 0, 120, None, None, 121, 241, None]
    assert rt._slot("10:30:07") == 60 and rt._slot("bad") is None
    pts = [("09:30", -5.0)] + [(f"11:{m}", -1.0) for m in range(26, 31)] + [(f"11:{m}", -99.0) for m in range(31, 36)] \
        + [(f"12:{m}", -88.0) for m in range(55, 60)] + [(f"13:{m}", -2.0) for m in range(0, 5)]
    _archive(env["db"], "2026-12-03", pts)
    a = rt._prior_scores("2026-12-04")[0]["pts"]
    assert a[116:121] == [-1.0] * 5 and a[121:126] == [-2.0] * 5           # 11:26~11:30、13:00~13:04 各是各的
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 1.0 * (i + 1)},
                 slots=list(range(225)) + [241])
    con = sqlite3.connect(str(env["db"]))
    samples = json.loads(con.execute("SELECT payload FROM rt_day WHERE date='2026-12-03'").fetchone()[0])["samples"]
    lunch = [{"t": f"11:{m}:03", "close": 3600.0, "cumamt": 1000.0, "etf": 100.0} for m in range(31, 36)] \
        + [{"t": f"12:{m}:03", "close": 3600.0, "cumamt": 2000.0, "etf": 200.0} for m in range(55, 60)]
    con.execute("UPDATE rt_day SET payload=? WHERE date='2026-12-03'",
                (json.dumps({"samples": samples[:-1] + lunch + samples[-1:]}),))       # 头尾照旧(09:30 起、15:00 止), 中间多出 10 个午休采样
    con.commit()
    con.close()
    assert rt._archive_minutes("2026-12-03", "cumamt") is None            # 226 个真槽 + 10 个午休采样: 午休的不算, 不够 230
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 1.0 * (i + 1)}, raw=True)
    got = rt._archive_minutes("2026-12-03", "cumamt")                      # 原始采样的日子(每槽两档 + 盘前 09:15 + 收盘后 15:05)
    assert len(got) == 242 and [k for k in got if "11:31" <= k <= "12:59"] == [] and got["09:30"]["t"] == "09:30:37"


def test_an_archive_whose_first_or_last_sample_is_out_of_place_is_not_yesterday(env):
    """「走完了的一天」的头尾也要看: 首:38 起 / 止于 14:49 的存档, 哪怕槽够 230 个也不拿来当昨日"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS)})
    fn = lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 1.0 * (i + 1)}     # noqa: E731
    mp.setattr(rt, "_mkline", lambda *a, **k: [])
    for slots in (list(range(8, 242)), list(range(0, 230))):              # 234 个槽但从 09:38 起 / 230 个槽但止于 14:49
        _day_archive(env["db"], "2026-12-03", fn, slots=slots)
        rt._yday_curve_cache.clear()
        assert rt._yday_curve("2026-12-04") is None, (slots[0], slots[-1])


def test_band_lines_follow_the_config_and_recover_from_it_being_unreadable(env, monkeypatch):
    """情绪分的分档线每次现读配置(和算分时同一份): 改了阈值跟着变; 配置读不了这一次不画, 下一次读到了就恢复(以前一次失败就永远不画)"""
    import score
    rt = env["rt"]
    th = sorted(score.load_cfg()["thresholds"])
    assert rt._meta("2026-12-04")["thresholds"] == th
    new = [t + 5 for t in th]
    monkeypatch.setattr(score, "load_cfg", lambda: {"thresholds": new, "weights": {}})
    assert rt._meta("2026-12-04")["thresholds"] == new and len(rt._meta("2026-12-04")["labels"]) == len(new) + 1
    monkeypatch.setattr(score, "load_cfg", lambda: (_ for _ in ()).throw(OSError("配置读不了")))
    assert rt._bands() == ([], [])
    monkeypatch.setattr(score, "load_cfg", lambda: {"thresholds": new, "weights": {}})
    assert rt._bands()[0] == new


def test_caches_that_read_the_quotes_database_follow_it_when_it_changes(env):
    """收盘分量、昨日曲线的缓存有一部分输入在行情库里(那一天的评分、前一交易日的官方合计): 行情库变了(更新链写完、恢复备份)
    缓存要跟着作废。以前按显示日缓存、只认实时库的写入: 周一早上行情库里还没有上周五的官方合计, 「昨日 ETF」按采到的数锚定、
    一整天不变; 收盘评分要等 5 分钟才再查一次"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS), "sentiment": (SENT_DDL, [])})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 10.0 * (i + 1), "etf": 743.5 * (i + 1) / 242})
    e = rt._yday_etf_curve("2026-12-07")                               # 周一早上: 行情库里还没有上周五(12-04)的官方合计
    assert (e["anchor"], e["total_yi"]) == ("sampled", 743.5)            # 官方的数还没有: 只能按前一天采到的
    assert rt._comps("2026-12-04", {"score": -1.0}) is None             # 那一天的收盘评分也还没有
    _insert(env["core"], "etf_daily", [(c, "2026-12-04", 1.0, 743.5 * 1e5 / 8, "x", 1) for c in NATION])   # 更新链跑完了
    _insert(env["core"], "sentiment", [("2026-12-04", -10.1, "中性偏弱", json.dumps(COMPS), None)])
    e = rt._yday_etf_curve("2026-12-07")
    assert (e["anchor"], e["total_yi"]) == ("official", 743.5) and rt._comps("2026-12-04", {"score": -1.0})["stored"] == -10.1


def test_a_quote_with_zeros_for_open_high_low_does_not_feed_the_index_card():
    """开盘前的报文: 现价 = 昨收、今开 / 最高 / 最低是 0。以前 0 被当成数, 指标卡上写着「开 0.00 · 高 0.00 · 低 0.00」;
    现价自己是 0 的(没开盘的品种)整条不要"""
    import server.rt as rt
    zeros = ["0"] * 24                                   # 中间的占位字段(7 ~ 30 之前), 时间戳在 index 31
    pre = 'v_x1="1~某指数~x1~3664.02~3664.02~0~100~' + "~".join([*zeros, "20261207192003", "0.00", "0.00", "0.00", "0.00", "p", "1", "20000"]) + '";\n'
    got = rt._parse_qt_list(pre)["x1"]
    assert (got["price"], got["pct"], got["open"], got["high"], got["low"]) == (3664.02, 0.0, None, None, None)
    dead = 'v_x2="1~某指数~x2~0~3664.02~0~100~' + "~".join([*zeros, "20261207192003", "-3664.02", "-100.0", "0.00", "0.00", "p", "1", ""]) + '";\n'
    assert rt._parse_qt_list(dead) == {}


def test_components_are_kept_on_the_latest_sample_that_has_them(env):
    """情绪分分量只有「最近一个带着它的采样点」用得到: 以前每个采样点各存一份, 一天的存档涨到三倍。
    新采样点自己带着分量时才把上一个采样点里的那份去掉; 最近这个没带(那一次评分没给分量)→ 面板用前一个带的"""
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 580.9)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: dict(BREADTH))
    rt.tick(datetime(2026, 12, 4, 10, 0, 3))
    assert rt._state["samples"][-1]["c"] == {"zt_count": -93.2, "chg": -34.9, "rsi": -12.8}
    mp.setitem(sys.modules, "rt_score", types.SimpleNamespace(
        fetch_snapshot=lambda conn: dict(SNAP), compute_rt=lambda conn, s: {"score": -11.0, "v1": -6.4, "stage": "中性偏弱", "comps": {}}))
    rt.tick(datetime(2026, 12, 4, 10, 0, 18))                             # 这一次评分没给分量
    assert [s["c"] for s in rt._state["samples"]] == [{"zt_count": -93.2, "chg": -34.9, "rsi": -12.8}, None]
    mp.setattr(rt, "_fetch_breadth", lambda now=None: dict(BREADTH))
    _mock_rt_score(mp)
    rt.tick(datetime(2026, 12, 4, 10, 0, 33))
    assert [s.get("c") for s in rt._state["samples"]] == [None, None, {"zt_count": -93.2, "chg": -34.9, "rsi": -12.8}]
    assert [s["lbd"] for s in rt._state["samples"]] == [SNAP["lb_dist"]] * 3      # 连板梯队每个点都留: 页面要往回找最近一个有的
    rt._state["samples"][-1]["c"] = None                                     # 最新这个不带: 面板用前一个带的
    rt._state["samples"][-2]["c"] = {"zt_count": -50.0}
    got = rt._decorate({"date": "2026-12-04", "samples": list(rt._state["samples"]), "updated_at": None},
                       datetime(2026, 12, 4, 10, 0, 40))["comps"]
    # 「今日合成」= 在场的分量按权重归一(除数是在场的那些权重之和, 不是 1): 全部 15 个都在的时候两个除数一样, 分不出除错了没有
    w = _weights()
    assert (got["source"], got["values"], got["raw"]) == ("tick", {"zt_count": -50.0}, -50.0)
    rt._state["samples"][-2]["c"] = {"zt_count": -50.0, "rsi": -10.0, "rsi_lin": 99.0}   # rsi_lin 不是评分用的分量: 不进来
    got = rt._decorate({"date": "2026-12-04", "samples": list(rt._state["samples"]), "updated_at": None},
                       datetime(2026, 12, 4, 10, 0, 40))["comps"]
    assert got["values"] == {"zt_count": -50.0, "rsi": -10.0}
    assert got["raw"] == round((-50.0 * w["zt_count"] - 10.0 * w["rsi"]) / (w["zt_count"] + w["rsi"]), 1)
    assert abs(w["zt_count"] + w["rsi"] - 1) > 0.5                                           # 夹具: 这两个的权重之和离 1 很远(除数错了就分得出)


def test_quotes_cache_lives_longer_than_one_poll_and_is_stamped_when_the_answer_arrives(env):
    """盘中页面 10 秒刷一回, 行情缓存只留 8 秒 → 一个页面开着也每回都出网(改成 30 秒); 只少了一块(新浪那几项没取到)
    不算全失败, 不按 10 秒重取; 缓存的时刻记在取到之后, 不记在出发的时候"""
    rt, net, mp = env["rt"], env["net"], env["mp"]
    clock = iter([datetime(2026, 12, 4, 10, 0, 0), datetime(2026, 12, 4, 10, 0, 7)])     # 出发时 / 回来时
    mp.setattr(rt, "_now", lambda: next(clock, datetime(2026, 12, 4, 10, 0, 7)), raising=False)
    net.bodies.update({"q=sh000001": QT_SH + QT_SZ + QT_BJ, "q=hkHSI": QT_HSI + QT_DJI})        # 新浪那一路没准备: 少外围的后 5 项
    q = rt.quotes()
    assert q["idx"] and len(q["global"]) == 2 and q["missing"] == [] and rt._q_cache["fail"] == []
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 36), raising=False)      # 回来后 29 秒: 还在缓存里
    assert rt.quotes()["ts"] == "2026-12-04 10:00:07"
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 10, 0, 38), raising=False)      # 31 秒: 重新取
    assert rt.quotes()["ts"] == "2026-12-04 10:00:38"


# ════════════ 第二轮评审(2026-12-07)之后补的 ════════════

def _tick_ready(mp, rt):
    """让 tick() 不出网: 评分 / ETF / 涨跌家数 / 断块自愈都换成替身"""
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 580.9)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: dict(BREADTH))
    mp.setattr(rt, "_heal_gaps", lambda now=None, snap=None: 0)


def test_a_restart_mid_session_does_not_throw_away_the_samples_collected_before(env):
    """盘中重启服务: 采集线程的第一次 tick() 跑在任何页面请求之前(没人替它把今天的存档读回内存), 以前它把空内存当成跨日,
    拿 1 个采样点把今天已经存下的那一行整个覆盖掉 — 重启前采的全丢了(价格能靠分钟线补回来,
    涨停 / 涨跌家数 / 分量这些只有盘中才采得到的补不回来)"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    etfs = iter((411.3, 412.6))
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: next(etfs, 413.9))
    for sec in (3, 18):
        assert rt.tick(datetime(2026, 12, 4, 10, 0, sec)) == "ok"
    mp.setattr(rt, "_state", {"date": None, "samples": [], "updated_at": None})     # 服务重启: 内存态是空的
    calls = []
    mp.setattr(rt, "_minute_etf", lambda final: calls.append(1) or {"10:00": 999.0})   # 普通的重启(存档是新代码写的): 不该来「补」ETF
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 33)) == "ok"                       # 中间没有任何页面请求来「水合」过
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 3 and [s["t"] for s in payload["samples"]] == ["10:00:03", "10:00:18", "10:00:33"]
    assert len(rt._state["samples"]) == 3 and payload["etf"] == "national"
    assert [s["etf"] for s in payload["samples"]] == [411.3, 412.6, 413.9] and calls == [] and rt._etf_refill == {"date": None, "tries": 0}


def test_an_etf_curve_whose_shape_could_not_be_fetched_is_not_cached_for_the_day(env):
    """要靠腾讯分钟线给形态的日子(改版后第一个交易日): 开盘第一次请求时分钟线还没取到 → 只给了参考线;
    这一份不能留一整天 — 分钟线取到了, 下一次请求就得有那条线。形态确实没有的(更早的日子不在窗口里)照旧缓存"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, _basket(743.5))})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 580.9 * (i + 1) / 242}, new=False)
    bars = [["20261204093000", "1.0", "1.0", "1.0", "1.0", "100"], ["20261204150000", "1.0", "1.0", "1.0", "1.0", "300"]]
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: [])
    e = rt._yday_etf_curve("2026-12-07")
    assert (e["total_yi"], e["anchor"], e["src"], e["points"]) == (743.5, "official", None, {})
    assert "2026-12-07" not in rt._yday_etf_curve_cache                       # 形态还没取到: 不缓存
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: bars)
    e = rt._yday_etf_curve("2026-12-07")
    assert (e["src"], e["points"]["15:00"]) == ("mkline", 743.5) and "2026-12-07" in rt._yday_etf_curve_cache
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 835.4 * (i + 1) / 242},
                 new=False)                                                    # 更早的、改版前采的日子: 前一交易日只有收盘那一个数
    _day_archive(env["db"], "2026-12-02", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), **({"etf": 372.8} if i == 241 else {})}, new=False)
    e = rt._yday_etf_curve("2026-12-03")
    assert (e["total_yi"], e["anchor"], e["src"], e["points"]) == (372.8, "sampled", None, {})
    assert rt._yday_etf_curve("2026-12-03") is e                                # 形态确实没有(窗口里够不着): 缓存, 不每次重算


def test_minute_bars_that_cannot_be_fetched_are_not_asked_for_again_right_away(env):
    """腾讯分钟线连不上(断网 / 超时): 一分钟内不再去要 — 昨日曲线拿不到形态的那一种不缓存, 每次页面刷新都会重算,
    没有这道闸就是每 10 秒 9 个 curl(每个最长等 10 秒)。连不上不是哪一个代码的事: 所有代码一起退避
    (每分钟 1 个 curl、头一个请求最多多等 10 秒; 接口是通的、只是某个代码没有数据的, 才只退避那一个代码, 见下一条用例)"""
    import probe_rt
    from datetime import timedelta
    rt, net, mp = env["rt"], env["net"], env["mp"]
    net.bodies["ifzq.gtimg.cn"] = (0, "")
    at = {"t": datetime(2026, 12, 7, 9, 31, 0)}
    mp.setattr(rt.time, "time", lambda: at["t"].timestamp(), raising=False)
    assert rt._mkline() == [] and len(net.calls) == 1
    assert rt._mkline("sz159915") == [] and len(net.calls) == 1       # 一分钟之内: 别的代码也不去要(整个网络不通时每分钟 1 个 curl)
    assert rt._mk_fail == {} and rt._mk_fail_all == {"at": at["t"].timestamp()}
    at["t"] += timedelta(seconds=59)
    assert rt._mkline() == [] and len(net.calls) == 1                   # 一分钟之内: 不再去要
    at["t"] += timedelta(seconds=2)
    assert rt._mkline() == [] and len(net.calls) == 2                   # 过了一分钟: 再试, 还是取不到
    bars = {"sh000001": {"m1": [["20261203093000", "1.0", "1.0", "1.0", "1.0", "100"]]},
            "sz159915": {"m1": [["20261203093100", "1.0", "1.0", "1.0", "1.0", "300"]]}}
    net.bodies["ifzq.gtimg.cn"] = (200, json.dumps({"data": bars}))
    at["t"] += timedelta(seconds=61)
    assert rt._mkline() == bars["sh000001"]["m1"] and len(net.calls) == 3       # 通了: 照常给
    assert rt._mkline() == bars["sh000001"]["m1"] and len(net.calls) == 3       # 取到过的按代码 + 日缓存(不只是一分钟)
    assert rt._mkline("sz159915") == bars["sz159915"]["m1"] and len(net.calls) == 4


def test_minute_bar_back_off_is_per_code(env):
    """接口是通的、正文是完整的 JSON, 只是某一个代码没有分钟线(HTTP 200, `data[代码]["m1"]` 是空的 / 没有这个代码): 只退避这一个代码。
    以前一次失败记在一个全局的时刻上 — 8 只 ETF 是并行去要的, 限流的时候常常只有一只回空, 那一只就把别的 7 只和上证(昨日累计额的曲线靠它)
    一起挡住; 它要是稳定回空, 每回重试都再挡一分钟。连不上 / 状态码不对 / 200 却不是完整的 JSON 是另一回事, 所有代码一起退避
    (上一条用例、这一条的末尾、下一条用例)"""
    from datetime import timedelta
    rt, net, mp = env["rt"], env["net"], env["mp"]
    at = {"t": datetime(2026, 12, 7, 9, 31, 0)}
    mp.setattr(rt.time, "time", lambda: at["t"].timestamp(), raising=False)
    bar = [["20261204093000", "1.0", "1.0", "1.0", "1.0", "100"]]
    good = {c: {"m1": bar} for c in ("sh000001", "sz159919", "sh512880", "sz159922", "sh510320", "sh510500")}
    net.bodies.update({"param=sz159915,m1": (200, json.dumps({"code": 0, "msg": "", "data": {"sz159915": {"m1": []}}})),
                       "ifzq.gtimg.cn": (200, json.dumps({"data": good}))})                  # sz159915 接口是通的, 只是没有分钟线; 别的都有
    assert rt._mkline("sz159915") == [] and len(net.calls) == 1
    assert rt._mkline("sz159919") == bar and len(net.calls) == 2      # 刚有一只失败: 别的照常去要(以前被挡一分钟)
    assert rt._mkline() == bar and len(net.calls) == 3                # 上证的也照常
    assert rt._mk_fail == {"sz159915": at["t"].timestamp()}
    assert rt._mkline("sz159915") == [] and len(net.calls) == 3      # 回空的那一只: 一分钟之内不再要
    at["t"] += timedelta(seconds=61)
    assert rt._mkline("sz159915") == [] and len(net.calls) == 4      # 过了一分钟: 只重试它
    assert rt._mkline("sz159919") == bar and len(net.calls) == 4     # 取到过的按代码 + 日缓存
    # 昨日 ETF 的形态走的是同一条路: 8 只并行里一只回空, 形态照给(少那一只)、只是不缓存; 一分钟内再要, 形态还是那一份, 不会变成「没有」
    mp.setattr(rt, "_etf_list", lambda: [("sz159915", "159915.SZ"), ("sh512880", "512880.SH"), ("sz159922", "159922.SZ")])
    shape = {"09:30": 200.0}
    assert rt._mkline_etf_shape("2026-12-04") == (shape, False) and len(net.calls) == 4 + 2    # 回空的那一只被退避跳过, 另两只各要了一次
    assert rt._mkline_etf_shape("2026-12-04") == (shape, False) and len(net.calls) == 4 + 2    # 再要一次: 不出网, 形态不变(以前这一回是 (None, False))
    at["t"] += timedelta(seconds=61)
    assert rt._mkline_etf_shape("2026-12-04") == (shape, False) and len(net.calls) == 4 + 3    # 过了一分钟: 只重试回空的那一只
    # 状态码不对(限流 / 网关出错)和连不上一样: 不是哪一个代码的事, 所有代码一起退避 — 整个网络不通时每分钟 1 个 curl, 头一个请求最多多等 10 秒
    net.bodies.update({"ifzq.gtimg.cn": (200, json.dumps({"data": good})), "param=sh510330,m1": (503, "")})   # sh510330 还没要过; sh510500 是好的
    n0 = len(net.calls)
    assert rt._mkline("sh510330") == [] and len(net.calls) == n0 + 1
    assert rt._mkline("sh510500") == [] and len(net.calls) == n0 + 1 and rt._mkline("sh510330") == [] and len(net.calls) == n0 + 1
    assert rt._mk_fail_all == {"at": at["t"].timestamp()}
    at["t"] += timedelta(seconds=61)
    assert rt._mkline("sh510500") == bar and len(net.calls) == n0 + 2   # 过了一分钟: 别的代码照常去要
    # 200 却不是完整的 JSON(响应头到了、正文传到一半卡住, _curl 回的就是这样 — 下一条用例拿真的 _curl 验): 同样是所有代码一起退避
    net.bodies["param=sh510310,m1"] = (200, '{"data":{"sh510310":{"m1":[["20261204093000"')
    n1 = len(net.calls)
    assert rt._mkline("sh510310") == [] and len(net.calls) == n1 + 1
    assert rt._mkline("sh510320") == [] and len(net.calls) == n1 + 1 and rt._mkline("sh510310") == [] and len(net.calls) == n1 + 1
    assert rt._mk_fail_all["at"] == at["t"].timestamp() and "sh510310" not in rt._mk_fail
    at["t"] += timedelta(seconds=61)
    assert rt._mkline("sh510320") == bar and len(net.calls) == n1 + 2
    # 状态码不对、正文却是完整的 JSON(网关回的 JSON 错误对象): 还是算「连不上」, 所有代码一起退避
    net.bodies.update({"param=sh510310,m1": (503, json.dumps({"code": -1, "msg": "rate limited"})),
                       "ifzq.gtimg.cn": (200, json.dumps({"data": {**good, "sh510880": {"m1": bar}}}))})
    n2 = len(net.calls)
    assert rt._mkline("sh510310") == [] and len(net.calls) == n2 + 1
    assert rt._mkline("sh510880") == [] and len(net.calls) == n2 + 1 and rt._mkline("sh510310") == [] and len(net.calls) == n2 + 1
    assert rt._mk_fail_all["at"] == at["t"].timestamp() and "sh510310" not in rt._mk_fail
    at["t"] += timedelta(seconds=61)
    assert rt._mkline("sh510880") == bar and len(net.calls) == n2 + 2


def test_minute_bars_that_arrive_half_way_are_treated_as_unreachable(monkeypatch):
    """`_curl` 在「响应头到了、正文传到一半卡住直到超时」时回的是 (200, 半截正文)(本机回环服务实测): 它和连不上是一回事 —
    等了整整一个超时, 别的代码多半也一样 → 所有代码一起退避。只看状态码会把它当成「接口是通的、这个代码没有数据」:
    上证那一个 curl 等 10 秒、8 只 ETF 并行再各等 10 秒, 一分钟后又是 9 个 curl(第 11 轮 code-review 指出)。
    不带 env 夹具: 这里要用真的 _curl(conftest 的护栏放行回环), env 会把它换成替身"""
    from datetime import timedelta
    import http.server
    import threading
    import time
    import probe_rt
    import server.rt as rt

    class Stall(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "200")
            self.end_headers()
            self.wfile.write(b'{"data":{"sh000001":{"m1":[["20261204093000"')
            self.wfile.flush()
            time.sleep(4)                                    # 正文卡在这儿

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stall)      # 每个请求各卡各的
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    at = {"t": datetime(2026, 12, 7, 9, 31, 0)}
    monkeypatch.setattr(rt.time, "time", lambda: at["t"].timestamp(), raising=False)
    monkeypatch.setattr(rt, "_mkline_cache", {})
    guard = probe_rt._curl                                 # conftest 的护栏(回环放行, 外部地址拦)
    calls = []

    def stalling_curl(url, timeout=8, referer=""):
        calls.append(str(url).rsplit("param=", 1)[-1].split(",")[0])
        return guard(f"http://127.0.0.1:{srv.server_port}/mkline", 1)   # 不管要哪个代码, 一律打到卡住的服务上, 1 秒超时
    monkeypatch.setattr(probe_rt, "_curl", stalling_curl)
    try:
        assert rt._mkline("sz159915") == [] and calls == ["sz159915"]   # 等满 1 秒, 回的是 200 加半截正文
        assert rt._mkline() == [] and calls == ["sz159915"]             # 上证的那一个一分钟之内不去要(以前照去, 又等 10 秒)
        assert rt._mk_fail == {} and rt._mk_fail_all == {"at": at["t"].timestamp()}
        at["t"] += timedelta(seconds=61)
        assert rt._mkline() == [] and calls == ["sz159915", "sh000001"]  # 过了一分钟: 再试
    finally:
        srv.shutdown()
        srv.server_close()


def test_breadth_backs_off_while_the_source_is_down(env):
    """东财不通的时候每次采样白等两个 4 秒(采样间隔从 15 秒拖到 20 多秒, 一天少掉两百多个采样点):
    两个域都失败之后 45 秒内不再去问, 沿用上一次的数(照旧最多沿用 90 秒)"""
    from datetime import timedelta
    rt, net = env["rt"], env["net"]
    t0 = datetime(2026, 12, 4, 10, 0, 0)
    net.bodies["ulist.np"] = EM_BREADTH
    assert rt._fetch_breadth(t0) == BREADTH and len(net.calls) == 1
    del net.bodies["ulist.np"]                                                # 东财不通了
    assert rt._fetch_breadth(t0 + timedelta(seconds=15)) == BREADTH and len(net.calls) == 3     # 两个域各试一次
    assert rt._fetch_breadth(t0 + timedelta(seconds=30)) == BREADTH and len(net.calls) == 3     # 退避: 不再去问, 沿用
    assert rt._fetch_breadth(t0 + timedelta(seconds=61)) == BREADTH and len(net.calls) == 5     # 45 秒过了: 再试, 又失败
    assert rt._fetch_breadth(t0 + timedelta(seconds=95)) is None and len(net.calls) == 5        # 上一次的数过了 90 秒: 留空, 也不去问
    net.bodies["ulist.np"] = EM_BREADTH                                        # 恢复了
    assert rt._fetch_breadth(t0 + timedelta(seconds=107)) == BREADTH and len(net.calls) == 6


def test_breadth_tries_the_mirror_host_when_the_main_one_answers_nothing(env):
    """主域回了 200 但正文是空的: 也换镜像域"""
    rt, net = env["rt"], env["net"]
    net.bodies["push2.eastmoney.com"] = (200, "")
    net.bodies["80.push2.eastmoney.com"] = EM_BREADTH
    assert rt._fetch_breadth(datetime(2026, 12, 4, 10, 0)) == BREADTH
    assert [u.split("//")[1].split(".eastmoney")[0] for u in net.calls] == ["push2", "80.push2"]


def test_breadth_refuses_a_reply_that_is_missing_one_market_s_counts():
    """东财的清单里深市那一行的上涨家数是「-」: 以前当成 0 加进去, 沪市一家的数就成了「全市场」(上涨占比从 33% 变成 18%);
    现在缺一项整份不要(和 ETF 少回一只不给数同一个道理), 调用方换镜像域 / 沿用上一次的"""
    import probe_rt as P
    half = {"data": {"diff": [{"f12": "000001", "f104": 236, "f105": 2113, "f106": 8},
                              {"f12": "399001", "f104": "-", "f105": 2699, "f106": 21}]}}
    assert P.parse_em_breadth(half) == {}
    assert P.parse_em_breadth({"data": {"diff": [{"f12": "000001", "f104": 236, "f105": 2113}]}}) == {}      # 缺平盘家数: 整份不要(不是当成 0)
    assert P.parse_em_breadth({"data": {"diff": [{"f12": "000001", "f104": 236, "f105": 2113, "f106": 8}, "x"]}}) == {}   # 不是字典的行: 整份不要(不是跳过它)
    both = {"data": {"diff": [{"f12": "000001", "f104": 236, "f105": 2113, "f106": 8},
                              {"f12": "399001", "f104": 220, "f105": 2699, "f106": 21}]}}
    whole = {"up": 236 + 220, "down": 2113 + 2699, "flat": 8 + 21, "markets": ["000001", "399001"]}
    assert P.parse_em_breadth(both) == whole and P.parse_em_breadth(json.loads(EM_BREADTH)) == whole
    # 只回来一个市场的那一行(12-10 实测: 请求里有一个代码东财不认, 照样回 200、只给另一行): 一个市场的家数不能当全市场
    assert P.parse_em_breadth({"data": {"diff": [both["data"]["diff"][0]]}}) == {}
    assert P.parse_em_breadth({"data": {"diff": [both["data"]["diff"][0], dict(both["data"]["diff"][0])]}}) == {}   # 同一个市场回来两行
    # 两行都在、其中一行缺一项 / 涨跌两边加起来有一边是 0: 整份不要(不是当成 0 加进去)
    assert P.parse_em_breadth({"data": {"diff": [both["data"]["diff"][0], {"f12": "399001", "f104": 220, "f105": 2699}]}}) == {}
    zero_up = [dict(r, f104=0) for r in both["data"]["diff"]]
    assert P.parse_em_breadth({"data": {"diff": zero_up}}) == {} and P.parse_em_breadth({"data": {"diff": [dict(r, f105=0) for r in both["data"]["diff"]]}}) == {}
    assert P.parse_em_breadth({"data": {"diff": {"0": both["data"]["diff"][0], "1": both["data"]["diff"][1]}}}) == whole   # 清单是对象: 照常
    assert P.parse_em_breadth({}) == {} and P.parse_em_breadth({"data": None}) == {} and P.parse_em_breadth({"data": {"diff": []}}) == {}
    assert P.parse_em_breadth({"data": {"diff": 5}}) == {} and P.parse_em_breadth({"data": {"diff": "ab"}}) == {}   # 清单不是数组也不是对象


def test_curl_never_raises_on_a_body_it_cannot_decode():
    """probe_rt._curl: curl 的输出以前按本地编码(cp936)严格解码, 遇到 UTF-8 中文读线程抛 UnicodeDecodeError、
    stdout 成 None, _curl 自己抛 AttributeError —— 采样 / 盘后重建 / 历史回补里所有走它的地方都会被带倒
    (东财带名称的应答就是这样)。现在按 UTF-8 解、解不开按本地编码解、还解不开的字节换成 U+FFFD: 永远回 (状态码, 正文)。
    这里起一个本机的小服务给 curl 取(禁网护栏放行回环)"""
    import http.server
    import threading

    import probe_rt as P
    bodies = {"/bad": b"\xff\xfe\x81\x80\xaf\xbe", "/utf8": "上证指数".encode("utf-8"), "/gbk": "上证指数".encode("gbk")}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in bodies:
                self.send_response(404)
                self.end_headers()
                return
            body = bodies[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        code, text = P._curl(base + "/bad", timeout=10)
        assert code == 200 and text.startswith(chr(0xFFFD) * 2) and len(text) >= 2   # 解不开的字节换成替换符(U+FFFD); 不抛异常, 状态码照旧
        assert P._curl(base + "/utf8", timeout=10) == (200, "上证指数")
        assert P._curl(base + "/gbk", timeout=10) == (200, "上证指数")
        assert P._curl(base + "/none", timeout=10)[0] == 404                       # 状态码照旧带回来
    finally:
        srv.shutdown()
        srv.server_close()


def test_which_etf_basket_a_day_was_sampled_with_is_written_down_with_the_day(env):
    """这一天采的是哪一组 ETF, 记在那一行存档的 payload 里(etf = national; 改版前的存档没有这一项),
    不靠采样点里有没有改版后才有的键去猜 — 改版前的半日档被新代码的历史回补重建之后, 分钟样本也带着新键
    (键是 _blank 给的, 值是 None), 按键认就把它当成官方口径那一组, 昨日的总量 / 形态就取错了组"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    rt.tick(datetime(2026, 12, 4, 10, 0, 3))
    assert rt._day_payload("2026-12-04")["etf"] == "national" and rt._same_etf_basket("2026-12-04") is True
    # 改版前采的半日档(payload 里没有记), 采了旧的一组、到 14:14 就停了: 部署后被新代码的历史回补重建
    old = [{"t": f"14:{m:02d}:05", "close": 3670 + i, "etf": 552.79, "zt": 60} for i, m in enumerate(range(10, 15))]
    con = sqlite3.connect(str(env["db"]))
    con.execute("CREATE TABLE IF NOT EXISTS rt_day(date TEXT PRIMARY KEY, updated_at TEXT, n INTEGER, payload TEXT)")
    con.execute("INSERT INTO rt_day VALUES('2026-11-11','x',?,?)", (len(old), json.dumps({"samples": old})))
    con.commit()
    con.close()
    # 改版后采的半日档(payload 里记着 etf = national, 采到 10:59 就停了): 回补重建之后记录还在, 还认得是官方口径这一组
    _day_archive(env["db"], "2026-11-10", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 50.0 * (i + 1) / 242}, slots=range(100))
    whole = [("09:30", 3655.66, 100.0, 1.0), ("15:00", 3680.64, 400.0, 4.0)]
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-11-10": whole, "2026-11-11": whole})
    assert rt.backfill_hist(now=datetime(2026, 11, 12, 16, 0))["repaired"] == ["2026-11-10", "2026-11-11"]
    payload, n = _read_day(rt, "2026-11-11")
    assert n == 2 and "amt2" in payload["samples"][0] and "etf" not in payload      # 样本带着新键, payload 里仍然没有记那一组
    assert rt._same_etf_basket("2026-11-11") is False
    kept, n = _read_day(rt, "2026-11-10")
    assert n == 2 and kept["etf"] == "national" and rt._same_etf_basket("2026-11-10") is True
    # 盘后重建(新代码做的, ETF 的形态和末值都按新的一组给): 记成 official 那一组; 旧档是改版前采的(只有 09:30~10:29, ETF 是旧的一组),
    # 它的 ETF 值不带进重建出来的分钟里(以前带: 新的一组的线上前面一段是另一组的数)
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 236.5 * (i + 1) / 242}, slots=range(60), new=False)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 743.5)
    mp.setattr(rt, "_minute_samples", lambda a: [rt._blank("09:30", close=3680.0), rt._blank("15:00", close=3618.69)])
    mp.setattr(rt, "_minute_etf", lambda final: {})                                  # 分钟形态这一路没取到
    mp.setattr(rt, "_day_cache", {})
    assert rt.backfill_today(datetime(2026, 12, 4, 23, 0)) == "ok"
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 2 and payload["etf"] == "national" and [s.get("etf") for s in payload["samples"]] == [None, 743.5]


def test_a_result_computed_just_before_an_invalidation_is_not_cached(env):
    """算昨日曲线 / 近几日路径 / 收盘分量的这几毫秒里, 实时库被回补重写、或者行情库被更新链写了(都是别的线程):
    按旧数据算出来的那一份不能存进缓存 — 存了就要等到下一次写入才换掉(回补刚修好的那一天看不到)。
    做法是算之前记下「第几代」, 算完还是同一代才存"""
    rt, mp = env["rt"], env["mp"]
    stale = {"date": "2026-12-03", "total_yi": 1.0, "points": {}, "px": {}}
    written = [0]

    def quotes_written():
        """更新链写了行情库(真写进去: 文件的大小和修改时刻都变), 请求线程随后发现它被写过"""
        written[0] += 1
        con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
        con.execute(f"CREATE TABLE written_{written[0]}(x TEXT)")
        con.commit()
        con.close()
        rt._forget_quotes_db()

    def racing(compute, invalidate):
        """compute 读到旧数据之后、存进缓存之前, 写入正好落在中间"""
        def wrapped(*a, **k):
            out = compute(*a, **k)
            invalidate()
            return out
        return wrapped
    got = {"yday": stale, "etf": {"date": "2026-12-03", "total_yi": 1.0, "anchor": "official", "src": None, "points": {}},
           "prior": [{"date": "2026-12-03", "pts": [1.0]}], "closing": ({"zt_count": -1.0}, -9.9)}
    mp.setattr(rt, "_yday_from_archive", racing(lambda d: got["yday"], rt._forget_archives))
    mp.setattr(rt, "_yday_etf", racing(lambda d, p: (got["etf"], True), quotes_written))
    mp.setattr(rt, "_load_prior", racing(lambda d, n=4: got["prior"], rt._forget_archives))
    mp.setattr(rt, "_read_closing", racing(lambda d: got["closing"], quotes_written))
    assert rt._yday_curve("2026-12-04") is stale and rt._yday_curve_cache == {}
    assert rt._yday_etf_curve("2026-12-04")["total_yi"] == 1.0 and rt._yday_etf_curve_cache == {}
    assert rt._prior_scores("2026-12-04") == got["prior"] and rt._prior_cache == {}
    assert rt._comps("2026-12-04", {})["stored"] == -9.9 and "2026-12-04" not in rt._comps_cache
    assert written == [2]                                                          # 行情库那两回是真的写进去了(不是只调了一下作废)
    # 没有撞上写入的时候照常缓存(第二次不再读)
    calls = []
    mp.setattr(rt, "_load_prior", lambda d, n=4: calls.append(d) or got["prior"])
    assert rt._prior_scores("2026-12-04") is rt._prior_scores("2026-12-04") and calls == ["2026-12-04"]


def test_sina_rows_with_zero_or_non_finite_numbers_are_dropped():
    """新浪的外围行情: 最新价是 0 / NaN / inf、昨结是 0 或者不是数的 → 这一条不要, 清单里没有的代码也不要。
    以前只要求昨结不是 0: 最新价 0 会画成「COMEX黄金 0.0000 -100.00%」, NaN 会让整个 /rt/quotes 的 JSON 非法(接口 500)"""
    import server.rt as rt
    a50 = (12780.060, 12734.000)                   # A50 这一行是好的: 它要留下
    bad = (_gc("0.000", "3820.000") + _diniw("0", "105.0501")
           + 'var hq_str_hf_CL="NaN,,nan,inf,81.650,05:59:58,84.360,84.390,0,7,1,2026-12-05,纽约原油,0";\n'
           'var hq_str_hf_CHA50CFD="12780.060,,12773.000,12775.000,12821.000,12728.000,05:14:55,12734.000,12735.000,983567,10,8,'
           '2026-12-05,富时中国A50期货,83177";\n'
           'var hq_str_fx_susdhkd="06:00:00,7.800000,7.801000,7.799000,153,7.790000,7.810000,7.780000,7.800000,离岸港元（香港）,'
           '0.080000,0.010000,0.001282,,6.995700,6.642700,,2026-12-05";\n')                    # 数都是好的, 只是清单里没有它
    assert rt._parse_sina(bad) == {"hf_CHA50CFD": {"price": a50[0], "pct": round((a50[0] / a50[1] - 1) * 100, 2)}}
    assert rt._parse_sina(SINA)["DINIW"] == {"price": 104.9478, "pct": round((104.9478 / 105.0501 - 1) * 100, 2)}


def _gc(price, prev):
    """新浪 hf_GC 的一行。字段位置照 2026-12-05 的真实报文: [0] 最新 [2] 买价 [3] 卖价 [4] 最高 [5] 最低 [6] 时间 [7] 昨结 [8] 开盘"""
    return f'var hq_str_hf_GC="{price},,3821.100,3821.800,3827.400,3653.600,05:59:58,{prev},3759.100,0,8,1,2026-12-05,纽约黄金,0";\n'


def _diniw(price, prev):
    """新浪美元指数的一行: [0] 时间 [1] 最新 [2] 买价 [3] 卖价 [4] 持仓 [5] 昨收 [6] 最高 [7] 最低"""
    return f'var hq_str_DINIW="06:06:42,{price},104.9400,105.0400,6620,{prev},105.3102,104.6482,{price},美元指数,2026-12-05";\n'


def test_sina_price_and_previous_settlement_must_both_be_finite():
    """期货看 [0] 和 [7]、外汇 / 美元指数看 [1] 和 [5]: 最新价和昨结都得是有限的正数"""
    import server.rt as rt
    rows = [_gc("3820.236", "0"), _gc("inf", "3820.000"), _gc("nan", "3820.000"), _gc("3820.236", "nan"), _gc("3820.236", "inf"),
            _gc("-", "3820.000"), _gc("3820.236", ""), _gc("", "3820.000"),
            _diniw("104.9478", "0"), _diniw("104.9478", "inf"), _diniw("nan", "105.0501"), _diniw("", "105.0501")]
    for row in rows:
        assert rt._parse_sina(row) == {}, row
    gold, dxy = (3820.236, 3820.000), (104.9478, 105.0501)
    assert rt._parse_sina(_gc(*gold)) == {"hf_GC": {"price": gold[0], "pct": round((gold[0] / gold[1] - 1) * 100, 2)}}
    assert rt._parse_sina(_diniw(*dxy)) == {"DINIW": {"price": dxy[0], "pct": round((dxy[0] / dxy[1] - 1) * 100, 2)}}
    # 缺了哪一个字段、整行是空的: 也不要, 不抛 IndexError
    assert rt._parse_sina('var hq_str_DINIW="06:06:42,104.9478";\n') == {} and rt._parse_sina('var hq_str_hf_GC="";\n') == {}


SINA_1211 = (
    'var hq_str_fx_susdcnh="01:15:13,6.679400,6.679800,6.673400,122,6.674300,6.681900,6.669700,6.679400,离岸人民币（香港）,'
    '0.090000,0.006000,0.001828,,6.995700,6.642700,,2026-12-11";\n'
    'var hq_str_DINIW="01:15:14,105.3678,105.3678,104.5666,10140,104.5808,105.5494,104.5354,105.3678,美元指数,2026-12-11";\n')


def test_sina_previous_close_is_the_fifth_field_even_though_the_reply_s_own_change_uses_another_one():
    """2026-12-11 凌晨的真实报文: 外汇那一行 18 个字段, 「[1] 最新 − [11] 涨跌额」= [3](6.6734), 不是 [5](6.6743) —
    12-05 那一份(SINA)正好反过来(「最新 − 涨跌额」= [5])。[3] 和 [5] 哪一个叫昨收没有被证实; 东财同一天的昨收是 6.6744, 和 [5] 只差 0.0001。
    这里取 [5], 按哪一个算涨跌幅差 0.01 ~ 0.02 个百分点。这一条把两次的真实报文都钉住: 以后要换下标, 是有意换的"""
    import server.rt as rt
    got = rt._parse_sina(SINA_1211)
    cnh, dxy = (6.6794, 6.6743, 6.6734), (105.3678, 104.5808, 104.5666)          # (最新, [5], [3])
    assert got["fx_susdcnh"] == {"price": cnh[0], "pct": round((cnh[0] / cnh[1] - 1) * 100, 2)}      # +0.08(东财 +0.08, 新浪自己的 [10] 写 +0.09)
    assert got["DINIW"] == {"price": dxy[0], "pct": round((dxy[0] / dxy[1] - 1) * 100, 2)}          # +0.75(东财 +0.79)
    assert rt.SINA_GLOBAL["fx_susdcnh"][1:] == (1, 5) and rt.SINA_GLOBAL["DINIW"][1:] == (1, 5)
    by3 = {"fx_susdcnh": round((cnh[0] / cnh[2] - 1) * 100, 2), "DINIW": round((dxy[0] / dxy[2] - 1) * 100, 2)}   # 同一份报文按 [3] 算
    assert by3 == {"fx_susdcnh": 0.09, "DINIW": 0.77}
    assert {k: round((by3[k] - got[k]["pct"]) * 100) for k in by3} == {"fx_susdcnh": 1, "DINIW": 2}   # 两个候选差 0.01 ~ 0.02 个百分点


def test_quotes_cache_and_component_cache_are_defined_once():
    """`_comps_cache` 定义了两次(中间夹着另一个函数): 读的人会以为有两张表"""
    src = Path(_RT.__file__).read_text(encoding="utf-8")
    assert src.count("\n_comps_cache = ") == 1 and src.count("\n_q_cache = ") == 1 and src.count("\n_prior_cache = ") == 1


def test_latest_does_not_compute_yesterday_s_etf_total_twice(env):
    """_meta 里算的「昨日 ETF 合计」随后就被 _attach_meta 用曲线的总量盖掉: 以前每个请求都白查一遍(热请求里占三分之一)。
    现在只在算曲线的时候查, 曲线按显示日缓存 — 缓存命中的请求一次都不查"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, IDX_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    both = lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": OFFICIAL_1203 * (i + 1) / 242, "score": -5.0}     # noqa: E731
    _day_archive(env["db"], "2026-12-03", both)
    _day_archive(env["db"], "2026-12-04", both)
    calls = []
    real = rt._etf_total
    mp.setattr(rt, "_etf_total", lambda *a, **k: calls.append(a) or real(*a, **k))
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 6, 10, 0, 0), raising=False)
    st = rt.latest()
    assert st["meta"]["prev_etf_yi"] == OFFICIAL_1203 and (st["meta"]["yday_etf"]["anchor"], st["meta"]["yday_etf"]["src"]) == ("official", "archive")
    first = len(calls)
    assert first > 0
    rt.latest()
    assert len(calls) == first                                                      # 第二个请求: 曲线是缓存里的, 不再查
    # 曲线给不出可比的总量(前一交易日查不到): 参考线和「达成昨日」都不给, 也不到行情库里拿更早那一天的合计来充
    mp.setattr(rt, "_yday_etf_curve", lambda d: None)
    calls.clear()
    st = rt.latest()
    assert "prev_etf_yi" not in st["meta"] and "prev_etf_date" not in st["meta"] and calls == []


def test_two_requests_at_the_same_time_send_one_round_of_quote_requests(env):
    """两个页面同时来要行情概览: 只出一个线程去取, 另一个等它取完读缓存(不然出网的请求数跟着页面数成倍)"""
    import threading
    import time
    rt, mp = env["rt"], env["mp"]
    calls, inside = [], threading.Event()

    def slow():
        calls.append(1)
        inside.set()
        time.sleep(0.25)
        return {"idx": [{"code": "sh000001", "name": "上证指数", "price": 1.0, "pct": 0.0}], "global": [], "missing": []}
    mp.setattr(rt, "_fetch_quotes", slow)
    out = {}

    def run(k):
        out[k] = rt.quotes()
    a = threading.Thread(target=run, args=("a",))
    a.start()
    assert inside.wait(5)                                   # A 已经在取了
    b = threading.Thread(target=run, args=("b",))
    b.start()
    a.join(5)
    b.join(5)
    assert len(calls) == 1 and out["a"]["ts"] == out["b"]["ts"] and out["a"]["idx"] == out["b"]["idx"]


def test_requests_that_arrive_while_another_thread_is_fetching_do_not_queue_behind_it(env):
    """上游卡住的时候(三个接口各最长等 6 秒): 正在取的那一个请求握着锁, 这时又来的请求不排在它后面 —
    以前一个个排在锁上, 同时来八个就把服务的工作线程占光, 别的页面也跟着不动。
    手里有上一次的数就先把那一份给出去(页面 10 秒后又会来要); 还一次都没取到过(刚启动后的头几个请求)才等它取完"""
    import threading
    rt, mp = env["rt"], env["mp"]
    out, gate, inside = {}, threading.Event(), threading.Event()

    def fetch(price):
        inside.set()
        gate.wait(5)                                               # 上游卡着, 由这条用例放行
        return {"idx": [{"code": "sh000001", "name": "上证指数", "price": price, "pct": 0.0}], "global": [], "missing": []}
    mp.setattr(rt, "_fetch_quotes", lambda: fetch(2.0))
    clock = {"t": datetime(2026, 12, 4, 10, 0, 0)}
    mp.setattr(rt, "_now", lambda: clock["t"])

    def run(k):
        out[k] = rt.quotes()
    a = threading.Thread(target=run, args=("a",))
    a.start()
    assert inside.wait(5)                                          # A 已经在取了(还没有任何一份缓存)
    b = threading.Thread(target=run, args=("b",))
    b.start()
    b.join(0.3)
    assert b.is_alive() and "b" not in out                          # 还没有过任何一份: B 等着 A 取完
    gate.set()
    a.join(5)
    b.join(5)
    assert out["a"]["idx"] == out["b"]["idx"] and out["a"]["idx"][0]["price"] == 2.0
    # 手里有上一次的数、缓存已经过了期、又一个线程在取新的: 这时来的请求不排队, 先把上一次的给出去
    gate.clear()
    mp.setattr(rt, "_fetch_quotes", lambda: fetch(3.0))
    clock["t"] = datetime(2026, 12, 4, 10, 5, 0)                    # 过了 5 分钟: 缓存早过期了
    a = threading.Thread(target=run, args=("a2",))
    a.start()
    assert inside.wait(5)
    b = threading.Thread(target=run, args=("b2",))
    b.start()
    b.join(2)
    assert not b.is_alive() and a.is_alive()                        # B 立刻回来了, A 还卡在上游
    assert out["b2"]["idx"][0]["price"] == 2.0 and out["b2"]["ts"] == "2026-12-04 10:00:00"   # 给的是上一次的那一份(带着它自己的时刻)
    gate.set()
    a.join(5)
    assert out["a2"]["idx"][0]["price"] == 3.0 and rt.quotes()["idx"][0]["price"] == 3.0


def test_health_knows_whether_the_poller_thread_is_alive(env):
    import threading
    rt = env["rt"]
    stop = threading.Event()
    th = threading.Thread(target=stop.wait, daemon=True)
    th.start()
    env["mp"].setattr(rt, "_thread", th)
    try:
        assert rt._health("2026-12-07 10:00:03", datetime(2026, 12, 7, 10, 0, 13)) == {"age_s": 10, "poller_alive": True}
    finally:
        stop.set()
        th.join(5)
    assert rt._health(None, datetime(2026, 12, 7, 10, 0, 13)) == {"age_s": None, "poller_alive": False}    # 线程结束了 / 说不清更新时刻


def test_component_names_fall_back_to_the_raw_keys_when_metrics_cannot_be_imported(env, monkeypatch):
    rt = env["rt"]
    monkeypatch.setitem(sys.modules, "metrics", None)
    got = rt._comps("2026-12-04", {"c": {"zt_count": -93.2, "rsi": -12.8}})
    assert got["labels"] == {k: k for k in got["weights"]} and got["values"]["zt_count"] == -93.2


def test_the_etf_minute_bars_shape_is_taken_from_the_previous_trading_day_not_whatever_day_the_bars_have(env):
    """腾讯分钟线里缺了前一交易日那一天(有更早的): 形态不能用更早那一天的来充"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 743.5 * (i + 1) / 242})
    bars = [["20261202093000", "1.0", "1.0", "1.0", "1.0", "100"], ["20261202150000", "1.0", "1.0", "1.0", "1.0", "300"],
            ["20261204093000", "1.0", "1.0", "1.0", "1.0", "100"], ["20261204150000", "1.0", "1.0", "1.0", "1.0", "300"]]   # 没有 12-03
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: bars)
    assert rt._mkline_etf_shape("2026-12-03") == (None, True)                    # 前一交易日是 12-03, 窗口里没有它: 不拿 12-02 的来充


def test_minute_bars_stamped_outside_the_trading_slots_are_left_out_of_the_etf_shape(env):
    """腾讯分钟线里混进一根不在 242 个分钟槽里的(盘后 15:01、午休里): 不算它 — 以前照收, 昨日曲线按槽号排序的时候在它上面抛异常,
    昨日 ETF 的总量、参考线、「达成昨日」跟着都没了, 每次请求还印一行错(12-10 的报文里没有这种点, 是潜在的问题)"""
    rt, mp = env["rt"], env["mp"]
    bars = [["20261203093000", "1", "1", "1", "1", "100"], ["20261203150100", "1", "1", "1", "1", "999"], ["20260311113000", "1", "1", "1", "1", "999"]]
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: bars)
    assert rt._mkline_etf_shape("2026-12-03") == ({"09:30": 800.0}, True)         # 8 只 × 100
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    e = rt._yday_etf_curve("2026-12-04")
    assert (e["src"], e["total_yi"], e["points"]) == ("mkline", OFFICIAL_1203, {"09:30": OFFICIAL_1203})


# ── 2026-12-08 对着真实接口 / 真实渲染又看出来的 ──

def test_rebuilt_minutes_take_the_cumulative_amount_the_minute_source_gives(env):
    """腾讯分时接口每一行自带累计成交额(第四个字段; 12-07 上证 15:00 那一行 = 7332 亿, 就是当天的成交额): 盘后重建 / 断块自愈
    出来的分钟样本直接用它。以前当「分钟线没有成交额」, 按量比从终值倒推(累计额 ∝ 累计量) — 当天涨跌越多偏得越多;
    断块自愈没带快照的时候连估算都没有(各分钟空着)"""
    rt, net = env["rt"], env["net"]
    # 12-07 上证的报文(实测): 价格一路走低, 同样多的手数在后半场对应的成交额更少
    lots = (5386589, 2.0e8, 455226318)
    good = ["0930 3606.14 5386589 8142263652.9", "1100 3620.00 2e8 3.0e11", "1500 3600.62 455226318 733220670090.3"]
    serve = lambda rows: net.bodies.__setitem__("minute/query?code=sh000001", json.dumps({"data": {"sh000001": {"data": {"data": rows}}}}))  # noqa: E731
    serve(good)
    out = rt._minute_samples(7.3322e11)                                # 快照里的成交额(元): 和分钟线末值对得上
    assert [x["t"] for x in out] == ["09:30", "11:00", "15:00"] and [x["close"] for x in out] == [3606.14, 3620.0, 3600.62]
    assert [x["cumamt"] for x in out] == [round(float(r.split()[3]) / 1e8, 1) for r in good] == [81.4, 3000.0, 7332.2]
    est = [round(7332.2 * v / lots[-1], 1) for v in lots]              # 按量比从终值倒推(以前只有这一种)
    assert abs(est[1] - 3221.3) < 0.1 and est[1] != out[1]["cumamt"], '夹具: 倒推出来的和真值不是一个数'
    assert rt._minute_samples(0)[1]["cumamt"] == 3000.0               # 没有快照可对(断块自愈没带快照): 照用
    # 快照里的成交额和分钟线末值差了一倍: 第四个字段不是想的那样的数, 按快照里的终值倒推
    assert [x["cumamt"] for x in rt._minute_samples(3.7e11)] == [round(3700.0 * v / lots[-1], 1) for v in lots]
    serve(["0930 3606.14 5386589 8142263652.9", "1100 3620.00 2e8 7.4e11", "1500 3600.62 455226318 7.3322e11"])
    assert [x["cumamt"] for x in rt._minute_samples(7.3322e11)] == est    # 累计额往回走: 不可信, 退回估算
    serve(["0930 3606.14 5386589 8142263652.9", "1100 3620.00 2e8 -", "1500 3600.62 455226318 733220670090.3"])
    assert [x["cumamt"] for x in rt._minute_samples(7.3322e11)] == est    # 有一行没有这个字段: 退回估算
    serve(["0930 3606.14 5386589", "1100 3620.00 2e8", "1500 3600.62 455226318"])
    assert [x["cumamt"] for x in rt._minute_samples(7.3322e11)] == est and all(x["cumamt"] is None for x in rt._minute_samples(0))


def test_etf_minutes_add_up_amounts_not_lots(env):
    """ETF 的分钟形态(断块自愈 / 盘后重建给每一分钟配 ETF 累计额): 8 只加的是各自的累计成交额。以前加的是累计量(手) —
    ETF 价格从 2 元多到 6 元多, 同样一手, 贵的那只的成交额是便宜那只的三倍, 加手数等于把形态掰向贵的那几只。
    收盘后的那几点(ETF 有 15:00~15:30 的盘后固定价格交易, 12-08 实测序列一直到 15:30)不算: 末值以 15:00 为准"""
    import probe_rt
    rt, mp = env["rt"], env["mp"]
    codes = [q for q, _d in rt._etf_list()]
    cheap, dear = codes[0], codes[1]                 # 便宜的那只(2 元多)、贵的那只(6 元多); 其余 6 只不给数

    def serve(cheap_rows, dear_rows):
        rows = {cheap: cheap_rows, dear: dear_rows}

        def minute(url, timeout=8, referer=""):
            code = url.split("code=")[1]
            body = rows.get(code, ["0930 1.0 0 0.0", "1500 1.0 0 0.0"])
            return 200, json.dumps({"data": {code: {"data": {"data": body}}}})
        mp.setattr(probe_rt, "_curl", minute)
    serve(["0930 2.3 1000 230000.0", "1500 2.3 3000 690000.0", "1530 2.3 3000 690000.0"],   # 便宜的那只序列到 15:30(末尾和 15:00 一样多)
          ["0930 6.4 1000 640000.0", "1500 6.4 2000 1280000.0"])
    # 09:30 两只各 1000 手: 合 87 万元; 15:00 合 197 万元 → 终值 197 亿时 09:30 是 87 亿。按手数是 2000 / 5000 → 78.8 亿
    assert rt._minute_etf(197.0) == {"09:30": 87.0, "15:00": 197.0}
    serve(["0930 2.3 1000 230000.0", "1500 2.3 3000"], ["0930 6.4 1000 640000.0", "1500 6.4 2000 1280000.0"])
    assert rt._minute_etf(197.0) == {"09:30": 78.8, "15:00": 197.0}             # 有一只缺这个字段: 8 只都按手数加(不一半按额一半按手)
    assert rt._minute_etf(0) == {}


# ── 第三轮评审(2026-12-08)之后补的 ──

def _put_day(db, date, samples, basket=None):
    """往临时实时库里直接写一天的存档(不走被测代码): basket = None 是改版前的代码写的(payload 里没有记是哪一组 ETF)"""
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS rt_day(date TEXT PRIMARY KEY, updated_at TEXT, n INTEGER, payload TEXT)")
    con.execute("INSERT OR REPLACE INTO rt_day VALUES(?,?,?,?)", (date, "x", len(samples), json.dumps({"samples": samples, **({"etf": basket} if basket else {})})))
    con.commit()
    con.close()


def _put_raw(db, date, raw):
    """往临时实时库里直接写一天的原始 payload(坏的存档用): raw 是没解析过的 JSON 文本"""
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS rt_day(date TEXT PRIMARY KEY, updated_at TEXT, n INTEGER, payload TEXT)")
    con.execute("INSERT OR REPLACE INTO rt_day VALUES(?,?,?,?)", (date, "x", 1, raw))
    con.commit()
    con.close()


def test_history_backfill_creates_the_table_when_the_realtime_db_does_not_exist_yet(env):
    """实时库还没建(新装机上第一次写它的是 15:35 的自动历史回补): 回补自己先把表建好。
    以前是读档的函数(_day_samples)顺带建的; 换成只读的 _day_payload 之后没人建了 → no such table: rt_day, 回补整次失败"""
    rt, mp = env["rt"], env["mp"]
    assert not env["db"].exists()
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-11-06": [("09:30", 3655.66, 100.0, 1.0), ("15:00", 3680.64, 400.0, 4.0)]})
    assert rt.backfill_hist(now=datetime(2026, 11, 7, 16, 0))["filled"] == ["2026-11-06"]
    payload, n = _read_day(rt, "2026-11-06")
    assert n == 2 and "etf" not in payload                                     # 这一天没有旧档: 不记是哪一组


def test_samples_taken_before_a_mid_session_deploy_belong_to_the_other_etf_basket(env):
    """盘中部署(改版后的服务在交易时段里重启): 今天重启前那些采样是改版前的代码采的, 里面的 ETF 累计额是另一组的。
    读回来的时候把它去掉, 不和后面的拼成一条线 — 以前照常拼: 重启处一个两成多的台阶, 这一天还被记成官方口径那一组,
    第二天的「昨日累计」照着这个台阶画。去掉的那一段随后用新这一组的分钟形态补回来(按这一次采到的累计额拉齐); 别的字段照旧"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    old = [{"t": f"10:{m:02d}:{s:02d}", "close": 3610 + i, "cumamt": 3000.0 + i, "etf": 411.3 + i, "zt": 40, "jl": 20.0}
           for i, (m, s) in enumerate([(0, 3), (0, 18), (0, 33), (0, 48), (1, 3)])]      # 旧的服务采到 10:01:03 就重启了
    _put_day(env["db"], "2026-12-04", old)                                                # 改版前的代码写的: 没记是哪一组
    mp.setattr(rt, "_minute_etf", lambda final: {"10:00": 600.0, "10:01": 640.0, "10:02": 650.0})
    assert rt.tick(datetime(2026, 12, 4, 10, 2, 3)) == "ok"
    s = rt._state["samples"]
    assert [x["t"] for x in s] == [x["t"] for x in old] + ["10:02:03"]                     # 重启前采的都还在
    assert [x["etf"] for x in s] == [600.0, 600.0, 600.0, 600.0, 640.0, 580.9]             # 前面那几个换成新这一组的; 新采的那个是接口给的
    assert [x["zt"] for x in s[:5]] == [40] * 5 and [x["close"] for x in s[:5]] == [x["close"] for x in old]
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 6 and payload["etf"] == "national" and [x["etf"] for x in payload["samples"]] == [600.0, 600.0, 600.0, 600.0, 640.0, 580.9]
    assert rt.tick(datetime(2026, 12, 4, 10, 2, 18)) == "ok"                              # 之后的采样照常, 不再动前面的
    assert [x["etf"] for x in rt._state["samples"][:5]] == [600.0] * 4 + [640.0]


def test_when_the_minute_shape_cannot_be_fetched_the_pre_deploy_etf_values_stay_empty(env):
    """盘中部署、分钟形态那一路又取不到: 重启前那一段的 ETF 先留空(不拿另一组的数充), 每次采样再试, 试满 20 回(约 5 分钟)就不试了;
    这一天照样记成官方口径那一组(里面的 ETF 值都是这一组的, 没有的那些是空的)"""
    from datetime import timedelta
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    _put_day(env["db"], "2026-12-04", [{"t": "10:00:03", "close": 3610.0, "cumamt": 3000.0, "etf": 411.3}])
    calls = []
    mp.setattr(rt, "_minute_etf", lambda final: calls.append(1) or {})
    t0 = datetime(2026, 12, 4, 10, 2, 3)
    assert rt.tick(t0) == "ok"
    assert [x["etf"] for x in rt._state["samples"]] == [None, 580.9] and len(calls) == 1
    for k in range(1, 25):
        assert rt.tick(t0 + timedelta(seconds=15 * k)) == "ok"
    assert len(calls) == 20 and [x["etf"] for x in rt._state["samples"]][0] is None
    payload, _n = _read_day(rt, "2026-12-04")
    assert payload["etf"] == "national" and payload["samples"][0]["etf"] is None


def test_an_old_basket_day_does_not_take_its_yesterday_line_or_total_from_the_other_basket(env):
    """显示日采的是改版前那一组: 昨日那条线只能来自同一组的存档。前一交易日的存档里没有每分钟的 ETF(只有收盘那一个数)时 —
    以前退而拿官方口径那一组的分钟形态套在另一组的总量上; 现在没有线、只有参考线。
    前一天没走完(盘中停了机)的: 它半路的累计额也不当「昨日总量」"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS)})
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: [["20261202093000", "1", "1", "1", "1", "100"], ["20261202150000", "1", "1", "1", "1", "300"]])
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 200.0 * (i + 1) / 242}, new=False)   # 改版前采的
    _day_archive(env["db"], "2026-12-02", lambda i, _s: {"close": 3640 + i, "cumamt": 10.0 * (i + 1), **({"etf": 372.8} if i == 241 else {})}, new=False)
    e = rt._yday_etf_curve("2026-12-03")                                   # 前一天走完了, ETF 只有收盘那一个数
    assert (e["total_yi"], e["anchor"], e["src"], e["points"]) == (372.8, "sampled", None, {})
    _day_archive(env["db"], "2026-12-02", lambda i, _s: {"close": 3640 + i, "cumamt": 10.0 * (i + 1), "etf": 236.5 * (i + 1) / 90}, slots=range(90), new=False)
    rt._yday_etf_curve_cache.clear()
    e = rt._yday_etf_curve("2026-12-03")                                   # 前一天只采到 11:00 就停了: 11:00 的累计额不是「昨日总量」
    assert (e["total_yi"], e["anchor"], e["src"], e["points"]) == (None, None, None, {})


def test_a_shape_put_together_from_only_some_of_the_etfs_is_not_kept_for_the_day(env):
    """8 只并行取分钟线, 一只先失败: 一分钟内不再要, 同批里还没发出去的也被跳过 — 形态只由先取到的那几只拼成。
    这一份照给(按比例缩放之后差得不多), 但不算完整、不缓存: 下一次请求接着取, 取齐了的那一份才留一整天。
    以前少几只的也当「完整」缓存, 一整天都是少几只的形态; 没取到的那几只里要是才有前一交易日, 「没有形态」的结论也是错的"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})
    codes = [q for q, _d in rt._etf_list()]
    day = [["20261203093000", "1", "1", "1", "1", "100"], ["20261203150000", "1", "1", "1", "1", "300"]]
    have = set(codes[:3])
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: day if code in have else [])
    assert rt._mkline_etf_shape("2026-12-03") == ({"09:30": 300.0, "15:00": 900.0}, False)   # 3 只 × 100 / × 300: 照给, 不算完整
    e = rt._yday_etf_curve("2026-12-04")
    assert (e["src"], e["points"]) == ("mkline", {"09:30": round(OFFICIAL_1203 * 100 / 400, 1), "15:00": OFFICIAL_1203})
    assert "2026-12-04" not in rt._yday_etf_curve_cache
    have.update(codes)                                                              # 过了一分钟退避过了: 都取到了
    assert rt._yday_etf_curve("2026-12-04") is not e and "2026-12-04" in rt._yday_etf_curve_cache
    assert rt._yday_etf_curve("2026-12-04")["points"] == {"09:30": round(OFFICIAL_1203 * 800 / 3200, 1), "15:00": OFFICIAL_1203}
    assert rt._yday_etf_curve("2026-12-04") is rt._yday_etf_curve("2026-12-04")   # 取齐了的那一份留一整天
    older = [["20261202093000", "1", "1", "1", "1", "999"], ["20261202150000", "1", "1", "1", "1", "999"]]
    mp.setattr(rt, "_mkline", lambda code="sh000001", n=800: [] if code in codes[:5] else older)
    assert rt._mkline_etf_shape("2026-12-03") == (None, False)                # 取到的 3 只里没有这一天、另 5 只根本没取到: 不能下「没有形态」的结论


def test_etf_minutes_give_nothing_when_one_of_the_eight_cannot_be_read(env):
    """给分钟配 ETF 累计额(_minute_etf): 8 只里有一只的分钟序列读不出来(正文不是 JSON / 没有这一只)→ 不给。
    少一只的形态当成 8 只的, 每一分钟都少一整只的量"""
    import probe_rt
    rt, mp = env["rt"], env["mp"]
    codes = [q for q, _d in rt._etf_list()]

    def minute(url, timeout=8, referer=""):
        code = url.split("code=")[1]
        if code == codes[3]:
            return 200, "{}"                                                  # 这一只: 应答里没有它
        return 200, json.dumps({"data": {code: {"data": {"data": ["0930 1.0 100 1000.0", "1500 1.0 1000 10000.0"]}}}})
    mp.setattr(probe_rt, "_curl", minute)
    assert rt._minute_etf(197.0) == {}


def test_a_locked_realtime_db_at_the_first_tick_after_a_restart_does_not_throw_away_the_day(env):
    """盘中重启后的第一次采样要把今天已采的读回来; 实时库正好被别的连接占着(手工回补 / 备份)、读不到: 这次采样记 err、
    内存不动, 过 15 秒再读。以前读不到当成「今天没有存档」往下走: 内存里只剩这一个新采样, 库一放开就拿它把今天那一行盖掉
    (读写锁最多等 5 秒: 这一回采样是持着锁读的, 等太久页面请求都排在后面)"""
    import time
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    for sec in (3, 18):
        assert rt.tick(datetime(2026, 12, 4, 10, 0, sec)) == "ok"
    mp.setattr(rt, "_state", {"date": None, "samples": [], "updated_at": None})     # 服务重启: 内存态是空的
    assert 1 <= rt._RT_READ_TIMEOUT <= 10                                      # 生产上持着锁等, 不能是落库那个 30 秒(页面请求都排在后面)
    mp.setattr(rt, "_RT_READ_TIMEOUT", 0.3)                                   # 用例里缩短: 下面这一段要真的等不到
    holder = sqlite3.connect(str(env["db"]), timeout=1, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")                                           # 别的连接握着写锁不放
    t0 = time.monotonic()
    try:
        assert rt.tick(datetime(2026, 12, 4, 10, 0, 33)) == "err"
        assert rt._state == {"date": None, "samples": [], "updated_at": None} and 0.2 < time.monotonic() - t0 < 5
        rt._hydrate_locked()                                                    # 页面请求那条路: 读不回来就先显示内存里的, 这个错不带进接口
        assert rt._state["samples"] == []
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 48)) == "ok"
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 3 and [s["t"] for s in payload["samples"]] == ["10:00:03", "10:00:18", "10:00:48"]


def test_the_ten_percent_check_does_not_judge_a_day_whose_etf_sampling_stopped_before_the_close(env):
    """「新的一组按 10% 核数」: 这一天走完了, ETF 那一路却在收盘前几十分钟就没再回全 — 最后一个带 ETF 的采样是 14:49 的累计额,
    离收盘还差一截(12-07 实测最后 10 分钟占全天的一成)。拿它去比官方合计会差出一成多, 把官方口径的一天判成另一组:
    第二天的昨日总量就按「前一天采到的旧组」来比了。离收盘还远的那个数不拿来核"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, _basket(743.5))})
    assert _hm(230) == "14:49" and _hm(236) == "14:55"
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), **({"etf": 660.0} if i <= 230 else {})})
    assert rt._same_etf_basket("2026-12-04") is True
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 660.0})   # 采到收盘还差 11%: 那才是另一组(某只整天没回)
    assert rt._same_etf_basket("2026-12-04") is False


def test_the_sampled_etf_total_of_a_day_whose_etf_sampling_stopped_before_the_close_is_not_a_total(env):
    """改版前采的日子没有官方合计, 「昨日总量」只能用前一天采到的收盘数。前一天的采样到了收盘、ETF 那一路却在收盘前就断了
    (历史回补重建的半日档只把采到的 ETF 值带到原来的末点; 或者下午起接口一直没回全): 半路的累计额不是全天总量, 不当「昨日总量」。
    到了 14:55 之后的算(离收盘很近了)"""
    rt, mp = env["rt"], env["mp"]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS)})
    mp.setattr(rt, "_mkline", lambda *a, **k: [])
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 200.0 * (i + 1) / 242}, new=False)
    upto = lambda n: lambda i, _s: {"close": 3640 + i, "cumamt": 10.0 * (i + 1), **({"etf": round(236.5 * (i + 1) / 242, 2)} if i <= n else {})}   # noqa: E731
    _day_archive(env["db"], "2026-12-02", upto(230), new=False)                       # 采样到了收盘, ETF 只到 14:49
    e = rt._yday_etf_curve("2026-12-03")
    assert (e["total_yi"], e["anchor"], e["src"], e["points"]) == (None, None, None, {})
    _day_archive(env["db"], "2026-12-02", upto(236), new=False)                       # ETF 到 14:55
    rt._yday_etf_curve_cache.clear()
    e = rt._yday_etf_curve("2026-12-03")
    last = round(236.5 * 237 / 242, 1)                                            # 237 个槽(09:30~14:55)有 ETF: 末值是 14:55 的累计额
    assert (e["total_yi"], e["anchor"], e["src"]) == (last, "sampled", "archive")
    assert len(e["points"]) == 237 and e["points"]["14:55"] == last and e["points"]["09:30"] == 1.0


def test_deploying_after_the_close_leaves_that_day_s_etf_values_alone(env):
    """交易日收盘之后才把服务重启到新代码(最常见的部署时点): 今天那一行是改版前的代码采的, 之后不会再有采样拼上去 —
    只显示、不采样的那条路读回来的时候不去掉它的 ETF 值。以前读回来就去掉、又没有采样来补: 休市时页面默认显示的就是这一天,
    「当日累计 ETF」整条是空的, 一直空到下一个交易日(周五晚上部署就是整个周末); 日期框回看同一天读的是库, 又显示旧组的值。
    这一天的存档没有记录, 照旧算另一组(它从头到尾都是另一组的数)"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    old = [{"t": _hm(i), "close": 3610 + i, "cumamt": 3000.0 + i, "etf": 411.3 + i} for i in range(242)]
    _put_day(env["db"], "2026-12-04", old)
    calls = []
    mp.setattr(rt, "_minute_etf", lambda final: calls.append(1) or {"09:30": 1.0})
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 20, 0))
    st = rt.latest()                                                             # 晚上打开页面(或者采集开关关着): 只有页面请求
    assert [x["etf"] for x in st["samples"]] == [x["etf"] for x in old] and calls == []
    assert rt.tick(datetime(2026, 12, 4, 20, 0)) == "idle" and rt._etf_refill == {"date": None, "tries": 0}
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0))                 # 第二天(周六)休市: 默认显示的还是这一天
    st = rt.latest()
    assert st["date"] == "2026-12-04" and st["fallback"] is True and [x["etf"] for x in st["samples"]] == [x["etf"] for x in old]
    assert rt._same_etf_basket("2026-12-04") is False and calls == []
    # 午休里部署也一样: 读回来先照旧显示(另一组的数), 12:55 第一次采样才换掉、补上新这一组的
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 12, 0))
    rt._state.update(date=None, samples=[], updated_at=None)
    assert rt.latest()["samples"][0]["etf"] == 411.3 and calls == []
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 700.0)
    mp.setattr(rt, "_minute_etf", lambda final: {t: 700.0 for t in ("09:30", "09:31", "15:00")})
    assert rt.tick(datetime(2026, 12, 4, 12, 56, 3)) == "ok"
    s = rt._state["samples"]
    assert len(s) == 243 and [x["etf"] for x in s[:2]] == [700.0, 700.0] and s[2]["etf"] is None and s[-1]["etf"] == 700.0
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 243 and payload["etf"] == "national"


def test_a_corrupt_row_for_today_does_not_stop_sampling(env):
    """今天那一行坏了(samples 不是列表 / JSON 坏了): 当作没有这一行, 接着采、新采的点把它盖掉。
    以前这一种也被当成「改版前采的」去清 ETF 值, 在坏样本上抛异常 — 每次采样都 err, 这一天不再采样
    (列表里只有个别元素坏了的, 读回来只去掉坏的, 见下一条)"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    for raw in ('{"samples": "x"}', '{"samples": null}', '{"samples": 5}', "not json", "[1, 2]"):
        _put_raw(env["db"], "2026-12-04", raw)
        mp.setattr(rt, "_state", {"date": None, "samples": [], "updated_at": None})
        assert rt.tick(datetime(2026, 12, 4, 10, 0, 33)) == "ok"
        payload, n = _read_day(rt, "2026-12-04")
        assert n == 1 and payload["etf"] == "national" and payload["samples"][0]["t"] == "10:00:33"
        assert rt.latest()["samples"][0]["etf"] == 580.9                              # 页面那条路也不会被它带倒


def test_refilling_does_not_write_into_memory_that_was_swapped_meanwhile(env):
    """补数要出网(几秒): 回来的时候内存已经不是那一天的(别的线程做了盘后重建): 不往里写"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    _put_day(env["db"], "2026-12-04", [{"t": "10:00:03", "close": 3610.0, "cumamt": 3000.0, "etf": 411.3}])
    other = {"date": "2026-12-03", "samples": [{"t": "09:30", "close": 1.0, "etf": None}], "updated_at": "x"}
    untouched = [{"t": "09:30", "close": 1.0, "etf": None}]                        # 期望值另抄一份(拿同一个列表比自己永远相等)

    def minute_shape(final):
        rt._state.update(other)                                                   # 出网这一会儿, 内存被换成了别的日子
        return {"10:00": 600.0, "09:30": 9.0}
    mp.setattr(rt, "_minute_etf", minute_shape)
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 18)) == "ok"
    assert rt._state["date"] == "2026-12-03" and rt._state["samples"] == untouched and rt._etf_refill["date"] is None
    payload, _n = _read_day(rt, "2026-12-04")                                     # 落盘的是换掉之前的那一份(带着去掉之后的空值), 没有补上的
    assert payload["etf"] == "national" and [x["etf"] for x in payload["samples"]] == [None, 580.9]


# ── 第五轮评审(2026-12-09)之后补的 ──

def test_a_malformed_earlier_archive_does_not_take_the_whole_page_down(env):
    """近几日的情绪分路径读的是显示日之前几个存档日: 其中一天坏了(payload 不是对象 / 不是 JSON / samples 是空的、不是列表 /
    列表里有不是字典的)只是这一天不列(那一天里好的采样点照用), 别的日子和页面照常 —
    以前在这里抛异常, 穿出 latest() / day(), 之后每一天的页面接口都回 500"""
    rt, mp = env["rt"], env["mp"]
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "score": -5.0})
    _day_archive(env["db"], "2026-12-02", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "score": -7.0})
    con = sqlite3.connect(str(env["db"]))
    for d, raw in (("2026-12-03", '{"samples": null}'), ("2026-12-01", '{"samples": "abc"}'),
                   ("2026-11-30", '{"samples": [1, {"t": "09:30", "score": -9.0}, "x"]}'), ("2026-11-27", "[1, 2]"), ("2026-11-26", "not json")):
        con.execute("INSERT OR REPLACE INTO rt_day VALUES(?,?,?,?)", (d, "x", 1, raw))
    con.commit()
    con.close()
    got = rt._prior_scores("2026-12-04", 6)
    assert [p["date"] for p in got] == ["2026-11-30", "2026-12-02"]
    assert got[0]["pts"][:3] == [-9.0, None, None] and got[1]["pts"][:2] == [-7.0, -7.0]
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0))
    st = rt.latest()                                                             # 休市回退到这一天: 页面接口照常
    assert st["date"] == "2026-12-04" and len(st["samples"]) == 242 and [p["date"] for p in st["meta"]["prior"]] == ["2026-11-30", "2026-12-02"]
    assert len(rt.day("2026-12-02")["meta"]["prior"]) == 1


def test_an_empty_realtime_db_file_does_not_stop_sampling(env):
    """实时库的文件在、表还没建(新装机; 或者别的代码只建了一个空文件): 采样自己把表建上, 照常采。
    读档的时候「no such table」当成今天还没有存档; 别的读不出来(库被占着)才是 _LoadFailed —
    不然每次采样都 err, 要等哪个页面请求碰巧把表建上才开始采"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    env["db"].write_bytes(b"")                                                    # 空文件
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 3)) == "ok"
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 1 and payload["etf"] == "national"
    assert rt.tick(datetime(2026, 12, 4, 10, 0, 18)) == "ok" and len(rt.latest()["samples"]) == 2


def test_the_previous_day_s_index_turnover_comes_from_the_archive_when_the_quote_db_has_none(env):
    """行情库里前一交易日上证的成交额是空的(2026-12-01 起生产库里最近这几天都是), 深市的还在: 「昨日全天」和两市「较昨日同时刻」
    的上证基准改用昨日曲线的总量(存档里采到的累计额; 和指数库里的口径一样, 都是沪市合计)。
    以前这个基准就是空的, 「两市成交额」那张卡在生产上只能退回只比上证的"""
    rt, mp = env["rt"], env["mp"]
    rows = [("1.000001", "2026-12-03", 3657.99, 3673.76, 3649.47, 3664.02, 4.43e8, None, -0.1),       # 上证: 成交额是空的
            ("0.399106", "2026-12-03", 2090.0, 2095.0, 2085.0, 2089.93, 5.0e8, 8.9955e11, -0.02)]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, rows)})
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": round(SH_1203 * (i + 1) / 242, 1)})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "amt2": 35.0 * (i + 1)})
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0))
    m = rt.latest()["meta"]
    assert (m["prev_date"], m["prev_close"], m["prev_amt2"]) == ("2026-12-03", 3664.02, round(8.9955e11 / 1e8, 1))
    assert m["yday"]["src"] == "archive" and m["prev_amt"] == round(SH_1203, 0) == m["yday"]["total_yi"]
    # 指数库里上证最近的那一行(成交额还是空的)不是前一交易日: 昨日曲线的总量是另一天的, 不拿来当它的基准
    rows = [("0.399106", "2026-12-03", 2090.0, 2095.0, 2085.0, 2089.93, 5.0e8, 8.9955e11, -0.02), ("1.000001", "2026-12-02", 3600.0, 3610.0, 3590.0, 3610.0, 4e8, None, 0.1)]
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    con.execute("DELETE FROM index_daily")
    con.executemany(f"INSERT INTO index_daily VALUES({','.join('?' * 9)})", rows)
    con.commit()
    con.close()
    rt._stamp.clear()                                                            # 行情库变了: 读它的那几张缓存作废
    m = rt.latest()["meta"]
    assert (m["prev_date"], m["yday"]["date"]) == ("2026-12-02", "2026-12-03") and "prev_amt" not in m


def test_switching_today_to_the_new_basket_invalidates_the_yesterday_etf_curve_cached_for_today(env):
    """午休里部署、先打开过页面: 那时今天还是改版前采的那一组,「昨日 ETF」按「和前一天采到的同一组比」算好并缓存了;
    12:55 第一次采样把今天换成官方口径那一组之后, 这份缓存要作废 — 不然这一天剩下的时间参考线和「达成昨日」
    拿新组的今数去比旧组的昨日(要等晚上行情库被写过才换)"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "etf_daily": (ETF_DDL, ETF_ROWS)})      # 12-03 官方合计 308.3
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "etf": 300.0 * (i + 1) / 121},
                 slots=range(121), new=False)                                      # 旧的服务采到 11:30
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": 10.0 * (i + 1), "etf": 236.5 * (i + 1) / 242}, new=False)
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 12, 0))
    e = rt.latest()["meta"]["yday_etf"]
    assert (e["total_yi"], e["anchor"]) == (236.5, "sampled")                        # 午休里: 今天还是另一组, 和前一天采到的同一组比
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 300.0)
    mp.setattr(rt, "_minute_etf", lambda final: {"09:30": 100.0})
    assert rt.tick(datetime(2026, 12, 4, 12, 56, 3)) == "ok"
    assert rt._day_payload("2026-12-04")["etf"] == "national"
    e = rt.latest()["meta"]["yday_etf"]
    assert (e["total_yi"], e["anchor"]) == (OFFICIAL_1203, "official")               # 今天换成官方口径那一组了: 和官方合计比


def test_a_corrupt_row_for_today_does_not_break_the_page_when_the_page_comes_first(env):
    """今天那一行坏了、页面请求先于任何一次采样(重启后头一两秒 / 午休里 / 收盘之后): 内存是空的, latest() 回退到 day(今天) —
    day() 也把坏行当作没有这一天的存档(列表里不是字典的元素只去掉那些)。以前在这里抛异常, 接口 500, 到下一次采样把坏行盖掉才好"""
    rt, mp = env["rt"], env["mp"]
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 12, 0))

    def put(raw):
        con = sqlite3.connect(str(env["db"]))
        con.execute("CREATE TABLE IF NOT EXISTS rt_day(date TEXT PRIMARY KEY, updated_at TEXT, n INTEGER, payload TEXT)")
        con.execute("INSERT OR REPLACE INTO rt_day VALUES('2026-12-04','x',1,?)", (raw,))
        con.commit()
        con.close()
        mp.setattr(rt, "_state", {"date": None, "samples": [], "updated_at": None})
    for raw in ('{"samples": "x"}', '[1, 2]', 'not json'):
        put(raw)
        assert rt.day("2026-12-04") is None and rt.latest()["samples"] == []        # 当作没有这一天的存档: 页面是空态, 不报错
    put('{"samples": [{"t": "10:00:03", "etf": 1.0, "close": 3600.0}, 5]}')
    st = rt.latest()
    assert st["date"] == "2026-12-04" and [x["t"] for x in st["samples"]] == ["10:00:03"] and len(rt.day("2026-12-04")["samples"]) == 1


def test_a_row_with_one_bad_element_keeps_its_good_samples_when_read_back(env):
    """今天那一行是「几个好的采样点 + 1 个坏元素」: 读回来只去掉坏的(和 day() / 近几日路径一个规矩) —
    以前整行当作没有: 重启后第一次采样就把这一行盖成 1 个点, 好的那些点丢了(涨停 / 涨跌家数这些补不回来)"""
    rt, mp = env["rt"], env["mp"]
    _tick_ready(mp, rt)
    good = [{"t": f"10:{m:02d}:{s:02d}", "close": 3610 + i, "cumamt": 3000.0 + i, "zt": 40 + i}
            for i, (m, s) in enumerate([(0, 3), (0, 18), (0, 33), (0, 48), (1, 3)])]
    _put_day(env["db"], "2026-12-04", good + [5], basket="national")
    assert rt.tick(datetime(2026, 12, 4, 10, 1, 18)) == "ok"
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 6 and [x["zt"] for x in payload["samples"]] == [40, 41, 42, 43, 44, 37]   # 新采的那个点排在最后(快照里的涨停家数是 37)
    assert rt.latest()["samples"][0]["zt"] == 40


def test_an_index_turnover_that_is_off_by_a_factor_of_a_thousand_is_not_used_as_the_baseline(env):
    """生产库里上证这一列的成交额(2026-12-10 实测): 2026-01 ~ 11-27 是「千元」的量级(比元小一千倍), 11-30 起是空的; 那天看深市的是正常的
    (12-11 再看反过来: 上证整列都是对的, 深证综指整列是空的 — 两列都靠不住, 见 _prev_amt2)。
    量级不对的当没有: 昨日曲线不拿它拉齐(以前整条线被压成几个亿)、基准改用存档里采到的、回看的指数概览里不写「7 亿」"""
    rt, mp = env["rt"], env["mp"]
    rows = [("1.000001", "2026-12-03", 3657.99, 3673.76, 3649.47, 3664.02, 4.43e8, SH_1203 * 1e5, -0.1),       # 小一千倍
            ("0.399106", "2026-12-03", 2090.0, 2095.0, 2085.0, 2089.93, 5.0e8, 8.9955e11, -0.02),
            ("1.000001", "2026-12-04", 3685.62, 3685.62, 3607.62, 3618.69, 5.39e8, 9.3416e5, -1.24),           # 显示日这一行也小一千倍
            ("0.399106", "2026-12-04", 2090.0, 2092.0, 2015.0, 2019.98, 7.1e8, 1.0891e12, -3.35)]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, rows)})
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": round(SH_1203 * (i + 1) / 242, 1)})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3618 - i, "cumamt": round(9341.6 * (i + 1) / 242, 1), "amt2": 10891.0 * (i + 1) / 242})
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0))
    m = rt.day("2026-12-04")["meta"]
    own = round(9341.6 * 242 / 242, 1)                                              # 显示日自己的存档里采到的全天成交额(末值)
    assert (m["yday"]["total_yi"], m["yday"]["points"]["15:00"]) == (round(SH_1203, 0), SH_1203)     # 不拿小一千倍的数拉齐: 用采到的
    assert (m["prev_amt"], m["prev_amt2"]) == (round(SH_1203, 0), round(8.9955e11 / 1e8, 1))         # 基准: 上证用存档里采到的, 深市的照旧
    assert m["day"]["amt"] == own and [(x["name"], x["amt"]) for x in m["idxs"]] == [("上证指数", own), ("深证综指", 10891.0)]
    # 深市前一交易日的那一行要是也小一千倍: 同样当没有(不然两市的基准只剩一个市场的)
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    con.execute("UPDATE index_daily SET amount=amount/1000 WHERE code='0.399106' AND date='2026-12-03'")
    con.commit()
    con.close()
    rt._stamp.clear()
    m = rt.day("2026-12-04")["meta"]
    assert "prev_amt2" not in m and m["prev_amt"] == round(SH_1203, 0) and m["idxs"][1]["amt"] == 10891.0   # 显示日(12-04)深市的那一行没动
    # 库里的数在合理范围里、却和存档里采到的差得多(口径不对的那种): 两处都以采到的为准
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    con.execute("UPDATE index_daily SET amount=? WHERE code='1.000001' AND date='2026-12-03'", (5000.0e8,))
    con.commit()
    con.close()
    rt._stamp.clear()
    m = rt.day("2026-12-04")["meta"]
    assert (m["prev_amt"], m["yday"]["total_yi"], m["yday"]["points"]["15:00"]) == (round(SH_1203, 0), round(SH_1203, 0), SH_1203)


def test_the_index_overview_of_an_archived_day_takes_shanghai_s_turnover_from_the_archive_when_the_quote_db_has_none(env):
    """回看某一天时指数概览里上证那一格的成交额: 行情库里是空的(生产库 11-30 起都是)→ 用这一天自己的存档里采到的全天累计额;
    库里有的、和采到的对得上 → 用库里的; 这一天没走完(盘中)→ 不补"""
    rt, mp = env["rt"], env["mp"]
    sh = ["1.000001", "2026-12-04", 3685.62, 3685.62, 3607.62, 3618.69, 5.39e8, None, -1.24]
    rows = [tuple(sh), ("0.399106", "2026-12-04", 2090.0, 2092.0, 2015.0, 2019.98, 7.1e8, 1.0891e12, -3.35)]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, rows)})
    own = lambda i, _s: {"close": 3618 - i, "cumamt": round(9341.6 * (i + 1) / 242, 1)}     # noqa: E731
    _day_archive(env["db"], "2026-12-04", own)
    m = rt.day("2026-12-04")["meta"]
    assert m["day"]["amt"] == 9341.6 and [(x["name"], x["amt"]) for x in m["idxs"]] == [("上证指数", 9341.6), ("深证综指", 10891.0)]
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    con.execute("UPDATE index_daily SET amount=? WHERE code='1.000001'", (9000.0e8,))          # 库里有、和采到的差不到 25%: 用库里的
    con.commit()
    con.close()
    rt._stamp.clear()
    m = rt.day("2026-12-04")["meta"]
    assert m["day"]["amt"] == 9000.0 and m["idxs"][0]["amt"] == 9000.0
    _day_archive(env["db"], "2026-12-04", own, slots=range(60))                                 # 只采到 10:30 的存档日: 半路的数不当全天
    m = rt.day("2026-12-04")["meta"]
    assert m["idxs"][0]["amt"] == 9000.0


# ── 提交 1c2da8f 之后的评审(2026-12-11, 含拿真实数据源的端到端演练) ──

def test_a_rebuilt_day_keeps_the_components_in_one_place_only(env):
    """盘后重建: 分量字典只留在收盘那一点(和 tick 一样一天一份)。以前按分钟也带了一份旧的(一天多约 50 KB), 页面只读最后那一份 —
    拿真实数据演练时, 重建出来的那一天里 10:02 那个分钟还留着一份"""
    rt, mp, net = env["rt"], env["mp"], env["net"]
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 580.9)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: dict(BREADTH))
    net.bodies["minute/query?code=sh000001"] = json.dumps(
        {"data": {"sh000001": {"data": {"data": ["0930 3680.0 100", "0945 3670.0 2e8", "1500 3618.69 538890760"]}}}})
    rt._state.update(date="2026-12-04", updated_at="x", samples=[{
        "t": "09:45:50", "close": 3664.0, "cumvol": 1e8, "cumamt": 3000.0, "score": -12.0, "v1": -12.0, "stage": "中性偏弱",
        "zt": 32, "jl": 14.9, "etf": 85.1, "dt": 10, "zb": 30.0, "lb": 4, "lbd": {"1": 25, "2": 5, "4": 2},
        "hi": 3690.0, "lo": 3650.0, "amt2": 3300.0, "up": 900, "down": 3000, "flat": 40, "c": {"zt_count": -80.0}}])
    rt._persist_locked()
    assert rt.backfill_today(datetime(2026, 12, 4, 15, 30)) == "ok"
    s = rt._state["samples"]
    assert [x["t"] for x in s if x.get("c")] == ["15:00"] and (s[0]["up"], s[0]["zt"], s[0].get("c")) == (None, None, None)
    assert (s[1]["up"], s[1]["amt2"], s[1].get("c")) == (900, 3300.0, None)              # 别的字段照旧按分钟带过来
    payload, _n = _read_day(rt, "2026-12-04")
    assert [x["t"] for x in payload["samples"] if x.get("c")] == ["15:00"]


def test_the_previous_day_s_shenzhen_turnover_comes_from_the_archive_when_the_quote_db_has_none(env):
    """行情库里前一交易日深证综指的成交额是空的(2026-12-10 晚起生产库这一整列都是空的; 两天前空的还是上证那一列):
    前一天是新代码采的(采样点里带着深市的累计额)而且走完了 → 「两市成交额」的深市基准改用前一天存档里采到的全天数;
    前一天是改版前采的、或者盘后重建过的分钟档(没有深市的数)、或者深市的数没采到收盘 → 不补, 卡片退回只比上证的。
    回看某一天时指数概览里深证综指那一格的成交额同理(用这一天采到的全天数)"""
    rt, mp = env["rt"], env["mp"]
    sh = ["1.000001", "2026-12-03", 3657.99, 3673.76, 3649.47, 3664.02, 4.43e8, SH_1203 * 1e8, -0.1]
    sz = ["0.399106", "2026-12-03", 2090.0, 2095.0, 2085.0, 2089.93, 5.0e8, None, -0.02]            # 前一天的: 空
    sz_day = ["0.399106", "2026-12-04", 2090.0, 2092.0, 2015.0, 2019.98, 7.1e8, None, -3.35]         # 显示日的: 也空
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, [tuple(sh), tuple(sz), tuple(sz_day)])})
    cum = lambda i, _s: round(7200.0 * (i + 1) / 242, 1)                                         # noqa: E731
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": cum(i, _s), "amt2": round(8500.0 * (i + 1) / 242, 1)})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "amt2": 35.0 * (i + 1)})
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0))
    m = rt.latest()["meta"]
    assert (m["prev_date"], m["prev_amt"], m["prev_amt2"]) == ("2026-12-03", SH_1203, 8500.0)      # 上证库里就有; 深市的用前一天采到的
    assert [(x["code"], x["amt"]) for x in m["idxs"] if x["code"] == "sz399106"] == [("sz399106", 8470.0)]
    for what, prev in (("改版前采的: 没有深市的数", lambda i, _s: {"close": 3650 + i, "cumamt": cum(i, _s)}),
                       ("采样点里一个深市的数都没有", lambda i, _s: {"close": 3650 + i, "cumamt": cum(i, _s), "amt2": None}),
                       ("前一天采到的深市数量级不对(小一千倍)", lambda i, _s: {"close": 3650 + i, "cumamt": cum(i, _s), "amt2": round(8.5 * (i + 1) / 242, 1)}),
                       ("深市的数只采到 11:30", lambda i, _s: {"close": 3650 + i, "cumamt": cum(i, _s),
                                                             **({"amt2": 4250.0 * (i + 1) / 121} if i <= 120 else {})})):
        _day_archive(env["db"], "2026-12-03", prev)
        rt._forget_archives(days=True)                                                 # 以前的存档日被重写了(历史回补就是这么作废缓存的)
        m = rt.latest()["meta"]
        assert m["prev_amt"] == SH_1203 and "prev_amt2" not in m, what
        assert [(x["code"], x["amt"]) for x in m["idxs"] if x["code"] == "sz399106"] == [("sz399106", 8470.0)], what   # 显示日自己的照旧
    # 缺早盘、采到了收盘的档(午后才开始采): 累计额从开盘起算、末值就是全天的, 但只认走完了的一天(首样本 ≤ 09:35、末样本 ≥ 14:55, 和昨日曲线
    # 用存档是同一个门槛)— 前一天的是这种档 → 不补; 显示日自己是这种档、库里又没有 → 那一格留空
    full = lambda base: (lambda i, _s: {"close": 3650 + i, "cumamt": 30.0 * (i + 1), "amt2": round(base * (i + 1) / 242, 1)})   # noqa: E731
    _day_archive(env["db"], "2026-12-03", full(8500.0), slots=range(121, 242))
    _day_archive(env["db"], "2026-12-04", full(8470.0), slots=range(121, 242))
    rt._forget_archives(days=True)
    m = rt.latest()["meta"]
    assert m["prev_amt"] == SH_1203 and "prev_amt2" not in m and [(x["code"], x["amt"]) for x in m["idxs"]] == [("sz399106", None)]
    # 指数库里最近的那一行不是前一交易日(前一交易日那一行还没有: 更新链没跑到): 昨日曲线和前一天存档里采到的数都是 12-03 的,
    # 库里那一行是 12-02 的 — 深市的基准不拿 12-03 的来配 12-02 的(上证的那一条同理: 两个基准得是同一天的)
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": cum(i, _s), "amt2": round(8500.0 * (i + 1) / 242, 1)})
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "amt2": 35.0 * (i + 1)})
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    con.execute("DELETE FROM index_daily")
    con.executemany(f"INSERT INTO index_daily VALUES({','.join('?' * 9)})",
                    [[c, "2026-12-02", *r] for c, r in (("1.000001", sh[2:]), ("0.399106", sz[2:]))] + [sz_day])
    con.commit()
    con.close()
    rt._stamp.clear()                                                            # 行情库变了: 读它的那几张缓存作废
    rt._forget_archives(days=True)                                               # 前一天的存档也被重写了
    m = rt.latest()["meta"]
    assert (m["prev_date"], m["yday"]["date"]) == ("2026-12-02", "2026-12-03") and "prev_amt2" not in m
    assert m["prev_amt"] == SH_1203 and m["yday"]["total_yi"] == 7200            # 上证的基准照旧是库里 12-02 那一行的, 不拿 12-03 的换
    assert m["idxs"][0]["amt"] == 8470.0                                          # 显示日自己采到的照旧
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    con.execute("DELETE FROM index_daily")
    con.executemany(f"INSERT INTO index_daily VALUES({','.join('?' * 9)})", [sh, sz, sz_day])   # 换回前一交易日那一行
    con.commit()
    con.close()
    rt._stamp.clear()
    rt._forget_archives(days=True)
    # 按显示日缓存: 前一天的存档没被重写的时候不每次请求都重读它(15 秒一档的存档一天几百 KB)
    _day_archive(env["db"], "2026-12-03", lambda i, _s: {"close": 3650 + i, "cumamt": cum(i, _s), "amt2": round(8500.0 * (i + 1) / 242, 1)})
    rt._forget_archives(days=True)
    assert "prev_amt2" in rt.latest()["meta"]
    reads = []
    real = rt._day_samples
    mp.setattr(rt, "_day_samples", lambda d: reads.append(d) or real(d))
    assert "prev_amt2" in rt.latest()["meta"] and "prev_amt2" in rt.day("2026-12-04")["meta"] and reads == []


def test_the_previous_day_s_shenzhen_baseline_in_the_other_situations(env):
    """深市基准的另外几种情形(上一条用例只造了「库里是空的」):
    - 库里有、却和前一天存档里采到的差 25% 以上 → 用采到的; 差在 25% 以内 → 用库里的;
    - 行情库里连前一交易日那一行都没有(prev_date 是空的): 昨日曲线的日子来自交易日历, 深市基准照样按那一天存档里采到的补;
    - 算缓存的那一会儿实时库被写过: 这一份照给, 但不留在缓存里;
    - 交易日历变了(同一个显示日的「前一交易日」换成另一天)而存档没被重写: 缓存跟着行情库作废, 基准换成新那一天的"""
    rt, mp = env["rt"], env["mp"]
    sh = ["1.000001", "2026-12-03", 3657.99, 3673.76, 3649.47, 3664.02, 4.43e8, SH_1203 * 1e8, -0.1]
    sz = ["0.399106", "2026-12-03", 2090.0, 2095.0, 2085.0, 2089.93, 5.0e8, None, -0.02]
    sz2 = ["0.399106", "2026-12-02", 2080.0, 2085.0, 2075.0, 2080.0, 4.9e8, None, -0.01]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, [tuple(sh), tuple(sz), tuple(sz2)])})
    full = lambda base: (lambda i, _s: {"close": 3650 + i, "cumamt": round(30.0 * (i + 1), 1), "amt2": round(base * (i + 1) / 242, 1)})   # noqa: E731
    _day_archive(env["db"], "2026-12-03", full(8500.0))
    _day_archive(env["db"], "2026-12-02", full(8000.0))
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3600 + i, "cumamt": 30.0 * (i + 1), "amt2": 35.0 * (i + 1)})
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0))
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))

    def quote_db_changed(sql, args=()):
        con.execute(sql, args)
        con.commit()
        rt._stamp.clear()                                                        # 行情库被写过: 读它的那几张缓存作废

    for what, amt, want in (("库里是空的", None, 8500.0), ("量级对、和采到的差 25% 以上", 5000.0e8, 8500.0),
                            ("量级对、差在 25% 以内", 8000.0e8, 8000.0), ("量级不对(小一千倍)", 1.0e9, 8500.0)):
        quote_db_changed("UPDATE index_daily SET amount=? WHERE date='2026-12-03' AND code='0.399106'", (amt,))
        m = rt.latest()["meta"]
        assert (m["prev_date"], m["prev_amt"], m["prev_amt2"]) == ("2026-12-03", SH_1203, want), what
    quote_db_changed("UPDATE index_daily SET amount=NULL WHERE date='2026-12-03' AND code='0.399106'")
    # 算缓存的那一会儿实时库被写过: 这一份照给, 但不留在缓存里(下一次重读)
    rt._forget_archives(days=True)
    reads = []
    real = rt._day_samples

    def read_and_get_written(d):
        if d == "2026-12-03" and reads.count("2026-12-03") == 1:                 # 昨日曲线读的是第一回, 深市基准读的是第二回: 这一回读的时候库里被写了
            rt._cache_gen[0] += 1
        reads.append(d)
        return real(d)
    mp.setattr(rt, "_day_samples", read_and_get_written)
    assert rt.latest()["meta"]["prev_amt2"] == 8500.0 and "2026-12-04" not in rt._prev_amt2_cache
    assert rt.latest()["meta"]["prev_amt2"] == 8500.0 and "2026-12-04" in rt._prev_amt2_cache
    n = len(reads)
    assert rt.latest()["meta"]["prev_amt2"] == 8500.0 and len(reads) == n
    # 行情库里连前一交易日那一行都没有: 昨日曲线的日子来自交易日历(12-03), 两个基准都按那一天的存档给
    quote_db_changed("DELETE FROM index_daily")
    m = rt.latest()["meta"]
    assert (m["prev_date"], m["prev_amt"], m["prev_amt2"]) == (None, 7260, 8500.0)
    # 交易日历变了: 12-03 改成休市 → 前一交易日是 12-02; 存档没被重写, 深市基准的缓存也得跟着行情库作废
    quote_db_changed("UPDATE calendar SET is_open=0 WHERE cal_date='20261203'")
    m = rt.latest()["meta"]
    assert (m["yday"]["date"], m["prev_amt"], m["prev_amt2"]) == ("2026-12-02", 7260, 8000.0)
    con.close()


# ── 提交 1c2da8f 之后第二道评审指出的(2026-12-11) ──

WHOLE = [("09:30", 3685.62, 100.0, 1.0), ("14:14", 3668.0, 200.0, 2.0), ("15:00", 3680.64, 400.0, 4.0)]   # 分钟线源里走完的一天


def test_history_backfill_that_repairs_the_day_shown_in_memory_swaps_the_memory_too(env):
    """收盘后 15:06 那一次盘后重建没拿到分钟线: 实时库里存下的是只有收盘一个点的半日档, 内存里也是它(进程活着, 盘后重建自己认这一天
    处理过了, 不会再重建)。15:35 的自动历史回补 / 手动的一键回补把库里这一行重建好了 — 以前只写库, 页面的默认视图读的是内存:
    到第二天开盘(或者重启)之前显示的还是那一个点。只换内存里正显示的那一天; 内存里已经是走完的一天的不拿它换(采样采来的比分钟重建的全)"""
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    # 这条用例里逐分钟情绪是算得出来的(重建出来的末点带着分数): 换不换只看下面这几个条件。「末点没有分数的时候不换」是另一条用例 —
    # 这里要是也不给分数, 那一道闸会先把「内存里已经是走完的一天」「回补的是别的日子」这两种情形拦住, 这两条判断就没被验到
    mp.setitem(sys.modules, "rt_score", types.SimpleNamespace(
        fetch_snapshot=lambda conn: dict(SNAP), compute_rt=lambda conn, s: {"score": -11.0, "v1": -6.4, "stage": "中性偏弱", "comps": dict(COMPS)},
        rt_series=lambda conn, snap, minutes: [-5.0] * len(minutes)))
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS)})
    # 把时钟拨开: 每调一回 time.strftime 时刻都不一样(同一秒里「现在」和「刚写进库的那个时刻」恰好相等, 分不出内存记的是哪一个);
    # 带着时间元组的那种调用是 datetime.strftime 在底下走的, 照旧
    stamps = iter(itertools.cycle(["2026-12-04 15:36:01", "2026-12-04 15:59:59"]))
    real_strftime = rt.time.strftime
    mp.setattr(rt.time, "strftime", lambda fmt, t=None: real_strftime(fmt, t) if t is not None else next(stamps), raising=False)
    final = {"t": "15:00:00", "close": 3618.69, "cumvol": 5.39e8, "cumamt": 9341.6, "score": -11.0, "v1": -6.4, "stage": "中性偏弱",
             "zt": 37, "jl": 18.4, "etf": 411.3, "up": 460, "down": 5096, "flat": 41, "amt2": 10891.0, "c": dict(COMPS)}
    _put_day(env["db"], "2026-12-04", [final], basket="national")
    rt._state.update(date="2026-12-04", samples=[dict(final)], updated_at="2026-12-04 15:06:03")
    rt._day_cache["2026-12-04"] = True
    _put_day(env["db"], "2026-12-02", [{"t": "09:30:03", "close": 3600.0}], basket="national")    # 别的半日档
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-12-02": WHOLE})
    assert rt.backfill_hist(now=datetime(2026, 12, 4, 15, 36)) == {"filled": [], "repaired": ["2026-12-02"], "skipped": 0}
    assert [x["t"] for x in rt._state["samples"]] == ["15:00:00"] and rt._state["updated_at"] == "2026-12-04 15:06:03"   # 回补的是别的日子: 内存不动
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-12-02": WHOLE, "2026-12-04": WHOLE})
    assert rt.backfill_hist(now=datetime(2026, 12, 4, 15, 36)) == {"filled": [], "repaired": ["2026-12-04"], "skipped": 1}
    payload, n = _read_day(rt, "2026-12-04")
    con = sqlite3.connect(str(env["db"]))
    stamp = con.execute("SELECT updated_at FROM rt_day WHERE date='2026-12-04'").fetchone()[0]
    con.close()
    assert n == 3 and rt._state["date"] == "2026-12-04" and rt._state["samples"] == payload["samples"]
    assert (rt._state["updated_at"], rt._mem_from) == (stamp, {"date": "2026-12-04", "old": False})   # 和库里那一行是同一份
    mp.setattr(rt, "_now", lambda: datetime(2026, 12, 4, 15, 37))
    page = rt.latest()
    assert [x["t"] for x in page["samples"]] == ["09:30", "14:14", "15:00"] and not page["live"] and not page["fallback"]
    assert (page["samples"][-1]["zt"], page["samples"][-1]["jl"], page["samples"][-1]["etf"]) == (37, 18.4, 411.3)   # 收盘点上盘中才有的数还在
    assert page["samples"][-1]["score"] == -5.0                                           # 分数是逐分钟算出来的那个, 不拿旧档里收盘那一刻的(−11.0)盖
    assert page["comps"]["source"] == "tick" and page["comps"]["values"]["zt_count"] == COMPS["zt_count"]
    assert rt.backfill_today(datetime(2026, 12, 4, 15, 38)) == "have"                   # 这一天已经处理过了: 没有别的地方会再来换内存
    # 内存里是走完的一天、库里那一行却是半日档(回补跑到一半, 另一个线程的盘后重建先把完整的一份放进了内存): 不拿重建的去换
    full = [dict(final, t=f"{_hm(i)}:03", zt=30 + i) for i in range(242)]
    rt._state.update(date="2026-12-03", samples=full, updated_at="2026-12-03 15:05:03")
    _put_day(env["db"], "2026-12-03", [dict(final, t="14:14:05")], basket="national")
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-12-03": WHOLE})
    assert rt.backfill_hist(now=datetime(2026, 12, 4, 15, 40))["repaired"] == ["2026-12-03"]
    assert rt._state["samples"] == full and rt._state["updated_at"] == "2026-12-03 15:05:03"
    assert _read_day(rt, "2026-12-03")[1] == 3                                        # 库里那一行照旧重建好了


def test_a_day_rebuilt_by_history_backfill_keeps_the_sampled_components_on_their_own_minute(env):
    """历史回补重建半日档: 旧档里那一份分量(一天一份, 在最后一个带着它的采样点上, 比如采到 14:14 的那一个)留在重建出来的同一个分钟的
    那个点上 — 不按分钟各带一份(以前每个分钟都多一份旧的, 一天约 50 KB, 读的只有最后那一份), 也不丢(收盘后更新链还没跑到的时候,
    分量面板靠的是它)。那一个采样不在分钟槽里(午休 11:35 / 收盘后 15:05 那几档): 落在它前面最近的那一分钟上"""
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS)})
    comps = {"zt_count": -80.0, "rsi": -3.4}
    src = WHOLE[:1] + [("11:30", 3670.0, 150.0, 1.5)] + WHOLE[1:]
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-12-03": src})
    for t, minute in (("14:14:05", "14:14"), ("11:35:20", "11:30")):              # 半日档的最后一份分量在分钟槽里 / 在午休那一档上
        _put_day(env["db"], "2026-12-03", [{"t": "09:30:03", "close": 3685.0}, {"t": t, "close": 3670.0, "zt": 60, "c": comps}],
                 basket="national")
        assert rt.backfill_hist(now=datetime(2026, 12, 4, 16, 0))["repaired"] == ["2026-12-03"], t
        payload, n = _read_day(rt, "2026-12-03")
        assert n == 4 and [(x["t"], x["c"]) for x in payload["samples"] if x.get("c")] == [(minute, comps)], t
        # 别的字段(涨停家数)照旧按分钟带、不外推: 旧档那一个采样所在的分钟才有; 午休 / 收盘后那一档不在分钟槽里 → 哪个分钟都没有
        assert [x["t"] for x in payload["samples"] if x.get("zt")] == ([t[:5]] if t[:5] in ("09:30", "11:30", "14:14", "15:00") else []), t
        mp.setattr(rt, "_now", lambda: datetime(2026, 12, 5, 10, 0))
        assert rt.day("2026-12-03")["comps"]["values"] == comps, t                             # 页面的分量面板还是这一份


def test_a_day_rebuilt_after_the_close_keeps_the_sampled_components_when_the_closing_point_got_none(env):
    """盘后重建: 收盘点上现算的分量没算出来(评分没给)→ 旧档里那一份留在它自己的那个分钟上, 不丢; 算出来了就只留收盘那一份"""
    rt, mp, net = env["rt"], env["mp"], env["net"]
    _mock_rt_score(mp)
    mp.setattr(rt, "_fetch_etf_amount_yi", lambda: 580.9)
    mp.setattr(rt, "_fetch_breadth", lambda now=None: dict(BREADTH))
    net.bodies["minute/query?code=sh000001"] = json.dumps(
        {"data": {"sh000001": {"data": {"data": ["0930 3680.0 100", "0945 3670.0 2e8", "1500 3618.69 538890760"]}}}})
    no_comps = types.SimpleNamespace(fetch_snapshot=lambda conn: dict(SNAP),
                                     compute_rt=lambda conn, s: {"score": -11.0, "v1": -6.4, "stage": "中性偏弱"},
                                     rt_series=lambda conn, s, minutes: [None] * len(minutes))
    mp.setitem(sys.modules, "rt_score", no_comps)
    # 旧档最后一份分量在哪个采样上 → 落在重建出来的哪个分钟上(分钟线只有 09:30 / 09:45 / 15:00 三个点):
    # 在分钟槽里 → 同一分钟; 在午休那一档上 → 它前面最近的那一分钟; 在收盘后那一档上 → 15:00
    for t, minute in (("09:45:50", "09:45"), ("11:35:20", "09:45"), ("15:05:45", "15:00")):
        rt._state.update(date="2026-12-04", updated_at="x", samples=[{"t": t, "close": 3670.0, "cumvol": 1e8, "cumamt": 2000.0,
                                                                       "score": -12.0, "c": {"zt_count": -80.0}}])
        rt._persist_locked()
        mp.setattr(rt, "_day_cache", {})
        assert rt.backfill_today(datetime(2026, 12, 4, 15, 30)) == "ok", t
        assert [(x["t"], x["c"]) for x in rt._state["samples"] if x.get("c")] == [(minute, {"zt_count": -80.0})], t


def test_a_turnover_in_the_quote_db_that_contradicts_what_was_sampled_is_replaced_by_the_sampled_one(env):
    """回看某一天(指数概览 + 开高低收那一份的成交额): 行情库里上证 / 深证综指的成交额量级是对的、却和这一天存档里采到的全天数差了 25% 以上
    (这一列被重写过、口径不对的那一种)→ 两处都用采到的。以前只在库里是空的、或者量级不对的时候才补。
    这一天没有采到的那个数(改版前采的存档里没有深市的成交额)→ 没有可补的: 库里量级不对的那一格照旧留空; 别的指数(科创50 一天一百多亿)不看量级"""
    rt, mp = env["rt"], env["mp"]
    sh = ("1.000001", "2026-12-04", 3685.62, 3685.62, 3607.62, 3618.69, 5.39e8, None, -1.24)
    sz = ("0.399106", "2026-12-04", 2090.0, 2092.0, 2015.0, 2019.98, 7.1e8, None, -3.35)
    star = ("1.000688", "2026-12-04", 1408.16, 1416.28, 1356.61, 1361.08, 1.26e7, 1.2571e11, -1.60)
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, [sh, sz, star])})
    own = lambda i, _s: {"close": 3618 - i, "cumamt": round(9341.6 * (i + 1) / 242, 1), "amt2": round(10891.0 * (i + 1) / 242, 1)}   # noqa: E731
    _day_archive(env["db"], "2026-12-04", own)
    m = rt.day("2026-12-04")["meta"]
    assert (m["day"]["amt"], [(x["code"], x["amt"]) for x in m["idxs"]]) == (9341.6, [("sh000001", 9341.6), ("sh000688", 1257.1), ("sz399106", 10891.0)])
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))
    for what, amt_sh, amt_sz in (("库里是空的", None, None), ("量级不对(小一千倍)", 9.3416e8, 1.0891e9),
                                 ("量级对、数不对(差 25% 以上)", 5000.0e8, 6000.0e8), ("量级对、差在 25% 以内", 8000.0e8, 9000.0e8)):
        con.execute("UPDATE index_daily SET amount=? WHERE code='1.000001'", (amt_sh,))
        con.execute("UPDATE index_daily SET amount=? WHERE code='0.399106'", (amt_sz,))
        con.commit()
        rt._stamp.clear()                                                      # 行情库被写过: 缓存作废
        m = rt.day("2026-12-04")["meta"]
        sh_yi = 8000.0 if amt_sh == 8000.0e8 else 9341.6                        # 和采到的差不到 25% 的那一种: 用库里的
        sz_yi = 9000.0 if amt_sz == 9000.0e8 else 10891.0
        assert (m["day"]["amt"], [(x["code"], x["amt"]) for x in m["idxs"]]) == (sh_yi, [("sh000001", sh_yi), ("sh000688", 1257.1), ("sz399106", sz_yi)]), what
    # 这一天自己采到的数量级不对(存档被写坏、单位错了的那种): 不拿来盖库里的; 库里也是空的就留空
    con.execute("UPDATE index_daily SET amount=NULL WHERE code IN ('1.000001', '0.399106')")
    con.commit()
    rt._stamp.clear()
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3618 - i, "cumamt": round(9.3416 * (i + 1) / 242, 3), "amt2": round(10.891 * (i + 1) / 242, 3)})
    m = rt.day("2026-12-04")["meta"]
    assert (m["day"]["amt"], [(x["code"], x["amt"]) for x in m["idxs"]]) == (None, [("sh000001", None), ("sh000688", 1257.1), ("sz399106", None)])
    _day_archive(env["db"], "2026-12-04", lambda i, _s: {"close": 3618 - i, "cumamt": 9341.6 * (i + 1) / 242}, new=False)   # 改版前采的: 没有深市的数
    con.execute("UPDATE index_daily SET amount=9.3416e8 WHERE code='1.000001'")
    con.execute("UPDATE index_daily SET amount=1.0891e9 WHERE code='0.399106'")
    con.commit()
    con.close()
    m = rt.day("2026-12-04")["meta"]
    assert (m["day"]["amt"], [(x["code"], x["amt"]) for x in m["idxs"]]) == (9341.6, [("sh000001", 9341.6), ("sh000688", 1257.1), ("sz399106", None)])   # 深市那一格没有可补的: 不写「11 亿」


RAW_DDL = ("CREATE TABLE IF NOT EXISTS daily(ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, "
           "pre_close REAL, change REAL, pct_chg REAL, vol REAL, amount REAL, PRIMARY KEY(ts_code, trade_date))")


def _raw_daily(core, rows):
    """临时目录里的个股日线库(core/data/raw_daily.db): rows = [(代码, 交易日 YYYYMMDD, pct_chg | None), …]; 库已经有了就往里追加"""
    con = sqlite3.connect(str(core / "data" / "raw_daily.db"))
    con.execute(RAW_DDL)
    con.executemany("INSERT INTO daily VALUES(?,?,0,0,0,0,0,0,?,0,0)", rows)
    con.commit()
    con.close()


def test_the_closing_flat_count_comes_from_the_per_stock_daily_db(env):
    """行情库 mood_raw 只记上涨 / 下跌 —— 按 pct_chg > 0 / < 0 数的, 平盘两边都不算, 表里也没有平盘这一列(core/fetch_daily.py;
    2026-12-10 的生产库 4671 / 786 / 123: 不算平盘「上涨占比」是 85.6%, 算上是 83.7%)。收盘的平盘家数从个股日线库
    (core/data/raw_daily.db)数那一天 pct_chg = 0 的行数, 随 mood 一起给页面(mood.flat_count)。
    mood_raw 的范围逐日不同(更新链算它的那一天, tushare 的返回里有没有北交所的行不一定: 2026-10-30 ~ 12-10 的 30 个交易日里
    14 天含北交所、14 天不含、2 天差一只): 个股日线库里两组各数一遍(全部行 / 不含北交所), 哪一组的上涨 / 下跌离 mood_raw 的数最近,
    就用哪一组的平盘 —— 12-03 那种日子全部行的平盘 176 家里有 16 家是北交所的。
    没有这个库、库里还没有这一天、读不到(更新链正写着)→ 不给这一项, 页面上退回采样里的平盘; mood 自己没有、或者上涨 / 下跌缺一个时也不给。
    查过的按日记在进程里, 个股日线库文件变了才再查; 读不到的不记(记下来就成了「这一天没有」)"""
    rt, mp = env["rt"], env["mp"]
    rows = [("1.000001", "2026-12-04", 3685.62, 3685.62, 3607.62, 3618.69, 5.39e8, 9.3416e11, -1.24)]
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS), "index_daily": (IDX_DDL, rows), "mood_raw": (MOOD_DDL, MOOD_ROWS)})
    con = sqlite3.connect(str(env["core"] / "data" / "sentiment.db"))

    def mood_of(up, down):
        con.execute("UPDATE mood_raw SET up_count=?, down_count=? WHERE date='2026-12-04'", (up, down))
        con.commit()
        return rt._meta("2026-12-04")["mood"]

    m = mood_of(460, 5096)
    assert "flat_count" not in m and (m["up_count"], m["down_count"]) == (460, 5096)      # 个股日线库还不存在: 别的照给
    # 12-04 这一天: 沪深 涨 2 跌 1 平 2, 北交所 涨 1 跌 1 平 1, 还有一行 pct_chg 是空的 → 全部行 涨 3 跌 2 平 3, 不含北交所 涨 2 跌 1 平 2
    _raw_daily(env["core"], [("000001.SZ", "20261204", 1.5), ("000002.SZ", "20261204", 0.0), ("000003.SZ", "20261204", None),
                             ("000004.SZ", "20261204", 0), ("000005.SZ", "20261204", -2.0), ("000006.SH", "20261204", 3.0),
                             ("920001.BJ", "20261204", 2.0), ("830001.BJ", "20261204", -3.0), ("830002.BJ", "20261204", 0.0),
                             ("000001.SZ", "20261203", 0.0)])
    for what, up, down, want in (("mood 等于全部行(12-10 那种日子)", 3, 2, 3), ("mood 等于不含北交所的(12-03 那种日子)", 2, 1, 2),
                                 ("和两组都差几只(有一只后来改过, 12-02 那种): 用离得近的那一组", 1, 1, 2),
                                 ("离全部行近", 20, 2, 3), ("离两组一样远: 用全部行的", 2, 2, 3)):
        m = mood_of(up, down)
        assert (m["up_count"], m["down_count"], m["flat_count"]) == (up, down, want), what
    for what, up, down in (("上涨 / 下跌都是空的", None, None), ("只有上涨", 460, None)):
        assert "flat_count" not in mood_of(up, down), what                                # 平盘是给上涨 / 下跌配分母的: 那两个不成对就不给
    assert rt._meta("2026-12-03")["mood"]["flat_count"] == 1
    _raw_daily(env["core"], [("000009.SZ", "20261120", 0.0)])                            # mood_raw 里没有这一天: 平盘不挂到任何地方
    assert rt._meta("2026-11-20")["mood"] is None and rt._closing_flat("2026-11-20", 1, 1) == 1
    assert rt._closing_flat("2026-11-19", 1, 1) is None and "2026-11-19" in rt._flat_cache["days"]   # 个股日线库里没有这一天: 记下来
    calls = []
    real = rt._count_breadth
    mp.setattr(rt, "_count_breadth", lambda d: calls.append(d) or real(d))
    assert rt._meta("2026-12-03")["mood"]["flat_count"] == 1 and rt._closing_flat("2026-11-19", 1, 1) is None
    assert calls == ["20261203"]                                                          # 查不到的那个日子记着, 不重查
    _raw_daily(env["core"], [("000010.SZ", "20261204", 0.0), ("000011.SZ", "20261119", 0.0)])   # 更新链写过了(文件变了): 从头再查
    calls.clear()
    m = mood_of(460, 5096)
    assert m["flat_count"] == 4 and rt._closing_flat("2026-11-19", 1, 1) == 1             # 12-04 多了一家平盘的
    assert sorted(calls) == ["20261119", "20261204"]
    # 算的那一会儿别的线程见文件变了、换了一张新缓存: 按旧文件算出来的这一份不写进新的那张
    def racing(d):
        got = real(d)
        rt._flat_cache["days"] = {}                                                      # 另一个线程: _flat_cache.update(sig=…, days={})
        return got
    mp.setattr(rt, "_count_breadth", racing)
    assert rt._closing_flat("2026-12-05", 1, 1) is None and rt._flat_cache["days"] == {}
    mp.setattr(rt, "_count_breadth", lambda d: real(d))
    # 更新链正写着(个股日线库是滚动日志模式, 读连接进不来): 最多等 _RAW_READ_TIMEOUT, 当没有; 不记进缓存 —
    # 写方回滚了(文件没变)也不会一直当成「这一天没有」
    mp.setattr(rt, "_RAW_READ_TIMEOUT", 0.2, raising=False)
    _raw_daily(env["core"], [("000012.SZ", "20261118", 0.0)])
    writer = sqlite3.connect(str(env["core"] / "data" / "raw_daily.db"))
    writer.execute("BEGIN EXCLUSIVE")
    try:
        assert rt._closing_flat("2026-11-18", 1, 1) is None and "2026-11-18" not in rt._flat_cache["days"]
    finally:
        writer.rollback()
        writer.close()
    assert rt._closing_flat("2026-11-18", 1, 1) == 1
    con.close()

def _swap_setup(env, last):
    """历史回补换内存的前置: 内存 / 库里只有 last 这一个点(15:06 的盘后重建没拿到分钟线), 分钟线源里有走完的一天"""
    rt, mp = env["rt"], env["mp"]
    for stale in (env["core"] / "data").glob("sentiment.db*"):                    # 这条用例里要来回搭几遍
        stale.unlink()
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS)})
    _put_day(env["db"], "2026-12-04", [last], basket="national")
    rt._state.update(date="2026-12-04", samples=[dict(last)], updated_at="2026-12-04 15:06:03")
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-12-04": WHOLE})
    return rt, mp


def test_history_backfill_keeps_the_closing_score_when_the_minute_scores_could_not_be_computed(env):
    """历史回补里逐分钟情绪算不出来(rt_series 抛了异常, 或者一个都没算出): 重建出来的样本一个分数都没有 —
    库里那一行丢了收盘分数是改版前就有的; 换内存之后默认视图上「实时情绪」那张卡也变成「--」(内存里那个带着收盘分数的点被换掉了)。
    现在: 旧档最后一个带分数的采样点上的分数 / 档位留在重建出来的同一个分钟的那个点上(盘后重建是拿现算的收盘值补在末点上的,
    历史回补没有现算的, 只有旧档里那一个); 末点还是没有分数、而内存里那个点有 → 不换内存(库里照旧重建好)"""
    final = {"t": "15:00:00", "close": 3618.69, "cumvol": 5.39e8, "cumamt": 9341.6, "score": -11.0, "v1": -6.4, "stage": "中性偏弱"}

    def raises(conn, snap, minutes):
        raise RuntimeError("行情库被更新链占着")

    for how, series in (("一个都没算出", lambda conn, snap, minutes: [None] * len(minutes)), ("抛了异常", raises)):
        rt, mp = _swap_setup(env, final)
        mp.setitem(sys.modules, "rt_score", types.SimpleNamespace(rt_series=series))
        mp.setitem(sys.modules, "db", types.SimpleNamespace(connect=lambda: sqlite3.connect(":memory:")))
        assert rt.backfill_hist(now=datetime(2026, 12, 4, 15, 36))["repaired"] == ["2026-12-04"], how
        got = rt.latest()["samples"]
        assert [(x["t"], x.get("score"), x.get("v1"), x.get("stage")) for x in got] == [
            ("09:30", None, None, None), ("14:14", None, None, None), ("15:00", -11.0, -6.4, "中性偏弱")], how
        payload, n = _read_day(rt, "2026-12-04")
        assert n == 3 and payload["samples"][-1]["score"] == -11.0, how
    # 旧档是截尾的(最后一个带分数的采样在 14:14): 分数留在 14:14 那个点上; 末点(15:00)还是没有分数, 内存里那个点有 → 不换
    cut = {"t": "14:14:05", "close": 3670.0, "cumvol": 1e8, "cumamt": 6000.0, "score": -12.5, "v1": -9.0, "stage": "中性偏弱"}
    rt, mp = _swap_setup(env, cut)
    mp.setitem(sys.modules, "rt_score", types.SimpleNamespace(rt_series=lambda conn, snap, minutes: [None] * len(minutes)))
    mp.setitem(sys.modules, "db", types.SimpleNamespace(connect=lambda: sqlite3.connect(":memory:")))
    assert rt.backfill_hist(now=datetime(2026, 12, 4, 15, 36))["repaired"] == ["2026-12-04"]
    payload, n = _read_day(rt, "2026-12-04")
    assert n == 3 and [(x["t"], x.get("score")) for x in payload["samples"]] == [("09:30", None), ("14:14", -12.5), ("15:00", None)]
    assert rt._state["samples"] == [cut] and rt.latest()["samples"][-1]["score"] == -12.5         # 内存没换: 默认视图上那个点还在
    # 逐分钟情绪算出来了: 那个点是算出来的分数, 不拿旧档里那一刻的盖掉; 末点有分数 → 换内存
    rt, mp = _swap_setup(env, cut)
    mp.setitem(sys.modules, "rt_score", types.SimpleNamespace(rt_series=lambda conn, snap, minutes: [-5.0] * len(minutes)))
    mp.setitem(sys.modules, "db", types.SimpleNamespace(connect=lambda: sqlite3.connect(":memory:")))
    assert rt.backfill_hist(now=datetime(2026, 12, 4, 15, 36))["repaired"] == ["2026-12-04"]
    assert [(x["t"], x["score"]) for x in rt.latest()["samples"]] == [("09:30", -5.0), ("14:14", -5.0), ("15:00", -5.0)]
    # 内存里那一个点本来就没有分数、换进去的末点也没有: 该换还是换(换进去的那一份价格 / 量额到 15:00, 库里那一行就是它)
    bare = {"t": "15:00:00", "close": 3618.69, "cumvol": 5.39e8, "cumamt": 9341.6}
    rt, mp = _swap_setup(env, bare)
    mp.setitem(sys.modules, "rt_score", types.SimpleNamespace(rt_series=lambda conn, snap, minutes: [None] * len(minutes)))
    mp.setitem(sys.modules, "db", types.SimpleNamespace(connect=lambda: sqlite3.connect(":memory:")))
    assert rt.backfill_hist(now=datetime(2026, 12, 4, 15, 36))["repaired"] == ["2026-12-04"]
    assert [x["t"] for x in rt._state["samples"]] == ["09:30", "14:14", "15:00"]
    # 旧档里带分数的采样点有好几个: 取最后那一个(截尾的档里上午那些都是半路的分)
    new = [rt._blank("09:30"), rt._blank("14:14"), rt._blank("15:00")]
    rt._carry_closing_score(new, [{"t": "10:00:03", "score": -3.0, "v1": -1.0, "stage": "中性"}, dict(cut)])
    assert [(x["t"], x["score"], x["stage"]) for x in new] == [("09:30", None, None), ("14:14", -12.5, "中性偏弱"), ("15:00", None, None)]


def test_history_backfill_uses_the_last_sample_that_has_components(env):
    """旧档里有好几份分量的(这次修之前重建过的日子): 取最后那一份, 不是最早的"""
    rt, mp = env["rt"], env["mp"]
    _mock_rt_score(mp)
    _sentiment_db(env["core"], {"calendar": (CAL_DDL, CAL_ROWS)})
    _put_day(env["db"], "2026-12-03", [{"t": "09:30:03", "close": 3685.0, "c": {"zt_count": 10.0}}, {"t": "14:14:05", "close": 3670.0, "c": {"zt_count": -80.0}}],
             basket="national")
    mp.setattr(rt, "_hist_src_days", lambda: {"2026-12-03": WHOLE})
    assert rt.backfill_hist(now=datetime(2026, 12, 4, 16, 0))["repaired"] == ["2026-12-03"]
    payload, _n = _read_day(rt, "2026-12-03")
    assert [(x["t"], x["c"]) for x in payload["samples"] if x.get("c")] == [("14:14", {"zt_count": -80.0})]
