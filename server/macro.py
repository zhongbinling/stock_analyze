# -*- coding: utf-8 -*-
"""D1-18 M1/M2: 宏观舆情事件库 — 独立库 macro.db(与核心行情库解耦)

表 macro_events: id自增/title/level(1-5)/content/source/date/type/时间戳。
批量导入通道(外部工具/第三方数据)按 (title,date) 去重, 逐条校验。
等级口径: L5股灾级 L4重大级 L3重要级 L2关注级 L1普通级。
"""
import re
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
import sys as _sys                                    # noqa: E402
if str(CORE) not in _sys.path:
    _sys.path.insert(0, str(CORE))
import macro_defs as MD                              # noqa: E402  宏观序列的登记表(纯常量, 不拉起 pandas)
MACRO_DB = CORE / "data" / "macro.db"

LEVELS = {
    5: ("L5·股灾级", "流动性危机/千股跌停/系统性风险"),
    4: ("L4·重大级", "政策组合拳(9·24类)/超预期重磅"),
    3: ("L3·重要级", "加息降息/重要经济数据/重大监管"),
    2: ("L2·关注级", "部委喊话/行业新闻/边际变化"),
    1: ("L1·普通级", "一般性事件/常规数据发布"),
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_lock = threading.Lock()

_SEED = [
    {"date": "2024-02-05", "title": "微盘股流动性危机·中证2000单日重挫(模拟样例)",
     "level": 5, "type": "市场", "source": "模拟样例",
     "content": "微盘股连续踩踏引发流动性危机, 千股跌停, 中证2000单日跌逾6%, 监管随后出手维稳。"},
    {"date": "2024-09-24", "title": "9·24政策组合拳: 降准降息+互换便利(模拟样例)",
     "level": 4, "type": "政策", "source": "模拟样例",
     "content": "一行一局一会联合发布重磅组合政策, 市场风险偏好急速扭转, 上证单日涨超4%。"},
    {"date": "2024-09-19", "title": "美联储降息50bp开启宽松周期(模拟样例)",
     "level": 3, "type": "货币", "source": "模拟样例",
     "content": "美联储超预期降息50个基点, 全球流动性宽松预期升温, 人民币资产吸引力提升。"},
    {"date": "2025-03-12", "title": "部委喊话支持低空经济产业(模拟样例)",
     "level": 2, "type": "产业", "source": "模拟样例",
     "content": "主管部门表态加快低空经济标准体系建设, 相关板块短线活跃。"},
    {"date": "2026-10-27", "title": "某行业季度运行数据发布(模拟样例)",
     "level": 1, "type": "产业", "source": "模拟样例",
     "content": "行业协会发布三季度运行数据, 同比小幅增长, 市场反应平淡。"},
]


def ensure_db(path=None) -> None:
    path = path or MACRO_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS macro_events(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      title TEXT NOT NULL, level INTEGER NOT NULL,
      content TEXT, source TEXT, date TEXT NOT NULL, type TEXT,
      created_at TEXT, updated_at TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_macro_date ON macro_events(date)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_macro_level ON macro_events(level)")
    if con.execute("SELECT COUNT(*) FROM macro_events").fetchone()[0] == 0:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        con.executemany(
            "INSERT INTO macro_events(title,level,content,source,date,type,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            [(e["title"], e["level"], e["content"], e["source"], e["date"],
              e["type"], now, now) for e in _SEED])
    con.commit()
    con.close()


def _conn(path=None):
    ensure_db(path)
    return sqlite3.connect(str(path or MACRO_DB), timeout=30)   # 并发写让锁


def _row(r):
    return {"id": r[0], "title": r[1], "level": r[2], "content": r[3],
            "source": r[4], "date": r[5], "type": r[6],
            "updated_at": r[8]}


