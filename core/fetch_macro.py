# -*- coding: utf-8 -*-
"""宏观策略页 · 宏观数据采集: 利率 / 汇率 / 货币 / 物价 / 景气度 / GDP / 海外市场 → macro.db 的 macro_data 长表。

序列的名称、频率、值域、历史起点都在 macro_defs(采集 / 页面接口 / 数据管理共用这一份)。
date 是所属期的最后一天(日频当天 / 月频月末 / 季频季末), 不是发布日。

用法:
  python fetch_macro.py                 # 日增(更新链每天走的就是它)
  python fetch_macro.py --backfill      # 全量回补(数据管理页「补全」), 可给 --start YYYYMMDD
  python fetch_macro.py --status        # 各序列的行数 / 区间 / 最新值 / 健康度

写库规矩(tests/test_db_lock_across_io.py 文件头): 接口全部调完才开始写 — 取数阶段不持有数据库连接,
写库阶段一个数据源一批、写完即提交; 某个数据源失败只影响它自己。

日增从哪里取起: 日频从「各序列库里最新日期里最早的那个, 往前 OVERLAP_DAYS 天」起(重叠的这一段重拉, 吃到修订值;
    同一个数据源里有一条序列落后的话, 它缺的那段也补得上), 月频往前 OVERLAP_MONTHS 个月, 季频每次全取(不到 200 行)。
库里还没有某个数据源的数据时, 日增里直接做一次全量。起点不会早于序列自己的历史起点 — 这样「停更后靠日增补回来」
与「一次全量」的结果相同。物价 / 货币 / 社融的数据在次月 9 ~ 15 日陆续公布, 所以次月 1 ~ 8 日的日增不去取它们(库里的月份落后时
不受这个限制); PMI 月末当天就公布, 不受这个限制。入库前的两道闸(合理值域、环比)在 macro_defs.check_rows。
"""
import argparse
import json
import sqlite3
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import em_api  # noqa: E402
import macro_defs as MD  # noqa: E402
import tushare_api as T  # noqa: E402

DB_PATH = BASE / "data" / "macro.db"

OVERLAP_DAYS = 10        # 日增重拉的日频天数
OVERLAP_MONTHS = 2       # 日增重拉的月数(另加当月)
MONTHLY_DAY = 9          # 月频数据最早的公布日: 这一天之前的日增不去取
PUBLISHED_AT_MONTH_END = frozenset({"pmi"})   # 例外: 当月最后一天(9:30)就公布的月频数据源, 次月 1 日起照常取
RANGE_YEARS = 5          # tushare 日频接口按几年一段来取(单次上限 2000 行; 一段 5 年约 1300 个交易日)
RANGE_YEARS_BY_API = {"index_global": 8}   # 这个接口单次 4000 行、限 10 次/分钟: 段拉长, 调用次数才不超限
RATE_WAIT_S = 20         # 撞上限频后等多久再试
MAX_PAGES = 40           # 东财数据中心最多翻多少页(500 行一页; 全史 1990 年起也只要 19 页)

_FUT = (("gold", "AU.SHF"), ("crude", "SC.INE"))
_GLOBAL = (("spx", "SPX"), ("hsi", "HSI"), ("n225", "N225"))
_PMI = {"pmi": "pmi010000", "pmi_prod": "pmi010400", "pmi_order": "pmi010500",
        "pmi_nm": "pmi020100", "pmi_all": "pmi030000"}


# ---------------------------------------------------------------- 库

