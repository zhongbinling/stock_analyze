# -*- coding: utf-8 -*-
"""D1-17 R3+R4: 实时行情采集 — 独立库 realtime.db, rt_day 按天一行

轮询线程: 交易时段判定 → 快照采样(量价+实时情绪分+ETF合计) → 内存缓冲
→ 当日行 upsert。页面/回看 API 的数据源。独立于核心库: 不写 sentiment.db
(只读), 备份矩阵注册后自动纳入日/周/手动备份。
"""
import json
import math
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

RT_DB = CORE / "data" / "realtime.db"

_state = {"date": None, "samples": [], "updated_at": None}
_lock = threading.Lock()
_thread = None
INTERVAL_S = 15                      # 采样间隔(秒), 盘中档


def _now() -> datetime:
    """现在的时刻。单独成一个函数: 用例里拨得动它(接口的「距现在几秒」「缓存过了没有」都按它算)"""
    return datetime.now()


_etf_list_cache = {}


def _etf_list() -> tuple:
    """页面上的「宽基 ETF」是哪几只 → ((腾讯行情的写法, 行情库里的写法), …), 就是行情库国家队口径的那 8 只
    (core/fetch_etf.ETF_INDEXES)。采样(当日累计)、分钟形态、昨日曲线、昨日总量(etf_daily 的合计)全都从这一处来。
    以前 rt.py 里写死的是另一组 8 只(深证100ETF / 嘉实300 / 创业板50 在里面, 易方达300 / 华夏300 / 科创50ETF 不在):
    12-04 当日采到 581 亿, 比的「昨日总量」却是另一组的合计(308 亿), 「达成昨日 189%」比的不是同一组东西
    (12-06 实测: 这 8 只一次请求取齐, 合计 743.5 亿 = etf_daily 这 8 只的合计)。
    清单取不到(core 里的模块导不进来) → 空元组: ETF 那几项不给数, 不退回别的一组"""
    if "v" not in _etf_list_cache:
        try:
            import fetch_etf
            _etf_list_cache["v"] = tuple(sorted((f"{c[-2:].lower()}{c[:6]}", c) for c in fetch_etf.ETF_INDEXES))
        except Exception:                              # noqa: BLE001
            return ()
    return _etf_list_cache["v"]