def list_events(level=None, d_from=None, d_to=None, type_=None, q=None,
                limit=500, path=None, level_min=None, page=1) -> dict:
    """M2+D1-30a: 检索(≥N等级/分页/L2+含AI分析); 返回{events,total,page,pages}"""
    sql, args = "SELECT * FROM macro_events WHERE 1=1", []
    if level:
        sql += " AND level=?"
        args.append(int(level))
    if level_min:
        sql += " AND level>=?"
        args.append(int(level_min))
    if d_from:
        sql += " AND date>=?"
        args.append(d_from)
    if d_to:
        sql += " AND date<=?"
        args.append(d_to)
    if type_:
        sql += " AND type=?"
        args.append(type_)
    if q:
        sql += " AND (title LIKE ? OR content LIKE ?)"
        args += [f"%{q}%", f"%{q}%"]
    # 先算总数(分页)
    count_sql = sql.replace("SELECT *", "SELECT COUNT(*)", 1)
    con = _conn(path)
    total = con.execute(count_sql, args).fetchone()[0]
    pages = max(1, (total + int(limit) - 1) // int(limit))
    page = max(1, min(int(page), pages))
    sql += " ORDER BY date DESC, id DESC LIMIT ? OFFSET ?"
    args += [int(limit), (page - 1) * int(limit)]
    rows = [_row(r) for r in con.execute(sql, args).fetchall()]
    # D1-30a: L2+附加AI分析(需在con.close()前执行)
    if rows:
        _attach_ai_analysis(con, rows, path)
    con.close()
    return {"events": rows, "total": total, "page": page, "pages": pages}


def _attach_ai_analysis(con, events, path=None):
    """D1-30a: 按标题匹配附加AI分析(本地impact/云端reasoning);
    IN列表按500分块 — 大批量(导出/回补后)会撞SQLite变量上限(999~32766),
    且被下方except吞掉 → AI列静默消失"""
    try:
        titles = [e["title"] for e in events if e["level"] >= 2]
        if not titles:
            return
        ai = {}
        for i in range(0, len(titles), 500):
            chunk = titles[i:i + 500]
            ph = ",".join("?" * len(chunk))
            for r in con.execute(f"""
                SELECT n.title, l.level, l.type, l.impact, l.direction,
                       COALESCE(c.analysis_json, l.analysis_json) as best_json
                FROM news_raw n
                JOIN news_local l ON l.news_id = n.id
                LEFT JOIN news_cloud c ON c.news_id = n.id
                WHERE n.title IN ({ph})""", chunk):
                ej = {}
                try:
                    ej = json.loads(r[5]) if r[5] else {}
                except (ValueError, TypeError):
                    pass
                ai[r[0]] = {"ai_level": r[1], "ai_type": r[2], "ai_impact": r[3],
                            "ai_direction": r[4], "ai_reasoning": ej.get("reasoning", "")}
        for e in events:
            if e["title"] in ai:
                e.update(ai[e["title"]])
    except sqlite3.Error:
        pass


def stats(path=None) -> dict:
    con = _conn(path)
    by = {str(l): n for l, n in con.execute(
        "SELECT level, COUNT(*) FROM macro_events GROUP BY level").fetchall()}
    total = con.execute("SELECT COUNT(*) FROM macro_events").fetchone()[0]
    con.close()
    return {"total": total, "by_level": by}


def _validate(e: dict, i: int) -> tuple | None:
    """单条校验: 返回 (错误信息) 或 None"""
    title = str(e.get("title") or "").strip()
    if not title or len(title) > 200:
        return f"[{i}] title 必填且≤200字"
    try:
        level = int(e.get("level"))
        if not 1 <= level <= 5:
            raise ValueError
    except (TypeError, ValueError):
        return f"[{i}] level 应为1-5"
    d = str(e.get("date") or "").strip()
    if not _DATE_RE.match(d):
        return f"[{i}] date 应为 YYYY-MM-DD"
    return None


def add_event(e: dict, path=None) -> int:
    """单条新增(校验失败抛 ValueError)"""
    err = _validate(e, 0)
    if err:
        raise ValueError(err)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    con = _conn(path)
    cur = con.execute(
        "INSERT INTO macro_events(title,level,content,source,date,type,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (str(e["title"]).strip(), int(e["level"]),
         str(e.get("content") or "")[:5000], str(e.get("source") or "")[:100],
         e["date"].strip(), str(e.get("type") or "")[:32], now, now))
    con.commit()
    eid = cur.lastrowid
    con.close()
    return eid


