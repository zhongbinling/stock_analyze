# -*- coding: utf-8 -*-
"""行情库(core/data/sentiment.db)只读统计: 数据集状态 / 最新日期 / 缺失天数

只读连接(URI mode=ro), 不import core模块(避免拉起pandas); 配置读 core/config.yaml。
例外: 宏观策略页的宏观序列那一行读 core/macro_defs.py(纯常量, 不拉起 pandas)。
"""
import sqlite3
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
SENT_DB = CORE / "data" / "sentiment.db"

_cfg_cache = None


def _core_cfg() -> dict:
    global _cfg_cache
    if _cfg_cache is None:
        with open(CORE / "config.yaml", encoding="utf-8") as f:
            _cfg_cache = yaml.safe_load(f)
    return _cfg_cache


def _conn():
    if not SENT_DB.exists():
        return None
    con = sqlite3.connect(f"file:{SENT_DB.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA busy_timeout=3000")
    return con


def latest_index_date():
    cfg = _core_cfg()
    con = _conn()
    if con is None:
        return None
    try:
        return con.execute("SELECT MAX(date) FROM index_daily WHERE code=?",
                           (cfg["index"]["primary"],)).fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _mood_latest() -> str | None:
    """mood_raw 最新日期(重试判定的数据跟上口径)"""
    con = _conn()
    if con is None:
        return None
    try:
        return con.execute("SELECT MAX(date) FROM mood_raw").fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        con.close()


def is_trading_day_today() -> bool:
    """交易日判定: 优先 tushare 交易日历(前验); 无日历时回退'行情最新日期==今天'(后验)"""
    today = time.strftime("%Y%m%d")
    try:
        con = _conn()
        if con is None:
            return latest_index_date() == time.strftime("%Y-%m-%d")
        row = con.execute("SELECT is_open FROM calendar WHERE cal_date=?",
                          (today,)).fetchone()
        con.close()
        if row is not None:
            return bool(row[0])
    except sqlite3.Error:
        pass
    return latest_index_date() == time.strftime("%Y-%m-%d")


