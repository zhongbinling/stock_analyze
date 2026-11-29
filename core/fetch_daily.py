# -*- coding: utf-8 -*-
"""每日数据采集: 指数日线 + 涨停/跌停/炸板/昨日涨停池 → SQLite

用法:
  python fetch_daily.py                    # 指数全量刷新 + 自 pool_start 起回补缺失的池数据
  python fetch_daily.py --start 20260901   # 只回补指定起始日之后的池数据
  python fetch_daily.py --force            # 忽略断点, 重新抓取(覆盖)
首次回补约 300 个交易日需 15~30 分钟, 支持断点续跑(重跑自动跳过已有日期)。
"""
import argparse
import json
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import pandas as pd  # noqa: E402
import yaml  # noqa: E402

import em_api  # noqa: E402
from db import connect, upsert_index, upsert_mood, get_mood_dates, trading_dates  # noqa: E402


def load_cfg():
    with open(BASE / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def norm_date(d) -> str:
    s = str(d)
    return s[:10] if "-" in s else f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def ymd(d) -> str:
    return norm_date(d).replace("-", "")


def _today_iso() -> str:
    """墙上时钟今天(ISO); 独立函数便于测试注入"""
    return time.strftime("%Y-%m-%d")


def _now_hm() -> str:
    """墙上时钟 HH:MM; 独立函数便于测试注入"""
    return time.strftime("%H:%M")


_CLOSE_HM = "15:05"      # 收盘后5分钟: 此前"今天"的数据都是未定型的盘中快照


def _today_unsettled(d: str) -> bool:
    """d 是墙上时钟的今天且尚未收盘 — 该日盘中数据不落库:
    THS池/涨停名单盘中返回的是快照, 写入后当日即成"已有日"(get_mood_dates
    按zt_count非空判定), 盘后定时链跳过不再重抓, 当日涨停结构被锁死在盘中值。"""
    return d == _today_iso() and _now_hm() < _CLOSE_HM


def fetch_index(cfg, index_start):
    conn = connect()
    for key in ("primary", "secondary"):
        secid = cfg["index"][key]
        beg = index_start.replace("-", "")
        df, source = em_api.index_kline(secid, beg=beg)
        if df.empty:
            print(f"[index] {secid}: 无数据!")
            continue
        n = 0
        for _, r in df.iterrows():
            amt = None if pd.isna(r.get("amount")) else float(r["amount"])
            n += upsert_index(conn, secid, norm_date(r["date"]),
                              r["open"], r["high"], r["low"], r["close"],
                              r["volume"], amt, r["pct_chg"])
        print(f"[index] {secid}({source}): {n} rows "
              f"({df['date'].iloc[0]} ~ {df['date'].iloc[-1]})")


_IDX_UPSERT = (
    "INSERT INTO index_daily(code,date,open,high,low,close,volume,amount,pct_chg) "
    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(code,date) DO UPDATE SET "
    "open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,"
    # 量额为空的行(指数基日只有基点收盘值)不把已有的量额冲掉
    "volume=COALESCE(excluded.volume, index_daily.volume),"
    "amount=COALESCE(excluded.amount, index_daily.amount),pct_chg=excluded.pct_chg")
# 东财 / 腾讯回退时只补库里还没有的日子: 这两个源给深证成指、创业板指的量额不是指数口径,
# 拿去覆盖已有的行等于把整段历史的成交量 / 成交额换成别的口径(或清空)
_IDX_FILL = (
    "INSERT OR IGNORE INTO index_daily(code,date,open,high,low,close,volume,amount,pct_chg) "
    "VALUES(?,?,?,?,?,?,?,?,?)")


def _extra_specs(cfg) -> list:
    """config index.extra: 指数情绪分用的三个指数(深证成指/创业板指/科创50)"""
    return list((cfg.get("index") or {}).get("extra") or [])


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def fetch_index_extra(cfg=None, start=None) -> dict:
    """三个新指数的日线 → index_daily(config index.extra; 主力/深综两个指数仍走 fetch_index)。

    以 tushare 为主: 它给的成交量 / 成交额是指数自身(成分股)口径, 每次整段重写。东财 / 腾讯
    对深证成指、创业板指给的是全市场 / 全板块合计(11-26 深证成指 5.45 亿手 = 深市全部个股
    之和, tushare 1.50 亿手), 所以 tushare 失败回退到它们时只补库里还没有的日子, 且只取
    开高低收与涨跌幅、量额留空, 已有的行不动 — 指数情绪分的量能分量只在这几天缺数据,
    下次更新链 tushare 恢复后补上。
    start(YYYYMMDD) 是各指数起点的下限, 省略时用 config 里的 start。
    返回 {代码: {"n": 写入行数, "src": 来源}}。"""
    import tushare_api
    cfg = cfg or load_cfg()
    specs = _extra_specs(cfg)
    if not specs:
        return {}
    conn = connect()
    out = {}
    end = time.strftime("%Y%m%d")
    floor = str(start).replace("-", "") if start else "0"
    try:
        for sp in specs:
            code, ts_code = sp["code"], sp["ts_code"]
            beg = max(str(sp.get("start") or "19900101"), floor)
            rows, src = [], None
            try:
                if not tushare_api.has_token():
                    raise RuntimeError("无 tushare token")
                frames = tushare_api.pull_frames(
                    "index_daily", "trade_date,open,high,low,close,vol,amount,pct_chg",
                    ts_code=ts_code, start_date=beg, end_date=end)
                for df in frames:
                    for r in (df.to_dict("records") if df is not None else []):
                        amt = _num(r.get("amount"))
                        rows.append((code, norm_date(str(r["trade_date"])), _num(r.get("open")),
                                     _num(r.get("high")), _num(r.get("low")), _num(r.get("close")),
                                     _num(r.get("vol")), amt * 1000.0 if amt is not None else None,   # 千元→元
                                     _num(r.get("pct_chg"))))
                src = "tushare"
            except Exception as e:                                   # noqa: BLE001
                print(f"[index-extra] {code} tushare 失败, 回退东财/腾讯(只取开高低收): {str(e)[:80]}")
                try:
                    df, src = em_api.index_kline(code, beg=beg)
                except Exception as e2:                             # noqa: BLE001  三个源都不通: 不影响其余指数
                    print(f"[index-extra] {code} 东财/腾讯也失败, 跳过: {str(e2)[:80]}")
                    out[code] = {"n": 0, "src": "none"}
                    continue
                rows = [(code, norm_date(str(r["date"])), _num(r.get("open")), _num(r.get("high")),
                         _num(r.get("low")), _num(r.get("close")), None, None, _num(r.get("pct_chg")))
                        for _, r in df.iterrows()]
                src = "fallback:" + src
            if not rows:
                print(f"[index-extra] {code}: 无数据")
                out[code] = {"n": 0, "src": src}
                continue
            # 接口若无视起点也不收; 连收盘都没有的行(全空)不收。指数基日那天只有基点收盘值、
            # 没有开高低与成交(创业板指 2010-05-31 = 1000 点)照常入库, 空的留空
            rows = [r for r in rows if r[1].replace("-", "") >= beg and r[5] is not None]
            rows.sort(key=lambda r: r[1])
            cur = conn.cursor()
            cur.execute("BEGIN")
            cur.executemany(_IDX_UPSERT if src == "tushare" else _IDX_FILL, rows)
            conn.commit()
            out[code] = {"n": max(cur.rowcount, 0), "src": src}
            if rows:
                print(f"[index-extra] {sp.get('name', code)}({code}) {src}: {out[code]['n']} 行 "
                      f"({rows[0][1]} ~ {rows[-1][1]})")
    finally:
        conn.close()
    return out


def fetch_pools(cfg, dates, force=False):
    conn = connect()
    done = set() if force else get_mood_dates(conn)
    todo = [d for d in dates if d not in done]
    # D1-33r: 交易时段内不抓"今天" — 盘中快照写入后当日即成"已有日",
    # 盘后定时链不再重抓(见_today_unsettled); 手动盘中点[更新]同样适用
    unsettled = [d for d in todo if _today_unsettled(d)]
    if unsettled:
        print(f"[pools] {unsettled[0]}: 交易时段内不抓当日池(盘中快照未定型), 留待盘后")
        todo = [d for d in todo if d not in unsettled]
    if not todo:
        print("[pools] 无缺失日期, 跳过")
        return
    per_day = 4 * (cfg["fetch"]["sleep"] + 0.4)
    print(f"[pools] 待抓取 {len(todo)} 天 ({todo[0]} ~ {todo[-1]}), "
          f"预计 {len(todo) * per_day / 60:.0f} 分钟")
    ok = 0
    from datetime import date as _date, timedelta as _td
    recent_cutoff = (_date.today() - _td(days=45)).strftime("%Y-%m-%d")
    for i, d in enumerate(todo):
        try:
            st = em_api.ths_pool_stats(ymd(d))
            if not st and d >= recent_cutoff:
                st = em_api.em_pool_stats(ymd(d))  # 东财兜底(仅近月)
            if not st:
                continue  # 非交易日/超出数据源历史范围
            upsert_mood(conn, d, **st)
            ok += 1
            if ok % 20 == 0 or i == len(todo) - 1:
                jl = f"{st['jl_rate']:.0f}%" if st.get("jl_rate") is not None else "--"
                print(f"  [{i + 1}/{len(todo)}] 最新 {d}: 涨停{st['zt_count']} "
                      f"跌停{st['dt_count']} 炸板率{st['zb_rate']}% "
                      f"连板高{st['lb_max']} 接力率{jl}")
        except Exception as e:  # noqa: BLE001
            print(f"  [{i + 1}/{len(todo)}] {d} 失败: {e}")
        time.sleep(cfg["fetch"]["sleep"])
    print(f"[pools] 完成, 成功 {ok} 天")


def _est_zt_count(df, date_iso):
    """从 daily(pct_chg) 估算涨停/跌停家数(按板块规则, 日期感知)
    创业板2020-08-24前为10%制, 之后为20%制"""
    import pandas as pd
    codes = df["ts_code"].astype(str)
    pct = pd.to_numeric(df["pct_chg"], errors="coerce")
    main = codes.str.startswith(("60", "00")) & ~codes.str.startswith(("68", "8", "4"))
    cyb = codes.str.startswith("30")
    kcb = codes.str.startswith("68")
    # 创业板阈值: 2020-08-24 改革前 10%, 之后 20%
    cyb_th = 9.8 if date_iso < "2020-08-24" else 19.8
    zt = (main & (pct >= 9.8)) | (cyb & (pct >= cyb_th)) | (kcb & (pct >= 19.8))
    dt = (main & (pct <= -9.8)) | (cyb & (pct <= -cyb_th)) | (kcb & (pct <= -19.8))
    return int(zt.sum()), int(dt.sum())


def backfill_zt_est(start="20120101"):
    """S2.2-B: 从 tushare daily 估算涨停/跌停家数(2012~2019, 不覆盖已有tushare数据)"""
    import tushare_api
    if not tushare_api.has_token():
        print("[zt-est] 无 token, 跳过")
        return
    conn = connect()
    s = str(start)
    iso_start = s if "-" in s else f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    dates = trading_dates(conn, load_cfg()["index"]["primary"], start=iso_start)
    have = {r[0] for r in conn.execute(
        "SELECT date FROM mood_raw WHERE zt_count IS NOT NULL")}
    todo = [d for d in dates if d not in have]
    if not todo:
        print("[zt-est] 无缺失日期")
        return
    print(f"[zt-est] {len(todo)} 天 ({todo[0]} ~ {todo[-1]}), 预计 {len(todo)*0.7/60:.0f} 分钟")
    t0, empty, err_streak = time.time(), 0, 0
    for i, d in enumerate(todo, 1):
        try:
            df = tushare_api.call("daily", "ts_code,pct_chg", trade_date=d.replace("-", ""))
            err_streak = 0
            if df.empty:
                empty += 1
                if empty >= 5:
                    print("  ✗✗ 连续空数据, 中断")
                    break
                continue
            empty = 0
            zt, dt_ = _est_zt_count(df, d)
            if zt > 0 or dt_ > 0:
                upsert_mood(conn, d, zt_count=zt, dt_count=dt_, zt_source="est")
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {d}: {e}")
            err_streak += 1
            if err_streak >= 5:
                print("  ✗✗ 连续5次异常(多为网络), 中断")
                break
            time.sleep(2)
        if i % 50 == 0:
            conn.commit()
            print(f"  [{i}/{len(todo)}] {time.time()-t0:.0f}s")
    conn.commit()
    print(f"[zt-est] 完成 {time.time()-t0:.0f}s")


def fetch_breadth_today():
    """当日涨跌家数(乐咕口径, 可选; 历史序列无法获取, 仅最新一天)"""
    conn = connect()
    try:
        import akshare as ak
        df = ak.stock_market_activity_legu()
        kv = dict(zip(df.iloc[:, 0].astype(str), df.iloc[:, 1]))
        up, down, stat = kv.get("上涨"), kv.get("下跌"), kv.get("统计日期")
        if up is None or down is None or stat is None:
            print(f"[breadth] 字段不全, 跳过: {list(kv.items())[:6]}")
            return
        d = norm_date(stat)
        upsert_mood(conn, d, up_count=int(up), down_count=int(down))
        print(f"[breadth] {d} 上涨{int(up)} 下跌{int(down)}")
    except Exception as e:  # noqa: BLE001
        print(f"[breadth] 失败(不影响主流程, 未安装akshare也会跳过): {type(e).__name__}")


def breadth_from_tushare(start="20180102"):
    """S2.1-B: 从 tushare daily 回补涨跌家数历史(2018起)
    每日全市场~5000股的 pct_chg → 统计 >0(上涨)/<0(下跌)家数"""
    import tushare_api
    if not tushare_api.has_token():
        print("[breadth-ts] 无 token, 跳过")
        return
    conn = connect()
    s = str(start)
    iso_start = s if "-" in s else f"{s[:4]}-{s[4:6]}-{s[6:8]}"   # YYYYMMDD→ISO
    dates = trading_dates(conn, load_cfg()["index"]["primary"], start=iso_start)
    have = {r[0] for r in conn.execute(
        "SELECT date FROM mood_raw WHERE up_count IS NOT NULL")}
    todo = [d for d in dates if d not in have]
    if not todo:
        print("[breadth-ts] 无缺失日期")
        return
    print(f"[breadth-ts] {len(todo)} 天 ({todo[0]} ~ {todo[-1]}), 预计 {len(todo)*0.7/60:.0f} 分钟")
    t0, empty, err_streak = time.time(), 0, 0
    for i, d in enumerate(todo, 1):
        try:
            df = tushare_api.call("daily", "ts_code,pct_chg",
                             trade_date=d.replace("-", ""))
            err_streak = 0
            if df.empty:
                empty += 1
                if empty >= 5:
                    print("  ✗✗ 连续空数据, 中断")
                    break
                continue
            empty = 0
            pct = df["pct_chg"]
            up = int((pct > 0).sum())
            down = int((pct < 0).sum())
            if up > 0 or down > 0:
                upsert_mood(conn, d, up_count=up, down_count=down)
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {d}: {e}")
            err_streak += 1
            if err_streak >= 5:
                print("  ✗✗ 连续5次异常(多为网络), 中断")
                break
            time.sleep(2)
        if i % 50 == 0:
            conn.commit()
            print(f"  [{i}/{len(todo)}] {time.time()-t0:.0f}s")
    conn.commit()
    print(f"[breadth-ts] 完成 {time.time()-t0:.0f}s (空{empty})")


def fetch_breadth_today_from_tushare():
    """S2.1-B: 主链增量——当日涨跌家数(tushare daily, 1请求/日)"""
    try:
        import tushare_api
        if not tushare_api.has_token():
            return
        d = time.strftime("%Y%m%d")
        df = tushare_api.call("daily", "ts_code,pct_chg", trade_date=d)
        if df.empty:
            return
        pct = df["pct_chg"]
        up, down = int((pct > 0).sum()), int((pct < 0).sum())
        if up > 0 or down > 0:
            conn = connect()
            upsert_mood(conn, time.strftime("%Y-%m-%d"), up_count=up, down_count=down)
            print(f"[breadth-ts] 当日: 上涨{up} 下跌{down}")
    except Exception as e:  # noqa: BLE001
        print(f"[breadth-ts] 当日失败(不影响主流程): {type(e).__name__}")


def fetch_sectors():
    """板块数据底座(S5): 清单/增量日线/资金流/当日涨停行业聚合; 首次自动全量回补"""
    try:
        import sectors
        sectors.update_daily()
    except Exception as e:  # noqa: BLE001
        print(f"[sectors] 失败(不阻塞主链): {type(e).__name__}: {e}")


def fetch_calendar():
    """同步交易日历(tushare, 可选): 过去2年+未来6个月 → calendar 表

    D1-11 F2: 守卫批次写入 — 日期格式/is_open值域/批内重复/行数下限校验,
    不合格整批拒写(旧日历不动)。返回 True/False 供补全入口感知成败
    (主链每日调用忽略返回值, 行为不变)。
    """
    try:
        import tushare_api
        if not tushare_api.has_token():
            return True
        from datetime import date
        start = (date.today().replace(year=date.today().year - 2)).strftime("%Y%m%d")
        end = (date.today().replace(year=date.today().year + 1)).strftime("%Y1231")
        df = tushare_api.trade_cal(start, end)
        conn = connect()

        def _check(rows):
            ds = [r[0] for r in rows]
            if any((not str(d).isdigit()) or len(str(d)) != 8 for d in ds):
                return f"日期格式异常(需YYYYMMDD): {ds[:3]}"
            if any(r[1] not in (0, 1) for r in rows):
                return "is_open 超出 {0,1}"
            if len(set(ds)) != len(ds):
                return f"批内日期重复 {len(ds) - len(set(ds))} 行"
            if len(rows) < 400:                    # 3年自然日≈1095, 半截数据拒收
                return f"行数 {len(rows)} < 下限400(疑似半截响应)"

        from db import guarded_batch
        rows = [(r["cal_date"], int(r["is_open"]), r["pretrade_date"])
                for _, r in df.iterrows()]
        guarded_batch(
            conn,
            "INSERT INTO calendar(cal_date,is_open,pretrade_date) VALUES(?,?,?) "
            "ON CONFLICT(cal_date) DO UPDATE SET is_open=excluded.is_open,"
            "pretrade_date=excluded.pretrade_date",
            rows, label="calendar", check=_check)
        n_open = conn.execute("SELECT COUNT(*) FROM calendar WHERE is_open=1").fetchone()[0]
        print(f"[calendar] tushare 交易日历: {len(df)} 天({df['cal_date'].min()}~{df['cal_date'].max()}), 交易日{n_open}")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[calendar] 失败(不影响主流程, 旧日历保留): {type(e).__name__}: {e}")
        return False


def _recent_open_days(conn, n: int = 5) -> list:
    """截至最新指数日的最近N个交易日(ISO, 新→旧); 无日历时退化为仅最新指数日"""
    last = conn.execute("SELECT MAX(date) FROM index_daily").fetchone()[0]
    cap = ymd(last) if last else time.strftime("%Y%m%d")
    try:
        rows = conn.execute(
            "SELECT cal_date FROM calendar WHERE is_open=1 AND cal_date<=? "
            "ORDER BY cal_date DESC LIMIT ?", (cap, int(n))).fetchall()
        return [norm_date(r[0]) for r in rows]
    except sqlite3.Error:
        return [last] if last else []


def fetch_tushare_mood_today():
    """tushare 涨停结构(主链内): 回看最近交易日, 补上尚无板块聚合的日子。

    D1-33: 原按墙上时钟"今天"查询 — tushare 当日名单盘后晚间才发布(16:35
    定时链恒查空), 且午夜后/周末运行查的是未开盘日 → 定时路径从未写入,
    sector_pool_stat 每个交易日都成缺口, 只能靠手动回补。现回看最近5个
    交易日(新→旧), 源端未出数的日子留待下次链路。
    口径与 backfill_tushare 一致(不覆盖已有THS段): THS 已提供涨停结构的
    日子只补 tushare 专有列(炸板家数)与板块聚合。原"统一为tushare"仅当
    链路恰在晚间运行才发生(近16个交易日仅3天被覆盖) — 同一序列的处理
    方式随运行时刻而变且历史分被回改(实测两口径同日差异很小: 116/118)。
    失败不影响 THS 主源。"""
    conn = None
    try:
        import tushare_api
        if not tushare_api.has_token():
            return
        import pandas as pd
        conn = connect()
        days = _recent_open_days(conn, 5)
        if not days:
            return
        have_pool = {r[0] for r in conn.execute(
            "SELECT DISTINCT date FROM sector_pool_stat WHERE date>=?",
            (days[-1],)).fetchall()}
        todo = [d for d in days if d not in have_pool]
        if not todo:
            return
        import sectors as _sec
        empty = 0
        for iso in todo:                            # 新→旧
            if _today_unsettled(iso):
                print(f"[ts-mood] {iso}: 交易时段内名单未定型, 不写入(留待盘后更新链)")
                continue
            df = tushare_api.limit_list_d(ymd(iso))
            if df is None or df.empty:
                empty += 1
                print(f"[ts-mood] {iso}: tushare名单未出数(盘后晚间发布, 留待下次更新链)")
                if empty >= 2:
                    break
                continue
            empty = 0
            u = df[df["limit"] == "U"]
            dn = df[df["limit"] == "D"]
            z = df[df["limit"] == "Z"]
            lb = pd.to_numeric(u.get("limit_times"), errors="coerce")
            lb2 = int((lb >= 2).sum()) if len(lb) else 0
            zt, zb = len(u), len(z)
            ths = conn.execute("SELECT zt_count FROM mood_raw WHERE date=?",
                               (iso,)).fetchone()
            if ths and ths[0] is not None:
                upsert_mood(conn, iso, zb_count=zb)      # THS已有 → 只补专有列
            else:
                prev = conn.execute(
                    "SELECT zt_count FROM mood_raw WHERE date<? AND zt_count IS NOT NULL "
                    "ORDER BY date DESC LIMIT 1", (iso,)).fetchone()
                upsert_mood(conn, iso, zt_count=zt, dt_count=len(dn), zb_count=zb,
                            zb_rate=round(zb / (zt + zb) * 100, 1) if (zt + zb) else 0.0,
                            lb_max=int(lb.max()) if lb.notna().any() else 0,
                            lb2_count=lb2,
                            jl_rate=round(lb2 / prev[0] * 100, 1) if prev and prev[0] else None,
                            yzt_count=prev[0] if prev else None)
            # 板块聚合(tushare industry)
            ind = {}

            def b(n):
                return ind.setdefault(n, {"zt": 0, "dt": 0, "zb": 0, "lb_max": 0, "lb2": 0})
            for _, r in u.iterrows():
                n = r.get("industry")
                if isinstance(n, str) and n:
                    lv = r.get("limit_times")
                    lv = float(lv) if lv == lv else 0
                    bb = b(n)
                    bb["zt"] += 1
                    bb["lb_max"] = max(bb["lb_max"], int(lv))
                    if lv >= 2:
                        bb["lb2"] += 1
            for _, r in dn.iterrows():
                n = r.get("industry")
                if isinstance(n, str) and n:
                    b(n)["dt"] += 1
            for _, r in z.iterrows():
                n = r.get("industry")
                if isinstance(n, str) and n:
                    b(n)["zb"] += 1
            _sec._write_pool_agg(conn, iso, ind)
            conn.commit()
            print(f"[ts-mood] {iso} tushare口径: zt={zt} dt={len(dn)} zb={zb} 行业{len(ind)}")
        conn.commit()
        _sec.remap_pending(conn)
    except Exception as e:  # noqa: BLE001
        print(f"[ts-mood] 失败(不影响主流程): {type(e).__name__}: {e}")
    finally:
        if conn is not None:
            conn.close()


def _shift_ymd(iso: str, days: int) -> str:
    from datetime import date, timedelta
    y, m, d = map(int, iso.split("-"))
    return (date(y, m, d) + timedelta(days=days)).strftime("%Y%m%d")


def _pull_margin(conn, start_ymd: str, end_ymd: str) -> int:
    """分页拉取[start,end]两融汇总(三所明细groupby求和)并守卫写入, 幂等upsert"""
    import re as _re
    from db import guarded_batch, all_checks, chk_unique
    import tushare_api
    _iso_re = _re.compile(r"^\d{4}-\d{2}-\d{2}$")
    total = 0
    while start_ymd <= end_ymd:
        df = tushare_api.margin(start_ymd, end_ymd)
        if df.empty:
            break
        mrows = []
        fresh = {}
        for d, g in df.groupby("trade_date"):
            iso = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
            tot = g.sum(numeric_only=True)
            sse = g[g["exchange_id"] == "SSE"]["rzrqye"].sum()
            szse = g[g["exchange_id"] == "SZSE"]["rzrqye"].sum()
            # 两融完整性守卫: 任一所缺(源端延迟) → 不写半截数据
            # (实测11-13仅SSE=1.19万亿入库, 缺SZSE≈1.1万亿 → 图表腰斩;
            # 下轮3日重叠回看自动补齐全值; 双向防: SSE有SZSE缺 / 反向亦跳)
            if (sse or szse) and not (sse and szse):
                continue
            fresh[iso] = (iso, float(tot["rzye"]), float(tot["rzmre"]),
                          float(tot["rqye"]), float(tot["rzrqye"]),
                          float(sse) if sse else None, float(szse) if szse else None)
        # D1-14r: 源端退化保护 — 重叠窗口幂等覆盖的前提是新值不差于旧值;
        # 若源端某日暂时缺深市/北交所行(如2026-10-23), 用单所合计覆盖完整
        # 三所值=好数据被降级。新值NULL多于库存的日期跳过不覆盖。
        if fresh:
            ph = ",".join("?" * len(fresh))
            stored = {r[0]: r for r in conn.execute(
                "SELECT date, rzye, rzmre, rqye, rzrqye, sse_rzrqye, szse_rzrqye "
                f"FROM margin_daily WHERE date IN ({ph})", list(fresh))}

            def _n_ok(row):
                return sum(v is not None for v in row[1:])
            mrows = [row for d, row in fresh.items()
                     if d not in stored or _n_ok(row) >= _n_ok(stored[d])]
        if mrows:
            # D1-12 F2: 守卫批次 — 日期ISO且落在分页窗口内(防错位/脏行), 单事务零污染
            guarded_batch(
                conn,
                "INSERT INTO margin_daily(date,rzye,rzmre,rqye,rzrqye,sse_rzrqye,szse_rzrqye) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(date) DO UPDATE SET "
                "rzye=excluded.rzye,rzmre=excluded.rzmre,rqye=excluded.rqye,"
                "rzrqye=excluded.rzrqye,sse_rzrqye=excluded.sse_rzrqye,szse_rzrqye=excluded.szse_rzrqye",
                mrows, label=f"margin {start_ymd}~{end_ymd}",
                check=all_checks(
                    chk_unique(0),
                    lambda rs: None if all(
                        _iso_re.match(r[0]) and start_ymd <= r[0].replace("-", "") <= end_ymd
                        for r in rs) else f"日期格式/窗口越界(应 {start_ymd}~{end_ymd})"))
        total += len(mrows)
        last_d = df["trade_date"].max()
        if last_d >= end_ymd:
            break
        start_ymd = _shift_ymd(f"{last_d[:4]}-{last_d[4:6]}-{last_d[6:8]}", 1)   # 分页续拉
    return total


def fetch_margin():
    """融资融券汇总(tushare, 可选): 增量(回看3天重叠) → margin_daily

    D1-14 H2: 增量起点从"最后日期+1"改为回看3天 — 深市/北交所当日数据
    延迟发布, 起点跳过会让当天只落沪市行成为永久缺口(2026-10-23即中招);
    upsert幂等覆盖, 重叠窗口自动补齐延迟行。"""
    try:
        import tushare_api
        if not tushare_api.has_token():
            return
        conn = connect()
        last = conn.execute("SELECT MAX(date) FROM margin_daily").fetchone()[0]
        start = _shift_ymd(last, -3) if last else "20100331"   # 首装直接全史(2010-03-31起)
        today = time.strftime("%Y%m%d")
        total = _pull_margin(conn, start, today)
        print(f"[margin] 两融汇总: 本次写入 {total} 日")
    except Exception as e:  # noqa: BLE001
        print(f"[margin] 失败(不影响主流程): {type(e).__name__}: {e}")


def backfill_margin(start="20100331") -> bool:
    """D1-14 H2: 回补 [start, 库内最早日-1] + **近端缺口段 [库内最晚+1, 今天]**。
    D1-21: 原仅"补更早段"对近端缺口(体检修复链的主场景)是死路 — 体检
    修复全部缺口的定向补全直达此函数; 两段各自独立, 中段历史洞由全量重拉兜底。"""
    import tushare_api
    if not tushare_api.has_token():
        print("[margin-hist] 无 tushare token, 跳过")
        return True
    conn = connect()
    iso = norm_date(str(start)).replace("-", "")
    today = time.strftime("%Y%m%d")
    first, last = conn.execute("SELECT MIN(date), MAX(date) FROM margin_daily").fetchone()
    t0, total = time.time(), 0
    end = _shift_ymd(first, -1) if first else today
    if end >= iso:
        print(f"[margin-hist] 更早段 {iso} ~ {end}")
        total += _pull_margin(conn, iso, end)
    else:
        print(f"[margin-hist] 无更早段可补 (库内最早 {first})")
    # D1-21: 近端段 — 源端T+1延迟/更新失败留下的最近缺口
    last = conn.execute("SELECT MAX(date) FROM margin_daily").fetchone()[0]
    rec_from = _shift_ymd(last, 1) if last else today
    if rec_from <= today:
        print(f"[margin-hist] 近端段 {rec_from} ~ {today}")
        total += _pull_margin(conn, rec_from, today)
    conn.close()
    print(f"[margin-hist] 结束 {time.time()-t0:.0f}s, 写入 {total} 日")
    return True


def backfill_tushare(start: str = "20200102"):
    """tushare limit_list_d 历史回补(2020年起):
    mood_raw 涨停结构(不覆盖已有THS段) + sector_pool_stat 行业聚合(@名落库, 自动remap)"""
    import tushare_api
    if not tushare_api.has_token():
        print("[ts-backfill] 无 token, 跳过")
        return
    conn = connect()
    cfg = load_cfg()
    s = str(start)
    iso_start = s if "-" in s else f"{s[:4]}-{s[4:6]}-{s[6:8]}"   # 支持 YYYYMMDD/ISO
    dates = trading_dates(conn, cfg["index"]["primary"], start=iso_start)
    have_mood = {r[0] for r in conn.execute(
        "SELECT date FROM mood_raw WHERE zt_count IS NOT NULL")}
    have_pool = {r[0] for r in conn.execute("SELECT DISTINCT date FROM sector_pool_stat")}
    todo = [d for d in dates if d not in have_mood or d not in have_pool]
    if not todo:
        print("[ts-backfill] 无缺失日期")
        return
    print(f"[ts-backfill] {len(todo)} 天 ({todo[0]} ~ {todo[-1]}), 预计 {len(todo) * 0.8 / 60:.0f} 分钟")
    import sectors as _sec
    import pandas as pd
    empty, prev_u, t0, err_streak = 0, None, time.time(), 0
    for i, d in enumerate(todo, 1):
        try:
            df = tushare_api.limit_list_d(d.replace("-", ""))
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {d}: {e}")
            err_streak += 1
            if err_streak >= 5:
                print("  ✗✗ 连续5次异常(多为网络), 中断")
                break
            time.sleep(2)
            continue
        err_streak = 0
        if df.empty:
            empty += 1
            if empty >= 5:
                print("  ✗✗ 连续5天空数据(超出tushare历史), 中断")
                break
            continue
        empty = 0
        u = df[df["limit"] == "U"]
        dn = df[df["limit"] == "D"]
        z = df[df["limit"] == "Z"]

        if d not in have_mood:
            zt, dt_n, zb = len(u), len(dn), len(z)
            lb = pd.to_numeric(u.get("limit_times"), errors="coerce")
            lb_max = int(lb.max()) if lb.notna().any() else 0
            lb2 = int((lb >= 2).sum()) if len(lb) else 0
            zb_rate = round(zb / (zt + zb) * 100, 1) if (zt + zb) else 0.0
            jl = round(lb2 / prev_u * 100, 1) if prev_u else None
            upsert_mood(conn, d, zt_count=zt, dt_count=dt_n, zb_count=zb,
                        zb_rate=zb_rate, lb_max=lb_max, lb2_count=lb2,
                        jl_rate=jl, yzt_count=prev_u)
        if d not in have_pool:
            def b(n):
                return ind.setdefault(n, {"zt": 0, "dt": 0, "zb": 0, "lb_max": 0, "lb2": 0})
            ind = {}
            for _, r in u.iterrows():
                if not r.get("industry"):
                    continue
                lv = r.get("limit_times")
                lv = float(lv) if lv == lv else 0
                bb = b(r["industry"])
                bb["zt"] += 1
                bb["lb_max"] = max(bb["lb_max"], int(lv))
                if lv >= 2:
                    bb["lb2"] += 1
            for _, r in dn.iterrows():
                if r.get("industry"):
                    b(r["industry"])["dt"] += 1
            for _, r in z.iterrows():
                if r.get("industry"):
                    b(r["industry"])["zb"] += 1
            _sec._write_pool_agg(conn, d, ind)
            conn.commit()     # 每天写完就提交: 下一天还要调接口, 写锁不能横跨接口调用(tests/test_db_lock_across_io.py)
        prev_u = len(u)
        if i % 30 == 0:
            conn.commit()
            print(f"  [{i}/{len(todo)}] {time.time()-t0:.0f}s 最新 {d}")
    conn.commit()
    _sec.remap_pending(conn)
    print(f"[ts-backfill] 完成 {time.time()-t0:.0f}s")


def fetch_sw_daily(lookback=10):
    """D1-9#5: SW底座每日增量 — raw/pool/breadth/fflow/等权指数 近N日刷新
    (幂等: 各步按已有日/整年覆盖); 失败不阻塞主链。"""
    import time as _t
    from datetime import date, timedelta
    start = (date.today() - timedelta(days=lookback)).strftime("%Y%m%d")
    for name, fn in (("raw", lambda: __import__("raw_daily").backfill(start)),
                     ("breadth", lambda: __import__("raw_daily").agg(start)),
                     ("pool-est", lambda: __import__("sw_pool").build(start)),
                     ("pool-official", lambda: __import__("sw_pool").overlay(start)),
                     ("fflow", lambda: __import__("sw_fflow").backfill(start)
                      and __import__("sw_fflow").agg(start)),
                     # MI-1: 板块级日表(沪/深/创业板/科创板的广度与强弱势结构), 指数情绪分的板块输入。
                     # 排在个股资金流入库之后: 表里的主力净流入要用当天的资金流, 排在它前面的话当天只能留空
                     # (11-28 实测: 那时写成 0, 页面上最新一天是"+0.0", 要等第二天的回看才自愈)
                     ("boards", lambda: __import__("boards").build(start)),
                     ("sic", lambda: __import__("sw_index_comp").build(start)),
                     # D1-24a: 官方日线增量(无ts_code全指单call) — 此前夜间
                     # 链不刷sw_daily, 近端缺口只能手工
                     ("bars", lambda: __import__("sw_bars").refresh())):
        try:
            t0 = _t.time()
            ok = fn()
            print(f"[sw-daily] {name}: {'✓' if ok else '✗'} ({_t.time()-t0:.0f}s)")
        except Exception as e:  # noqa: BLE001
            print(f"[sw-daily] {name}: 失败(不阻塞) {type(e).__name__}: {e}")
    return True


def backfill_sw_daily(start="19990101"):
    """D1-6 P4 + D1-24a: 先增量refresh(近端缺口 — backfill的7日豁免会
    跳过体检所报的近端缺日), 再全史backfill(深缺口; 幂等)"""
    import sw_bars
    sw_bars.refresh()
    return sw_bars.backfill(start)


def backfill_sw_fflow(start="20070101"):
    """D1-6 P3: 主力资金流(SW层级, 2007+) — sw_fflow.run"""
    import sw_fflow
    return sw_fflow.run(start)


def backfill_sw_pool(start="20050101"):
    """D1-6 P2: 涨停结构(SW层级+全市场est2段) — sw_pool.run"""
    import sw_pool
    return sw_pool.run(start)


def backfill_sw_breadth(start="20050101"):
    """D1-6 P1: 板块涨跌家数(SW层级) — raw_daily.run(raw回补+聚合)"""
    import raw_daily
    return raw_daily.run(start)


def backfill_sector_history(start="20120101"):
    """D1-5: 板块日线历史回补(东财beg参数). 幂等: 只补早于现有最早日的增量段;
    板块已有数据早于等于start则跳过请求. 熔断: 连续10次失败(push2his限流) /
    连续5次网络异常快速失败. [i/N]进度兼容D1-4运行态解析."""
    import sectors as _sec
    conn = connect()
    codes = _sec._enabled_industries(conn)
    if not codes:
        print("[sec-hist] 无启用板块, 先刷新清单")
        return True
    iso_want = norm_date(start)
    todo = []
    for c in codes:
        first = conn.execute("SELECT MIN(date) FROM sector_daily WHERE code=?",
                             (c,)).fetchone()[0]
        if not first or first > iso_want:
            todo.append(c)
    print(f"[sec-hist] {len(todo)}/{len(codes)} 板块需回补至 {iso_want} 前"
          f" (beg={ymd(iso_want)})")
    if not todo:
        return True
    t0, fails, err_streak = time.time(), 0, 0
    for i, code in enumerate(todo, 1):
        try:
            df = em_api.sector_kline(code, beg=ymd(iso_want))
            err_streak = 0
            if not df.empty:
                _sec._upsert_bars(conn, code, df)
                fails = 0
            else:
                fails += 1
        except Exception as e:  # noqa: BLE001
            fails += 1
            err_streak += 1
            if fails == 1:
                print(f"  ✗ {code}: {e}")
            if err_streak >= 5:
                print("  ✗✗ 连续5次异常(多为网络), 中断")
                break
        if fails >= 10:
            print("  ✗✗ 连续10次失败(push2his可能限流), 中断; 稍后重跑续传")
            break
        time.sleep(_sec.SLEEP)
        if i % 25 == 0:
            conn.commit()
            print(f"  [{i}/{len(todo)}] {time.time()-t0:.0f}s")
    conn.commit()
    lo = conn.execute("SELECT MIN(date) FROM sector_daily").fetchone()[0]
    print(f"[sec-hist] 结束 {time.time()-t0:.0f}s, sector_daily 最早 {lo}")
    return True


# ---------------------------------------------------------------- D1-2: 统一补全入口

# 数据集 → 额外pre快照资产(修复写入非sentiment.db的库时, 该库也要有回滚保护)
_PRE_BACKFILL_ASSETS = {"stock_daily": ("stock",), "stock_hist": ("stock",), "macro_hist": ("macro",)}

# dataset: (标签, [(表, 计数列None=全行, 日期列[, 库别名])], 执行函数(start), 默认起始日)
# 增量度量=执行前后按日计数差集, 不改既有回补函数内部; 重复执行幂等(函数自身跳过已有日期)
# 目标的第 4 个元素是库别名: macro = macro.db(宏观策略页的宏观序列); 不写 = 行情库 sentiment.db
BACKFILLS = {
    "zt_est": ("涨停家数·估算回补(2012-2019)", [("mood_raw", "zt_count", "date")],
               lambda start: backfill_zt_est(start), "20120101"),
    "zt_ts": ("涨停结构·tushare回补(2020起)",
              [("mood_raw", "zt_count", "date"), ("sector_pool_stat", None, "date")],
              lambda start: backfill_tushare(start), "20200102"),
    "breadth": ("涨跌家数·tushare回补(2018起)", [("mood_raw", "up_count", "date")],
                lambda start: breadth_from_tushare(start), "20180102"),
    "calendar": ("交易日历·刷新", [("calendar", None, "cal_date")],
                 lambda start: fetch_calendar(), "20240101"),
    "sector_history": ("板块日线·历史回补(东财, 目标2012起)",
                       [("sector_daily", None, "date")],
                       lambda start: backfill_sector_history(start), "20120101"),
    "dc_daily": ("板块日线·tushare近端回补(推荐, 免东财限流)",
                 [("sector_daily", "close", "date"), ("sector_daily", "up_count", "date")],
                 lambda start: __import__("fetch_dc").run(start), "20260901"),
    "dc_fflow": ("板块资金流·tushare回补(2023-09起)",
                 [("sector_fundflow", None, "date")],
                 lambda start: __import__("fetch_dc").backfill_fflow_dc(start), "20230901"),
    "index_val": ("指数估值PE/PB回补(2014-06起, 含深证成指)",
                  [("index_val_daily", None, "date")],
                  lambda start: __import__("fetch_val").run(start), "20140601"),
    # MI-1: 情绪图多指数 — 三个指数的日线 / 板块级日表
    "index_extra": ("指数日线·深证成指/创业板指/科创50(2004起, tushare)",
                    [("index_daily", None, "date")],
                    lambda start: fetch_index_extra(start=start), "20040101"),
    "board_daily": ("板块广度与结构·沪/深/创业板/科创板(2005起)",
                    [("board_daily", None, "date")],
                    lambda start: __import__("boards").build(start), "20050101"),
    # MI-4: 情绪图副图的两份数据 — 板块两融余额(创业板 / 科创板)、指数成分股快照与由它算出的成分股广度
    "board_margin": ("板块两融余额·创业板/科创板(2013起, tushare个股明细聚合)",
                     [("board_margin", None, "date")],
                     lambda start: __import__("board_margin").backfill(start), "20130131"),
    "index_weight": ("指数成分股·月度快照(深证成指/创业板指/科创50, tushare)",
                     [("index_weight", None, "trade_date")],
                     lambda start: __import__("index_breadth").fetch_run(start), "20100101"),
    "index_breadth": ("成分股广度·上涨占比/站上20日线占比(2010起, 个股日线聚合)",
                      [("index_breadth", None, "date")],
                      lambda start: __import__("index_breadth").build_run(start), "20100101"),
    "margin_hist": ("两融余额历史回补(2010-03起)",
                    [("margin_daily", None, "date")],
                    lambda start: backfill_margin(start), "20100331"),
    "etf_daily": ("宽基ETF日线回补(2005-02起, 国家队8只+深成指ETF)",
                  [("etf_daily", None, "date")],
                  lambda start: __import__("fetch_etf").run(start), "20050223"),
    "etf_flow": ("宽基ETF份额·净流入历史回补(fund_share全史, 按年分块控频)",
                 [("etf_share", None, "trade_date")],
                 lambda start: __import__("fetch_etf_flow").backfill(start), "20060101"),
    "mkt_val": ("全A/宽基估值回补(2010起, 自算整体法)",
                [("mkt_val_daily", None, "date")],
                lambda start: __import__("fetch_mktval").run(start), "20100101"),
    "stock_daily": ("个股数据·自选池日增(日线/两融/估值/事件增量)",
                    [],   # stock.db独立库, 不走sentiment.db缺口检测
                    lambda start: __import__("fetch_stock").refresh_daily(), "20180601"),
    "stock_hist": ("个股数据·自选池全量补全(含财务/股东/解禁全史)",
                   [],
                   lambda start: __import__("fetch_stock").run_nightly(weekly=True), "20050101"),
    "news_fetch": ("宏观新闻抓取·major_news回补(2018起)+em快讯增量",
                   [("news_raw", None, "pub_time")],
                   lambda start: __import__("fetch_news").run(start), "20180601"),
    "float_hist": ("月度解禁·share_float回补(2006起, 公告月拉取解禁月分桶)",
                   [("float_month", None, "month")],
                   lambda start: __import__("fetch_float").run(start), "20060101"),
    # 宏观策略页: 利率 / 汇率 / 货币 / 物价 / 景气度 / GDP / 海外市场 — 存在 macro.db 的 macro_data, 不进评分。
    # 计数也在 macro.db 里做(第 4 个元素 macro); 更新链每天日增, 这里是全量重拉
    "macro_hist": ("宏观数据·利率/汇率/货币/物价/景气/GDP/海外(2005起, tushare+东财)",
                   [("macro_data", None, "date", "macro")],
                   lambda start: __import__("fetch_macro").backfill(start), "20050101"),
    "sw_breadth": ("板块涨跌家数·SW层级(2005起)", [("sw_breadth", None, "date")],
                   lambda start: backfill_sw_breadth(start), "20050101"),
    "sw_pool": ("涨停结构·SW层级(2005起, 含全市场段)", [("sw_pool", None, "date"),
              ("mood_raw", "zt_count", "date")],
              lambda start: backfill_sw_pool(start), "20050101"),
    "sw_fflow": ("主力资金流·SW层级(2007起)", [("sw_fflow", None, "date")],
              lambda start: backfill_sw_fflow(start), "20070101"),
    "sw_daily": ("SW行业指数日线(官方~2012-08起)", [("sw_daily", None, "date")],
              lambda start: backfill_sw_daily(start), "19990101"),
}


def _count_by_date(conn, table, col, date_col) -> dict:
    q = f"SELECT {date_col}, COUNT(*) FROM {table}"
    if col:
        q += f" WHERE {col} IS NOT NULL"
    q += " GROUP BY 1"
    try:
        return dict(conn.execute(q).fetchall())
    except sqlite3.Error:
        return {}                    # 表未建(首次补全, fn执行时才建表) → 视为空


def _count_targets(targets: dict) -> dict:
    """各目标当前的按日行数 {key: {日期: 行数}}。

    targets: {key: (表, 计数列, 日期列[, 库别名])}; 库别名 macro = macro.db(宏观策略页的宏观序列), 不写 = 行情库。
    取完数连接全部关掉: 补全函数跑起来之后手里不能留着连接。"""
    out, conns = {}, {}
    try:
        for key, target in targets.items():
            alias = target[3] if len(target) > 3 else ""
            if alias not in conns:
                conns[alias] = (__import__("fetch_macro").connect() if alias == "macro" else connect())
            out[key] = _count_by_date(conns[alias], *target[:3])
    finally:
        for c in conns.values():
            c.close()
    return out


def run_backfill(dataset, start=None) -> dict:
    """统一补全: 前置快照 → 执行 → 逐日增量度量 → 结构化结果(服务端落 data_backfill_log)

    start 省略时用该数据集的默认起始日(zt_est 2012/breadth 2018/zt_ts 2020)。
    目标全在别的库里的数据集(宏观序列)只给那个库留快照, 不为一份数据都没变的行情库做 1.4GB 的快照。
    """
    t0 = time.time()
    spec = BACKFILLS.get(dataset)
    if not spec:
        return {"dataset": dataset, "label": "", "status": "fail",
                "error": f"未知数据集: {dataset}", "days": [], "rows_written": 0,
                "scanned": 0, "date_from": None, "date_to": None, "duration_s": 0}
    label, targets, fn, def_start = spec
    iso_start = norm_date(start or def_start)
    outside = [len(t) > 3 for t in targets]
    assets = ([] if targets and all(outside) else ["sentiment"])
    try:
        from backup import snapshot
        for asset in assets + list(_PRE_BACKFILL_ASSETS.get(dataset, ())):
            snapshot(asset, "pre-backfill")
    except Exception as e:  # noqa: BLE001
        print(f"[backfill] pre-backfill快照失败(继续): {e}")
    keys = {(t[0], t[1], t[2]): t for t in targets}
    pre = _count_targets(keys)
    err = None
    try:
        ret = fn(ymd(iso_start))
        if ret is False:            # 执行函数自报失败(内部吞错型, 如 calendar 网络失败)
            err = "执行函数自报失败(详见任务日志)"
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        print(f"[backfill] ✗ 执行异常: {err}")
    post = _count_targets(keys)
    per_day = {}
    horizon = None
    for key, target in keys.items():
        counts = post.get(key) or {}
        if counts:
            mx = max(counts)
            horizon = mx if horizon is None or mx > horizon else horizon
        for d, n in counts.items():
            delta = n - pre.get(key, {}).get(d, 0)
            if delta > 0:
                per_day[d] = per_day.get(d, 0) + delta
    # D1-19 P4b: 扫描日数 = [start, min(数据末日, 今天)]内交易日(回补实际
    # 走过的窗口, 与"新增日"分离 — 幂等空跑不再被误读为补了全史;
    # today上限: calendar类target数据末日是2027(未来日历日不计入扫描)
    # 目标不在行情库里的数据集(宏观序列)不走 A 股交易日历: 同一段窗口按自然日数算。算不出来一律记 0
    # (形似日期的非法起点, 如月 13 — 那时补全已经跑完, 回执不能因为一个说明性的数字而丢)
    scanned = 0
    if horizon:
        conn = None
        try:
            cap = min(horizon, time.strftime("%Y-%m-%d"))
            if targets and all(outside):
                scanned = max(0, (date.fromisoformat(cap) - date.fromisoformat(iso_start)).days + 1)
            else:
                conn = connect()
                tds = trading_dates(conn, load_cfg()["index"]["primary"], start=iso_start)
                scanned = sum(1 for d in tds if d <= cap)
        except Exception:  # noqa: BLE001
            scanned = 0
        finally:
            if conn is not None:
                conn.close()
    days = [{"date": d, "rows": n} for d, n in sorted(per_day.items())]
    return {"dataset": dataset, "label": label,
            "status": "fail" if err else "ok",
            "date_from": days[0]["date"] if days else iso_start,
            "date_to": days[-1]["date"] if days else iso_start,
            "rows_written": sum(n for n in per_day.values()),
            "days": days, "scanned": scanned,
            "duration_s": round(time.time() - t0, 1), "error": err}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=None, help="池回补起始日 YYYYMMDD (默认取 config pool_start)")
    ap.add_argument("--end", default=None, help="池回补结束日 YYYYMMDD (默认今天)")
    ap.add_argument("--index-start", default=None, help="指数起始日 (默认取 config index_start)")
    ap.add_argument("--force", action="store_true", help="忽略断点重新抓池")
    ap.add_argument("--no-breadth", action="store_true", help="跳过当日涨跌家数")
    ap.add_argument("--no-sectors", action="store_true", help="跳过板块数据(S5)")
    ap.add_argument("--ts-backfill", nargs="?", const="20200102", metavar="START",
                    help="tushare历史回补(涨跌停→mood_raw+板块聚合), 默认20200102起")
    ap.add_argument("--breadth-backfill", nargs="?", const="20180102", metavar="START",
                    help="涨跌家数历史回补(tushare daily_basic), 默认20180102起")
    ap.add_argument("--zt-est-backfill", nargs="?", const="20120101", metavar="START",
                    help="涨停/跌停家数估算回补(daily pct_chg), 默认20120101起")
    ap.add_argument("--backfill", metavar="DATASET",
                    help="D1-2 只跑数据补全(不走常规抓取链): " + "|".join(BACKFILLS))
    args = ap.parse_args()

    if args.backfill:
        r = run_backfill(args.backfill, args.start)   # start空 → 数据集默认起始日
        print("@@BACKFILL@@ " + json.dumps(r, ensure_ascii=False))
        return

    cfg = load_cfg()
    fetch_index(cfg, args.index_start or cfg["index_start"])
    try:                                  # MI-1: 情绪图多指数的三个指数日线(可选链, 失败不影响主流程)
        fetch_index_extra(cfg)
    except Exception as e:                # noqa: BLE001
        print(f"[index-extra] 挂载异常(跳过): {type(e).__name__}: {e}")

    conn = connect()
    start = args.start or cfg["pool_start"]
    start = f"{start[:4]}-{start[4:6]}-{start[6:8]}"
    end = args.end
    end = f"{end[:4]}-{end[4:6]}-{end[6:8]}" if end else None
    dates = trading_dates(conn, cfg["index"]["primary"], start=start, end=end)
    fetch_pools(cfg, dates, force=args.force)
    if not args.no_breadth:
        fetch_breadth_today()
        fetch_breadth_today_from_tushare()
    if not args.no_sectors:
        fetch_sectors()
    fetch_calendar()
    fetch_margin()
    try:                                  # D1-14 H1: 指数估值日增(可选链, 失败不影响主流程)
        import fetch_val
        fetch_val.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[val] 挂载异常(跳过): {type(e).__name__}: {e}")
    try:                                  # D1-14 H3: 宽基ETF日增(可选链, 失败不影响主流程)
        import fetch_etf
        fetch_etf.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[etf] 挂载异常(跳过): {type(e).__name__}: {e}")
    try:                                  # D1-15 I1: 全A/宽基估值聚合日增
        import fetch_mktval
        fetch_mktval.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[mktval] 挂载异常(跳过): {type(e).__name__}: {e}")
    try:                                  # D1-20: 近6+未来4月解禁滚动修订
        import fetch_float
        fetch_float.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[float] 挂载异常(跳过): {type(e).__name__}: {e}")
    try:                                  # 宏观策略页: 利率 / 汇率 / 货币 / 物价 / 景气度 / GDP / 海外市场(不进评分)
        import fetch_macro                # 日增约 17 次取数; 单个数据源失败只记日志(见它自己打的 [macro] 那一行)
        fetch_macro.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[macro] 挂载异常(跳过): {type(e).__name__}: {e}")
    try:                                  # C1: ETF份额日增(净流入/流出数据源)
        import fetch_etf_flow
        fetch_etf_flow.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[etf_flow] 挂载异常(跳过): {type(e).__name__}: {e}")
    try:                                  # D1-28 N1+N4: 新闻日增+自动AI分析
        import fetch_news                                  # backfill=False: 修复链
        fetch_news.refresh(backfill=False)                 # 不做渐进回补(留给晚间驱动)
        import analyze_news
        analyze_news.auto_analyze()
    except Exception as e:  # noqa: BLE001
        print(f"[news] 挂载异常(跳过): {type(e).__name__}: {e}")
    fetch_tushare_mood_today()
    fetch_sw_daily()
    try:                                  # MI-4: 板块两融余额(创业板 / 科创板, 情绪图副图; 不进评分)
        import board_margin
        board_margin.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[board-margin] 挂载异常(跳过): {type(e).__name__}: {e}")
    try:                                  # MI-4: 指数成分股快照 + 成分股广度(个股日线入库之后再算)
        import index_breadth
        index_breadth.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[index-breadth] 挂载异常(跳过): {type(e).__name__}: {e}")
    if args.ts_backfill:
        backfill_tushare(args.ts_backfill)
    if args.breadth_backfill:
        breadth_from_tushare(args.breadth_backfill)
    if args.zt_est_backfill:
        backfill_zt_est(args.zt_est_backfill)


if __name__ == "__main__":
    main()