def delete_event(eid: int, path=None) -> bool:
    con = _conn(path)
    n = con.execute("DELETE FROM macro_events WHERE id=?", (int(eid),)).rowcount
    con.commit()
    con.close()
    return n > 0


EDITABLE = ("level", "type", "date", "content", "source")


def _has_table(con, name) -> bool:
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone())


def update_event(eid: int, fields: dict, path=None) -> bool:
    """宏观打磨: 事件编辑 — 可改level/type/date/content/source;
    title保持只读(_attach_ai_analysis按title关联news_raw, 改名会断AI概要)。
    若有对应news_local记录(按title匹配), 同步level/type保持列表AI等级一致。
    校验失败抛ValueError; id不存在返回False"""
    fields = {k: v for k, v in (fields or {}).items() if k in EDITABLE}
    if not fields:
        raise ValueError(f"无可编辑字段(允许: {','.join(EDITABLE)}; title只读保AI关联)")
    con = _conn(path)
    row = con.execute("SELECT title, level, date FROM macro_events WHERE id=?",
                      (int(eid),)).fetchone()
    if not row:
        con.close()
        return False
    err = _validate({"title": row[0],          # 未传字段用旧值补齐参与校验
                     "level": fields.get("level", row[1]),
                     "date": fields.get("date", row[2])}, 0)
    if err:
        con.close()
        raise ValueError(err.split("] ", 1)[-1])
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    sets, args = [], []
    for k in fields:
        v = fields[k]
        if k == "level":
            v = int(v)
        elif k == "date":
            v = str(v).strip()
        elif k == "type":
            v = str(v or "")[:32]
        elif k == "source":
            v = str(v or "")[:100]
        else:                                  # content
            v = str(v or "")[:5000]
        sets.append(f"{k}=?")
        args.append(v)
    sets.append("updated_at=?")
    args.append(now)
    args.append(int(eid))
    with _lock:
        con.execute(f"UPDATE macro_events SET {', '.join(sets)} WHERE id=?", args)
        # AI等级/类型修正 → 同步news_local(列表AI概要列与等级口径一致)
        sync_sets, sync_args = [], []
        if "level" in fields:
            sync_sets.append("level=?")
            sync_args.append(int(fields["level"]))
        if "type" in fields:
            sync_sets.append("type=?")
            sync_args.append(str(fields.get("type") or "")[:16])
        if sync_sets and _has_table(con, "news_local") and _has_table(con, "news_raw"):
            con.execute(
                f"UPDATE news_local SET {', '.join(sync_sets)} "
                "WHERE news_id IN (SELECT id FROM news_raw WHERE title=?)",
                sync_args + [row[0]])
    con.commit()
    con.close()
    return True


def delete_events(level_max: int, d_from=None, d_to=None, path=None) -> int:
    """宏观打磨: 按等级批量清理(≤level_max), 可选日期范围缩小爆炸半径;
    level_max限1-4(L5不允许批量误删)。返回删除条数"""
    try:
        lv = int(level_max)
    except (TypeError, ValueError):
        raise ValueError("level_max 应为数字")
    if not 1 <= lv <= 4:
        raise ValueError("level_max 应为1-4(L5不允许批量清理)")
    sql, args = "DELETE FROM macro_events WHERE level<=?", [lv]
    if d_from:
        sql += " AND date>=?"
        args.append(str(d_from))
    if d_to:
        sql += " AND date<=?"
        args.append(str(d_to))
    con = _conn(path)
    with _lock:
        n = con.execute(sql, args).rowcount
    con.commit()
    con.close()
    return n