def prev_trading_day(day: str):
    """day('YYYY-MM-DD')之前最近的一个开市日('YYYY-MM-DD') — 只看交易日历里 day 之前的记录, day 本身开不开市不影响。
    没有日历库 / 之前没有记录到的开市日 → None"""
    con = _conn()
    if con is None:
        return None
    try:
        row = con.execute("SELECT MAX(cal_date) FROM calendar WHERE is_open=1 AND cal_date<?",
                          (str(day).replace("-", ""),)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    got = row[0] if row else None
    return f"{got[:4]}-{got[4:6]}-{got[6:]}" if got else None


def _stale_days(last: str) -> int:
    """最新数据距今天数(粗略, 用于健康度)"""
    if not last:
        return 99
    try:
        from datetime import date
        y, m, d = map(int, last.split("-"))
        return (date.today() - date(y, m, d)).days
    except ValueError:
        return 99


def pipeline_stats() -> dict:
    """更新链各步关键计数(D2-1 分步日志): 轻量只读, 返回 {key: {rows,last}}"""
    con = _conn()
    if con is None:
        return {}
    try:
        out = {}

        def q(key, sql):
            try:
                out[key] = con.execute(sql).fetchone()
            except sqlite3.Error:
                out[key] = (0, None)
        q("index", "SELECT COUNT(*), MAX(date) FROM index_daily")
        # MI-1: 情绪图多指数的底座(更新链日志显示每步增量)
        q("index_extra", "SELECT COUNT(*), MAX(date) FROM index_daily "
                         "WHERE code IN ('0.399001','0.399006','1.000688')")
        q("board_daily", "SELECT COUNT(*), MAX(date) FROM board_daily")
        # MI-4: 情绪图副图的两份数据(板块两融余额、成分股广度)
        q("board_margin", "SELECT COUNT(*), MAX(date) FROM board_margin")
        q("index_breadth", "SELECT COUNT(*), MAX(date) FROM index_breadth")
        q("mood", "SELECT COUNT(*), MAX(date) FROM mood_raw")
        q("sentiment", "SELECT COUNT(*), MAX(date) FROM sentiment")
        # MI-2: 指数情绪分(没出分的日子也存、score 为空 — 只数出了分的)
        q("index_sentiment", "SELECT COUNT(score), MAX(CASE WHEN score IS NOT NULL THEN date END) "
                             "FROM index_sentiment")
        q("sector_daily", "SELECT COUNT(*), MAX(date) FROM sector_daily")
        q("bk", "SELECT COUNT(*), MAX(date) FROM sector_scores WHERE code LIKE 'BK%'")
        q("sw1", "SELECT COUNT(*), MAX(date) FROM sector_scores WHERE code LIKE 'SW1_%'")
        q("sw2", "SELECT COUNT(*), MAX(date) FROM sector_scores WHERE code LIKE 'SW2_%'")
        # 宏观策略页: 利率 / 汇率 / 货币 / 物价 / 景气度 / GDP / 海外市场(macro.db 的 macro_data; 更新链日志的增量计数)
        mc = _macro_conn()
        if mc is not None:
            try:
                out["macro"] = mc.execute("SELECT COUNT(*), MAX(date) FROM macro_data").fetchone()
            except sqlite3.Error:
                out["macro"] = (0, None)
            finally:
                mc.close()
        return {k: {"rows": r[0] or 0, "last": r[1]} for k, r in out.items()}
    finally:
        con.close()


MACRO_DB = CORE / "data" / "macro.db"


def _macro_conn():
    """macro.db 的只读连接; 库不存在返回 None"""
    if not MACRO_DB.exists():
        return None
    con = sqlite3.connect(f"file:{MACRO_DB.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA busy_timeout=3000")
    return con


def score_datasets() -> list:
    """评分数据状态(D2-2): 每类评分数据的区间/行数/最新/健康

    健康基准=行情最新日期(index_daily 主力指数MAX): 评分未跟上行情即warn。
    """
    con = _conn()
    if con is None:
        return [{"code": "score:db", "name": "评分数据", "source": "--", "rows": 0,
                 "first": None, "last": None, "health": "bad", "note": "行情库不存在"}]
    try:
        base = latest_index_date()          # 行情最新日期(健康基准)
        out = []

        def _lag(last):
            """落后行情天数; 行情基准缺失时回落自然日陈旧度口径(>4天视为落后)"""
            if not last:
                return 0
            if not base:
                return 0 if _stale_days(last) <= 4 else _stale_days(last)
            return _days_between(base, last)

        rows, first, last = con.execute(
            "SELECT COUNT(*), MIN(date), MAX(date) FROM sentiment").fetchone()
        lag = _lag(last)
        out.append({"code": "score:sentiment", "name": "大盘情绪分", "source": "score.py",
                    "rows": rows or 0, "first": first, "last": last, "codes": None,
                    "days": rows or 0,
                    "health": ("bad" if not last else "warn" if lag > 0 else "ok"),
                    "note": ("无数据" if not last else
                             f"{'与行情同步' if lag == 0 else f'落后行情 {lag} 天'}·重算评分后刷新")})

        out.extend(_index_score_rows(con))

        for code, pat, name in (("score:bk", "BK%", "板块温度·行业板块"),
                                ("score:sw1", "SW1_%", "板块温度·申万一级"),
                                ("score:sw2", "SW2_%", "板块温度·申万二级"),
                                ("score:sw3", "SW3_%", "板块温度·申万三级")):
            rows, codes, days, first, last = con.execute(
                "SELECT COUNT(*), COUNT(DISTINCT code), COUNT(DISTINCT date), "
                "MIN(date), MAX(date) FROM sector_scores WHERE code LIKE ?",
                (pat,)).fetchone()
            lag = _lag(last)
            note = ("" if not last else
                    ("与行情同步" if lag == 0 else f"落后行情 {lag} 天"))
            if code == "score:bk" and last:
                comp_last = con.execute(
                    "SELECT MAX(date) FROM sector_scores WHERE components IS NOT NULL "
                    "AND code LIKE 'BK%'").fetchone()[0]
                note += f"·分量明细覆盖至 {comp_last or '--'}(保留260日)"
            out.append({"code": code, "name": name, "source": "sector.py calc",
                        "rows": rows or 0, "first": first, "last": last,
                        "codes": codes or 0, "days": days or 0,
                        "health": ("bad" if not last else "warn" if lag > 0 else "ok"),
                        "note": note or "无数据"})
        return out
    except sqlite3.Error as e:
        return [{"code": "score:db", "name": "评分数据", "source": "--", "rows": 0,
                 "first": None, "last": None, "health": "bad", "note": f"读取失败: {e}"}]
    finally:
        con.close()


def _index_score_rows(con) -> list:
    """MI-2: 指数情绪分, config index.extra 的每个指数一行。

    健康基准 = 该指数自己的最新行情日(不是主力指数的): 评分没跟上自己的行情即 warn,
    最后一个交易日没出分时把原因写进说明; 首个出分日之后有空洞(没出分的日子)时也标 warn 并写出天数。
    表还没生成时逐行给出"未生成", 不拖垮整张卡。
    """
    out = []
    for sp in (_core_cfg().get("index") or {}).get("extra") or []:
        code, name = sp.get("code"), sp.get("name") or sp.get("code")
        row = {"code": f"score:idx_{str(sp.get('ts_code') or code).split('.')[0]}",
               "name": f"指数情绪分·{name}", "source": "score_index.py",
               "rows": 0, "first": None, "last": None, "codes": None, "days": 0,
               "health": "bad", "note": "未生成 — 更新链的「指数情绪评分」步骤生成"}
        out.append(row)
        try:
            base = con.execute("SELECT MAX(date) FROM index_daily WHERE code=?", (code,)).fetchone()[0]
        except sqlite3.Error:
            continue
        if not base:
            row["note"] = "无该指数日线 — 先在数据管理页补全该指数的日线"
            continue
        try:
            rows, first, last = con.execute(
                "SELECT COUNT(score), MIN(date), MAX(date) FROM index_sentiment "
                "WHERE index_code=? AND score IS NOT NULL", (code,)).fetchone()
        except sqlite3.Error:
            continue                                  # 评分表还没生成
        row.update(rows=rows or 0, first=first, last=last, days=rows or 0)
        if not last:
            continue
        bits = []
        try:
            tip = con.execute(
                "SELECT date, note FROM index_sentiment WHERE index_code=? ORDER BY date DESC LIMIT 1",
                (code,)).fetchone()
            # 最后一个交易日之前没出分的日子(首个出分日之后的空洞): 多半是上游数据缺了一段。
            # 最新出分日照常往前走, 不提示的话这种空洞在页面上看不出来
            gaps = con.execute(
                "SELECT COUNT(*) FROM index_sentiment WHERE index_code=? AND score IS NULL AND date<?",
                (code, base)).fetchone()[0]
        except sqlite3.Error:
            tip, gaps = None, 0
        health = "ok"
        if last < base:
            health = "warn"
            bits.append(f"落后该指数行情 {_days_between(base, last)} 天")
        else:
            bits.append("与该指数行情同步")
        if tip and tip[1]:
            bits.append(f"{tip[0]} 未出分({tip[1]})")
        if gaps:
            health = "warn"
            bits.append(f"此前另有 {gaps} 日未出分")
        bits.append(f"评分自 {first}")
        row.update(health=health, note="·".join(bits))
    return out


def _days_between(later: str, earlier: str) -> int:
    """两个 ISO 日期相差的自然日; 解析不了返回 0"""
    try:
        from datetime import date
        return (date(*map(int, later.split("-"))) - date(*map(int, earlier.split("-")))).days
    except (ValueError, TypeError):
        return 0


# ---- D1-1: 数据资产注册表 (代码级清单; 第四阶段运维动态注册时再迁 app.db) ----
# (code, 名称, 表, 日期口径where, 来源, 陈旧阈值天, 基础说明)
_ASSET_DATE_TABLES = [
    # MI-1: 只认主力/深综两个代码 — index_daily 里另有三个指数情绪分用的指数(见下),
    # 不加条件的话"最早"会被深证成指(2004起)拉前、行数混在一起
    ("index", "指数日线(上证+深综)", "index_daily", "code IN ('1.000001','0.399106')",
     "东财/腾讯", 4, "三源回退·上证为评分主力指数"),
    ("index_399001", "指数日线·深证成指", "index_daily", "code='0.399001'",
     "tushare", 4, "指数情绪分的量价输入·2004起"),
    ("index_399006", "指数日线·创业板指", "index_daily", "code='0.399006'",
     "tushare", 4, "指数情绪分的量价输入·2010-06起"),
    ("index_000688", "指数日线·科创50", "index_daily", "code='1.000688'",
     "tushare", 4, "指数情绪分的量价输入·2019-12-31起"),
    # MI-1: 板块级日表 — 指数情绪分的结构分量(沪/深/创业板/科创板的强弱势家数)
    ("board_daily", "板块广度与结构(沪/深/创业板/科创板)", "board_daily", None,
     "个股日线聚合", 4, "强势/弱势=涨跌幅≥±9.8%·资金流2007起"),
    # MI-4: 板块两融余额(创业板 / 科创板)与成分股广度 — 情绪图副图, 不进评分。
    # 每个板块 / 每个指数各一行: 完成度与缺口按各自算, 只缺创业板或只缺科创50 的那些日子体检才看得出
    # (同 MI-1 对三个指数日线的做法)。月度成分股快照 index_weight 不是日频数据, 不在本表: 在补全清单里
    ("board_margin_cyb", "板块两融余额·创业板", "board_margin", "board='CYB'", "tushare", 7,
     "个股两融明细按板块合计·2013-01-31起(首批6只成为标的)·只含两融标的"),
    ("board_margin_kcb", "板块两融余额·科创板", "board_margin", "board='KCB'", "tushare", 7,
     "个股两融明细按板块合计·2019-07-22起(开板首日25只)·只含两融标的"),
    ("index_breadth_399001", "成分股广度·深证成指", "index_breadth", "code='0.399001'", "个股日线聚合", 4,
     "月度成分股·上涨占比/站上20日线占比·等权·2010-01起"),
    ("index_breadth_399006", "成分股广度·创业板指", "index_breadth", "code='0.399006'", "个股日线聚合", 4,
     "月度成分股·上涨占比/站上20日线占比·等权·2010-06起"),
    ("index_breadth_000688", "成分股广度·科创50", "index_breadth", "code='1.000688'", "个股日线聚合", 4,
     "月度成分股·上涨占比/站上20日线占比·等权·2020-07起"),
    ("pool", "涨停复盘池(同花顺口径)", "mood_raw", "zt_count IS NOT NULL", "同花顺", 4,
     "源历史约一年滚动·2012-2019为估算回补"),
    ("breadth", "当日涨跌家数", "mood_raw", "up_count IS NOT NULL", "乐咕(可选)", 4,
     "仅最新一天可得, 不参与评分历史分量"),
    ("sector_daily", "板块日线", "sector_daily", None, "东财push2his", 4,
     "涨跌家数采集日起积累"),
    ("sector_pool", "板块涨停聚合(THS行业)", "sector_pool_stat", None, "同花顺", 4,
     "tushare行业聚合·2020起(东财池每日增量补充)"),
    ("sector_fflow", "板块资金流", "sector_fundflow", None, "东财fflow", 7,
     "约最近120日滚动"),
    ("margin", "融资融券(tushare)", "margin_daily", None, "tushare", 7, ""),
    # D1-10 S1: SW底座表(D1-6起新增, 此前未注册导致无完成度)
    ("sw_daily", "SW行业指数日线(官方)", "sw_daily", None, "tushare", 7,
     "官方源2026-10恢复(10-19~10-26曾停更); 温度主力已用SW等权自算(sw_sic)"),
    ("sw_sic", "SW等权自算指数", "sw_index_comp", None, "本系统聚合", 4,
     "温度量价输入(成分等权累乘)"),
    ("sw_breadth", "SW涨跌家数", "sw_breadth", None, "成分聚合", 4, ""),
    ("sw_pool", "SW涨停结构", "sw_pool", None, "估算+官方", 4,
     "2005-2019估算/2020+官方覆盖"),
    ("sw_fflow", "SW主力资金流", "sw_fflow", None, "成分聚合", 4, "moneyflow 2007起"),
    # D1-14 H1: 指数估值(50/300/500/1000/上证/创业板/科创50/深证成指, 2014-06起)
    ("index_val", "指数估值PE/PB", "index_val_daily", None, "tushare", 7,
     "7宽基+深证成指·中证全指不在源清单"),
    # D1-14 H3: 宽基ETF(国家队口径8只, 2005-02起)
    ("etf", "宽基ETF成交", "etf_daily", None, "tushare", 7,
     "国家队8只·50/三只300/500/1000/科创50/创业板; 另存深成指ETF(指数情绪副图用)"),
    # C1+: ETF份额(净流入底座) — 日期列trade_date且YMD格式(第8元覆盖默认date列)
    ("etf_flow", "宽基ETF份额·净流入", "etf_share", None, "tushare", 7,
     "fund_share 国家队8只+深成指ETF·净流入=份额差×收盘价(2006起逐步上市)", "trade_date"),
    # D1-15 I1: 全A/宽基估值(daily_basic自算整体法, 2010起)
    ("mkt_val", "全A/宽基估值PE/PB", "mkt_val_daily", None, "tushare计算", 7,
     "全A整体法+四宽基成分加权·与官方互校"),
]
# D1-10 S1: raw_daily.db 跨库表(ATTACH只读挂载后并入datasets); 日期列=trade_date
RAW_TABLES = [
    ("raw_daily", "个股日线(全A)", "daily", None, "tushare", 4, "评分/聚合底座"),
    ("raw_mf", "个股资金流", "moneyflow", None, "tushare", 4, "SW资金流底座"),
]
RAW_DATE_COL = "trade_date"
BASELINE = "2013-01-01"     # D1-10 S2: 完成度基准线(用户确认的规则边界)
_HEALTH_RANK = {"ok": 0, "warn": 1, "bad": 2}


def _trading_days_since(days: int) -> list:
    """近N个自然日内的交易日(ISO升序) — U1缺口扫描基线(calendar回退index_daily)"""
    from datetime import date, timedelta
    con = _conn()
    if con is None:
        return []
    try:
        lo = (date.today() - timedelta(days=days)).strftime("%Y%m%d")
        hi = date.today().strftime("%Y%m%d")
        rows = con.execute(
            "SELECT cal_date FROM calendar WHERE is_open=1 AND cal_date>=? AND cal_date<=?",
            (lo, hi)).fetchall()
        out = [_norm_date(r[0]) for r in rows]
        if out:
            return sorted(out)
        # 回退: 主力指数日期
        lo_iso = _norm_date(lo)
        primary = _core_cfg()["index"]["primary"]
        return [r[0] for r in con.execute(
            "SELECT DISTINCT date FROM index_daily WHERE code=? AND date>=? ORDER BY date",
            (primary, lo_iso))]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _today() -> str:
    """本地今日 ISO(独立函数便于测试注入)"""
    from datetime import date
    return date.today().isoformat()


# D1-19 P1 / D1-24c: 源端发布滞后配置(单位=交易日lag, 从窗口末端数)。
# 体检分类与修复跳过共用; 新数据集源滞后只改这里。
# 实测: margin D日数据 D+2 早间链才可得(仅豁免末端lag, 更早仍算真缺)。
# D1-33: etf_flow/sector_pool 同属末端滞后 — 此前按真缺口处理:
# 体检常年红标, 修复链跑完仍剩缺口并误诊"定向回补零写入—疑源端接口变化"
# (11-24 00:43 定时修复日志实测)。
#   etf_flow: fund_share 份额 D+1 才发布(实测 D+1 00:42 仍未出数)
#   sector_pool: tushare 涨停名单盘后晚间才发布, 16:35 定时链恒查空,
#                由次日的更新链回看补上(见 fetch_tushare_mood_today)
#   board_margin(MI-4): 与 margin 同源同节奏 — D 日数据次日才发布
_SOURCE_LAG = {"margin": 1, "etf_flow": 1, "sector_pool": 1, "board_margin_cyb": 1, "board_margin_kcb": 1}
# D1-24b/c: 资产code→定向补全数据集(镜像data.html BF_ROWS的asset映射;
# 24e已立项: SCAN_DS应迁移服务端单点维护, 此为过渡)
_REPAIR_DS = {"sw_breadth": "sw_breadth", "sw_pool": "sw_pool",
              "sw_fflow": "sw_fflow", "sw_daily": "sw_daily",
              "pool": "zt_ts", "sector_pool": "zt_ts",
              "breadth": "breadth", "sector_daily": "dc_daily",
              "sector_fflow": "dc_fflow", "index_val": "index_val",
              "margin": "margin_hist", "etf": "etf_daily",
              "etf_flow": "etf_flow",
              "mkt_val": "mkt_val", "calendar": "calendar",
              # MI-1: 情绪图多指数的底座(三个指数日线共用一个补全数据集)
              "index_399001": "index_extra", "index_399006": "index_extra",
              "index_000688": "index_extra", "board_daily": "board_daily",
              # MI-4: 板块两融余额、成分股广度(后者由本地的成分股快照 + 个股日线重算, 不调接口);
              # 各板块 / 各指数一行资产, 映射到同一个补全数据集
              "board_margin_cyb": "board_margin", "board_margin_kcb": "board_margin",
              "index_breadth_399001": "index_breadth", "index_breadth_399006": "index_breadth",
              "index_breadth_000688": "index_breadth",
              # 宏观策略页的宏观序列(macro.db): 数据管理页那一行的资产 → 全量重拉的数据集。
              # 它不在 _ASSET_DATE_TABLES 里(不走交易日历), 所以缺口体检不会报它, 这条映射只供补全行取数
              "macro": "macro_hist"}
# 注: raw_daily/raw_mf 无定向补全通道(纯链路内自愈), 不入本表 —
# 否则修复诊断会误报"回补零写入"
# 兼容别名(D1-19期名称)
_DELAY_LAG = _SOURCE_LAG


def scan_gaps(window_days: int = 7) -> dict:
    """D1-10 U1: 近窗口交易日 vs 各资产表覆盖 → {code: {name, missing: [...]}}

    D1-11h: 覆盖口径含最低行数 — sector_daily 一天行数不足(半截覆盖,
    如2026-10-19 仅47/523板块)同样判为缺口, 体检可报、修复链可修。
    D1-19 P1: 缺失三级分类 — missing=真缺口(语义收窄, 修复只针对它),
    pending=当日未出数(今晚更新自愈), delay=源端延迟白名单末端日。
    """
    base = _trading_days_since(window_days)
    if not base:
        return {"window_days": window_days, "trading_days": 0, "assets": []}
    today = _today()
    pos = {d: i for i, d in enumerate(base)}
    con = _conn()
    assets = []
    try:
        raw_path = CORE / "data" / "raw_daily.db"
        if raw_path.exists():
            try:
                con.execute(f"ATTACH DATABASE 'file:{raw_path.as_posix()}?mode=ro' AS rawdb")
            except sqlite3.Error:
                pass
        for spec in _ASSET_DATE_TABLES + RAW_TABLES:
            code, name, table, where, _src, _st, _note = spec[:7]
            if table in _SCAN_SKIP:
                continue
            is_raw = spec in RAW_TABLES
            qtable = f"rawdb.{table}" if is_raw else table
            # C1+: 第8元可覆盖日期列(etf_share=trade_date); raw库默认trade_date
            dcol = spec[7] if len(spec) > 7 else (
                RAW_DATE_COL if is_raw else "date")
            try:
                cond = f" WHERE {where}" if where else ""
                have = _covered_dates(con, qtable, dcol, cond, table)
                have = {_norm_date(x) for x in have}   # YMD表归一(ISO原样)
                missing = [d for d in base if d not in have]
            except sqlite3.Error:
                continue                    # 表未建(全新环境)
            # D1-19 P1: 三级分类(真缺口/当日未出数/源端延迟)
            lag_ok = _DELAY_LAG.get(code, 0)
            real, pend, dly = [], [], []
            for d in missing:
                if d >= today:
                    pend.append(d)
                elif lag_ok and len(base) - 1 - pos[d] <= lag_ok:
                    dly.append(d)
                else:
                    real.append(d)
            assets.append({"code": code, "name": name,
                           "db": "raw_daily.db" if is_raw else "sentiment.db",
                           "missing": real, "pending": pend, "delay": dly,
                           "has_path": code in _REPAIR_DS})
        return {"window_days": window_days, "trading_days": len(base),
                "latest": base[-1], "assets": assets}
    finally:
        try:
            con.execute("DETACH DATABASE rawdb")
        except sqlite3.Error:
            pass
        con.close()


def _norm_date(s) -> str:
    """calendar.cal_date(YYYYMMDD) → YYYY-MM-DD; None/ISO原样"""
    if not s:
        return s
    s = str(s)
    if len(s) == 8 and "-" not in s:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


# D1-11h: 半截覆盖判定(尺度无关) — 行数低于 max(近10健康日水位×25%, 全期峰值×10%)
# 的日期视为未覆盖。起因: 2026-10-19/20 更新链未跑成, sector_daily 仅47/523板块有行,
# 日期存在但内容残缺, 原DISTINCT-date口径的体检/完成度均无法发现。
# D1-19 P2: etf_daily 改走 _covered_dates_etf 逐日分母(成员逐步上市型,
# 固定水位阈值会产生永续假缺口), 不再在本表注册。
_MIN_ROW_RATIO = {"sector_daily": (0.25, 0.10),
                  "index_val_daily": (0.6, 0.3)}   # D1-14: 7指数/日, <5行=半截
# D1-11h: 体检排除集 — D1-21: sw_daily 官方源已恢复(2026-10-27起有数据),
# 退出豁免回归正常体检/修复(10-19~10-26停更段按需行内补全)。
_SCAN_SKIP = set()


def _covered_dates(con, qtable, dcol, cond, table) -> set:
    """表的已覆盖日期集; 配置了行数比的表按'健康日水位'过滤(半截=未覆盖)

    D1-19 P2: etf_daily 为"成员逐步上市"型 — 固定阈值(≈60%×8只)把
    2013-2018 尚未全部上市的半截日永久判缺(45个假缺口, 补全写0行死循环);
    改为按"该日已上市只数"计分母(每只ETF以其库内首日为上市日)。"""
    if table == "etf_daily":
        return _covered_dates_etf(con, qtable, dcol, cond)
    rule = _MIN_ROW_RATIO.get(table)
    if not rule:
        return {r[0] for r in con.execute(f"SELECT DISTINCT {dcol} FROM {qtable}{cond}")}
    stats = con.execute(
        f"SELECT {dcol}, COUNT(*) FROM {qtable}{cond} GROUP BY {dcol}").fetchall()
    if not stats:
        return set()
    counts = sorted((c for _, c in stats), reverse=True)
    healthy = counts[min(10, len(counts)) - 1]      # 近期健康水位(第10大日行数)
    floor = max(healthy * rule[0], counts[0] * rule[1])
    return {d for d, c in stats if c >= floor}


def _covered_dates_etf(con, qtable, dcol, cond) -> set:
    """D1-19 P2: ETF 逐日分母 = 截至该日的运行最大日行数(成员逐步上市的
    水位锚)。阈值 = ceil(60%·分母) 且 ≥1 — 8只全上市时与旧口径一致(≥5行),
    早期1~4只时代按当时规模判; 后续真半截日(如8只时代仅4只有行)仍被抓。
    不用"各code库内首日"做上市锚: 当日缺行的code若全表无行, 分母会随
    损坏同步缩水(循环依赖), 运行最大值无此问题。
    已知局限: 若未来某ETF真退市(成员永久减少), 水位不回落会持续判瘦 —
    国家队8只口径不适用, 出现时再议(可改分段水位)。"""
    import math
    stats = con.execute(
        f"SELECT {dcol}, COUNT(*) FROM {qtable}{cond} GROUP BY {dcol}").fetchall()
    out = set()
    run_max = 0
    for d, n in sorted(stats):
        run_max = max(run_max, n)
        if n >= max(1, math.ceil(run_max * 0.6)):
            out.add(d)
    return out


def _expected_days(con, first, last, primary) -> list:
    """区间内交易日(完成度基准)。

    日历**完整覆盖**区间时用日历; 否则(部分覆盖/表缺失/旧行少)回退主力指数日期
    量全区间——避免静默只量日历覆盖的那一小段。回退时指数自身恒为100%(自为基准,
    其缺口会体现在其他数据集的完成度上)。
    """
    if not first or not last:
        return []
    lo, hi = first.replace("-", ""), last.replace("-", "")
    try:
        cov = con.execute(
            "SELECT MIN(cal_date), MAX(cal_date) FROM calendar WHERE is_open=1").fetchone()
        if cov and cov[0] and cov[0] <= lo and cov[1] >= hi:
            rows = con.execute(
                "SELECT cal_date FROM calendar WHERE is_open=1 AND cal_date>=? AND cal_date<=?",
                (lo, hi)).fetchall()
            if rows:
                return [_norm_date(r[0]) for r in rows]
    except sqlite3.Error:
        pass                        # 日历表缺失(旧库) → 回退指数基准
    return [r[0] for r in con.execute(
        "SELECT DISTINCT date FROM index_daily WHERE code=? AND date>=? AND date<=? ORDER BY date",
        (primary, first, last))]


def datasets() -> list:
    """数据集状态列表(数据管理页) — D1-1 注册表驱动: 区间/行数/完成度%/缺口明细"""
    cfg = _core_cfg()
    con = _conn()
    if con is None:
        return [{"code": "db", "name": "行情库", "source": "--", "rows": 0,
                 "first": None, "last": None, "health": "bad",
                 "note": "core/data/sentiment.db 不存在, 请先执行数据更新"}]
    out = []
    try:
        raw_path = CORE / "data" / "raw_daily.db"
        if raw_path.exists():
            try:
                con.execute(f"ATTACH DATABASE 'file:{raw_path.as_posix()}?mode=ro' AS rawdb")
            except sqlite3.Error:
                pass
        primary = cfg["index"]["primary"]
        for spec in _ASSET_DATE_TABLES + RAW_TABLES:
            code, name, table, where, source, stale_max, base_note = spec[:7]
            is_raw = spec in RAW_TABLES
            qtable = f"rawdb.{table}" if is_raw else table
            # C1+: 第8元可覆盖日期列(etf_share=trade_date); raw库默认trade_date
            dcol = spec[7] if len(spec) > 7 else (
                RAW_DATE_COL if is_raw else "date")
            try:
                cond = f" WHERE {where}" if where else ""
                rows, first, last = con.execute(
                    f"SELECT COUNT(*), MIN({dcol}), MAX({dcol}) FROM {qtable}{cond}").fetchone()
                have = _covered_dates(con, qtable, dcol, cond, table)   # D1-11h: 半截覆盖=未覆盖
                first, last = _norm_date(first), _norm_date(last)   # YMD表归一(ISO原样)
                have = {_norm_date(x) for x in have}
                expected = _expected_days(con, first, last, primary)
                missing = [d for d in expected if d not in have]
                completeness = (round((len(expected) - len(missing)) / len(expected) * 100)
                                if expected else None)
                # D1-10 S2: 2013基准线 — 分母只计 max(起点, 基准)起的交易日
                if completeness is not None and first and first < BASELINE:
                    exp_bl = [d for d in expected if d >= BASELINE]
                    miss_bl = [d for d in missing if d >= BASELINE]
                    if exp_bl:
                        completeness = round((len(exp_bl) - len(miss_bl))
                                             / len(exp_bl) * 100)
                        missing = miss_bl
                codes = None
                if table in ("sector_daily", "sector_pool_stat", "sector_fundflow"):
                    codes = con.execute(
                        f"SELECT COUNT(DISTINCT code) FROM {qtable}{cond}").fetchone()[0]
                # 健康 = 陈旧度 与 完成度 取差者; 有缺失交易日(<100)即warn, <80 bad
                h = "ok" if _stale_days(last) <= stale_max else "warn"
                if completeness is not None:
                    if completeness < 80:
                        h = "bad"
                    elif missing:
                        h = "warn"
                note = base_note
                if missing:
                    note = (f"缺 {len(missing)} 天(近期: {','.join(missing[-3:])})"
                            + (f"·{base_note}" if base_note else ""))
                elif last:                     # D1-24d: 自区间完整但落后日历
                    try:
                        latest_cal = con.execute(
                            "SELECT MAX(cal_date) FROM calendar WHERE is_open=1 "
                            "AND cal_date<=?", (time.strftime("%Y%m%d"),)).fetchone()[0]
                        behind = con.execute(
                            "SELECT COUNT(*) FROM calendar WHERE is_open=1 "
                            "AND cal_date>? AND cal_date<=?",
                            (last.replace("-", ""), latest_cal)).fetchone()[0] if latest_cal else 0
                        lag_ok = _SOURCE_LAG.get(code, 0)
                        if behind > lag_ok:
                            note = (f"落后{behind}个交易日" + (f"·{base_note}" if base_note else ""))
                    except sqlite3.Error:
                        pass
                extra = ""
                if table == "margin_daily":
                    rzrq = con.execute(
                        "SELECT rzrqye FROM margin_daily ORDER BY date DESC LIMIT 1").fetchone()
                    extra = f"·最新两融余额 {(rzrq[0] or 0) / 1e12:.2f}万亿" if rzrq and rzrq[0] else ""
                out.append({"code": code, "name": name, "source": source,
                            "db": "raw_daily.db" if is_raw else "sentiment.db",
                            "rows": rows or 0, "codes": codes,
                            "first": first, "last": last,
                            "completeness": completeness,
                            "missing_n": len(missing), "missing_recent": missing[-10:],
                            "health": h, "note": (note + extra) or "--"})
            except sqlite3.Error:
                continue                    # 该表未建(旧库)时跳过

        # ---- 非日期型资产 ----
        try:
            n_ind, n_con = con.execute(
                "SELECT SUM(kind='industry'), SUM(kind='concept') FROM sectors").fetchone()
            out.append({"code": "sectors", "name": "板块清单(东财BK)", "source": "东财clist",
                        "rows": (n_ind or 0) + (n_con or 0), "codes": None,
                        "first": None, "last": con.execute(
                            "SELECT MAX(updated_at) FROM sectors").fetchone()[0],
                        "completeness": None, "missing_n": 0, "missing_recent": [],
                        "health": "ok" if (n_ind or 0) >= 100 else "warn",
                        "note": f"行业{n_ind or 0}(启用) + 概念{n_con or 0}(停用)"})
        except sqlite3.Error:
            pass
        try:
            ts_token = CORE / "data" / "tushare_token.txt"
            has_token = ts_token.exists() and ts_token.read_text(encoding="utf-8").strip()
            rows, first, last = con.execute(
                "SELECT COUNT(*), MIN(cal_date), MAX(cal_date) FROM calendar").fetchone()
            out.append({"code": "calendar", "name": "交易日历(tushare)", "source": "tushare",
                        "rows": rows or 0, "codes": None,
                        "first": _norm_date(first) if first else None,
                        "last": _norm_date(last) if last else None,
                        "completeness": None, "missing_n": 0, "missing_recent": [],
                        "health": "ok" if rows else "warn",
                        # D1-19 P3: 覆盖终点入说明(「最新更新」列原显示日历终点, 语义错位)
                        "note": f"完成度基准·覆盖至{_norm_date(last) if last else '--'}"
                                f"·token{'已配置' if has_token else '未配置'}"})
        except sqlite3.Error:
            pass
        # 申万映射 L1/L2(表存在才显示); L3 无map表(P5起SW3温度直接用sw_components+sw_daily)
        _lvl_cn = {"sw1": "一级", "sw2": "二级"}
        for lvl, label in (("sw1", "申万一级映射"), ("sw2", "申万二级映射")):
            t = f"{lvl}_map"
            exists = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
            if not exists:
                out.append({"code": lvl, "name": label, "source": "tushare投票",
                            "rows": 0, "codes": None, "first": None, "last": None,
                            "completeness": None, "missing_n": 0, "missing_recent": [],
                            "health": "warn", "note": "未构建"})
                continue
            try:
                rows = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                sws = con.execute(f"SELECT COUNT(DISTINCT {lvl}_name) FROM {t}").fetchone()[0]
                bks = con.execute(f"SELECT COUNT(DISTINCT bk_code) FROM {t}").fetchone()[0]
                # D1-19 P3: 未映射BK计数(有未映射才提示, 全命中不添噪)
                unmapped = con.execute(
                    f"SELECT COUNT(*) FROM {t} WHERE {lvl}_name IS NULL "
                    f"OR {lvl}_name=''").fetchone()[0]
                out.append({"code": lvl, "name": label, "source": "tushare投票",
                            "rows": rows, "codes": bks, "first": None, "last": None,
                            "completeness": None, "missing_n": 0, "missing_recent": [],
                            "health": "ok" if rows else "warn",
                            "note": f"{sws} 个{_lvl_cn[lvl]} · 覆盖 {bks} 个东财BK"
                                    + (f" · 未映射{unmapped}" if unmapped else "")})
            except sqlite3.Error:
                pass
        # P5: SW3 实况(指数日线 L3 层)
        try:
            r = con.execute(
                "SELECT COUNT(*), COUNT(DISTINCT sd.index_code), MIN(sd.date), MAX(sd.date) "
                "FROM sw_daily sd JOIN (SELECT DISTINCT index_code FROM sw_components "
                "WHERE level='L3') c ON sd.index_code=c.index_code").fetchone()
            if r[0]:
                out.append({"code": "sw3", "name": "申万三级·指数日线", "source": "tushare sw_daily",
                            "rows": r[0], "codes": r[1], "first": r[2], "last": r[3],
                            "completeness": None, "missing_n": 0, "missing_recent": [],
                            "health": "ok",
                            "note": f"{r[1]} 个三级指数 · 数据至{r[3]}"})
        except sqlite3.Error:
            pass
        # 宏观策略页的宏观序列(macro.db): 不走交易日历、不算完成度, 单独一行
        out.append(_macro_dataset())
        return out
    except sqlite3.Error as e:
        return [{"code": "db", "name": "行情库", "source": "--", "rows": 0,
                 "first": None, "last": None, "health": "bad", "note": f"读取失败: {e}"}]
    finally:
        try:
            con.execute("DETACH DATABASE rawdb")
        except sqlite3.Error:
            pass
        con.close()


def _macro_defs():
    """序列登记表 core/macro_defs.py(纯常量与纯函数, 不拉起 pandas)。

    按文件路径加载, 这个模块自己不把 core/ 加进 sys.path(core/ 下有 db.py、backup.py 这类与别处同名的模块)。
    已经加载过就用那一份, 不重复执行文件。加载失败(文件损坏、正被改写)时不留半成品在 sys.modules 里:
    下一次调用重新加载。(server/macro.py 为了 import fetch_float, 早就在模块顶层把 core/ 插进了 sys.path —
    那是改版前就有的写法; 先开数据管理页、后开宏观页时, 第一次加载登记表的是这里。)"""
    import importlib.util
    MD = sys.modules.get("macro_defs")
    if MD is None:
        path = CORE / "macro_defs.py"
        spec = importlib.util.spec_from_file_location("macro_defs", path)
        if spec is None or not path.exists():
            raise FileNotFoundError(f"序列登记表不在: {path}")
        MD = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(MD)
        sys.modules["macro_defs"] = MD           # 执行成功才登记
    return MD


def _macro_dataset(today: str | None = None) -> dict:
    """宏观策略页的宏观序列(macro.db 的 macro_data: 一个序列一行一个观测值)在数据管理页里的那一行。

    这些序列不走 A 股交易日历(美债按美国工作日、离岸人民币 24 小时交易、月频季频按发布节奏), 所以不进缺口体检、
    也不算完成度。健康度逐个序列按「距所属期期末的天数」判(规则在 core/macro_defs.py), 取最差的那个,
    落后的序列在说明里点名; 一个观测值都没有的序列单独列出(多半是 token 没有那个接口的权限)。
    登记表(有哪些序列、各自的频率)从 core/macro_defs.py 读(_macro_defs)。"""
    row = {"code": "macro", "name": "宏观数据·利率/汇率/货币/物价/景气/GDP/海外",
           "source": "tushare+东财数据中心", "db": "macro.db", "rows": 0, "codes": 0,
           "first": None, "last": None, "completeness": None, "missing_n": 0, "missing_recent": [],
           "health": "bad",
           "note": "未采集 — 更新链的「抓取」步骤每天增量, 或在这里点[补全]做一次全量"}
    con = _macro_conn()
    if con is None:
        return row
    try:
        stats = con.execute("SELECT code, COUNT(*), MIN(date), MAX(date) FROM macro_data "
                            "GROUP BY code").fetchall()
    except sqlite3.Error:
        return row                                     # 库在、表还没建: 同「未采集」
    finally:
        con.close()
    if not stats:
        return row
    MD = _macro_defs()
    today = today or _today()
    last_of = {r[0]: r[3] for r in stats}
    worst, behind, empty = "ok", [], []
    for spec in MD.SERIES.values():
        health = MD.staleness(spec, last_of.get(spec.code), today)
        if health == "none":
            empty.append(spec.short)
            continue
        if health != "ok":
            behind.append(f"{spec.short}至{last_of[spec.code]}({'落后' if health == 'warn' else '停更'})")
        worst = max(worst, health, key=_HEALTH_RANK.__getitem__)
    by_freq = {f: [d for c, n, _a, d in stats if c in MD.SERIES and MD.SERIES[c].freq == f] for f in (MD.D, MD.M, MD.Q)}
    daily = max(by_freq[MD.D]) if by_freq[MD.D] else None
    monthly = max(by_freq[MD.M]) if by_freq[MD.M] else None
    quarter = max(by_freq[MD.Q]) if by_freq[MD.Q] else None
    note = f"{len(stats)} 个序列 / 共 {len(MD.SERIES)} 个"
    if daily:
        note += f" · 日频至 {daily}"
    if monthly:
        note += f" · 月频至 {monthly[:7]}"
    if quarter:
        note += f" · 季频至 {int(quarter[:4])}Q{(int(quarter[5:7]) - 1) // 3 + 1}"
    if empty:
        note += f" · 未取到: {'、'.join(empty)}"
    if behind:
        note += f" · {'、'.join(behind)}"
    return {"code": "macro", "name": row["name"], "source": row["source"], "db": "macro.db",
            "rows": sum(r[1] for r in stats), "codes": len(stats),
            "first": min(r[2] for r in stats), "last": daily or max(r[3] for r in stats),
            "completeness": None, "missing_n": 0, "missing_recent": [],
            "health": worst if worst != "ok" else ("warn" if empty else "ok"), "note": note}