def connect(path=None):
    """macro.db 的连接(等锁 30 秒), 表不存在就建"""
    p = Path(path or DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    return ensure_db(sqlite3.connect(str(p), timeout=30))


def ensure_db(con):
    """macro_data: 一个序列一行一个观测值, (code, date) 主键; macro_meta: 每个数据源最近一次更新的时间与结果"""
    con.execute("""CREATE TABLE IF NOT EXISTS macro_data(
      code TEXT NOT NULL, date TEXT NOT NULL, value REAL NOT NULL,
      PRIMARY KEY(code, date)) WITHOUT ROWID""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_macro_data_date ON macro_data(date)")
    con.execute("CREATE TABLE IF NOT EXISTS macro_meta(source TEXT PRIMARY KEY, updated_at TEXT, error TEXT)")
    con.commit()
    return con


def last_rows(con, codes) -> dict:
    """各序列库里的最后一个观测值 {code: (date, value)}; 没有数据的序列不在结果里"""
    codes = [c for c in codes]
    out = {}
    for i in range(0, len(codes), 500):
        chunk = codes[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for c, d, v in con.execute(
                f"SELECT m.code, m.date, m.value FROM macro_data m "
                f"WHERE m.code IN ({marks}) AND m.date=(SELECT MAX(date) FROM macro_data x WHERE x.code=m.code)",
                chunk):
            out[c] = (d, v)
    return out


def _set_meta(con, source, error=None):
    con.execute("INSERT INTO macro_meta(source,updated_at,error) VALUES(?,?,?) "
                "ON CONFLICT(source) DO UPDATE SET updated_at=excluded.updated_at, error=excluded.error",
                (source, time.strftime("%Y-%m-%d %H:%M:%S"), error))
    con.commit()


# ---------------------------------------------------------------- 取数(只调接口, 不碰库)

def date_ranges(since_iso: str, until_iso: str, years: int = RANGE_YEARS) -> list:
    """[since, until] 切成每段最多 years 年的区间 → 接口要的 (起 YYYYMMDD, 止 YYYYMMDD)。
    tushare 日频接口单次行数有上限(2000 或 4000 行), 一段 5 年约 1300 个交易日, 在上限之内 — 不依赖 offset 翻页。"""
    out, lo = [], date.fromisoformat(since_iso)
    until = date.fromisoformat(until_iso)
    while lo <= until:
        hi = min(date(lo.year + years - 1, 12, 31), until)
        out.append((lo.strftime("%Y%m%d"), hi.strftime("%Y%m%d")))
        lo = hi + timedelta(days=1)
    return out


def _call_paced(api: str, fields: str, **params) -> pd.DataFrame:
    """tushare 调用, 撞上限频(40203 …频率超限)时等一会儿再试, 最多两次"""
    for i in range(3):
        try:
            return T.call(api, fields, **params)
        except RuntimeError as e:
            if "频率超限" not in str(e) or i == 2:
                raise
            print(f"  … {api} 限频, {RATE_WAIT_S} 秒后重试")
            time.sleep(RATE_WAIT_S)
    raise AssertionError("unreachable")


def _pull_daily(api: str, fields: str, since_iso: str, today: str, **params) -> pd.DataFrame:
    years = RANGE_YEARS_BY_API.get(api, RANGE_YEARS)
    frames = [_call_paced(api, fields, start_date=a, end_date=b, **params)
              for a, b in date_ranges(since_iso, today, years)]
    frames = [f for f in frames if f is not None and len(f)]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _pull_monthly(api: str, fields: str, since_ym: str, today: str) -> pd.DataFrame:
    return T.call(api, fields, start_m=since_ym, end_m=today[:4] + today[5:7])


def _daily(df: pd.DataFrame, date_col: str, value_col: str) -> list:
    """日频 DataFrame 的两列 → [(ISO 日期, 值)]; 空值与认不出的日期不要"""
    if df is None or df.empty:
        return []
    pos = {c: i for i, c in enumerate(df.columns)}
    out = []
    for r in df.itertuples(index=False, name=None):
        iso, v = MD.ymd_to_iso(r[pos[date_col]]), MD._num(r[pos[value_col]])
        if iso and v is not None:
            out.append((iso, v))
    return out


def _monthly(df: pd.DataFrame, colmap: dict) -> dict:
    """月频 DataFrame(有 month 列, YYYYMM) → {序列: [(月末日期, 值)]}; colmap: 序列 → 列名"""
    out = {code: [] for code in colmap}
    if df is None or df.empty:
        return out
    pos = {c: i for i, c in enumerate(df.columns)}
    for r in df.itertuples(index=False, name=None):
        end = MD.month_end(r[pos["month"]])
        if not end:
            continue
        for code, col in colmap.items():
            v = MD._num(r[pos[col]])
            if v is not None:
                out[code].append((end, v))
    return out


def fetch_cn_yield(since_iso: str, today: str) -> dict:
    """东财数据中心: 中国 2 / 5 / 10 / 30 年期国债收益率(%), 每页 500 行、按日期倒序。
    从最新一页往前翻, 翻到某一页的最早一行早于 since 为止(日增的起点离现在十天, 第一页就够了)"""
    out = {c: [] for c in em_api.EM_TREASURY_FIELDS}
    page = 1
    while True:
        rows = em_api.treasury_yield_page(page)
        for row in rows:
            d = str(row.get("SOLAR_DATE") or "")[:10]
            if d < since_iso:                      # 停下来那一页里有比起起点更早的行
                continue
            for code, fld in em_api.EM_TREASURY_FIELDS.items():
                v = MD._num(row.get(fld))
                if v is not None:
                    out[code].append((d, v))
        oldest = min((str(r.get("SOLAR_DATE") or "")[:10] for r in rows), default="")
        if len(rows) < em_api.EM_TREASURY_PAGE or not oldest or oldest < since_iso or page >= MAX_PAGES:
            return out
        page += 1


def fetch_us_yield(since_iso: str, today: str) -> dict:
    df = _pull_daily("us_tycr", "date,y10,y2", since_iso, today)
    return {"us10y": _daily(df, "date", "y10"), "us2y": _daily(df, "date", "y2")}


def fetch_shibor(since_iso: str, today: str) -> dict:
    df = _pull_daily("shibor", "date,3m,1y,on", since_iso, today)
    return {"shibor_3m": _daily(df, "date", "3m"), "shibor_1y": _daily(df, "date", "1y"),
            "shibor_on": _daily(df, "date", "on")}


def fetch_lpr(since_iso: str, today: str) -> dict:
    df = _pull_daily("shibor_lpr", "date,1y,5y", since_iso, today)
    return {"lpr_1y": _daily(df, "date", "1y"), "lpr_5y": _daily(df, "date", "5y")}


def fetch_fx(since_iso: str, today: str) -> dict:
    """美元兑离岸人民币: (买价收盘 + 卖价收盘) / 2。周末的平盘报价(只有 1 笔成交)不要"""
    df = _pull_daily("fx_daily", "trade_date,bid_close,ask_close", since_iso, today,
                     ts_code="USDCNH.FXCM")
    out = []
    if not df.empty:
        pos = {c: i for i, c in enumerate(df.columns)}
        for r in df.itertuples(index=False, name=None):
            iso = MD.ymd_to_iso(r[pos["trade_date"]])
            bid, ask = MD._num(r[pos["bid_close"]]), MD._num(r[pos["ask_close"]])
            if iso and bid and ask and date.fromisoformat(iso).weekday() < 5:
                out.append((iso, round((bid + ask) / 2, 4)))
    return {"usdcnh": out}


def fetch_fut(since_iso: str, today: str) -> dict:
    return {code: _daily(_pull_daily("fut_daily", "trade_date,close",
                                      max(since_iso, MD.SERIES[code].since), today, ts_code=ts),
                         "trade_date", "close")
            for code, ts in _FUT}


def fetch_global(since_iso: str, today: str) -> dict:
    return {code: _daily(_pull_daily("index_global", "trade_date,close", since_iso, today, ts_code=ts),
                         "trade_date", "close")
            for code, ts in _GLOBAL}


def fetch_pmi(since_ym: str, today: str) -> dict:
    return _monthly(_pull_monthly("cn_pmi", "month," + ",".join(_PMI.values()), since_ym, today), _PMI)


def fetch_price(since_ym: str, today: str) -> dict:
    return {"cpi_yoy": _monthly(_pull_monthly("cn_cpi", "month,nt_yoy", since_ym, today),
                                {"cpi_yoy": "nt_yoy"})["cpi_yoy"],
            "ppi_yoy": _monthly(_pull_monthly("cn_ppi", "month,ppi_yoy", since_ym, today),
                                {"ppi_yoy": "ppi_yoy"})["ppi_yoy"]}


def fetch_money(since_ym: str, today: str) -> dict:
    return _monthly(_pull_monthly("cn_m", "month,m1_yoy,m2_yoy", since_ym, today),
                    {"m1_yoy": "m1_yoy", "m2_yoy": "m2_yoy"})


def fetch_sf(since_ym: str, today: str) -> dict:
    return _monthly(_pull_monthly("sf_month", "month,inc_month,stk_endval", since_ym, today),
                    {"sf_inc": "inc_month", "sf_stock": "stk_endval"})


def fetch_gdp(since_iso: str, today: str) -> dict:
    """累计 GDP 差分成单季, 再取连续 4 季之和(macro_defs.gdp_series)。全史不到 200 行, 每次全取"""
    df = T.call("cn_gdp", "quarter,gdp,gdp_yoy")
    return MD.gdp_series(list(df.itertuples(index=False, name=None)) if not df.empty else [],
                         MD.SERIES["gdp_q"].since)


FETCH = {"cn_yield": fetch_cn_yield, "us_yield": fetch_us_yield, "shibor": fetch_shibor,
         "lpr": fetch_lpr, "fx": fetch_fx, "fut": fetch_fut, "global": fetch_global,
         "pmi": fetch_pmi, "price": fetch_price, "money": fetch_money, "sf": fetch_sf,
         "gdp": fetch_gdp}


# ---------------------------------------------------------------- 这次从哪里取起

def _full_since(codes, start: str | None) -> str:
    """全量回补的起点: 各序列历史起点里最早的那个; 给了 start(ISO 日期)就取两者里晚的那个"""
    earliest = min(MD.SERIES[c].since for c in codes)
    if not start:
        return earliest
    if MD.SERIES[codes[0]].freq == MD.M:
        return max(earliest, start[:7].replace("-", ""))
    return max(earliest, start)


def _inc_since(key: str, codes, last: dict, today: str):
    """日增时这个数据源从哪里取起; 这次不用取返回 None。
    起点按这个数据源里各序列「最后日期中最早的那个」算: 其中一条落后时(比如接口有一阵没回它), 它缺的那一段
    也会被补上; 按最晚的算的话, 落后的那条永远补不上"""
    if key == "gdp":
        return ""
    floor = _full_since(codes, None)               # 不早于历史起点: 日增补出来的内容才与一次全量相同
    have = [last[c] for c in codes if c in last]
    if not have:                                   # 库里还没有这个数据源: 做一次全量
        return floor
    oldest = min(h[0] for h in have)
    if key not in MD.MONTHLY_SOURCES:              # 日频: 从最早的那一期往前 10 天起
        return max(MD.shift_iso(oldest, -OVERLAP_DAYS), floor)
    prev_m = MD.month_shift(today[:4] + today[5:7], -1)
    ready = 1 if key in PUBLISHED_AT_MONTH_END else MONTHLY_DAY
    if int(today[8:]) < ready and all(h[0] == MD.month_end(prev_m) for h in have):
        return None                                # 上个月的数还没公布(PMI 例外: 月末当天就有, 月末碰上周末的话次月第一个交易日就取)
    return max(MD.month_shift(oldest[:7].replace("-", ""), -OVERLAP_MONTHS), floor)


def _run(full: bool, start: str | None, path, today: str) -> dict:
    res = {"rows": 0, "sources": 0, "failed": {}, "rejected": 0, "skipped": []}
    if not T.has_token():
        res["skipped"].append("token")
        return res
    con = connect(path)
    try:
        last = last_rows(con, MD.SERIES)
    finally:
        con.close()
    # 取数阶段: 手里没有数据库连接
    fetched = {}
    for key, (_label, codes) in MD.SOURCES.items():
        since = _full_since(codes, start) if full else _inc_since(key, codes, last, today)
        if since is None:
            res["skipped"].append(key)
            continue
        try:
            fetched[key] = FETCH[key](since, today)
        except Exception as e:                     # noqa: BLE001   一个数据源失败不影响别的
            res["failed"][key] = f"{type(e).__name__}: {str(e)[:120]}"
            print(f"  ✗ {key}: {res['failed'][key]}")
    # 写库阶段: 不再调接口; 一个数据源一批, 写完即提交
    con = connect(path)
    try:
        for key, data in fetched.items():
            codes = MD.SOURCES[key][1]
            try:
                n, rej = _store(con, codes, data, today)
                res["rows"] += n
                res["rejected"] += rej
                res["sources"] += 1
                _set_meta(con, key)
            except sqlite3.Error as e:             # noqa: BLE001
                con.rollback()
                res["failed"][key] = f"写库失败: {e}"
        for key, err in res["failed"].items():
            _set_meta(con, key, err[:200])
    finally:
        con.close()
    return res


def _base_row(con, code, first_date):
    """环比闸的基准: 库里严格早于这批第一个日期的最后一个观测值 (date, value); 没有返回 None。

    不能拿「库里的最后一期」当基准: 日增的批次从最后一期往前 10 天起, 批次里比它早的行与它比不出先后,
    会一律放行 — 一个一直没被源端修正的毛刺, 等到「库里最新日期 = 毛刺日 + 10 天」那天成了批次的第一行,
    就会混进库(独立评审实测)。也不拿「窗口起点那天库里已有的那一行」当基准: 它要是以前混进来的毛刺,
    就成了让它自己给自己作证; 与它之前的正常值比才拦得下。"""
    return con.execute("SELECT date, value FROM macro_data WHERE code=? AND date<? "
                       "ORDER BY date DESC LIMIT 1", (code, first_date)).fetchone()


def _store(con, codes, data: dict, today: str) -> tuple:
    """一个数据源取回来的观测值写库: 每个序列先过两道闸(macro_defs.check_rows), 再 upsert; 写完提交。
    环比闸从库里在这批之前的最后一个观测值比起(_base_row)。→ (写入的行数, 拦下的个数)"""
    n = rej = 0
    for code in codes:
        spec = MD.SERIES[code]
        # 不收比这个序列的历史起点更早的观测值: 同一个数据源一起取回来, 各序列的起点可能不一样
        rows = [(d, v) for d, v in (data.get(code) or ()) if str(d) >= spec.start]
        base = _base_row(con, code, min(str(d) for d, _v in rows)) if rows else None
        ok, bad, moved = MD.check_rows(spec, rows, base, today)
        rej += len(bad)
        for why in dict.fromkeys(w for _d, _v, w in bad):     # 每种原因一行: 只打第一种的话, 环比跳变会被「未来的日期」这类挡住看不见
            first = next((bd, bv) for bd, bv, bw in bad if bw == why)
            k = sum(1 for _d, _v, bw in bad if bw == why)
            print(f"  ! {code}: 拦下 {k} 个值({why}; 例: {first[0]} = {first[1]})")
        if moved:
            print(f"  ~ {code}: {moved} 个值与上一个值差得远、被后面的值证实为新水平, 放行(源端换了口径?)")
        con.executemany(
            "INSERT INTO macro_data(code,date,value) VALUES(?,?,?) "
            "ON CONFLICT(code,date) DO UPDATE SET value=excluded.value",
            [(code, d, v) for d, v in ok])
        n += len(ok)
    con.commit()
    return n, rej


def refresh(path=None, today: str | None = None) -> dict:
    """日增(更新链每天走)。→ {rows 写入行数, sources 成功的数据源个数, failed {数据源: 原因},
    rejected 被两道闸拦下的个数, skipped 这次不用取的数据源}"""
    res = _run(False, None, path, today or date.today().isoformat())
    msg = f"[macro] 宏观数据: +{res['rows']}行 / {res['sources']}个数据源"
    if res["skipped"]:
        msg += f"(不用取: {','.join(res['skipped'])})"
    if res["rejected"]:
        msg += f" · 拦下 {res['rejected']} 个异常值"
    if res["failed"]:
        msg += " · 失败: " + "; ".join(f"{k} {v}" for k, v in res["failed"].items())
    print(msg)
    return res


def backfill(start: str | None = None, path=None, today: str | None = None) -> dict:
    """全量回补(数据管理页「补全」): 每个数据源从自己的历史起点(或 start, YYYYMMDD 或 ISO 日期)重拉,
    upsert 幂等。一个数据源都没成功时抛 RuntimeError(补全任务记为失败)"""
    res = _run(True, MD.ymd_to_iso(start) if start and "-" not in start else start, path,
               today or date.today().isoformat())
    print(f"[macro] 回补: +{res['rows']}行 / {res['sources']}个数据源"
          + (f" · 拦下 {res['rejected']} 个异常值" if res["rejected"] else "")
          + (" · 失败: " + "; ".join(f"{k} {v}" for k, v in res["failed"].items()) if res["failed"] else ""))
    if not res["sources"]:
        raise RuntimeError("全部数据源都失败: "
                           + ("; ".join(f"{k} {v}" for k, v in res["failed"].items()) or "无 tushare token"))
    return res


def status(path=None, today: str | None = None) -> list:
    """各序列的行数 / 区间 / 最新值 / 健康度(命令行与数据管理页用)"""
    order = list(MD.SERIES)
    con = connect(path)
    try:
        rows = con.execute("SELECT code, COUNT(*), MIN(date), MAX(date) FROM macro_data GROUP BY code").fetchall()
        latest = last_rows(con, [r[0] for r in rows])
    finally:
        con.close()
    out = []
    for code, n, first, last in sorted(rows, key=lambda r: order.index(r[0]) if r[0] in order else 999):
        spec = MD.SERIES.get(code)
        out.append({"code": code, "name": spec.name if spec else code,
                    "freq": spec.freq if spec else "?", "rows": n, "first": first, "last": last,
                    "latest": latest.get(code, (None, None))[1],
                    "health": MD.staleness(spec, last, today) if spec else "bad"})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", metavar="START", nargs="?", const="20050101",
                    help="全量回补(默认 2005 起, 可给 YYYYMMDD)")
    ap.add_argument("--status", action="store_true", help="只看各序列的状态, 不调接口")
    a = ap.parse_args()
    if a.status:
        print(json.dumps(status(), ensure_ascii=False, indent=1))
    elif a.backfill:
        backfill(a.backfill)
    else:
        refresh()
    return 0


if __name__ == "__main__":
    sys.exit(main())