def import_events(events: list, path=None) -> dict:
    """批量导入通道(外部工具/第三方数据): 逐条校验, (title,date)去重,
    合法条目整批落库, 返回 {inserted, skipped, errors}"""
    out = {"inserted": 0, "skipped": 0, "errors": []}
    if not isinstance(events, list):
        out["errors"].append("events 应为数组")
        return out
    clean, seen = [], set()
    for i, e in enumerate(events):
        if not isinstance(e, dict):
            out["errors"].append(f"[{i}] 应为对象")
            continue
        err = _validate(e, i)
        if err:
            out["errors"].append(err)
            continue
        key = (str(e["title"]).strip(), e["date"].strip())
        if key in seen:
            out["skipped"] += 1
            continue
        seen.add(key)
        clean.append(e)
    if not clean:
        return out
    con = _conn(path)
    have = {(r[0], r[1]) for r in con.execute(
        "SELECT title, date FROM macro_events").fetchall()}
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        for e in clean:
            key = (str(e["title"]).strip(), e["date"].strip())
            if key in have:
                out["skipped"] += 1
                continue
            con.execute(
                "INSERT INTO macro_events(title,level,content,source,date,"
                "type,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (key[0], int(e["level"]), str(e.get("content") or "")[:5000],
                 str(e.get("source") or "")[:100], key[1],
                 str(e.get("type") or "")[:32], now, now))
            have.add(key)
            out["inserted"] += 1
        con.commit()
    con.close()
    return out


# ── D1-18 M4: 巴菲特指标(总市值/GDP) ──
# 中国年度GDP(万亿元, 手填编辑值 — 官方初步核算口径, 用户可按修订数调整;
# 比值用"上一已完成年度", 2026年的日子用2025年值)。
# 宏观策略页改版后只作兜底: 分母优先用 macro_data 里的滚动 4 季 GDP(core/fetch_macro.py 每天维护),
# 那张表还没有数据时才用这里
GDP_ANNUAL = {
    2005: 18.7, 2006: 21.9, 2007: 27.0, 2008: 31.9, 2009: 34.9,
    2010: 41.2, 2011: 48.8, 2012: 54.0, 2013: 59.3, 2014: 64.4,
    2015: 68.9, 2016: 74.4, 2017: 83.2, 2018: 91.9, 2019: 98.7,
    2020: 101.4, 2021: 114.4, 2022: 121.0, 2023: 126.1, 2024: 134.9,
    2025: 140.0,
}