def ensure_db(path=None) -> None:
    path = path or RT_DB                     # 运行时取模块属性(可测注入)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS rt_day(
      date TEXT PRIMARY KEY, updated_at TEXT, n INTEGER, payload TEXT)""")
    con.commit()
    con.close()


def is_market_time(now: datetime = None) -> bool:
    """交易时段判定: 周一~五 且 (09:15~11:35 或 12:55~15:05)。
    节假日由"快照日≠今天"兜底(qt 非交易日返回上一交易日数据)。"""
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= hm <= 11 * 60 + 35 or 12 * 60 + 55 <= hm <= 15 * 60 + 5


def _fetch_etf_amount_yi() -> float | None:
    """国家队口径那 8 只宽基 ETF 当日累计成交额合计(亿) — qt 多码单 call(清单见 _etf_list)。
    8 只都回了、各回一段才给数: 少一只就把在场的加起来, 是另一个数(偏小一两成) — 这一次宁可不给。
    这一路只是采样的附属品: 传输上 / 解析上出了任何岔子(报文里的数不是数之类)都只当没取到, 不把异常带给 tick()"""
    from probe_rt import _curl, parse_qt
    codes = tuple(q for q, _db in _etf_list())
    if not codes:
        return None
    try:
        code, body = _curl("https://qt.gtimg.cn/q=" + ",".join(codes), timeout=6)
        segs = [s for s in (parse_qt(x + ";") for x in (body or "").split(";") if "v_" in x) if s]
        if code != 200 or len(segs) != len(codes) or len({s.get("code") for s in segs}) != len(codes):
            return None
        return round(sum(float(s["amount_wan"]) for s in segs) / 1e4, 2)
    except Exception:                              # noqa: BLE101
        return None


# ── 涨跌家数(2026-12-05, 实时行情页改版) ──
# 只要代码和三个家数, 不要名称(f14): 应答短、全是 ASCII, 解码上不出岔子
BREADTH_URL = ("https://{host}.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=1.000001,0.399001"
               "&fields=f12,f104,f105,f106")
_BREADTH_HOLD = timedelta(seconds=90)      # 取不到的时候, 上一次的数最多沿用这么久
_breadth_last = {"at": None, "v": None, "fail": None}
_BREADTH_RETRY = timedelta(seconds=45)     # 两个域都不通之后, 这么久之内不再去问


def _fetch_breadth(now: datetime = None) -> dict | None:
    """全市场涨跌家数 {up, down, flat}(沪深合计) — 东财行情清单: 上证、深证成指各带自己市场的上涨 / 下跌 / 平盘家数
    (f104 / f105 / f106; D1-17 R1 实测 stock/get 对指数不给这三个字段)。主域不通换编号镜像。
    两个域都不通(限流 / 断连是常事): 90 秒内沿用上一次的数, 再久留空; 并且 45 秒内不再去问。→ None = 这一次没有可用的数。
    这一路同样是采样的附属品: 传输上 / 解析上出了任何岔子都只算「这一路没取到」, 异常不外传 —
    以前穿到 tick() 的外层, 价格 / 情绪 / ETF 都取到了, 采样点却一个不存; 盘后重建也跟着中断"""
    from probe_rt import _curl, parse_em_breadth
    now = now or _now()
    failed = _breadth_last.get("fail")
    retry = failed is None or now - failed >= _BREADTH_RETRY
    for host in (("push2", "80.push2") if retry else ()):   # 两个域刚都不通: 45 秒内不再去问(每个域白等 4 秒, 每次采样都等就把采样间隔拖长)
        try:
            code, body = _curl(BREADTH_URL.format(host=host), timeout=4)
            got = parse_em_breadth(json.loads(body)) if code == 200 and body else {}
        except Exception:                          # noqa: BLE101
            got = {}
        if got:
            v = {k: got[k] for k in ("up", "down", "flat")}
            _breadth_last.update(at=now, v=v)
            return dict(v)
    if retry:
        _breadth_last["fail"] = now                # 这一次问过了、两个域都没给数: 45 秒内不再问
    at, v = _breadth_last.get("at"), _breadth_last.get("v")
    if at is not None and v is not None and now - at <= _BREADTH_HOLD:
        return dict(v)
    return None


def tick(now: datetime = None) -> str:
    """单次采样(可测): idle=非交易时段, stale=快照日乖离(节假日/盘前),
    ok=已采样落库; 异常吞掉返回 err(轮询不中断)"""
    now = now or datetime.now()
    if not is_market_time(now):
        return "idle"
    try:
        import rt_score
        from db import connect
        conn = connect()
        try:
            snap = rt_score.fetch_snapshot(conn)
            today = now.strftime("%Y-%m-%d")
            if not snap:
                return "stale"                  # D1-25: qt失败跳过本tick
            if snap.get("date") != today:
                return "stale"                  # 节假日/盘前: qt返回上日数据
            rt = rt_score.compute_rt(conn, snap)
        finally:
            conn.close()
        # 库连接已经放开: 下面两个都是出网的请求, 不能握着写锁等它们(见 tests/test_db_lock_across_io.py)
        etf = _fetch_etf_amount_yi()
        sample = _sample_from(now.strftime("%H:%M:%S"), snap, rt, etf, _fetch_breadth(now))
        with _lock:
            # 服务是盘中重启的: 采集线程的第一次 tick() 跑在任何页面请求之前, 没人替它把今天已经采的读回内存 —
            # 不先读回来, 下面这句「跨日滚动」会把空内存当成新的一天, 拿 1 个采样点把今天那一行整个覆盖掉(重启前采的全丢;
            # 价格能靠分钟线补, 涨停 / 涨跌家数 / 分量这些只有盘中才采得到的补不回来)
            _load_today_locked(today)
            if _state["date"] != today:         # 跨日滚动
                _state.update(date=today, samples=[])
                _mem_from.update(date=None, old=False)
            if _mem_from["date"] == today and _mem_from["old"]:
                # 盘中部署(改版后的服务在交易时段里重启): 今天重启前那些采样是改版前的代码采的, ETF 累计额是另一组的 —
                # 去掉, 落盘之后 _refill_etf 用新这一组的分钟形态补回来。不去掉的话重启前后的两段拼成一条线(重启处差两成多),
                # 这一天还被记成官方口径那一组, 第二天的「昨日累计」照着它画
                _state["samples"] = [x if x.get("etf") is None else {**x, "etf": None} for x in _state["samples"]]   # 换新的字典
                _etf_refill.update(date=today, tries=0)
                _mem_from["old"] = False
                # 这一天的组换了: 午休里(或者采集开关关着的时候)页面按「改版前那一组」算过、缓存下来的「昨日 ETF」作废
                # (那一份是和前一天采到的另一组比的; 不作废的话这一天剩下的时间都在拿新组的今数比旧组的昨日)
                _yday_etf_curve_cache.pop(today, None)
            if sample.get("c"):
                # 情绪分分量只有「最近一个带着它的采样点」用得到(页面上的分量面板): 不在每个采样点里各存一份(一天的存档涨到三倍)。
                # 去掉的是最近那个带着分量的采样点里的那一份, 换一个新的字典而不是就地删(请求线程可能正拿着它序列化);
                # 新采样点自己没带分量的时候不动, 上一个的留着
                for j in range(len(_state["samples"]) - 1, -1, -1):
                    if _state["samples"][j].get("c"):
                        _state["samples"][j] = {k: v for k, v in _state["samples"][j].items() if k != "c"}
                        break
            _state["samples"].append(sample)
            _state["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            _persist_locked()
        try:
            _refill_etf(now, etf)               # 盘中部署那一天: 重启前那一段的 ETF 累计额从新这一组的分钟形态补
        except Exception as e:                      # noqa: BLE101   这一步只是补数: 出了岔子不影响这一次采样
            print(f"[rt] 重启前那一段的 ETF 累计额没补上: {e}")
        _heal_gaps(now, snap)                   # 盘中断块自愈(前缀+中间缺口)
        return "ok"
    except Exception as e:                      # noqa: BLE001
        print(f"[rt] tick失败(轮询继续): {e}")
        return "err"


_gap_cooldown = {"until": None}                 # 断块自愈失败冷却(源恢复重试)
_GAP_MIN = 3                                    # 相邻样本间隔>N交易分钟=断块


def _tmin(t: str) -> int:
    """'HH:MM[:SS]' → 交易分钟序号(09:30=0; 剔午休, 上午121分钟)。
    只给断块判定算「隔着几分钟」用: 午休两头它也给数(11:31 → 121, 12:55 → 116), 不是「第几个分钟槽」"""
    mo = int(t[:2]) * 60 + int(t[3:5])
    if mo < 12 * 60:
        return mo - (9 * 60 + 30)
    return mo - 13 * 60 + 121


def _slot(t: str):
    """'HH:MM[:SS]' → 242 个分钟槽里的第几个(09:30 = 0, 11:30 = 120, 13:00 = 121, 15:00 = 241);
    不在槽里的 → None: 采集时段比交易时段两头各长一点(09:15 起、11:35 止, 12:55 起、15:05 止), 午休那几个采样不属于任何一分钟。
    存档按分钟对齐(页面给今天对齐、昨日曲线、近几日路径)都用它 — 以前用 _tmin, 12:55 的分数被放到 11:26 的槽上"""
    try:
        mo = int(t[:2]) * 60 + int(t[3:5])
    except (TypeError, ValueError):
        return None
    if 9 * 60 + 30 <= mo <= 11 * 60 + 30:
        return mo - (9 * 60 + 30)
    if 13 * 60 <= mo <= 15 * 60:
        return mo - 13 * 60 + 121
    return None


def _heal_gaps(now: datetime = None, snap: dict = None) -> int:
    """盘中断块自愈(定轴断块批): 开盘前缀(tick晚启动) + **中间缺口**(服务器
    盘中停机重启)统一处理 — 相邻样本交易分钟间隔>GAP_MIN 或首样本>09:35
    → 分钟线源拉缺失块原位拼接(严格介于两侧样本之间的整分钟, 不与tick重叠)
    + rt_series逐块情绪 + ETF分钟映射。检测O(n)内存级每tick可跑, 网络仅
    检出时; 失败冷却10分钟(源恢复重试); 午休边界(11:30→13:00)经交易分钟
    序号化后间隔=1不算缺口; 补后缺口闭合天然幂等。返回补入点数。"""
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    cu = _gap_cooldown.get("until")
    if cu is not None and now < cu:
        return 0
    hm = now.hour * 60 + now.minute
    if hm < 9 * 60 + 40:                        # 09:40前不判(tick起步留余量)
        return 0
    with _lock:
        _hydrate_locked()
        cur = _state["samples"]
        if _state["date"] != today or not cur:
            return 0
        cur = list(cur)
    # 锁外检测: 开盘前缀 + 相邻间隔断块
    segs = []                                    # [(lo|None, hi)] hi=锚样本t
    if cur[0]["t"] > "09:35":
        segs.append((None, cur[0]["t"]))
    prev = None
    for x in cur:
        if prev is not None and _tmin(x["t"]) - _tmin(prev["t"]) > _GAP_MIN:
            segs.append((prev["t"], x["t"]))
        prev = x
    if not segs:
        return 0
    stage = cur[-1].get("stage")
    try:
        minutes = _minute_samples((snap or {}).get("amount1") or 0)
        if not minutes:
            raise RuntimeError("分钟源空")
        blocks = {}                              # hi锚 → 补入块(严格介于)
        for lo, hi in segs:
            lo5 = lo[:5] if lo else None
            blk = [dict(m) for m in minutes
                   if (lo5 is None or m["t"] > lo5) and m["t"] < hi[:5]]
            if not blk:
                continue
            blocks[hi] = blk
        if not blocks:
            _gap_cooldown["until"] = now + timedelta(minutes=10)
            return 0
        import rt_score
        from db import connect
        conn = connect()
        try:
            for blk in blocks.values():         # 逐块情绪(框架改末行)
                scores = rt_score.rt_series(conn, snap or {}, blk)
                for m, sc in zip(blk, scores):
                    if sc is not None:
                        m["score"] = m["v1"] = sc
                    if m.get("stage") is None and stage:
                        m["stage"] = stage
        finally:
            conn.close()
        etf = _fetch_etf_amount_yi()            # ETF分钟累计(失败容忍)
        if etf:
            em = _minute_etf(etf)
            for blk in blocks.values():
                for m in blk:
                    if m["t"] in em:
                        m["etf"] = em[m["t"]]
        added = filled = 0
        with _lock:
            if _state["date"] != today or not _state["samples"]:
                return 0
            out = []
            for x in _state["samples"]:
                blk = blocks.pop(x["t"], None)    # pop: 重复t锚点只插一次
                if blk:
                    out.extend(blk)
                    added += len(blk)
                    filled += 1
                out.append(x)
            _state["samples"] = out
            _state["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            _persist_locked()
            print(f"[rt] 盘中断块自愈: 补{added}点({filled}块)")
        _gap_cooldown["until"] = None
        return added
    except Exception as e:                      # noqa: BLE001
        print(f"[rt] 盘中断块自愈失败: {e}")
        _gap_cooldown["until"] = now + timedelta(minutes=10)
        return 0


# ── 采样点的字段 ──
# 2026-12-05 起多带的键(老存档没有, 页面按缺省处理): dt 跌停家数 / zb 炸板率 / lb 最高连板 / lbd 连板梯队 {几板: 家数} /
# hi lo 上证日内最高最低 / amt2 深市累计成交额(亿) / up down flat 涨跌家数 / c 情绪分的分量
NEW_KEYS = ("dt", "zb", "lb", "lbd", "hi", "lo", "amt2", "up", "down", "flat", "c")
# 只有盘中采样才采得到、分钟线源里没有的: 重建时按分钟带过去。分量(c)不在这里 — 一天只留一份, 放在它自己的那个分钟上(见 _carry_components);
# 以前也按分钟带, 每个分钟都多一份旧的(一天约 50 KB), 读的只有最后那一份
_CARRY_KEYS = ("zt", "jl", "etf") + tuple(k for k in NEW_KEYS if k != "c")
_V2_KEYS = ("zt_count", "dt_count", "zb_rate", "lb_max", "jl_rate", "rsi", "chg", "gap", "kr", "bias20", "bias60",
            "vol_total", "vr", "close", "amp")  # 配置读不了的时候: 这 15 个分量的权重记 0(分量照记, 「今日合成」这次算不了)


def _score_weights() -> dict:
    """评分用的分量 → 权重(config.yaml 的 weights, 叠加管理台的覆盖文件)。每次现读, 和算分时用的是同一份、不缓存:
    管理台改了权重之后, 页面上的「今日合成」要跟着变。读不了就用全 0 的那一份"""
    try:
        import score
        return dict(score.load_cfg()["weights"])
    except Exception:                              # noqa: BLE001
        return dict.fromkeys(_V2_KEYS, 0.0)


def _blank(t: str, **over) -> dict:
    """一个各项都是空的样本(分钟线重建 / 历史回补用): 键和采样点一样全, 页面不用为一类存档写两种读法"""
    return {"t": t, "close": None, "cumvol": None, "cumamt": None, "score": None, "v1": None, "stage": None,
            "zt": None, "jl": None, "etf": None, **dict.fromkeys(NEW_KEYS), **over}


def _sample_from(t: str, snap: dict, rt: dict, etf, extra: dict = None) -> dict:
    """tick / 盘后补采共用的采样点(键和 _blank 一样全)。extra: 这次采样顺带取到的东西(目前是涨跌家数 {up, down, flat}, 取不到给 None)"""
    extra = extra or {}
    weights = _score_weights()
    comps = rt.get("comps") or {}
    amt2 = snap.get("amount2")
    return _blank(t, close=snap.get("close"), cumvol=snap.get("volume1"),
                  cumamt=round((snap.get("amount1") or 0) / 1e8, 1),
                  score=rt["score"], v1=rt["v1"], stage=rt["stage"],
                  zt=snap.get("zt_count"), jl=snap.get("jl_rate"), etf=etf,
                  dt=snap.get("dt_count"), zb=snap.get("zb_rate"), lb=snap.get("lb_max"),
                  lbd=snap.get("lb_dist"), hi=snap.get("high"), lo=snap.get("low"),
                  amt2=round(amt2 / 1e8, 1) if amt2 else None,
                  up=extra.get("up"), down=extra.get("down"), flat=extra.get("flat"),
                  c={k: v for k, v in comps.items() if k in weights} or None)   # 只留评分用的分量(另几个只给 V1 对照用)


_etf_refill = {"date": None, "tries": 0}         # 哪一天的「重启前那一段」还要从分钟形态补 ETF 累计额、已经试了几回(见 tick / _refill_etf)
_ETF_REFILL_TRIES = 20                           # 最多试这么多回采样(约 5 分钟), 还补不上就留空
_RT_READ_TIMEOUT = 5.0                           # 秒: 读回今天已采的存档最多等锁这么久(见 _load_today_locked)
_mem_from = {"date": None, "old": False}         # 内存里这一天的采样是从实时库的哪一行读来的: old = 那一行没有记是哪一组 ETF(改版前的代码写的)


class _LoadFailed(RuntimeError):
    """今天的存档读不回来(实时库被别的连接占着)。读不到不等于「今天没有存档」— 调用方不能照「没有」往下走"""


def _load_today_locked(today: str) -> None:
    """内存态里没有今天的数据时, 从 rt_day 把今天已经采的读回来(调用方持 _lock)。只读样本和更新时刻 —
    不像 day() 那样连对比基准、昨日曲线一起算(那要出网, 不能在采样线程里握着锁做)。库还不存在 / 没有今天的行 / 那一行坏了
    (样本不是列表、列表里有不是字典的)→ 不动, 当作没有这一行。库被别的连接占着、等了 _RT_READ_TIMEOUT 还读不到 → 抛 _LoadFailed
    (调用方持着锁在等: 等太久页面请求都排在后面; 更不能当成「今天没有存档」往下走 — 那样内存里只剩新采的点, 库一放开就拿它把
    今天那一行盖掉)。
    这一行是改版前的代码写的(payload 里没有记是哪一组 ETF, 里面的 ETF 累计额是另一组的)→ 只记在 _mem_from 里, 这里不动它:
    要采样的时候才去掉它、再补上新这一组的(tick / _refill_etf — 不然重启前后的两段拼成一条线);
    只显示不采样的那条路(收盘之后才部署、采集开关关着)照旧显示 — 这一天从头到尾都是另一组的数, 库里存的也是"""
    if _state["date"] == today and _state["samples"]:
        return
    if not RT_DB.exists():
        return
    try:
        con = sqlite3.connect(str(RT_DB), timeout=_RT_READ_TIMEOUT)
        try:
            row = con.execute("SELECT updated_at, payload FROM rt_day WHERE date=?", (today,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        if "no such table" not in str(e):
            raise _LoadFailed(str(e)) from e
        try:                                    # 文件在、表还没建(新装机; 别的代码只建了一个空文件): 建上, 当作今天还没有存档
            ensure_db()
        except sqlite3.Error as e2:
            raise _LoadFailed(str(e2)) from e2
        return
    if not row:
        return
    try:
        payload = json.loads(row[1])
        samples = payload.get("samples") or []
    except (ValueError, AttributeError, TypeError):
        return
    if not isinstance(samples, list):
        return                                    # 那一行坏了(samples 不是列表): 当作没有这一行
    samples = [x for x in samples if isinstance(x, dict)]        # 列表里不是字典的元素只去掉那些(和 day() / 近几日路径一个规矩):
    if samples:                                              # 好的采样点读回来, 下一次采样不会把它们盖掉
        _mem_from.update(date=today, old=payload.get("etf") != "national")
        _state.update(date=today, samples=samples, updated_at=row[0])


def _hydrate_locked() -> None:
    """R5a: 空态时从 rt_day 恢复当日内存态(重启后已采数据可见/续采)。读不回来(库被占着)就先显示内存里的, 这个错不带进页面接口"""
    try:
        _load_today_locked(_now().strftime("%Y-%m-%d"))
    except _LoadFailed as e:
        print(f"[rt] 读回今天已采的存档失败(页面先显示内存里的): {e}")


def _refill_etf(now: datetime, etf) -> None:
    """盘中部署那一天: 重启前那一段采样点的 ETF 累计额(采样的时候去掉了, 见 tick)从新这一组的分钟形态补,
    按这一次采到的累计额拉齐(_minute_etf)。每次采样试一回, 试满 _ETF_REFILL_TRIES 回还没补上就不试了(那一段留空: 不拿另一组的数充)。
    补上了就落盘。出网的那一步不握着锁"""
    if not etf or _etf_refill.get("date") != now.strftime("%Y-%m-%d"):
        return
    with _lock:
        if _state["date"] != _etf_refill["date"] or not any(x.get("etf") is None for x in _state["samples"]):
            _etf_refill["date"] = None
            return
        _etf_refill["tries"] += 1
        if _etf_refill["tries"] > _ETF_REFILL_TRIES:
            _etf_refill["date"] = None
            return
    etf_m = _minute_etf(etf)
    if not etf_m:
        return
    with _lock:
        if _state["date"] != _etf_refill.get("date"):
            _etf_refill["date"] = None               # 出网这一会儿内存被换成了别的日子(别的线程做了盘后重建): 不往里写
            return
        hit = False
        for i, x in enumerate(_state["samples"]):
            if x.get("etf") is None and x["t"][:5] in etf_m:
                _state["samples"][i] = {**x, "etf": etf_m[x["t"][:5]]}     # 换新的字典(请求线程可能正拿着旧的在序列化)
                hit = True
        if hit:
            _persist_locked()
        _etf_refill["date"] = None


def _minute_rows(body: str, code: str) -> list:
    """腾讯分时接口(minute/query)的分钟序列 → [(HH:MM, 收盘, 累计量(手), 累计额(元) | None)], 按时间排好、只留 242 个分钟槽里的。
    每一行是「时刻 价格 累计量 [累计额]」: 第四个字段是累计成交额 — 2026-12-08 实测上证 15:00 那一行就是当天的成交额(7332 亿),
    以前把它当成「分钟线没有成交额」, 按量比从终值倒推。字段不够的行跳过; 午休里重复的点和收盘后的点(ETF 的序列一直到 15:30:
    盘后固定价格交易)不要。正文不是 JSON / 没有这一只 → []"""
    try:
        arr = json.loads(body)["data"][code]["data"]["data"]
    except (ValueError, KeyError, TypeError):
        return []
    rows = {}
    for x in arr:
        p = x.split()
        if len(p) < 3 or len(p[0]) < 4 or _slot(f"{p[0][:2]}:{p[0][2:]}") is None:
            continue
        try:
            close, vol = float(p[1]), float(p[2])
        except ValueError:
            continue
        try:                                        # 第四个字段不是数: 这一行照留(价格 / 累计量有用), 累计额当没有
            amt = float(p[3]) if len(p) >= 4 and p[3] else None
        except ValueError:
            amt = None
        rows[f"{p[0][:2]}:{p[0][2:]}"] = (f"{p[0][:2]}:{p[0][2:]}", close, vol, amt)
    return [rows[k] for k in sorted(rows)]


def _minute_etf(etf_final: float) -> dict:
    """国家队 8 只 ETF 的分钟线加在一起 → {"HH:MM": 那一分钟的累计成交额(亿)}, 末值拉齐到 etf_final(qt 给的真值)。
    加的是每一只的累计成交额(分钟线的第四个字段); 哪一只没有这个字段, 8 只就都退回加累计量(手) — ETF 的价格从 2 元多到 6 元多,
    同样一手贵的那只成交额是便宜那只的三倍, 加手数等于把形态掰向贵的那几只(以前只有加手数这一种)。
    收盘后的点不算(见 _minute_rows): 末值以 15:00 为准。哪一只取不到 → {}"""
    from probe_rt import _curl
    fetched = []
    for code, _db in _etf_list():
        _, body = _curl(f"https://web.ifzq.gtimg.cn/appstock/app/minute/query"
                        f"?code={code}", timeout=8)
        rows = _minute_rows(body, code)
        if not rows:
            return {}
        fetched.append(rows)
    by_amt = all(r[3] is not None for rows in fetched for r in rows)
    sums = {}
    for rows in fetched:
        for t, _c, v, a in rows:
            sums[t] = sums.get(t, 0.0) + (a if by_amt else v)
    if not sums or not etf_final:
        return {}
    tot = max(sums.values()) or 1.0
    out, mx = {}, 0.0
    for k, v in sorted(sums.items()):     # D1-25: 累计口径cummax防源毛刺回退
        mx = max(mx, round(etf_final * v / tot, 1))
        out[k] = mx
    return out


def _minute_samples(amt1f: float) -> list:
    """上证分钟线 → 分时样本(价格 / 累计量 / 累计额; 口径 = 上证, 和实时采样的 cumamt 一样)。
    累计额: 分钟线每一行自带(第四个字段, 元) — 和快照里的成交额对得上(差不到一成)就用它, 是接口给的真值;
    对不上 / 没有这个字段 / 累计额往回走 → 按量比从终值倒推(以前只有这一种: 累计额 ∝ 累计量, 当天涨跌越多偏得越多)。
    amt1f = 快照里的成交额(元); 0 / None = 没有可对的(断块自愈没带快照): 那就只认分钟线自带的, 倒推不了(留空)"""
    from probe_rt import _curl
    _, body = _curl("https://web.ifzq.gtimg.cn/appstock/app/minute/query"
                    "?code=sh000001", timeout=10)
    rows = _minute_rows(body, "sh000001")
    if not rows:
        return []
    amts = [r[3] for r in rows]
    real = bool(all(a is not None for a in amts) and amts[-1] > 0                  # 累计额只该往上走
                and all(b >= a * 0.9999 for a, b in zip(amts, amts[1:]))
                and (not amt1f or abs(amts[-1] - amt1f) <= 0.1 * amt1f))
    out = [_blank(t, close=c, cumvol=v, cumamt=(round(a / 1e8, 1) if real else None)) for t, c, v, a in rows]
    if not real and amt1f and out[-1]["cumvol"] > 0:
        amt_f = amt1f / 1e8
        for smp in out:
            smp["cumamt"] = round(amt_f * smp["cumvol"] / out[-1]["cumvol"], 1)
    return out


_day_cache = {}


def backfill_today(now: datetime = None) -> str | None:
    """R6a 盘后/盘前补采(目标日制): 目标日=快照源当前服务的交易日。
    - 目标=今天且未收盘 → None(盘中由tick负责)
    - 已有全日健康档(首≤09:35且末≥14:55, D1-29含截尾判定) → have(按日缓存)
    - 否则重建: 当日盘后空行 / 半日档(截尾/缺早盘) / 盘前服务昨日的瘦行
    返回 ok=已建/重建 / have=已有健康行 / None=条件不满足"""
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    hm = now.hour * 60 + now.minute
    snap = rt = etf = None
    try:
        import rt_score
        from db import connect
        conn = connect()
        try:
            snap = rt_score.fetch_snapshot(conn)
            target = snap.get("date")
            if not target or snap.get("close") is None:
                return None                     # D1-25: 无价格快照不补采
            if target == today and hm <= 15 * 60 + 5:
                return None                  # 盘中当日: tick负责
            rt = rt_score.compute_rt(conn, snap)
        finally:
            conn.close()
        etf = _fetch_etf_amount_yi()
    except Exception as e:                    # noqa: BLE001
        print(f"[rt] 补采终值失败: {e}")
        return None
    if _day_cache.get(target):
        return "have"
    old_payload = _day_payload(target)                  # 轻量读档(免meta网络)
    existing = (old_payload or {}).get("samples") or []
    if existing and _day_complete(existing):
        _day_cache[target] = True
        return "have"
    if existing:
        print(f"[rt] {target} 为半日档(首{existing[0]['t']} 末{existing[-1]['t']}), 盘后重建全日")
    samples = _minute_samples(snap.get("amount1") or 0)
    final = _sample_from("15:00:00", snap, rt, etf, _fetch_breadth(now))
    if samples:
        # D1-23: 逐分钟情绪(框架一次+末行改写); ETF 的分钟形态见下
        try:
            import rt_score
            from db import connect as _conn2
            c2 = _conn2()
            try:
                scores = rt_score.rt_series(c2, snap, samples)
            finally:
                c2.close()
            for smp, sc in zip(samples, scores):
                if sc is not None:
                    smp["score"], smp["v1"], smp["stage"] = sc, sc, rt["stage"]
        except Exception as e:                  # noqa: BLE001
            print(f"[rt] 分钟情绪重算失败(仅收盘点): {e}")
        # ETF 的分钟形态: 8 只的分钟线加在一起、末值拉齐到 qt 给的真值(_minute_etf; 2026-12-08 起加的是成交额, 就是每一分钟的真值)
        etf_m = _minute_etf(etf) if etf else {}
        for smp in samples:
            if smp.get("etf") is None and smp["t"] in etf_m:
                smp["etf"] = etf_m[smp["t"]]
        # 旧档是改版前采的(ETF 是另一组): 它的 ETF 值不带进重建出来的分钟里 — 这一天的形态和末值是新代码按官方口径那一组给的, 两组不能拼在一起
        _carry_fields(samples, existing, keys=_CARRY_KEYS if (old_payload or {}).get("etf") == "national"
                      else tuple(k for k in _CARRY_KEYS if k != "etf"))
        samples[-1].update({k: v for k, v in final.items()
                            if v is not None and samples[-1].get(k) is None})
        if not samples[-1].get("c"):              # 收盘点上现算的分量没算出来: 旧档里那一份留在它自己的那个分钟上(见 _carry_components)
            _carry_components(samples, existing)
    else:
        samples = [final]
    with _lock:
        _state.update(date=target, samples=samples,
                      updated_at=now.strftime("%Y-%m-%d %H:%M:%S"))
        _mem_from.update(date=None, old=False)     # 内存里现在是重建出来的这一份(ETF 的值和记录是同一组的), 不是从旧行读来的
        _persist_locked()
    _day_cache[target] = True
    print(f"[rt] 补采 {target}: {len(samples)} 点(分钟重建+终值)")
    return "ok"


def _persist_locked(path=None) -> None:
    path = path or RT_DB                     # 运行时取模块属性(可测注入)
    ensure_db(path)
    con = sqlite3.connect(str(path), timeout=30)
    con.execute(
        "INSERT INTO rt_day(date,updated_at,n,payload) VALUES(?,?,?,?) "
        "ON CONFLICT(date) DO UPDATE SET updated_at=excluded.updated_at,"
        "n=excluded.n,payload=excluded.payload",
        (_state["date"], _state["updated_at"], len(_state["samples"]),
         json.dumps({"samples": _state["samples"], "etf": "national"}, ensure_ascii=False)))   # 这一天的 ETF 是官方口径那一组(见 _same_etf_basket)
    con.commit()
    con.close()
    _forget_archives()                       # 「近几日路径」读的是存档: 实时库写过之后重新读


_prior_cache = {}                            # 显示日 → 之前的存档日的情绪分路径(存档写了会变, 见 _forget_archives)
_cache_gen = [0]                             # 缓存的「代」: 实时库 / 行情库被写过就加一。算缓存的那几毫秒里正好被写过, 结果不存(见 _closing_comps 等)


def _forget_archives(days: bool = False) -> None:
    """实时库被写过: 「近几日路径」和收盘分量的缓存作废(补回来的那一天、更新链刚写进去的分数都要重新读)。
    days=True: 连「昨日曲线」的两张缓存也作废 — 昨日曲线读的是前一交易日的存档, 历史回补会重写以前的存档日;
    盘中每 15 秒一次的采样只写今天, 以前的存档日不变, 那条路上不动它(不然每次采样之后都要重读一遍前一日的存档)"""
    _cache_gen[0] += 1
    _prior_cache.clear()
    _comps_cache.clear()
    if days:
        _yday_curve_cache.clear()
        _yday_etf_curve_cache.clear()
        _prev_amt2_cache.clear()


_IDX_LIST = (("sh000001", "1.000001", "上证指数"), ("sz399001", "0.399001", "深证成指"), ("sz399006", "0.399006", "创业板指"),
             ("sh000688", "1.000688", "科创50"), ("sh000300", None, "沪深300"), ("sh000016", None, "上证50"),
             ("sh000905", None, "中证500"), ("sh000852", None, "中证1000"), ("sz399303", None, "国证2000"),
             ("bj899050", None, "北证50"), ("sz399106", "0.399106", "深证综指"))
IDX_ORDER = tuple((c, n) for c, _db, n in _IDX_LIST)       # 指数概览的顺序: 大盘 → 大小盘; 第三列是它在行情库 index_daily 里的代码(None = 库里没有)


def _yi(v) -> float | None:
    """指数库里的成交额(元)→ 亿"""
    return round(v / 1e8, 1) if v else None


_MARKET_YI = (300.0, 40000.0)     # 一个市场(沪市 / 深市)一天的成交额(亿)的合理范围: 地量在千亿以上, 2024-10-08 的天量是 1.5 万亿 / 1.9 万亿


def _market_yi(v) -> float | None:
    """整个市场那两个指数(上证 / 深证综指)在指数库里的成交额(元)→ 亿; 不在合理范围里的(空的、小一千倍的)→ None。
    生产库里这两列都出过问题(2026-12-10 实测: 上证 2026-01 ~ 11-27 是「千元」的量级、11-30 起是空的, 那天深证综指是正常的;
    12-11 再看反过来: 上证整列都是对的, 深证综指整列是空的) — 当成元来用会把昨日曲线整条压成几个亿"""
    yi = _yi(v)
    return yi if yi is not None and _MARKET_YI[0] <= yi <= _MARKET_YI[1] else None


def _within(a, b, tol=0.25) -> bool:
    """a 和 b 是不是同一个数的两种量法(差不到 tol)"""
    return a is not None and b is not None and abs(a / b - 1) <= tol


def _index_cfg() -> tuple:
    """config.yaml 里的 (主指数代码, 副指数代码)"""
    import yaml
    cfg = yaml.safe_load((CORE / "config.yaml").read_text(encoding="utf-8"))
    return cfg["index"]["primary"], cfg["index"]["secondary"]


def _etf_total(con, before: str = None, on: str = None) -> tuple | None:
    """行情库里国家队口径 8 只宽基 ETF 的成交额合计 → (日期, 亿)。on = 那一天; before = before 之前最近的一个交易日;
    都不给 = 最新的一天。只算这 8 只(清单见 _etf_list), etf_daily 里别的 ETF(深成指ETF)不进来; amount 单位千元。
    8 只不齐的那一天不算(那只那天取数失败、要等第二天晚上才补): 以前把在场的那几只的和当成合计。
    没有这张表 / 没有 code 这一列 / 没有哪一天是齐的 → None"""
    db = tuple(d for _q, d in _etf_list())
    if not db:
        return None
    marks = ",".join("?" * len(db))
    sql = f"SELECT date, SUM(amount) FROM etf_daily WHERE code IN ({marks})"
    try:
        if on:
            row = con.execute(sql + " AND date=? GROUP BY date HAVING COUNT(DISTINCT code)=?", (*db, on, len(db))).fetchone()
        elif before:
            row = con.execute(sql + " AND date<? GROUP BY date HAVING COUNT(DISTINCT code)=? ORDER BY date DESC LIMIT 1",
                              (*db, before, len(db))).fetchone()
        else:
            row = con.execute(sql + " GROUP BY date HAVING COUNT(DISTINCT code)=? ORDER BY date DESC LIMIT 1",
                              (*db, len(db))).fetchone()
    except sqlite3.Error:
        return None
    return (row[0], round(row[1] / 1e5, 1)) if row and row[1] else None


def _meta(display_date: str = None, etf: bool = True) -> dict:
    """页面对比基准 + 显示日自己的数:
    - 昨收 / 昨日 ETF 合计取**显示日之前**的最近交易日(D1-23 修复: 显示 10-29 时原取到 10-29 收盘(=今收)致参考线错位);
      2026-12-05 起再给前一交易日沪市 / 深市的成交额(prev_amt / prev_amt2, 两市成交额「较昨日同时刻」的基准);
      昨日 ETF 合计只算国家队口径那 8 只(_etf_list); etf=False 时不查它(调用方随后就拿曲线的总量, 不必白查一遍);
    - 显示日那一天的: 开高低收 / 涨跌幅(day, 更新链跑完才有)、收盘的涨停结构与涨跌家数(mood, 回看老存档日用它;
      涨跌家数里的平盘家数取自个股日线库, flat_count, 见 _closing_flat)、库里有的那几个指数的收盘(idxs, 回看时的「指数概览」);
    - 情绪分分档线与档位名(thresholds / labels, 取自 config.yaml)。
    行情库里缺哪张表、哪一行, 对应的部分就不给(回 None / 空), 不连累别的。"""
    try:
        pri, sec = _index_cfg()
        con = sqlite3.connect(f"file:{CORE / 'data' / 'sentiment.db'}?mode=ro", uri=True)
        try:
            try:
                row = con.execute(
                    "SELECT date,close FROM index_daily WHERE code=? AND date<? "
                    "ORDER BY date DESC LIMIT 1" if display_date else
                    "SELECT date,close FROM index_daily WHERE code=? "
                    "ORDER BY date DESC LIMIT 1", (pri, display_date) if display_date else (pri,)).fetchone()
            except sqlite3.Error:                   # 没有指数日线这张表: 昨收不给, 别的照给(以前整段作废, 连昨日 ETF 合计也跟着没了)
                row = None
            etf = _etf_total(con, display_date) if etf else None
            extra = _meta_day(con, display_date, row[0] if row else None, pri, sec) if display_date else {}
        finally:
            con.close()
        out = {"prev_date": row[0] if row else None,
               "prev_close": row[1] if row else None}
        if etf:
            out["prev_etf_yi"], out["prev_etf_date"] = round(etf[1]), etf[0]
        out.update(extra)
    except Exception as e:                          # noqa: BLE001   行情库打不开 / 配置读不了: 对比基准不给, 页面照常画图
        out = {"error": str(e), "day": None, "mood": None, "idxs": []}
    out["thresholds"], out["labels"] = _bands()     # 分档线取自配置, 和行情库在不在无关
    return out


def _meta_day(con, display_date: str, prev_date, pri: str, sec: str) -> dict:
    """_meta 里「显示日」的那一部分(行情库缺表 / 缺行时对应的部分留空)"""
    out = {"day": None, "mood": None, "idxs": []}

    def rows(sql, args=()):
        try:
            return con.execute(sql, args).fetchall()
        except sqlite3.Error:                   # 没有这张表(库还没建全 / 用例里只建了别的表)
            return []

    if prev_date:
        for code, amount in rows("SELECT code, amount FROM index_daily WHERE date=? AND code IN (?,?)",
                                 (prev_date, pri, sec)):
            if _market_yi(amount) is not None:
                out["prev_amt2" if code == sec else "prev_amt"] = _market_yi(amount)
    day = rows("SELECT open,high,low,close,pct_chg,amount FROM index_daily WHERE code=? AND date=?",
               (pri, display_date))
    if day:
        out["day"] = dict(zip(("open", "high", "low", "close", "pct"), day[0][:5]), amt=_market_yi(day[0][5]))
    mood = rows("SELECT zt_count,dt_count,zb_rate,lb_max,jl_rate,up_count,down_count FROM mood_raw WHERE date=?",
                (display_date,))
    if mood:
        out["mood"] = dict(zip(("zt_count", "dt_count", "zb_rate", "lb_max", "jl_rate", "up_count", "down_count"), mood[0]))
        if out["mood"]["up_count"] is not None and out["mood"]["down_count"] is not None:
            # mood_raw 没有平盘这一列(见 _closing_flat): 「上涨占比」的分母里要有它。平盘是给上涨 / 下跌配分母的, 那两个缺一个就不给
            flat = _closing_flat(display_date, out["mood"]["up_count"], out["mood"]["down_count"])
            if flat is not None:
                out["mood"]["flat_count"] = flat
    closes = {r[0]: r[1:] for r in rows("SELECT code, close, pct_chg, amount FROM index_daily WHERE date=?", (display_date,))}
    out["idxs"] = [{"code": qt, "name": name, "close": closes[db][0], "pct": closes[db][1],
                    "amt": (_market_yi if db in (pri, sec) else _yi)(closes[db][2])}   # 整个市场的那两个要看量级, 别的指数(科创50 一天几百亿)不看
                   for qt, db, name in _IDX_LIST if db and db in closes]
    return out


def _bands() -> tuple:
    """情绪分的分档: (阈值升序, 每一档的名字)。名字取自 score.stage_label — 各档中点过一遍它, 不在这里另抄一份。
    每次现读(和算分时同一份配置, 同 _score_weights): 管理台改了阈值, 分档线跟着变; 读不了这一次不画([], [])"""
    try:
        import score
        th = sorted(score.load_cfg()["thresholds"])
        edges = [-100.0, *th, 100.0]
        return th, [score.stage_label((edges[i] + edges[i + 1]) / 2, th) for i in range(len(th) + 1)]
    except Exception:                              # noqa: BLE001   配置读不了: 页面不画分档线
        return [], []


def _comp_meta() -> tuple:
    """(评分用的分量 → 权重, 分量 → 中文名)"""
    weights = _score_weights()
    try:
        import metrics
        return weights, dict(metrics.LABELS)
    except Exception:                                  # noqa: BLE001
        return weights, {}


_stamp = {}                                  # 上次看到的行情库文件(大小, 修改时刻), 见 _forget_quotes_db


def _forget_quotes_db() -> None:
    """行情库(sentiment.db)被写过(更新链写完、恢复备份、管理台改了规则): 读它的那几张缓存作废 —
    收盘分量、昨日两条曲线(末值要拉齐到库里的官方合计)、深市基准(前一交易日是哪一天由这个库里的交易日历定)。看的是文件的大小和修改时刻: 它是滚动日志模式, 每次写入都动主文件;
    读不到也算变了。以前这几张只认实时库的写入: 周一早上库里还没有上周五的官方合计, 昨日 ETF 按采到的数锚定、一整天不变。
    (写方握着连接连着写的时候, NTFS 要等它放开连接才更新文件的修改时刻 — 作废可能晚到一步, 下一次请求再补上)"""
    try:
        st = (CORE / "data" / "sentiment.db").stat()
        v = (st.st_size, st.st_mtime_ns)
    except OSError:
        v = None
    if v != _stamp.get("sent"):
        _stamp["sent"] = v
        _cache_gen[0] += 1
        _comps_cache.clear()
        _yday_curve_cache.clear()
        _yday_etf_curve_cache.clear()
        _prev_amt2_cache.clear()       # 深市基准跟着「前一交易日是哪一天」走, 那是交易日历(在这个库里)说了算


_comps_cache = {}                            # 日期 → [分量 | None, 库里的分数]

_flat_cache = {"sig": None, "days": {}}      # 个股日线库文件(路径, 大小, 修改时刻) → {日期: 那一天的涨跌家数(两组)}, 见 _closing_flat
_RAW_READ_TIMEOUT = 1.0                      # 秒: 读个股日线库最多等写方这么久(它是滚动日志模式, 更新链写的时候读连接进不来)
_BJ = "%.BJ"                                 # 北交所的代码后缀(tushare 口径)


def _count_breadth(trade_date: str):
    """个股日线库(core/data/raw_daily.db, core/raw_daily.py 维护)里某一天的涨跌家数, 一次查两组(按交易日有索引) →
    (全部行的 上涨, 下跌, 平盘, 不含北交所的 上涨, 下跌, 平盘, pct_chg 有数的行数); 某一项相应行数是 0 的时候是 NULL, 这一天一行都没有时全空。
    没有这个库 / 被写着读不到(最多等 _RAW_READ_TIMEOUT)→ None"""
    try:
        con = sqlite3.connect(f"file:{(CORE / 'data' / 'raw_daily.db').as_posix()}?mode=ro", uri=True, timeout=_RAW_READ_TIMEOUT)
        try:
            nb = f"ts_code NOT LIKE '{_BJ}'"
            return con.execute("SELECT SUM(pct_chg > 0), SUM(pct_chg < 0), SUM(pct_chg = 0), "
                               f"SUM(pct_chg > 0 AND {nb}), SUM(pct_chg < 0 AND {nb}), SUM(pct_chg = 0 AND {nb}), COUNT(pct_chg) "
                               "FROM daily WHERE trade_date=?", (trade_date,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _flat_of(got, up: int, down: int) -> int | None:
    """按行情库 mood_raw 那一天的上涨 / 下跌家数(up / down), 从两组里挑同一范围的平盘家数。
    mood_raw 的范围逐日不同: 它是更新链拿 tushare 的 daily 数的, 那次返回里有没有北交所的行不一定
    (2026-10-30 ~ 12-10 的 30 个交易日只读核对: 14 天等于个股日线库的全部行, 14 天等于不含北交所的, 2 天差一只 —— 有一只后来改过)。
    哪一组的上涨 / 下跌离 mood_raw 的数最近就用哪一组(差一只的那种也归对); 离得一样远用全部行的。
    个股日线库里没有这一天(一行都没有)→ None"""
    if not got or not got[6]:
        return None
    whole, nb = (got[0] or 0, got[1] or 0), (got[3] or 0, got[4] or 0)
    near_nb = abs(nb[0] - up) + abs(nb[1] - down) < abs(whole[0] - up) + abs(whole[1] - down)
    return int((got[5] if near_nb else got[2]) or 0)        # 那一天没有平盘的行时 SUM 是 NULL


def _closing_flat(date_iso: str, up: int, down: int) -> int | None:
    """某一天收盘的平盘家数(范围和 mood_raw 那一天的上涨 / 下跌一致, 见 _flat_of)。行情库的 mood_raw 只记上涨 / 下跌 ——
    是按 pct_chg > 0 / < 0 数的, 平盘两边都不算, 表里也没有平盘这一列(core/fetch_daily.py)。页面上「上涨占比」的分母里要有平盘
    (2026-12-10 的生产库: 4671 / 786 / 123, 不算平盘是 85.6%, 算上是 83.7%; 平盘多的日子差到 2 个多点), 所以从个股日线库里数
    (更新链收盘后写进去, 当天的要等它跑完才有)。
    查过的按日记在进程里(查不到的也记), 个股日线库文件变了(大小 / 修改时刻)才从头再查; 读不到(被写着)的不记。
    没有这个库、没有这一天、读不到 → None(页面上退回采样里的平盘)"""
    if not date_iso:
        return None
    path = CORE / "data" / "raw_daily.db"
    try:
        sig = (str(path), path.stat().st_size, path.stat().st_mtime_ns)
    except OSError:
        sig = (str(path), None)                 # 没有这个库(新装机 / 用例的临时目录)
    if sig != _flat_cache["sig"]:
        _flat_cache.update(sig=sig, days={})
    days = _flat_cache["days"]                  # 记住这一张: 查的这一会儿别的线程见文件变了、换了一张新的, 结果写进旧的这张(等于没写), 不污染新的
    if date_iso not in days:
        got = _count_breadth(date_iso.replace("-", ""))
        if got is None:                        # 被写着读不到: 不记(记下来就成了「这一天没有」), 下一次请求再试
            return None
        days[date_iso] = got
    return _flat_of(days[date_iso], up, down)


def _read_closing(display_date: str) -> tuple:
    """行情库里某一天的收盘分量(sentiment.components)和那一天的分数 → (分量 | None, 分数 | None); 库打不开 / 没有这一天 → 都给 None"""
    comps, stored = None, None
    try:
        con = sqlite3.connect(f"file:{CORE / 'data' / 'sentiment.db'}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT score, components FROM sentiment WHERE date=?", (display_date,)).fetchone()
        finally:
            con.close()
        if row and row[1]:
            try:
                comps, stored = json.loads(row[1]), row[0]
            except ValueError:
                comps = None
    except sqlite3.Error:
        pass
    return comps, stored


def _closing_comps(display_date: str) -> tuple:
    """行情库里某一天的收盘分量和分数, 查过的按日缓存(查过还没有的也算): 行情库被写过才再查(_forget_quotes_db)。
    读的这几毫秒里行情库正好被写了(别的线程): 这一份不存 — 存了就要等到下一次写入才换掉"""
    if not display_date:
        return None, None
    _forget_quotes_db()
    hit = _comps_cache.get(display_date)
    if hit:
        return hit[0], hit[1]
    gen = _cache_gen[0]
    comps, stored = _read_closing(display_date)
    if gen == _cache_gen[0]:
        _comps_cache[display_date] = [comps, stored]
    return comps, stored


def _comps(display_date: str, last: dict) -> dict | None:
    """情绪分分量面板的数据 → {source, values, weights, labels, raw, stored}。
    盘中: 最新采样点里的分量(source = tick); 老存档日没有, 退回行情库里那一天的收盘分量(source = close, sentiment 表);
    两处都没有 → None。只列评分用的分量; raw = 可用分量按权重归一(平滑之前的「今日合成」),
    stored = 库里那一天的分数(只在库里有: 采样点带着分量的时候也要去查, 不然改版后存的日子再也显示不出「当日评分」)"""
    weights, labels = _comp_meta()
    tick = (last or {}).get("c")
    closing, stored = _closing_comps(display_date)
    if isinstance(tick, dict) and tick:
        source, comps = "tick", tick
    else:
        comps = closing
        if not comps:
            return None
        source = "close"
    values = {k: comps[k] for k in weights if comps.get(k) is not None}
    wsum = sum(weights[k] for k in values)
    raw = round(sum(values[k] * weights[k] for k in values) / wsum, 1) if wsum > 0 else None
    return {"source": source, "values": values, "weights": weights,
            "labels": {k: labels.get(k, k) for k in weights}, "raw": raw, "stored": stored}


def _load_prior(display_date: str, n: int = 4) -> list:
    """读实时库: 显示日之前最近的 n 个存档日的情绪分路径 → [{date, pts}] 旧 → 新; pts = 242 个分钟槽(同分钟取最后一个采样,
    没有分数的槽是 None)。整天都没有分数的存档不列。
    坏了的存档只是这一天不列(那天里好的采样点照用): payload 不是 JSON / 不是对象、samples 是空的 / 不是列表、列表里有不是字典的 —
    这里抛异常会穿出 latest() / day(), 之后每一天的页面接口都回 500"""
    try:
        con = sqlite3.connect(str(RT_DB), timeout=30)
        try:
            rows = con.execute("SELECT date, payload FROM rt_day WHERE date<? ORDER BY date DESC LIMIT ?",
                               (display_date, int(n))).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        rows = []
    out = []
    for d, payload in reversed(rows):
        try:
            parsed = json.loads(payload)
        except (ValueError, TypeError):
            continue
        samples = parsed.get("samples") if isinstance(parsed, dict) else None
        if not isinstance(samples, list):
            continue
        pts = [None] * 242
        for x in samples:
            if isinstance(x, dict):
                i = _slot(x.get("t") or "")        # 午休两头那些采样不属于任何槽: 不往别的分钟上盖
                if i is not None and x.get("score") is not None:
                    pts[i] = x["score"]
        if any(v is not None for v in pts):
            out.append({"date": d, "pts": pts})
    return out


def _prior_scores(display_date: str, n: int = 4) -> list:
    """近几日的情绪分路径(见 _load_prior)。按显示日缓存, 实时库被写过之后作废(_forget_archives);
    读的这几毫秒里实时库正好被写过: 这一份不存"""
    if not display_date:
        return []
    hit = _prior_cache.get(display_date)
    if hit is not None:
        return hit
    gen = _cache_gen[0]
    out = _load_prior(display_date, n)
    if gen == _cache_gen[0]:
        _prior_cache[display_date] = out
    return out


def _health(updated_at: str, now: datetime) -> dict:
    """采集健康: 距上一次采样几秒(None = 说不清), 采集线程在不在"""
    age = None
    try:
        age = int((now - datetime.strptime(updated_at, "%Y-%m-%d %H:%M:%S")).total_seconds())
    except (TypeError, ValueError):
        pass
    return {"age_s": age, "poller_alive": _thread is not None and _thread.is_alive()}


def _decorate(state: dict, now: datetime) -> dict:
    """latest() / day() 共用的收尾: 分量、采集健康、近几日路径、服务器的「现在」。
    分量取自最近一个带着它的采样点(采样点里只在最近那个带分量的点上存了一份, 见 tick)"""
    samples = state.get("samples") or []
    state["now"] = now.strftime("%Y-%m-%d %H:%M:%S")
    state["health"] = _health(state.get("updated_at"), now)
    state["comps"] = _comps(state.get("date"), next((x for x in reversed(samples) if isinstance(x.get("c"), dict) and x["c"]),
                                                   samples[-1] if samples else None))
    state.setdefault("meta", {})["prior"] = _prior_scores(state.get("date"))
    return state


def _attach_meta(state: dict) -> dict:
    """latest() / day() 共用: 对比基准(_meta) + 昨日两条曲线, 都放进 state["meta"]。
    昨日 ETF 的总量以曲线为准: 曲线说「按采到的数比」(yday_etf.anchor = sampled)时, 参考线和「达成昨日」也得按它;
    没有可比的总量(显示日采的是改版前那一组、又找不到同组的昨日; 或者前一交易日的官方合计还没有)→ 参考线和「达成昨日」都不给 —
    _meta 给的是库里最近一个有合计的日子, 不一定是前一交易日, 不拿更早那天的总量来充"""
    date = state.get("date")
    meta = state.setdefault("meta", {})
    meta.update(_meta(date, etf=False))      # 昨日 ETF 合计以曲线为准(下面), 不在 _meta 里再查一遍
    meta["yday"] = _yday_curve(date)
    yd = meta["yday"] or {}
    if yd.get("total_yi") and meta.get("prev_date") in (None, yd.get("date")) and not _within(meta.get("prev_amt"), yd["total_yi"]):
        # 行情库里前一交易日上证的成交额是空的(更新链走了不带成交额的回退源 — 2026-12-01 起生产库里最近这几天都是)、
        # 或者和昨日曲线的总量对不上(量级不对的那一种, 见 _market_yi): 上证的基准改用昨日曲线的总量
        # (存档里采到的累计额, 库里有官方额的话已经拉齐过; 口径一样, 都是沪市合计)。
        # 不这么做的话「两市成交额」那张卡只能退回只比上证的。昨日曲线的日子要和库里最近的那一行是同一天(两个基准才配得上)
        meta["prev_amt"] = yd["total_yi"]
    if yd.get("date") and meta.get("prev_date") in (None, yd.get("date")):
        # 深市的基准同理(2026-12-10 晚起生产库里深证综指这一整列是空的): 前一天是新代码采的、走完了 → 用它采到的全天数
        prev2 = _prev_amt2(date, yd["date"])
        if prev2 is not None and not _within(meta.get("prev_amt2"), prev2):
            meta["prev_amt2"] = prev2
    meta["yday_etf"] = _yday_etf_curve(date)
    if meta["yday_etf"]:
        meta["prev_etf_yi"], meta["prev_etf_date"] = meta["yday_etf"]["total_yi"], meta["yday_etf"]["date"]
    own = _sampled_total(state.get("samples"), "cumamt")
    if own is not None:
        # 显示日自己的上证成交额(回看的指数概览里那一格): 库里是空的、或者和这一天采到的对不上(量级不对的那种, 见 _market_yi)→
        # 用采到的。不补的话这一格在回看时一直没有成交额(库里那一列对所有存档日都不可靠)
        if meta.get("day") and not _within(meta["day"].get("amt"), own):
            meta["day"]["amt"] = own
        for x in meta.get("idxs") or []:
            if x["code"] == "sh000001" and not _within(x.get("amt"), own):
                x["amt"] = own
    own2 = _sampled_total(state.get("samples"), "amt2")
    if own2 is not None:
        for x in meta.get("idxs") or []:
            if x["code"] == "sz399106" and not _within(x.get("amt"), own2):   # 深证综指 = 深市合计, 和采样里的 amt2 同口径
                x["amt"] = own2
    return state


def _sampled_total(samples: list, key: str) -> float | None:
    """某一天的存档里采到的全天成交额(亿; key = "cumamt" 上证 / "amt2" 深市): 走完了的一天, 并且最后一个带着这个数的采样点不早于
    _DAY_TOTAL_FROM(那一天的采样到了收盘、这个数却只采到半路 — 这一路接口下午起没回 — 也是半路的数), 取它的值
    (接口给的累计额, 收盘后就是全天); 不在一个市场一天的合理范围里(见 _market_yi)的当没有。不合要求、一个都没有 → None"""
    samples = samples or []
    if not _day_complete(samples):
        return None
    last = next((x for x in reversed(samples)
                 if x.get(key) and _slot(str(x.get("t") or "")) is not None), None)
    if not last or str(last["t"])[:5] < _DAY_TOTAL_FROM:
        return None
    v = round(last[key], 1)
    return v if _MARKET_YI[0] <= v <= _MARKET_YI[1] else None


def _prev_amt2(display_date: str, prev: str) -> float | None:
    """前一交易日的存档里采到的全天深市成交额(亿; 采样点里的 amt2)。按显示日缓存, 和昨日曲线的两张缓存一起作废、一样算代数。
    前一天没有存档 / 没走完 / 没有采到收盘的深市数 → None: 改版前采的存档里没有这一项; 采样点里一个深市的数都没有的(历史回补重建出来的
    半日档也就没有)。盘后重建(backfill_today)的分钟档算数 — 它的收盘那一点上带着快照里的深市全天数(2026-12-10 生产库里那一份就是)"""
    if not display_date or not prev:
        return None
    if display_date in _prev_amt2_cache:
        return _prev_amt2_cache[display_date]
    gen = _cache_gen[0]
    v = _sampled_total(_day_samples(prev) or [], "amt2")
    if gen == _cache_gen[0]:
        _prev_amt2_cache[display_date] = v
    return v


def latest() -> dict:
    """页面数据: 当日样本(无则回退最近存档日·fallback标注) + live态 +
    对比基准 + 采集开关态"""
    now = _now()
    with _lock:
        _hydrate_locked()                 # R5a: 重启后恢复当日已采数据
        state = {"date": _state["date"], "samples": list(_state["samples"]),
                 "updated_at": _state["updated_at"]}
    if not state["samples"]:              # R6b: 盘前/休市回退最近交易日
        recent = days()[0] if days() else None
        if recent:
            d = day(recent)
            if d and d["samples"]:        # day() 已经把这一天的对比基准、曲线、健康、分量都配好了, 不再重算一遍
                d.update(fallback=True, live=False, enabled=_enabled_cached())
                return d
    state["fallback"] = bool(state["samples"]) and state["date"] != now.strftime("%Y-%m-%d")
    state["live"] = bool(state["samples"]) and is_market_time(now) and not state["fallback"]
    state["enabled"] = _enabled_cached()
    _attach_meta(state)
    return _decorate(state, now)


def day(date_iso: str) -> dict | None:
    """R4 回看: 读取已存档交易日。这一行的存档坏了(payload 不是 JSON / 不是对象 / samples 不是列表)→ None, 当作没有这一天的存档 —
    内存是空的时候 latest() 回退到最近一天, 走的也是这里(以前在这里抛异常, 接口 500); 列表里不是字典的元素只去掉那些"""
    ensure_db()
    con = sqlite3.connect(str(RT_DB), timeout=30)
    try:
        row = con.execute("SELECT updated_at, payload FROM rt_day WHERE date=?",
                          (date_iso,)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    try:
        payload = json.loads(row[1])
    except (ValueError, TypeError):
        return None
    samples = payload.get("samples") or [] if isinstance(payload, dict) else None
    if not isinstance(samples, list):
        return None
    return _decorate(_attach_meta({"date": date_iso, "updated_at": row[0],
                                   "samples": [x for x in samples if isinstance(x, dict)]}), _now())


def days() -> list:
    ensure_db()
    con = sqlite3.connect(str(RT_DB), timeout=30)
    out = [r[0] for r in con.execute(
        "SELECT date FROM rt_day ORDER BY date DESC LIMIT 120")]
    con.close()
    return out


# ── 实时行情历史管理: 双源分钟线回补(近5个交易日) ──

EM_TRENDS_URL = ("https://push2his.eastmoney.com/api/qt/stock/trends2/get"
                 "?secid=1.000001&fields1=f1,f2,f3&fields2=f51,f53,f56,f57"
                 "&ndays=5&iscr=0")
SINA_MIN_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/"
                "CN_MarketDataService.getKLineData?symbol=sh000001"
                "&scale=1&ma=no&datalen=1023")


def _em_trends_days() -> dict:
    """东财trends2(ndays=5实测上限; 8/10/15返回null) →
    {date: [(t, close, cumvol, cumamt), ...]}
    字段语义(2026-11对照tushare真值逐日校验, 量/额总和偏差<1e-7):
    f56=每分钟成交量增量(手), f57=每分钟成交额增量(元) — 均需逐分钟累计;
    旧版取f58当"累计额亿"实为均价(点位), f56增量当累计 — 已修正。"""
    from probe_rt import _curl
    code, body = _curl(EM_TRENDS_URL, timeout=10)
    if code != 200:
        return {}
    try:
        trends = json.loads(body)["data"]["trends"]
    except (ValueError, KeyError, TypeError):
        return {}
    out = {}
    for x in trends:
        p = x.split(",")
        if len(p) < 4:
            continue
        dt2 = p[0].split()                    # "2026-11-05 09:30" → 日期+时间
        if len(dt2) < 2:
            continue
        try:
            c, v, a = float(p[1]), float(p[2]), float(p[3])
        except ValueError:                    # 非数值 → 脏行跳过
            continue
        arr = out.setdefault(dt2[0], [])
        prev = arr[-1] if arr else None
        arr.append((dt2[1][:5], c, (prev[2] if prev else 0.0) + v,
                    round((prev[3] if prev else 0.0) + a / 1e8, 1)))
    return out


def _sina_minute_days() -> dict:
    """新浪1分钟K线备源(datalen=1023≈4日, 窗口头部为残日) → 同em形状。
    口径(2026-11对照tushare真值): volume=股(÷100转手), amount=元(累计÷1e8亿)。"""
    from probe_rt import _curl
    code, body = _curl(SINA_MIN_URL, timeout=10)
    if code != 200:
        return {}
    try:
        arr = json.loads(body)
    except ValueError:
        return {}
    if not isinstance(arr, list):
        return {}
    out, cv, ca, prev_d = {}, 0.0, 0.0, None
    for x in sorted(arr, key=lambda r: str(r.get("day", ""))):
        try:
            d, t = x["day"][:10], x["day"][11:16]
            c = float(x["close"])
            v = float(x["volume"]) / 100.0
            a = float(x["amount"]) / 1e8
        except (KeyError, TypeError, ValueError):
            continue
        if d != prev_d:                       # 日界 → 累计清零
            cv = ca = 0.0
            prev_d = d
        cv += v
        ca += a
        out.setdefault(d, []).append((t, c, cv, round(ca, 1)))
    return out


def _hist_src_days() -> dict:
    """回补源: 东财trends2(5日, 主) ∪ 新浪分钟线(≈4日, 备) — 同日东财优先。
    东财被WAF/限流时新浪兜底; 新浪头部残日在回补端有完整性守卫。"""
    src = _em_trends_days()
    if not src or len(src) < 5:
        try:
            for d, pts in _sina_minute_days().items():
                src.setdefault(d, pts)
        except Exception as e:                               # noqa: BLE001
            print(f"[rt] 新浪备源失败: {e}")
    return src


def _day_complete(samples: list) -> bool:
    """全日健康档: 首样本≤09:35(不缺早盘) 且 末样本≥14:55(收盘完整)。
    半日档两类: 盘中断档截尾(如11-11止于14:14) / 服务晚启动缺早盘 —
    旧版只查首样本, 截尾档被误判健康永不修复(11-11实测668点止于14:14)。"""
    return bool(samples) and samples[0]["t"] <= "09:35:00" \
        and samples[-1]["t"] >= "14:55:00"


def _carry_fields(new_samples: list, old_samples: list,
                  keys=_CARRY_KEYS) -> None:
    """重建(盘后补采 / 历史回补)时把旧 tick 样本里只有盘中才采得到的字段按时间前值填充到新分钟样本 —
    涨停 / 接力 / ETF, 加上 2026-12-05 起的跌停 / 炸板 / 连板 / 连板梯队 / 日内高低 / 深市成交额 / 涨跌家数(分量不带: 一天只留一份)。
    仅填到旧档末样本分钟为止(超出无据, 留 None 不造平尾)。旧档里没有的键不往新样本里加(改版前的存档只有老字段)。
    旧档时刻带秒(tick)与新分钟样本(HH:MM)统一截断到分钟后比较。"""
    olds = [s for s in (old_samples or [])
            if any(s.get(k) is not None for k in keys)]
    if not new_samples or not olds:
        return
    horizon = max(s["t"][:5] for s in olds)
    last, i = {k: None for k in keys}, 0
    for s in new_samples:
        if s["t"][:5] > horizon:
            break                            # 旧档覆盖区间之外: 不外推
        while i < len(olds) and olds[i]["t"][:5] <= s["t"][:5]:
            for k in keys:
                if olds[i].get(k) is not None:
                    last[k] = olds[i][k]
            i += 1
        for k in keys:
            if s.get(k) is None and last[k] is not None:
                s[k] = last[k]


def _point_at(new_samples: list, t: str):
    """重建出来的样本(按时间排)里, 旧档某个采样点所在的那个分钟上的那个点。那个采样不在分钟槽里(午休 / 收盘后那一档, 重建出来的
    样本里没有这一分钟)→ 它前面最近的那一分钟上的; 比哪个都早(盘前 09:15 ~ 09:29 的采样)→ None"""
    at = str(t)[:5]
    last = None
    for s in new_samples:
        if s["t"][:5] > at:
            break
        last = s
    return last


def _carry_components(new_samples: list, old_samples: list) -> None:
    """重建时旧档里那一份分量(c; 一天一份, 在最后一个带着它的采样点上)放到重建出来的同一个分钟的那个点上(见 _point_at) —
    不带到别的分钟上(分量是那一刻的数; 以前按分钟带, 每个分钟多一份旧的), 也不挪到收盘那一点上(那不是收盘那一刻的分量),
    更不能丢: 收盘后更新链还没跑到的时候, 分量面板靠的是它。
    那个点上已经有分量的不动(盘后重建: 收盘点那一份是现算的, 比旧档里的新)。旧档里没有分量 → 什么也不做"""
    old = next((s for s in reversed(old_samples or []) if isinstance(s, dict) and isinstance(s.get("c"), dict) and s["c"]), None)
    if not old:
        return
    s = _point_at(new_samples, old["t"])
    if s is not None and not s.get("c"):
        s["c"] = old["c"]


def _carry_closing_score(new_samples: list, old_samples: list) -> None:
    """历史回补专用: 旧档最后一个带分数的采样点上的分数 / V1 / 档位, 留在重建出来的同一个分钟的那个点上(那个点自己没算出分数的时候)。
    逐分钟情绪算不出来(rt_series 抛了异常, 或者一点都没算出)的时候, 重建出来的样本一个分数都没有 — 以前库里那一行就丢了收盘分数
    (盘后重建是拿现算的收盘值补在末点上的; 历史回补没有现算的, 只有旧档里那一个), 换内存之后默认视图上「实时情绪」那张卡也跟着变成「--」。
    那个点已经有分数的不动(算出来的比旧档里那一刻的准)。旧档里没有带分数的采样点 → 什么也不做"""
    old = next((s for s in reversed(old_samples or []) if isinstance(s, dict) and s.get("score") is not None), None)
    if not old:
        return
    s = _point_at(new_samples, old["t"])
    if s is None:
        return
    for k in ("score", "v1", "stage"):
        if s.get(k) is None and old.get(k) is not None:
            s[k] = old[k]


def _day_payload(date_iso: str) -> dict | None:
    """轻量读档: 某一天存档的 payload 整个({samples, etf?}), 不带 meta / 昨日曲线(day() 会触发网络) — 回补判定、认 ETF 那一组用。
    payload 里的 etf = "national": 这一天的 ETF 是官方口径那一组(改版后的代码写的); 没有这一项 = 改版前采的, 是另一组。
    没有这一天 / 库打不开 → None"""
    if not date_iso:
        return None
    try:
        con = sqlite3.connect(f"file:{Path(RT_DB).as_posix()}?mode=ro", uri=True, timeout=30)
        row = con.execute("SELECT payload FROM rt_day WHERE date=?", (date_iso,)).fetchone()
        con.close()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        out = json.loads(row[0])
    except ValueError:
        return None
    return out if isinstance(out, dict) else {"samples": []}


def _day_samples(date_iso: str) -> list | None:
    """轻量读档: 仅样本不带meta/昨日曲线(day()会触发网络) — 回补判定用"""
    got = _day_payload(date_iso)
    return (got.get("samples") or []) if got is not None else None


def hist_gap_map() -> dict:
    """源窗口覆盖 vs 库内存档 → 缺失日/半日档清单(管理卡展示)"""
    src = _hist_src_days()
    have = set(days())
    partial = sorted(d for d in have & set(src)
                     if (lambda s: s and not _day_complete(s))(_day_samples(d) or []))
    return {"src_days": sorted(src), "missing": sorted(d for d in src if d not in have),
            "partial": partial,
            "have_recent": sorted(d for d in have if d >= sorted(src)[0]) if src else []}


def backfill_hist(now: datetime = None) -> dict:
    """一键回补: 源窗口(近5个交易日)内 缺失日+半日档 统一分钟重建(含情绪
    回算/真值字段保留); 幂等, 健康全日档不动; 源本身不完整的残日跳过。
    半日档修复(11-11实测: tick止于14:14后停机, 旧版只查首样本判健康, 截尾
    档永不重建)。返回 {filled: 缺失日, repaired: 半日档, skipped: n}"""
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    hm = now.hour * 60 + now.minute
    src = _hist_src_days()
    if not src:
        return {"filled": [], "repaired": [], "skipped": 0, "msg": "源不可达"}
    filled, repaired = [], []
    for d in sorted(src):
        if d == today and hm < 15 * 60 + 6:
            continue                     # 当日未收盘: tick负责, 不动
        pts = src[d]
        if not (pts[0][0] <= "09:35" and pts[-1][0] >= "14:55"):
            continue                     # 源残日(如新浪窗口头部): 不造半日档
        old_payload = _day_payload(d)             # 旧档整份读: 除了样本, 还要沿用「ETF 是哪一组」的记录(改版前的日子没有这一项)
        old_samples = (old_payload or {}).get("samples") or []
        if old_samples and _day_complete(old_samples):
            continue                     # 健康全日档不动
        samples = [_blank(t, close=c, cumvol=v, cumamt=a) for t, c, v, a in pts]
        _carry_fields(samples, old_samples)
        _carry_components(samples, old_samples)
        try:                                   # 逐分钟情绪(框架改末行)
            import rt_score
            from db import connect
            conn = connect()
            try:
                snap = {"date": d, "close": pts[-1][1],
                        "volume1": pts[-1][2], "amount1": (pts[-1][3] or 0) * 1e8}
                scores = rt_score.rt_series(conn, snap, samples)
                stage = None
                if hasattr(rt_score, "replay"):   # 收盘终值档位(库内日线+mood)
                    try:
                        rp = rt_score.replay(conn, d)
                        stage = rp.get("stage") if rp else None
                    except Exception:                              # noqa: BLE001
                        stage = None               # 日线缺该日: 档位置空不连累分数
            finally:
                conn.close()
            for smp, sc in zip(samples, scores):
                if sc is not None:
                    smp["score"] = smp["v1"] = sc
                if stage:
                    smp["stage"] = stage
        except Exception as e:                               # noqa: BLE001
            print(f"[rt] 历史回补{d}情绪失败(仅量价): {e}")
        _carry_closing_score(samples, old_samples)       # 逐分钟情绪没算出来: 旧档里那个收盘分数留在它自己的分钟上(见 _carry_closing_score)
        ensure_db()                     # 实时库还没建的时候(新装机上第一次写它的是这个回补): 下面的 INSERT 要这张表。读档的 _day_payload 是只读的, 不建表
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        con = sqlite3.connect(str(RT_DB), timeout=30)
        con.execute("INSERT INTO rt_day(date,updated_at,n,payload) VALUES(?,?,?,?) "
                    "ON CONFLICT(date) DO UPDATE SET updated_at=excluded.updated_at,"
                    "n=excluded.n,payload=excluded.payload",
                    (d, stamp, len(samples),
                     # 这一天的 ETF 是哪一组: 沿用旧档的记录(分钟样本是 _blank 造的、带着改版后才有的键, 不能拿键去认)
                     json.dumps({"samples": samples, **({"etf": old_payload["etf"]} if old_payload and old_payload.get("etf") else {})},
                                ensure_ascii=False)))
        con.commit()
        con.close()
        with _lock:
            # 回补的是内存里正显示的那一天、内存里还是半日档 → 内存换成重建出来的这一份(和库里那一行是同一份)。
            # 以前只写库: 15:06 的盘后重建没拿到分钟线、只存下收盘一个点, 15:35 的自动回补(或者手动的一键回补)把库里补全了,
            # 页面的默认视图读的是内存 — 到第二天开盘(或者重启)之前显示的还是那一个点。
            # 内存里已经是走完的一天的不换: 那一份比分钟重建的全(这里能走到, 说明回补跑到一半内存被别的线程换过了)。
            # 换进去的那一份末点没有分数、内存里最后那个点有(逐分钟情绪没算出来、旧档又是截尾的: 分数留在它原来那个分钟上, 没到 15:00)
            # 也不换 — 换了「实时情绪」那张卡就从有数变成「--」
            loses = (bool(_state["samples"]) and _state["samples"][-1].get("score") is not None
                     and samples[-1].get("score") is None)
            if _state["date"] == d and not _day_complete(_state["samples"]) and not loses:
                _state.update(samples=samples, updated_at=stamp)
                _mem_from.update(date=d, old=not (old_payload and old_payload.get("etf") == "national"))   # 和 _load_today_locked 读回这一行时记的一样
        _forget_archives(days=True)            # 以前的存档日被重写了: 昨日曲线读的是存档, 一起作废
        (repaired if old_samples else filled).append(d)
        print(f"[rt] 历史回补 {d}: {len(samples)}点"
              + ("(半日档修复)" if old_samples else ""))
    return {"filled": filled, "repaired": repaired,
            "skipped": len(src) - len(filled) - len(repaired)}


_hist_auto = {"date": None}


def _hist_auto_once(now: datetime = None) -> None:
    """每日15:35后自动跑一次历史回补: 缺口日/半日档修复不再依赖手动按钮
    (源窗口仅约5个交易日, 漏采超窗即永久缺失)。当日去重, 失败不阻塞轮询。"""
    now = now or datetime.now()
    if now.hour * 60 + now.minute < 15 * 60 + 35:
        return
    d = now.strftime("%Y-%m-%d")
    if _hist_auto["date"] == d:
        return
    _hist_auto["date"] = d
    try:
        r = backfill_hist(now)
        if r.get("filled") or r.get("repaired"):
            print(f"[rt] 自动历史回补: 补{r['filled']} 修{r['repaired']}")
    except Exception as e:                                    # noqa: BLE001
        print(f"[rt] 自动历史回补失败: {e}")


_app = None


def _loop() -> None:
    from server import jobs as J
    while True:
        try:
            if _app is not None:
                with _app.app_context():       # get_setting 需 app 上下文(同调度器)
                    enabled = J.get_setting("rt_enabled", "1") == "1"
            else:
                enabled = True
            if enabled:
                if tick() == "idle":
                    backfill_today()      # R5b: 盘后一次(内部自检幂等)
                    _hist_auto_once()     # D1-29: 每日15:35后自动回补窗口缺口/半日档
            time.sleep(INTERVAL_S)
        except Exception:                       # noqa: BLE001
            time.sleep(INTERVAL_S)


def ensure_started(app=None) -> None:
    """create_app 挂载(TESTING/SA_NO_JOBS 之外); 单例守护线程"""
    global _thread, _app
    if _thread is not None and _thread.is_alive():
        return
    _app = app
    _thread = threading.Thread(target=_loop, name="rt-poller", daemon=True)
    _thread.start()


def stats() -> dict:
    """R6c 数据管理卡: 实时库状态概览"""
    ensure_db()
    con = sqlite3.connect(str(RT_DB), timeout=30)
    try:
        rows = con.execute("SELECT date, n FROM rt_day ORDER BY date DESC").fetchall()
    finally:
        con.close()
    today = time.strftime("%Y-%m-%d")
    out = {
        "days": len(rows),
        "first": rows[-1][0] if rows else None,
        "latest": rows[0][0] if rows else None,
        "latest_n": rows[0][1] if rows else 0,
        "today_n": next((n for d, n in rows if d == today), 0),
        "size_kb": round(RT_DB.stat().st_size / 1024, 1) if RT_DB.exists() else 0,
        "enabled": _enabled_cached(),
        "poller_alive": _thread is not None and _thread.is_alive(),
        "recent": recent_days(5),             # D1-27: 近5交易日(chips日历化)
    }
    try:                                      # D1-27: realtime资产最近备份
        mf = (ROOT / "backups" / "manifest.json")
        if mf.exists():
            m = json.loads(mf.read_text(encoding="utf-8"))
            e = next((x for x in reversed(m.get("entries", []))
                      if x.get("asset") == "realtime"), None)
            if e:
                out["backup_at"] = (e.get("file", "").split("/")[0] or "")[:16]
    except Exception:                                      # noqa: BLE001
        pass
    return out


def _enabled_cached() -> bool:
    try:
        if _app is not None:
            with _app.app_context():
                from server import jobs as J
                return J.get_setting("rt_enabled", "1") == "1"
    except Exception:                       # noqa: BLE001
        pass
    return True


def backfill_now() -> str:
    """R6c 数据管理卡「立即补采」入口(同步执行, 秒级)"""
    return backfill_today() or "idle"


# ── D1-23b: 同花顺式量额副图数据 ──

_mkline_cache = {}          # code -> (day, bars)
_mk_fail = {}               # code -> 上一次「接口是通的、却没有这个代码的分钟线」的时刻(见 _mkline): 只退避这一个代码
_mk_fail_all = {"at": None}  # 上一次连不上 / 状态码不对的时刻(见 _mkline): 不是哪一个代码的事, 所有代码一起退避
_MKLINE_HOLD = 60           # 秒: 取不到之后这么久之内不再去要
_yday_anchor_cache = {}
_yday_curve_cache = {}
_yday_etf_curve_cache = {}  # 显示日 -> 昨日 ETF 曲线(见 _yday_etf_curve)
_prev_amt2_cache = {}        # 显示日 -> 前一交易日采到的全天深市成交额(见 _prev_amt2)


def _mkline(code: str = "sh000001", n: int = 800) -> list:
    """腾讯mkline m1分钟柱(数组: [dt,open,close,high,low,vol,...]); 按code+日缓存

    n=800(原640): 盘中今日占~80根时, 640窗口边缘截断前交易日头部
    (实测Nov11仅剩1053起158根→昨日虚线10:53后才可见); 800覆盖
    今日242+昨日242+前日242=726余74根。API实测n>=1000时反降至320根。
    一根都没取到之后一分钟内不再去要: 昨日曲线里「形态暂时取不到」的那一份不缓存、每次页面刷新都会重算 —
    没有这道闸就是每 10 秒 9 个 curl、每个最长等 10 秒。退避分两种(2026-12-11):
    - 接口是通的(HTTP 200, 正文是完整的 JSON), 只是没有这个代码的数据 → 只退避这一个代码。以前所有代码共用一次退避: 8 只 ETF 是并行去要的,
      限流的时候常常只有一只回空, 那一只就把别的 7 只和上证(昨日累计额的曲线靠它)一起挡住; 它要是稳定回空, 每回重试都再挡一分钟。
    - 连不上 / 状态码不对 / 200 却不是完整的 JSON → 所有代码一起退避: 那不是哪一个代码的事。两条曲线先后出网(上证 1 个 curl、ETF 8 个并行),
      各退各的话头一个请求最长等 20 秒、每分钟 9 个 curl; 一起退避是最多 10 秒、每分钟 1 个。
      「200 却不是完整的 JSON」是响应头到了、正文传到一半卡住直到超时 —— `_curl` 那时回的就是 200 加半截正文(2026-12-11 拿本机回环服务实测),
      只看状态码会把它当成「这个代码没有数据」"""
    today = time.strftime("%Y-%m-%d")
    c = _mkline_cache.get(code)
    if c and c[0] == today and c[1]:
        return c[1]
    now = time.time()
    if any(v is not None and now - v < _MKLINE_HOLD for v in (_mk_fail.get(code), _mk_fail_all["at"])):
        return []
    from probe_rt import _curl
    import json as _json
    status, body = _curl(f"https://ifzq.gtimg.cn/appstock/app/kline/mkline"
                         f"?param={code},m1,,{n}", timeout=10)
    got = None
    try:
        got = _json.loads(body)
        bars = got["data"][code]["m1"]
    except (ValueError, KeyError, TypeError):
        bars = []
    if not bars:
        if status == 200 and isinstance(got, dict):
            _mk_fail[code] = now                 # 接口是通的、正文是完整的 JSON, 只是这个代码没有数据: 只退避它自己
        else:
            _mk_fail_all["at"] = now             # 连不上 / 状态码不对 / 200 却不是完整的 JSON: 不是哪一个代码的事, 所有代码一起退避
        return []
    _mkline_cache[code] = (today, bars)
    return bars


def _prev_mkday(days: dict, display_date: str):
    """mkline日组中 < display_date 的最近日(YYYYMMDD)"""
    prev = None
    for d in sorted(days):
        if d < display_date.replace("-", ""):
            prev = d
    return prev


def _whole_prev_day(days: dict, display_date: str):
    """分钟线的日组里, 显示日的前一交易日(YYYYMMDD) — 前提是窗口里留着它的整整一天(第一根在 09:31 之前)。
    窗口只够今天 + 前两天, 再往前的那一天在窗口里只剩后半截: 那不算 — 以前照样按全天总额锚定画出来,
    回看 12-02 时「昨日累计额」从 13:44 才开始、一路涨到全天总额(12-06 实测)"""
    prev = _prev_mkday(days, display_date)
    bars = days.get(prev) if prev else None
    return prev if bars and bars[0][0][8:12] <= "0931" else None


_YDAY_MIN_SLOTS = 230       # 「走完了的一天」至少要有这么多分钟槽有数(共 242 个)


def _prev_open_day(display_date: str) -> str | None:
    """显示日的前一交易日(行情库的交易日历)。没有日历 / 查不到 → None"""
    try:
        con = sqlite3.connect(f"file:{(CORE / 'data' / 'sentiment.db').as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT cal_date FROM calendar WHERE is_open=1 AND cal_date<? "
                              "ORDER BY cal_date DESC LIMIT 1", (display_date.replace("-", ""),)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return _norm(row[0]) if row else None


def _archive_minutes(date_iso: str, key: str) -> dict | None:
    """存档日 → {HH:MM: 那一分钟最后一个采样}(只算 242 个分钟槽里的, 和页面给今天对齐分钟槽是同一个取法)。
    只认走完了的一天: 首样本 ≤ 09:35、末样本 ≥ 14:55, 并且 key 至少在 _YDAY_MIN_SLOTS 个分钟槽里有数 —
    盘中停机很久、断块又没补上的那种不要: 缺一大段的「昨日」画出来是错的。不合要求 / 没有这一天的存档 → None"""
    if not date_iso:
        return None
    samples = _day_samples(date_iso) or []
    if not _day_complete(samples):
        return None
    out = {}
    for x in samples:
        t = str(x.get("t") or "")
        i = _slot(t) if len(t) >= 5 and x.get(key) is not None else None
        if i is not None:
            out[t[:5]] = x
    return out if len(out) >= _YDAY_MIN_SLOTS else None


def _index_amount(date_iso: str) -> float | None:
    """行情库里某一天上证的成交额(亿; index_daily.amount 单位元; 量级不对的当没有, 见 _market_yi)。
    库里还没有这一天(当天的更新链要收盘后才跑)→ None"""
    try:
        pri, _sec = _index_cfg()
        con = sqlite3.connect(f"file:{(CORE / 'data' / 'sentiment.db').as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT amount FROM index_daily WHERE code=? AND date=?", (pri, date_iso)).fetchone()
        finally:
            con.close()
    except Exception:                                  # noqa: BLE101   配置读不了 / 没有这张表
        return None
    return _market_yi(row[0]) if row else None


def _etf_day_total(date_iso: str) -> float | None:
    """行情库里某一天国家队口径 8 只 ETF 的成交额合计(亿); 没有这一天 → None"""
    try:
        con = sqlite3.connect(f"file:{(CORE / 'data' / 'sentiment.db').as_posix()}?mode=ro", uri=True)
        try:
            got = _etf_total(con, on=date_iso)
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return got[1] if got else None


_ETF_BASKET_TOL = 0.10      # 采到的 ETF 累计额和官方合计差不到这个比例, 就算同一组
_DAY_TOTAL_FROM = "14:55"   # 「采到的全天累计额」只认最后一个带着它的采样不早于这一刻的: 没采到收盘的是半路的数(ETF / 上证 / 深市的成交额都按它)


def _last_etf_sample(samples: list):
    """某一天的存档里最后一个带着 ETF 累计额的采样(只看 242 个分钟槽里的: 午休两头、收盘后那一档是抄来的, 以它为准不稳妥); 没有 → None"""
    return next((x for x in reversed(samples or [])
                 if x.get("etf") and _slot(str(x.get("t") or "")) is not None), None)


def _sampled_etf_final(date_iso: str):
    """某一天的存档里「采到的全天 ETF 累计额」(亿): 最后一个带着它的采样点的那个值, 要那个采样离收盘很近(不早于 _DAY_TOTAL_FROM)。
    累计额是从开盘起算的, 采样从几点开始不要紧; 要紧的是采到了收盘没有 — 没采到的(盘中停了机; 或者采样到了收盘、ETF 那一路
    却在收盘前就断了: 历史回补重建的半日档只把采到的值带到原来的末点、下午起接口一直没回全)是半路的数, 不当「昨日总量」。
    没有这一天的存档 / 不合要求 / 一个都没有 → None"""
    if not date_iso:
        return None
    last = _last_etf_sample(_day_samples(date_iso) or [])
    return last["etf"] if last and str(last["t"])[:5] >= _DAY_TOTAL_FROM else None


def _same_etf_basket(date_iso: str) -> bool:
    """这一天采的 ETF 是不是官方口径这一组(国家队 8 只)。
    先看这一天的存档里记的(payload 的 etf 一项: 改版后的代码写存档时记 etf = national, 改版前的存档没有这一项 = 另一组 8 只,
    合计碰巧差不差都算不同组 — 11-20 两组合计只差几个点, 按比例分就分错了)。不看采样点里带不带改版后才有的键:
    改版前的半日档被新代码回补重建之后样本也带着那些键(_blank 给的), 按键认会认错。
    新的一组再核一下数: 这一天走完了、行情库里有官方合计, 采到的合计却差了一成以上(某只整天没回之类)→ 也算不同组(采到的数不可靠)。
    只有最后一个带着 ETF 累计额的采样离收盘很近(不早于 _DAY_TOTAL_FROM)才核: 收盘前那一段没回全的时候(12-07 实测最后 10 分钟
    占全天的一成), 半路的累计额比官方合计少一截, 拿它核会把对的一天判成另一组。
    这一天还没走完(盘中, 采到的本来就少)、没有这一天的存档、或者还没有官方数 → True"""
    if not date_iso:
        return True
    payload = _day_payload(date_iso) or {}
    samples = payload.get("samples") or []
    if not samples:
        return True
    if payload.get("etf") != "national":
        return False                             # 改版前采的: 另一组
    if not _day_complete(samples):
        return True
    last = _last_etf_sample(samples)
    official = _etf_day_total(date_iso)
    if not last or not official or str(last["t"])[:5] < _DAY_TOTAL_FROM:
        return True
    return abs(last["etf"] / official - 1) <= _ETF_BASKET_TOL


def _mkline_etf_shape(prev: str) -> tuple:
    """前一交易日 prev(ISO)在腾讯最近 800 根分钟线里的形态: 国家队 8 只每分钟的量加在一起 →
    ({HH:MM: 那一分钟的量}(没累计) | None, 完不完整)。
    D1-26 / P4③: 8 只并行拉取(串行 8 秒 → 并行约 1 秒)。只取 prev 那一天的: 哪一只的窗口里没有这一天的整段
    (窗口头部截掉了)就不算它。完不完整 = 8 只是不是都取到了: 不完整的(断网 / 超时 / 正在退避)得重试;
    「那一天不在窗口里」(都取到了、只是没有那一天)永远是这样"""
    import collections
    from concurrent.futures import ThreadPoolExecutor
    codes = tuple(q for q, _db in _etf_list())
    if not codes or not prev:
        return None, True
    with ThreadPoolExecutor(max_workers=8) as ex:
        fetched = list(ex.map(_mkline, codes))
    day8 = prev.replace("-", "")
    usable = []
    for bars in fetched:
        day_bars = [b for b in (bars or []) if b[0][:8] == day8 and _slot(f"{b[0][8:10]}:{b[0][10:12]}") is not None]
        if day_bars and day_bars[0][0][8:12] <= "0931":      # 窗口头部截掉的不算
            usable.append(day_bars)
    if not usable:
        return None, all(bool(bars) for bars in fetched)
    volsum = collections.defaultdict(float)
    for day_bars in usable:
        for b in day_bars:
            volsum[f"{b[0][8:10]}:{b[0][10:12]}"] += float(b[5])
    # 8 只都取到了才算完整: 有的没取到(断网 / 超时, 或者正在按代码退避的那一分钟里)→ 形态照给(少几只, 按比例缩放之后差得不多),
    # 但这一份不完整, 调用方不缓存它、下一次再取。
    # 以前少几只的也当「完整」缓存, 一整天都是少几只的形态
    return (dict(volsum) or None), all(bool(bars) for bars in fetched)


def _prev_day_from_bars(display_date: str):
    """行情库里没有交易日历的时候: 上证的腾讯分钟线里, 显示日的前一交易日(ISO; 窗口里留着整整一天才算)"""
    bars = _mkline()
    if not bars:
        return None
    import collections
    days = collections.defaultdict(list)
    for b in bars:
        days[b[0][:8]].append(b)
    prev = _whole_prev_day(days, display_date)
    return f"{prev[:4]}-{prev[4:6]}-{prev[6:8]}" if prev else None


def _yday_etf(display_date: str, prev: str) -> tuple:
    """昨日 ETF 曲线的那一份(没缓存的时候现算) → (曲线, 完不完整)。总量和分钟形态分开定。

    总量(末值)按哪个来 —
    - 显示日采的是改版前那一组: 只能和前一交易日采到的同一组比 → 前一天采样里的收盘数(前一天走完了才算数);
      前一天一个数都没有 → 总量不给(不拿官方口径的另一组来比);
    - 显示日是官方口径这一组: 官方总额(etf_daily 里这 8 只的合计; 和行情库里别处的「宽基 ETF 成交额」一个数);
      官方还没有前一天的数(更新链没跑到)→ 前一天采的要是同一组就用它采到的, 不是同一组就不给。
    分钟形态 —
    - 前一交易日的存档里有每分钟的 ETF 累计额、而且它和显示日是同一组: 用存档(src = "archive");
    - 显示日是官方口径这一组、存档里没有可用的: 用腾讯分钟线里国家队 8 只在前一交易日的形态(src = "mkline");
    - 显示日采的是改版前那一组、存档里没有可用的: 不拿另一组的分钟形态来套 → 只有参考线、没有昨日那条线(points 空)。
    前一交易日查不到(行情库里没有交易日历)的时候, 以上证分钟线里找到的那一天为准。
    → {date, total_yi, anchor("official" 官方合计 / "sampled" 采到的数 / None 没有), src, points};
    没有可比的总量时 total_yi / anchor 是 None(页面不画参考线、不写「达成昨日」) — 不退回行情库里更早那一天的合计。
    完不完整: 要靠分钟线给形态、分钟线却暂时取不到 → 不完整(这一份不能缓存, 下次请求再试)"""
    old = not _same_etf_basket(display_date)
    frac, src, complete = None, None, True          # frac: 每一分钟走到总量的几分之几
    if prev and (old or _same_etf_basket(prev)):  # 同一组(或者显示日本来就只能和采到的比): 存档的形态用得上
        by_min = _archive_minutes(prev, "etf")
        ks = sorted(by_min, key=_slot) if by_min else []
        last = by_min[ks[-1]]["etf"] if ks else None
        if last:                                 # 存档里是累计额: 按末值等比拉齐
            frac, src = {m: by_min[m]["etf"] / last for m in ks}, "archive"
    if frac is None and not old:                  # 显示日是官方口径这一组、存档里没有可用的: 分钟线里这一组的形态。
        # 显示日采的是改版前那一组时不去拿: 那是另一组的形态, 套在另一组的总量上是两组拼在一起(以前照样拼)
        prev = prev or _prev_day_from_bars(display_date)
        shape, available = _mkline_etf_shape(prev) if prev else (None, True)
        all_vol = sum(shape.values()) if shape else 0.0
        if shape and all_vol > 0:                # 分钟线里是每分钟的量: 累计之后再按总量拉齐
            cum, frac = 0.0, {}
            for m in sorted(shape, key=_slot):
                cum += shape[m]
                frac[m] = cum / all_vol
            src = "mkline"
        if not available:                        # 8 只没取齐(暂时取不到 / 被退避跳过): 形态要么没有、要么只是先取到的那几只拼的 — 这一份不完整
            complete = False
    if not prev:
        return None, True
    prev_old = not _same_etf_basket(prev)
    sampled = _sampled_etf_final(prev)
    if old:
        anchor, kind = (sampled, "sampled") if sampled else (None, None)
    else:
        anchor, kind = _etf_day_total(prev), "official"
        if not anchor:
            anchor, kind = ((sampled, "sampled") if sampled and not prev_old else (None, None))
    out = {"date": prev, "total_yi": None if anchor is None else round(anchor, 1), "anchor": kind,
           "src": None, "points": {}}
    if anchor is None:
        return out, True
    if frac:
        out["points"] = {m: round(anchor * frac[m], 1) for m in frac}
        out["src"] = src
    return out, complete


def _yday_etf_curve(display_date: str) -> dict | None:
    """D1-26: 昨日宽基 ETF 累计成交额曲线(亿, HH:MM) → {date, total_yi, anchor, src, points}(见 _yday_etf)。
    按显示日缓存(2026-12-05): 昨日的曲线不会变; 原先每次请求都重拉 8 只 ETF 的分钟线, 盘中页面每 10 秒请求一次。
    行情库被写过就作废(_forget_quotes_db); 算的这一会儿正好被写过就不存(_cache_gen)。
    取不到的(None)、以及形态要靠分钟线却暂时没取到的那一份(只有参考线)不缓存, 下次请求再试"""
    if not display_date:
        return None
    _forget_quotes_db()
    hit = _yday_etf_curve_cache.get(display_date)
    if hit is not None:
        return hit
    gen = _cache_gen[0]
    try:
        out, complete = _yday_etf(display_date, _prev_open_day(display_date))
    except Exception as e:                              # noqa: BLE101   同 _yday_curve: 分钟线那边出岔子只是昨日曲线不给
        print(f"[rt] 昨日 ETF 曲线取不到: {e}")
        out, complete = None, True
    if out is not None and complete and gen == _cache_gen[0]:
        _yday_etf_curve_cache[display_date] = out
    return out


def _yday_amt_anchor(date_iso: str) -> float | None:
    """昨日上证官方成交额(亿, tushare index_daily 千元口径); 按日缓存(终值数据)"""
    hit = _yday_anchor_cache.get(date_iso)
    if hit is not None:
        return hit
    try:
        import tushare_api as T
        if not T.has_token():
            return None
        df = T.call("index_daily", "trade_date,amount", ts_code="000001.SH",
                    start_date=date_iso.replace("-", ""),
                    end_date=date_iso.replace("-", ""))
        v = float(df.iloc[0]["amount"]) / 1e5 if len(df) else None   # 千元→亿
    except Exception:                                       # noqa: BLE101
        v = None
    if v is not None:                 # 瞬时失败不缓存 — 下次请求重试
        _yday_anchor_cache[date_iso] = v
    return v


def _yday_from_archive(display_date: str) -> dict | None:
    """昨日曲线 ①: 前一交易日的存档里有每分钟的累计成交额和点位(采样时接口给的真值, 不出网)。
    末值拉齐到官方总额(行情库 index_daily); 库里还没有、或者和采到的差太多(量级 / 口径不对 — 正常两边是同一个数,
    12-03 / 12-04 / 12-07 实测差不到 0.01%)→ 不拉齐, 用采样到的原值"""
    prev = _prev_open_day(display_date)
    by_min = _archive_minutes(prev, "cumamt") if prev else None
    if not by_min:
        return None
    ks = sorted(by_min, key=_slot)
    last = by_min[ks[-1]]["cumamt"]
    anchor = _index_amount(prev)
    if anchor is not None and not _within(anchor, last):
        anchor = None
    k = anchor / last if anchor and last else 1.0
    return {"date": prev, "total_yi": round(anchor or last, 0), "src": "archive",
            "points": {m: round(by_min[m]["cumamt"] * k, 1) for m in ks},
            "px": {m: by_min[m]["close"] for m in ks if by_min[m].get("close") is not None}}


def _yday_from_mkline(display_date: str) -> dict | None:
    """昨日曲线 ②: 前一交易日没有可用的存档 — 腾讯最近 800 根分钟线里找那一天, 分钟量的形状 × 官方总额
    (指数点数×量非金额, 不能直接乘 — 实测偏差 2.3 倍)。窗口只够今天 + 前两天, 再往前的日子在窗口里只剩后半截:
    剩半截的不用 — 以前把它也按全天总额锚定画出来, 回看 12-02 时「昨日累计额」从 13:44 才开始、一路涨到全天总额(12-06 实测)"""
    bars = _mkline()
    if not bars:
        return None
    import collections
    days = collections.defaultdict(list)
    for b in bars:
        days[b[0][:8]].append(b)
    prev = _whole_prev_day(days, display_date)
    if not prev:
        return None
    prev_iso = f"{prev[:4]}-{prev[4:6]}-{prev[6:8]}"
    day_bars = days[prev]
    anchor = _yday_amt_anchor(prev_iso)
    if not anchor:
        return None
    cum, total, pts, px = 0.0, 0.0, {}, {}
    for b in day_bars:
        v = float(b[5])
        cum += v
        total += v
        hhmm = f"{b[0][8:10]}:{b[0][10:12]}"
        pts[hhmm] = cum
        try:                                   # 昨日同一时刻的点位(分时主图上的「昨日同时刻」那条虚线; 没有就只画累计额)
            px[hhmm] = float(b[2])
        except (IndexError, TypeError, ValueError):
            pass
    return {"date": prev_iso, "total_yi": round(anchor, 0), "src": "mkline",
            "points": {k: round(anchor * c / total, 1) for k, c in pts.items()}, "px": px}


def _yday_curve(display_date: str) -> dict | None:
    """昨日累计成交额曲线(亿, 按 HH:MM 对齐今日时刻)+ 同一时刻的点位(px, 分时主图上「昨日同时刻」那条虚线):
    前一交易日的存档 → 没有可用的存档才用腾讯分钟线。按显示日缓存; 行情库被写过就作废(_forget_quotes_db: 末值要拉齐到
    库里的官方额); 没取到的(None)不缓存, 下次请求再试"""
    if not display_date:
        return None                              # 空态(latest无任何样本日)
    _forget_quotes_db()
    hit = _yday_curve_cache.get(display_date)
    if hit is not None:
        return hit
    gen = _cache_gen[0]                                # 算的这一会儿实时库 / 行情库被写过: 结果不存(_closing_comps 同)
    try:
        out = _yday_from_archive(display_date) or _yday_from_mkline(display_date)
    except Exception as e:                              # noqa: BLE001   分钟线那边出了岔子只是昨日曲线不给, 页面数据照常
        print(f"[rt] 昨日曲线取不到: {e}")              # (以前异常穿出 latest(), 整个接口回 500)
        out = None
    if out and gen == _cache_gen[0]:
        _yday_curve_cache[display_date] = out
    return out


def recent_days(n: int = 5) -> list:
    """D1-27: 近N个交易日(ISO降序) — chips日历化(无档日也显示, 点击给提示)"""
    try:
        con = sqlite3.connect(
            f"file:{(CORE / 'data' / 'sentiment.db').as_posix()}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT cal_date FROM calendar WHERE is_open=1 AND cal_date<=? "
            "ORDER BY cal_date DESC LIMIT ?",
            (time.strftime("%Y%m%d"), int(n))).fetchall()
        con.close()
        return [_norm(r[0]) for r in rows]
    except Exception:                                      # noqa: BLE001
        return []


def _norm(ymd: str) -> str:
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}" if len(ymd) == 8 else ymd


# ── 指数概览 + 外围行情(2026-12-05, 实时行情页改版) ──
# 页面自己另起一个请求来取(/admin/api/rt/quotes): 这里要出网, 不能卡住分时 / 情绪那一路; 服务端带缓存,
# 多开几个页面也不会把请求成倍地打到接口上。只在非回看时取 — 回看某一天时页面用行情库里那天的收盘(meta.idxs)

QT_IDX_URL = "https://qt.gtimg.cn/q=" + ",".join(c for c, _n in IDX_ORDER)
QT_GLOBAL = (("hkHSI", "恒生指数"), ("hkHSTECH", "恒生科技"), ("usDJI", "道琼斯"), ("usIXIC", "纳斯达克"), ("usINX", "标普500"))
QT_GLOBAL_URL = "https://qt.gtimg.cn/q=" + ",".join(c for c, _n in QT_GLOBAL)
# 新浪: (代码, 名称, 最新价在第几个字段, 昨收 / 昨结在第几个字段)。字段没有官方文档, 按真实返回逐个对过(2026-12-05、12-11 两次):
# 期货 hf_ 开头: [0] 最新 [2] 买价 [3] 卖价 [4] 最高 [5] 最低 [7] 昨结 [8] 开盘;
# 外汇 / 美元指数: [1] 最新 [5] 昨收 [6] 最高 [7] 最低。[3] 也是个和昨收很近的数(两次实测差 0.001 / 0.014), 哪一个才是昨收没有被证实:
#   12-05 的报文里「最新 − [5]」等于报文自己给的涨跌额, 12-11 的是「最新 − [3]」; 东财给的昨收 12-11 和 [5] 只差 0.0001。
#   按哪一个算, 涨跌幅差 0.01 ~ 0.02 个百分点 — 取 [5]
# 「美元/离岸人民币」的涨跌是这一对汇率的: 涨 = 人民币贬 — 名字里带上「美元/」, 免得红字被读成人民币升值
SINA_GLOBAL = {"hf_CHA50CFD": ("A50期货", 0, 7), "fx_susdcnh": ("美元/离岸人民币", 1, 5), "DINIW": ("美元指数", 1, 5),
               "hf_GC": ("COMEX黄金", 0, 7), "hf_CL": ("NYMEX原油", 0, 7)}
SINA_GLOBAL_URL = "https://hq.sinajs.cn/list=" + ",".join(SINA_GLOBAL)
# 缓存留多久(秒): 盘中 / 其余时间 / 两块都没取到(别把空结果留两分钟)。盘中的页面 10 秒刷一回, 缓存比它还短的话一个页面开着也每回都出网
_Q_TTL_LIVE, _Q_TTL_IDLE, _Q_TTL_FAIL = 30, 120, 10
_q_lock = threading.Lock()
_q_cache = {"at": None, "v": None, "fail": False}


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and math.isfinite(x) else None           # NaN / ±inf 都不算数: inf 写进 JSON 是 `Infinity`, 浏览器解析不了, 整份都废了


_QT_TS = re.compile(r"^(?:\d{14}|\d{4}[-/]\d{2}[-/]\d{2} \d{2}:\d{2}:\d{2})$")   # 腾讯报文里的时间戳: 20261204161427 / 2026/12/04 18:31:13 / 2026-12-04 16:48:34


def _parse_qt_list(text: str) -> dict:
    """腾讯 qt 多码应答 → {代码: {name, price, prev, open, pct, high, low, amt(亿), t}}。
    现价 / 昨收 / 今开固定在开头的第 3 ~ 5 个字段; 再往后的字段数各种品种并不一样(12-06 的真实报文: 北证50 87 个、
    港股 78 个、美股 73 个, 其余 88 个), 时间戳 12-05 / 12-06 两次实测各种品种都在第 30 个(0 起) — 但不赌这个位置:
    先在后面一段里找时间戳(前面那段的成交量也可能是 14 位数字), 涨跌点 / 涨跌幅 / 最高 / 最低 / 成交额(万)按它往下数。
    对不上号的整条不要, 宁可不画也不画错: 报文里的涨跌幅(ts + 2)和自己按现价、昨收算的差得多, 说明这份报文的字段位置不是想的那样。
    现价不是数或者是 0(没开盘的品种)、找不到时间戳的同样不要; 今开 / 最高 / 最低是 0 的当没有(开盘前的报文这三个就是 0,
    以前 0 被当成数, 指标卡上写着「开 0.00 · 高 0.00 · 低 0.00」) — 不把 0 / 「-」画到页面上"""
    out = {}

    def pos(i):                                # 第 i 个字段当「正数」读: 不是数 / 0 / 负数 → None
        v = _num(f[i]) if len(f) > i else None
        return v if v and v > 0 else None

    for m in re.finditer(r'v_(\w+)="([^"]*)"', text or ""):
        f = m.group(2).split("~")
        price, prev = pos(3), pos(4)
        ts = next((i for i in range(20, len(f) - 7) if _QT_TS.match(f[i])), None)
        if price is None or prev is None or ts is None:
            continue
        pct = round((price / prev - 1) * 100, 2)
        said = _num(f[ts + 2])                      # 报文里的涨跌幅: 拿它核对自己找的位置对不对
        if said is None or abs(said - pct) > 0.05:
            continue
        amt = pos(ts + 7)
        out[m.group(1)] = {"name": f[1], "price": price, "prev": prev, "open": pos(5),
                           "pct": pct, "high": pos(ts + 3), "low": pos(ts + 4),
                           "amt": round(amt / 1e4, 1) if amt else None, "t": f[ts]}
    return out


def _parse_sina(text: str) -> dict:
    """新浪 hq 应答 → {代码: {price, pct}}(只认 SINA_GLOBAL 里列了的; 最新价 / 昨结不是数、不是有限的正数(0 / NaN / inf)的不要 —
    和腾讯那边同一个规矩: 0 会画成「-100%」, NaN 会让整个接口的 JSON 非法)"""
    out = {}
    for m in re.finditer(r'hq_str_(\w+)="([^"]*)"', text or ""):
        spec = SINA_GLOBAL.get(m.group(1))
        if not spec:
            continue
        f = m.group(2).split(",")
        try:
            price, prev = float(f[spec[1]]), float(f[spec[2]])
        except (IndexError, ValueError):
            continue
        if price > 0 and prev > 0 and math.isfinite(price) and math.isfinite(prev):
            out[m.group(1)] = {"price": price, "pct": round((price / prev - 1) * 100, 2)}
    return out


def _fetch_quotes() -> dict:
    """三个接口并行取; 哪个不通就少哪一块(missing 里写明), 不连累别的 → quotes() 的那一份。
    每一路出了岔子(_curl 自己现在不抛了, 这里是兜底: 别的异常)只当这一路没取到: 以前 _curl 遇到按本地编码解不开的正文会抛异常、
    穿出 quotes(), 接口回 500、缓存也没写, 页面每 10 秒的刷新把它打成连珠炮"""
    from concurrent.futures import ThreadPoolExecutor
    from probe_rt import _curl

    def get(url, referer=""):
        try:
            return _curl(url, 6, referer)
        except Exception:                          # noqa: BLE101
            return 0, ""

    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = (ex.submit(get, QT_IDX_URL), ex.submit(get, QT_GLOBAL_URL), ex.submit(get, SINA_GLOBAL_URL, "https://finance.sina.com.cn"))
        (c_idx, b_idx), (c_glb, b_glb), (c_sina, b_sina) = [f.result() for f in futs]
    idx_q = _parse_qt_list(b_idx) if c_idx == 200 else {}
    out = {"idx": [], "global": [], "missing": []}
    for code, name in IDX_ORDER:
        q = idx_q.get(code)
        if q:
            out["idx"].append(dict(code=code, name=name, **{k: q[k] for k in ("price", "pct", "amt", "open", "high", "low", "t")}))
    glb_q = _parse_qt_list(b_glb) if c_glb == 200 else {}
    for code, name in QT_GLOBAL:
        q = glb_q.get(code)
        if q:
            out["global"].append({"code": code, "name": name, "price": q["price"], "pct": q["pct"], "t": q["t"]})
    sina = _parse_sina(b_sina) if c_sina == 200 else {}
    for code, (name, _i, _p) in SINA_GLOBAL.items():
        q = sina.get(code)
        if q:
            out["global"].append({"code": code, "name": name, **q})
    if not out["idx"]:
        out["missing"].append("idx")
    if not out["global"]:
        out["missing"].append("global")
    return out


_Q_WAIT = 15              # 秒: 还一次都没取到过行情概览时, 等正在取的那个线程最多这么久(三路各最长等 6 秒)


def quotes(now: datetime = None) -> dict:
    """指数概览(11 个) + 外围(10 项), 带缓存: 盘中 30 秒、其余时间 120 秒; 两块都没取到的结论只留 10 秒
    (只少一块的按正常的留: 新浪那几项不通是常事, 不值得为它把三路都重取一遍)。
    两个请求同时到时只出一个线程去取(取的那一个握着锁); 这时又来的请求**不排在它后面** — 上游卡住的时候(三路各最长等 6 秒)
    排在锁上的请求会把服务的工作线程占光, 别的页面也跟着不动 — 手里有上一次的数就先把那一份给出去(带着它自己的时刻,
    页面 10 秒后又来要), 还一次都没取到过(刚启动后的头几个请求)才等它取完。缓存的时刻记在取到之后。
    → {ts 服务端时刻, idx: [{code, name, price, pct, amt, open, high, low, t}], global: [{code, name, price, pct, t?}],
        missing: 取不到的那几块}"""
    now = now or _now()
    if not _q_lock.acquire(blocking=False):        # 别的线程正在取
        stale = _q_cache["v"]
        if stale is not None:
            return dict(stale)
        if not _q_lock.acquire(timeout=_Q_WAIT):   # 还没有任何一份(刚启动): 等它取完; 等不到(它卡死了)就如实说
            return {"ts": now.strftime("%Y-%m-%d %H:%M:%S"), "idx": [], "global": [], "missing": ["idx", "global"]}
    try:
        at, v = _q_cache["at"], _q_cache["v"]
        if v is not None and at is not None:
            ttl = _Q_TTL_FAIL if len(_q_cache["fail"]) == 2 else (_Q_TTL_LIVE if is_market_time(at) else _Q_TTL_IDLE)
            if (now - at).total_seconds() < ttl:
                return dict(v)
        got = _fetch_quotes()
        done = _now()
        got["ts"] = done.strftime("%Y-%m-%d %H:%M:%S")
        _q_cache.update(at=done, v=got, fail=list(got["missing"]))
        return dict(got)
    finally:
        _q_lock.release()