def _load_gdp_ttm(path=None) -> dict:
    """滚动 4 季 GDP(万亿元, 现价) {(年, 季): 值} — 读 macro.db 的 gdp_ttm 序列。
    库不存在 / 表还没建 / 读不了都返回空(上层回落 GDP_ANNUAL)。只读库, 不调接口:
    简报、行为因子和宏观策略页都会走到这里, 其中行为因子要对四千多天逐天取数。"""
    p = Path(path or MACRO_DB)
    if not p.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT date, value FROM macro_data WHERE code='gdp_ttm'").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    out = {}
    for d, v in rows:
        try:
            out[(int(d[:4]), (int(d[5:7]) - 1) // 3 + 1)] = float(v)
        except (ValueError, TypeError):
            continue
    return out


def _gdp_ttm_pick(date_iso: str, ttm=None):
    """日期 → (截至那天已经公布的最近一个有数的季度, 它的滚动 GDP); 没有返回 (None, None)。

    哪个季度算「已经公布」见 macro_defs.usable_gdp_quarter(公布月的 25 日起采用)。
    那个季度库里还没有时往前找, 最多找 12 个季度(早年数据缺、或某一季的取数失败了)。"""
    if ttm is None:
        ttm = _load_gdp_ttm()
    if not ttm:
        return None, None
    y, q = MD.usable_gdp_quarter(date_iso)
    k = y * 4 + (q - 1)                        # 季度的序号(相邻季度相差 1)
    for i in range(12):
        cand = ((k - i) // 4, (k - i) % 4 + 1)
        if cand in ttm:
            return cand, ttm[cand]
    return None, None


def _gdp_ttm_for(date_iso: str, ttm=None) -> float | None:
    """日期 → 截至那天已经公布的最近一个季度的滚动 GDP(万亿); 没有返回 None(上层回落 GDP_ANNUAL)"""
    return _gdp_ttm_pick(date_iso, ttm)[1]


def _gdp_for(year: int) -> float | None:
    """≤year 的最近年度值(缺上年时回落更早)"""
    ys = [y for y in GDP_ANNUAL if y <= year]
    return GDP_ANNUAL[max(ys)] if ys else None


def buffett(path_sentiment=None, path_macro=None) -> dict:
    """总市值/GDP(巴菲特指标): mkt_val_daily.mv_total(亿) ÷ GDP(万亿)×100%。
    分母: 截至该日已公布的最近一个季度的滚动 4 季 GDP(macro.db, 更新链维护); 库里没有时回落上一年度手填值。
    返回 series + 最新值的全史/近5年分位; 数据缺失→空series(页面隐藏)。
    简报(core/briefing.py)与行为因子(core/behavior.py)也在用, 输出结构不要改。"""
    import bisect
    import sqlite3 as sq
    from datetime import date as _d, timedelta as _td
    p = path_sentiment or (CORE / "data" / "sentiment.db")
    if not p.exists():
        return {"series": [], "latest": None}
    con = sq.connect(f"file:{Path(p).as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT date, mv_total FROM mkt_val_daily "
                           "WHERE mv_total IS NOT NULL ORDER BY date").fetchall()
    except sq.Error:
        return {"series": [], "latest": None}
    finally:
        con.close()
    ttm = _load_gdp_ttm(path_macro)
    series = []
    for d, mv in rows:
        g = _gdp_ttm_for(d, ttm) or _gdp_for(int(d[:4]) - 1)  # 滚动四季优先, 年度兜底
        if not g:
            continue
        series.append({"date": d, "mv_yi": mv, "gdp_year": int(d[:4]) - 1,
                       "ratio": round(mv / (g * 10000) * 100, 1)})
    latest = None
    if series:
        last = series[-1]
        ratios = [x["ratio"] for x in series]
        cut = (_d.fromisoformat(last["date"]) - _td(days=1826)).isoformat()
        r5 = [x["ratio"] for x in series if x["date"] >= cut]
        rs = sorted(ratios)                     # bisect需有序(序列按日期非按值)
        rs5 = sorted(r5)
        yq, g = _gdp_ttm_pick(last["date"], ttm)
        latest = {**last,
                  "pct_all": round(bisect.bisect_right(rs, last["ratio"]) / len(rs) * 100, 1),
                  "pct_5y": round(bisect.bisect_right(rs5, last["ratio"]) / len(rs5) * 100, 1) if rs5 else None,
                  # 分母是哪个口径: 滚动四季 GDP(哪一季度)还是手填的年度值 — 页面标题里写明
                  "gdp_ttm": g, "gdp_quarter": "%dQ%d" % yq if yq else None}
    return {"series": series, "latest": latest}


def float_overview(hist_n: int = 36, future_n: int = 3) -> dict:
    """D1-20 F2: 月度解禁 — float_month 历史(前收口径) + 当月两段 +
    未来N月(最新价预判)动态重算; 无数据→空(页面隐藏)"""
    import sqlite3 as sq
    import time as _t
    import fetch_float as FF
    p = CORE / "data" / "sentiment.db"
    if not p.exists():
        return {"hist": [], "cur": None, "future": [], "latest_day": None}
    con = sq.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        con.execute(f"ATTACH DATABASE '{(CORE / 'data' / 'raw_daily.db').as_posix()}' AS rawdb")
        has = con.execute("SELECT name FROM sqlite_master WHERE name='float_month'").fetchone()
        if not has:
            return {"hist": [], "cur": None, "future": [], "latest_day": None}
        cur_m = _t.strftime("%Y-%m")
        rows = con.execute(
            "SELECT month, amount_yi, n_events FROM float_month WHERE month<? "
            "ORDER BY month DESC LIMIT ?", (cur_m, int(hist_n))).fetchall()
        hist = [{"month": m, "amount_yi": a, "n_events": n}
                for m, a, n in reversed(rows)]

        def month_view(month):
            lo, hi = f"{month}-01", f"{month}-31"
            evs = con.execute(
                "SELECT ts_code, float_date, float_share FROM float_raw "
                "WHERE float_date>=? AND float_date<=? AND float_share>0",
                (lo, hi)).fetchall()
            latest_map, latest_day = FF._latest_close_map(con)
            done = plan = 0.0
            n_done = n_plan = 0
            pre_days = {}
            for ts, fd, share in evs:
                if latest_day and fd <= latest_day:
                    d = pre_days.setdefault(
                        fd, FF._preclose_map(con, fd.replace("-", "")))
                    price = d.get(ts)
                else:
                    price = latest_map.get(ts)
                if not price or price <= 0:
                    continue
                v = share * price / 1e8
                if latest_day and fd <= latest_day:
                    done += v
                    n_done += 1
                else:
                    plan += v
                    n_plan += 1
            return {"month": month, "done_yi": round(done, 1), "plan_yi": round(plan, 1),
                    "n_done": n_done, "n_plan": n_plan}

        cur = month_view(cur_m)
        future = []
        y, m = int(cur_m[:4]), int(cur_m[5:7])
        for _ in range(int(future_n)):
            m += 1
            if m > 12:
                y, m = y + 1, 1
            future.append(month_view(f"{y:04d}-{m:02d}"))
        _, latest_day = FF._latest_close_map(con)
        return {"hist": hist, "cur": cur, "future": future,
                "latest_day": latest_day}
    except sq.Error:
        return {"hist": [], "cur": None, "future": [], "latest_day": None}
    finally:
        con.close()


# ── 宏观策略页: 宏观总览 ──
# 页面一次取齐全部序列, 每条序列是「日期 + 数值」的点, 页面同一套画法。三类:
#   macro_data 里的(登记表 macro_defs.SERIES) + 行情库的全A估值(下面) + 由前两者现算的派生序列(再下面)
class _Extra(NamedTuple):
    """登记表之外的序列: 名称 / 短名 / 单位 / 小数位 / 频率 / 怎么来"""
    name: str
    short: str
    unit: str
    decimals: int
    freq: str
    how: tuple = ()


_VAL_COLS = {                                      # 行情库 mkt_val_daily 的列: how = (列名, 换算系数)
    "pe_all": _Extra("全A市盈率 PE(TTM)", "全A PE", "倍", 2, MD.D, ("alla_pe", 1)),
    "pb_all": _Extra("全A市净率 PB", "全A PB", "倍", 2, MD.D, ("alla_pb", 1)),
    "pe300": _Extra("沪深300市盈率 PE(TTM)", "沪深300 PE", "倍", 2, MD.D, ("pe300", 1)),
    "mv_total": _Extra("全A总市值", "全A总市值", "万亿元", 2, MD.D, ("mv_total", 1e-4)),   # 库里是亿元
}
_DERIVED = {                                       # 派生序列(_derive): 月频的同比、剪刀差不要标成日频 —
    "spread10y": _Extra("中美10年期国债利差(中国 − 美国)", "中美利差", "%", 2, MD.D, ("sub", "cn10y", "us10y")),
    "us_term": _Extra("美国国债期限利差(10年 − 2年)", "美债10Y−2Y", "%", 2, MD.D, ("sub", "us10y", "us2y")),
    "erp": _Extra("股债利差(全A盈利收益率 − 中国10年期国债收益率)", "股债利差", "%", 2, MD.D, ("erp",)),
    "m1_m2": _Extra("M1 − M2 同比剪刀差", "M1−M2", "pp", 1, MD.M, ("sub", "m1_yoy", "m2_yoy")),
    "sf_stock_yoy": _Extra("社融存量同比", "社融存量同比", "%", 1, MD.M, ("yoy", "sf_stock")),
}                                                  # 页面按频率决定「变化」说成基点还是百分点
OVERVIEW_YEARS = (3, 5, 10, 0)                     # 总览可选的时间范围; 0 = 全部


def _ro(path):
    """只读连接; 文件不存在返回 None"""
    p = Path(path)
    return sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True) if p.exists() else None


def _macro_series(path_macro=None) -> dict:
    """macro_data 全表 → {序列: [(日期, 值)] 按日期升序}; 库不存在 / 表还没建返回空"""
    con = _ro(path_macro or MACRO_DB)
    if con is None:
        return {}
    try:
        rows = con.execute("SELECT code, date, value FROM macro_data ORDER BY code, date").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    return _group(rows)


def _group(rows) -> dict:
    out = {}
    for code, d, v in rows:
        out.setdefault(code, []).append((d, v))
    return out


def _mval_series(col: str, scale: float = 1.0, path_sentiment=None) -> list:
    """行情库 mkt_val_daily 的一列 → [(日期, 值 × scale)]; 库 / 表不存在返回空"""
    con = _ro(path_sentiment or (CORE / "data" / "sentiment.db"))
    if con is None:
        return []
    try:
        return [(d, v * scale) for d, v in con.execute(
            f"SELECT date, {col} FROM mkt_val_daily WHERE {col} IS NOT NULL ORDER BY date")]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _derive(spec: tuple, data: dict) -> list:
    """派生序列(先在全部历史上算, 再由调用方截窗口):
    sub = 两条序列在同一天(月)的差; erp = 100 / 全A PE − 中国10年期国债; yoy = 月频序列比去年同月"""
    if spec[0] == "sub":
        b = dict(data.get(spec[2]) or [])
        return [(d, round(v - b[d], 4)) for d, v in (data.get(spec[1]) or []) if d in b]
    if spec[0] == "erp":
        rates = dict(data.get("cn10y") or [])
        return [(d, round(100.0 / v - rates[d], 4)) for d, v in (data.get("pe_all") or []) if v and v > 0 and d in rates]
    by_m = {d[:7]: v for d, v in (data.get(spec[1]) or [])}
    out = []
    for d, v in (data.get(spec[1]) or []):
        p = by_m.get(f"{int(d[:4]) - 1}{d[4:7]}")
        if p:
            out.append((d, round((v / p - 1) * 100, 2)))
    return out


def _pct_rank(values, v):
    """v 在 values 里「小于等于它的占比」(0 ~ 100, 一位小数); 没有样本返回 None"""
    if not values:
        return None
    return round(sum(1 for x in values if x <= v) / len(values) * 100, 1)


def overview(years: int = 5, path_macro=None, path_sentiment=None, today: str | None = None) -> dict:
    """宏观总览(宏观策略页一次取齐) → {years, today, series: {code: {名称, 单位, 频率, 来源, points, latest, n}}}。

    years: 3 / 5 / 10 / 0(全部)。points 是窗口内的 [[日期, 值]]; latest 带上一期的值与日期、全史与近 5 年分位
    (分位在全部历史上算, 与巴菲特指标的口径一致: 当前值在观测值里「小于等于它的占比」, 近 5 年以最新一期为基准
    往前 1826 天)。库里没有的序列也返回(points 空、latest 为 None), 页面据此显示「暂无数据」。"""
    from datetime import date as _date, timedelta as _td
    years = int(years or 0)
    today = today or time.strftime("%Y-%m-%d")
    cut = None if not years else (
        _date.fromisoformat(today) - _td(days=round(years * 365.25))).isoformat()
    data = _macro_series(path_macro)
    for code, x in _VAL_COLS.items():
        data[code] = _mval_series(x.how[0], x.how[1], path_sentiment)
    for code, x in _DERIVED.items():
        data[code] = _derive(x.how, data)
    out = {}
    for code in list(MD.SERIES) + list(_VAL_COLS) + list(_DERIVED):
        pts = data.get(code) or []
        s = MD.SERIES.get(code)
        x = s or _VAL_COLS.get(code) or _DERIVED[code]
        latest = None
        if pts:
            cut5 = (_date.fromisoformat(pts[-1][0]) - _td(days=1826)).isoformat()
            latest = {"date": pts[-1][0], "value": pts[-1][1],
                      "prev": pts[-2][1] if len(pts) > 1 else None,
                      "prev_date": pts[-2][0] if len(pts) > 1 else None,
                      "pct_all": _pct_rank([v for _dt, v in pts], pts[-1][1]),
                      "pct_5y": _pct_rank([v for dt, v in pts if dt >= cut5], pts[-1][1])}
        out[code] = {"code": code, "name": x.name, "short": x.short, "unit": x.unit,
                     "decimals": x.decimals, "freq": x.freq,
                     "source": x.source if s else ("行情库" if code in _VAL_COLS else "本系统计算"),
                     "n": len(pts), "latest": latest,
                     "points": [[d, round(v, 6)] for d, v in pts if cut is None or d >= cut]}
    return {"years": years, "today": today, "series": out}
