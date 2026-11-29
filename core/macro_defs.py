# -*- coding: utf-8 -*-
"""宏观策略页 · 数据序列登记表(纯常量与纯函数, 不 import pandas)。

采集(core/fetch_macro.py)、页面接口(server/macro.py)、数据管理(server/market.py)三处共用这一份口径。

存储: macro.db 的 macro_data 是一张长表 (code, date, value), 一个序列一行一个观测值。
date 是**所属期**的最后一天, 不是发布日: 日频 = 当天, 月频 = 当月最后一天, 季频 = 当季末月的最后一天。

入库前的两道闸在 check_rows: 合理值域、与上一个已入库值相比的环比。
"""
import math
import re
from calendar import monthrange
from datetime import date, timedelta
from typing import NamedTuple

D, M, Q = "D", "M", "Q"                 # 日频 / 月频 / 季频

_EM, _TS = "东财数据中心", "tushare"


class Series(NamedTuple):
    code: str
    name: str            # 全名(悬停 / 表格)
    short: str           # 短名(图例 / 总览卡片)
    freq: str            # D / M / Q
    unit: str            # 显示单位
    decimals: int
    source: str          # 给人看的来源
    since: str           # 历史起点: 日频 YYYY-MM-DD / 月频 YYYY-MM / 季频 YYYYQn
    lo: float            # 合理值域(含两端)
    hi: float
    jump: float = 0.0    # 环比上限(与上一个已入库值相比的比例); 0 = 不检查
    jump_abs: float = 0.0  # 环比的绝对下限: 变化没超过它就不算跳变(给接近 0 的序列用)
    stale: tuple = ()    # 健康度改按「距最新一期多少天」判时的 (落后, 异常) 天数; 空 = 按频率的默认规则

    @property
    def start(self) -> str:
        """历史起点的 ISO 日期: 这个序列不收比它更早的观测值(同一个数据源里各序列的起点可能不一样)"""
        if self.freq == D:
            return self.since
        if self.freq == M:
            return month_end(self.since)
        y, q = parse_quarter(self.since)
        return quarter_end(y, q)


def _s(code, name, short, freq, unit, decimals, source, since, lo, hi, jump=0.0, jump_abs=0.0, stale=()):
    return Series(code, name, short, freq, unit, decimals, source, since, lo, hi, jump, jump_abs, stale)


# 顺序 = 总览接口里序列的先后。每个序列的值域按各自历史极值(2026-11 实测)留了很宽的余量; 环比上限取「历史最大环比
# 再留余量」(实测的几个大数: 中国 2 年期单日 22%、沪金 13.2%、INE 原油 16.1%、单季 GDP 从三季度到四季度 +34%)。
# 环比的绝对下限(利率类才有): 变化没超过它就不算跳变 — 美国 2 年期在 0.1 ~ 1% 的低位时单日 +40%(才 0.05 ~ 0.36 个
# 百分点)是常事, 所以下限 0.5 个百分点; 中国国债的利率从来没这么低过(2006 年以来单日最大 17.5% / 0.31 个百分点),
# 下限 0.3 个百分点 — 用 0.5 的话在现在 1.2% ~ 1.6% 的水平上实际容忍到 31% ~ 41%, 登记的 30% 就名存实亡了。
SERIES = {s.code: s for s in (
    # ── 利率与汇率(日频) ──
    _s("cn10y", "中国国债收益率·10年期", "中国10年", D, "%", 2, _EM, "2005-01-01", 0.2, 8.0, 0.3, 0.3),
    _s("us10y", "美国国债收益率·10年期", "美国10年", D, "%", 2, _TS, "2005-01-01", 0.0, 25.0, 0.3, 0.5),
    _s("cn2y", "中国国债收益率·2年期", "中国2年", D, "%", 2, _EM, "2005-01-01", 0.2, 8.0, 0.3, 0.3),
    _s("cn5y", "中国国债收益率·5年期", "中国5年", D, "%", 2, _EM, "2005-01-01", 0.2, 8.0, 0.3, 0.3),
    _s("cn30y", "中国国债收益率·30年期", "中国30年", D, "%", 2, _EM, "2005-01-01", 0.2, 9.0, 0.3, 0.3),
    _s("us2y", "美国国债收益率·2年期", "美国2年", D, "%", 2, _TS, "2005-01-01", 0.0, 25.0, 0.3, 0.5),
    _s("shibor_3m", "Shibor·3个月", "Shibor 3M", D, "%", 2, _TS, "2006-10-08", 0.3, 20.0),
    _s("shibor_1y", "Shibor·1年", "Shibor 1Y", D, "%", 2, _TS, "2006-10-08", 0.3, 20.0, 0.35, 0.5),
    _s("shibor_on", "Shibor·隔夜", "Shibor 隔夜", D, "%", 2, _TS, "2006-10-08", 0.3, 20.0),
    # LPR 每月 20 日发布一次: 库里的最新日期平常就有 9 ~ 30 天, 不能按日频的天数判
    _s("lpr_1y", "贷款市场报价利率 LPR·1年期", "LPR 1年", D, "%", 2, _TS, "2013-10-25", 1.0, 12.0, 0.3, 0.5, (40, 80)),
    _s("lpr_5y", "贷款市场报价利率 LPR·5年期以上", "LPR 5年", D, "%", 2, _TS, "2019-08-20", 1.0, 12.0, 0.3, 0.5, (40, 80)),
    _s("usdcnh", "美元兑离岸人民币", "美元兑离岸人民币", D, "", 4, _TS, "2012-02-18", 5.5, 8.5, 0.15),
    # ── 海外市场(日频, 各自所在市场的交易日) ──
    _s("spx", "标普500指数", "标普500", D, "", 0, _TS, "2005-01-04", 500.0, 20000.0, 0.3),
    _s("hsi", "恒生指数", "恒生指数", D, "", 0, _TS, "2005-01-04", 5000.0, 100000.0, 0.3),
    _s("n225", "日经225指数", "日经225", D, "", 0, _TS, "2005-01-04", 5000.0, 100000.0, 0.3),
    _s("gold", "沪金主力连续(元/克)", "沪金主力", D, "", 2, _TS, "2010-01-04", 100.0, 5000.0, 0.25),
    _s("crude", "INE原油主力连续(元/桶)", "INE原油主力", D, "", 2, _TS, "2018-03-26", 50.0, 3000.0, 0.3),
    # ── 景气度与物价(月频) ──
    _s("pmi", "制造业PMI", "制造业PMI", M, "", 1, _TS, "200501", 20.0, 80.0),
    _s("pmi_prod", "制造业PMI·生产指数", "生产", M, "", 1, _TS, "200501", 20.0, 80.0),
    _s("pmi_order", "制造业PMI·新订单指数", "新订单", M, "", 1, _TS, "200501", 20.0, 80.0),
    _s("pmi_nm", "非制造业PMI·商务活动", "非制造业", M, "", 1, _TS, "200701", 20.0, 80.0),
    _s("pmi_all", "综合PMI·产出指数", "综合PMI", M, "", 1, _TS, "201701", 20.0, 80.0),
    _s("cpi_yoy", "CPI·同比", "CPI同比", M, "%", 1, _TS, "200501", -15.0, 30.0),
    _s("ppi_yoy", "PPI·同比", "PPI同比", M, "%", 1, _TS, "200501", -20.0, 40.0),
    # ── 货币与信用(月频) ──
    _s("m1_yoy", "M1·同比", "M1同比", M, "%", 1, _TS, "200501", -20.0, 60.0),
    _s("m2_yoy", "M2·同比", "M2同比", M, "%", 1, _TS, "200501", -5.0, 40.0),
    _s("sf_inc", "社会融资规模增量·当月值", "社融增量", M, "亿元", 0, _TS, "200501", -20000.0, 150000.0),
    _s("sf_stock", "社会融资规模存量", "社融存量", M, "万亿元", 2, _TS, "200501", 1.0, 5000.0, 0.15),
    # ── 国内生产总值(季频, 现价) ──
    # gdp_q 的环比上限: 四季度的单季 GDP 比三季度大三成多(2007 ~ 2010 年实测 32% ~ 34%)
    _s("gdp_q", "GDP·单季(现价)", "单季GDP", Q, "万亿元", 2, _TS, "2000Q1", 0.3, 300.0, 0.5),
    _s("gdp_ttm", "GDP·滚动4季(现价)", "滚动4季GDP", Q, "万亿元", 2, _TS, "2000Q1", 8.0, 2000.0, 0.15),
    _s("gdp_yoy", "GDP·累计同比(官方)", "GDP累计同比", Q, "%", 1, _TS, "2000Q1", -15.0, 30.0),
)}

# 每个数据源里有哪几个序列(一个数据源 = 一次或几次接口调用, 一起成功或一起失败)。顺序 = 日增时的调用顺序。
SOURCES = {
    "cn_yield": ("中美国债收益率", ("cn10y", "cn2y", "cn5y", "cn30y")),
    "us_yield": ("美国国债收益率", ("us10y", "us2y")),
    "shibor": ("Shibor", ("shibor_3m", "shibor_1y", "shibor_on")),
    "lpr": ("LPR", ("lpr_1y", "lpr_5y")),
    "fx": ("美元兑离岸人民币", ("usdcnh",)),
    "fut": ("黄金与原油期货", ("gold", "crude")),
    "global": ("全球指数", ("spx", "hsi", "n225")),
    "pmi": ("PMI", ("pmi", "pmi_prod", "pmi_order", "pmi_nm", "pmi_all")),
    "price": ("CPI 与 PPI", ("cpi_yoy", "ppi_yoy")),
    "money": ("货币供应量", ("m1_yoy", "m2_yoy")),
    "sf": ("社会融资规模", ("sf_inc", "sf_stock")),
    "gdp": ("GDP", ("gdp_q", "gdp_ttm", "gdp_yoy")),
}
SOURCE_OF = {code: key for key, (_name, codes) in SOURCES.items() for code in codes}   # 序列 → 数据源

# 月频数据源(其余除 GDP 外都是日频): 日增时重拉最近几个月; 除 PMI(月末当天就公布)外, 次月 1 ~ 8 日不去取 —
# 那时上个月的数还没公布(具体天数与窗口在 core/fetch_macro.py)
MONTHLY_SOURCES = ("pmi", "price", "money", "sf")

# ── 健康度 ──
# 日频: 距库里最新一期超过 (落后, 异常) 天 — 留出长假 + 1 天的发布延迟(宏观序列不走 A 股交易日历: 美债按美国
# 工作日, 离岸人民币 24 小时交易)。月频: 次月 MONTH_READY_DAY 日起要有上个月的数, 再宽一个月才落后;
# 季频(GDP): 公布月的 25 日起采用上一季(见 usable_gdp_quarter), 那之后还没有算落后, 再缺一季算异常。
STALE_DAYS = {D: (10, 30)}
MONTH_READY_DAY = 16

# ── 环比闸 ──
# 只在与上一个已入库值间隔不长时生效(日频 35 天 / 月频 92 天 / 季频 400 天): 长时间停更后重新取数, 新值本来
# 就该和旧值差得很远, 这时不拦。
JUMP_GAP_DAYS = {D: 35, M: 92, Q: 400}
# 与上一个值差得远的新值先不给写: 后面再连着来 CONFIRM 个彼此一致的新值, 就认定是新水平(源端换了口径,
# 实测过两处: 30 年期国债 2003-11 由 2.75 跳到 4.29, 社融存量 2017-01 一个月涨 18%), 这几个一起放行;
# 中间只要有一个值回到了原来的水平附近, 前面那些就是毛刺, 丢掉。库里还没有上一个值时(全新序列), 这批的第一个值
# 也要被后面的值证实(实测: 30 年期国债 2005-01-04 的 2.06 是脏数据, 第二天起一直在 4.9 上下)。
CONFIRM = {D: 3, M: 2, Q: 2}

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------- 日期与期间

def ymd_to_iso(s) -> str | None:
    """'YYYYMMDD' → 'YYYY-MM-DD'; 不是合法日期返回 None"""
    s = str(s or "").strip()
    if not re.fullmatch(r"\d{8}", s):
        return None
    try:
        date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def month_end(ym) -> str | None:
    """'YYYYMM' → 当月最后一天 'YYYY-MM-DD'; 不是合法年月返回 None"""
    s = str(ym or "").strip()
    if not re.fullmatch(r"\d{6}", s):
        return None
    y, m = int(s[:4]), int(s[4:6])
    if not 1 <= m <= 12:
        return None
    return f"{y:04d}-{m:02d}-{monthrange(y, m)[1]:02d}"


def month_shift(ym: str, n: int) -> str:
    """'YYYYMM' 加减 n 个月"""
    y, m = int(ym[:4]), int(ym[4:6])
    k = y * 12 + (m - 1) + n
    return f"{k // 12:04d}{k % 12 + 1:02d}"


def months_between(later_ym: str, earlier_ym: str) -> int:
    """两个 'YYYYMM' 相差的月数"""
    return (int(later_ym[:4]) - int(earlier_ym[:4])) * 12 + int(later_ym[4:6]) - int(earlier_ym[4:6])


def quarter_end(y: int, q: int) -> str:
    """(年, 季) → 季末月的最后一天"""
    return month_end(f"{y:04d}{q * 3:02d}")


def parse_quarter(s) -> tuple[int, int] | None:
    """'YYYYQn' → (年, 季)"""
    m = re.fullmatch(r"(\d{4})Q([1-4])", str(s or "").strip())
    return (int(m[1]), int(m[2])) if m else None


def usable_gdp_quarter(day_iso: str) -> tuple[int, int]:
    """截至 day_iso 已经可以采用的 GDP 季度。

    季度 GDP 在 1 / 4 / 7 / 10 月的中下旬公布(近年: 1 月 17 日前后、4 月 16 ~ 18 日、7 月 15 ~ 17 日、
    10 月 18 ~ 20 日), 这里从当月 25 日起采用 — 不会用到还没公布的数。
    原先按「公布滞后一个季度」的月份规则, 一年里有 11 个月用的是更早一个季度的滚动 GDP(只有 1 月上中旬相同)。"""
    y, m, d = (int(x) for x in day_iso.split("-"))
    if (m, d) >= (10, 25):
        return (y, 3)
    if (m, d) >= (7, 25):
        return (y, 2)
    if (m, d) >= (4, 25):
        return (y, 1)
    if (m, d) >= (1, 25):
        return (y - 1, 4)
    return (y - 1, 3)


def days_between(later: str, earlier: str) -> int | None:
    """两个 ISO 日期相差的自然日(晚的在前); 认不出返回 None"""
    try:
        return (date.fromisoformat(later) - date.fromisoformat(earlier)).days
    except (ValueError, TypeError):
        return None


def shift_iso(iso: str, days: int) -> str:
    """ISO 日期加减天数"""
    return (date.fromisoformat(iso) + timedelta(days=days)).isoformat()


# ---------------------------------------------------------------- GDP: 累计值 → 单季 / 滚动四季

def gdp_series(rows, since="2000Q1") -> dict:
    """tushare cn_gdp 的行 → 三条季频序列, 各自按季末日期升序:
      gdp_q    单季 GDP(万亿元, 现价)
      gdp_ttm  连续 4 个单季之和(万亿元)
      gdp_yoy  官方累计同比(%)
    rows: [(quarter 'YYYYQn', 累计 GDP(亿元), 官方累计同比), ...], 顺序任意。
    cn_gdp 的 gdp 是**累计值**(Q2 = 上半年, Q3 = 前三季度, Q4 = 全年), 所以先对同年相邻两季的累计值差分;
    缺了上一季的累计值时这个季度的单季值算不出来, 不出(只有早年才有只列了 Q4 的年份)。"""
    cum = {}
    for qtr, g, yoy in rows:
        yq = parse_quarter(qtr)
        g = _num(g)
        if yq and g is not None:
            cum[yq] = (g, _num(yoy))
    single = {}
    for (y, q), (g, _yoy) in cum.items():
        if q == 1:
            v = g
        elif (y, q - 1) in cum:
            v = g - cum[(y, q - 1)][0]
        else:
            continue                   # 缺了上一季的累计值: 这个季度的单季值算不出来(只有早年才有只列了 Q4 的年份)
        if v > 0:                      # 累计值修订后倒挂(单季值不为正): 不可信, 不用 — 滚动四季也不能把它加进去
            single[(y, q)] = v
    lo = parse_quarter(since) or (0, 1)
    out = {"gdp_q": [], "gdp_ttm": [], "gdp_yoy": []}
    for yq in sorted(cum):                # 官方累计同比: 有数的季度都出, 不管单季值算不算得出来
        yoy = cum[yq][1]
        if yq >= lo and yoy is not None:
            out["gdp_yoy"].append((quarter_end(*yq), yoy))
    for yq in sorted(single):
        if yq < lo:
            continue
        y, q = yq
        end = quarter_end(y, q)
        out["gdp_q"].append((end, round(single[yq] / 1e4, 4)))
        k = y * 4 + (q - 1)             # 季度的序号(相邻季度相差 1)
        four = [((k - i) // 4, (k - i) % 4 + 1) for i in range(4)]
        if all(yq2 in single for yq2 in four):
            out["gdp_ttm"].append((end, round(sum(single[yq2] for yq2 in four) / 1e4, 2)))
    return out


# ---------------------------------------------------------------- 入库前的检查

def _num(v) -> float | None:
    """转成有限数; 空、NaN、认不出的文字都返回 None"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _far(spec: Series, value: float, base, day: str) -> bool:
    """value 与 base(日期, 值)相比算不算「差得远」: 环比超过上限, 且两者挨得近(间隔不长)。base 为空不算。
    同一天的值被修订时也按环比看(间隔 0 天): 库里最新那天的值被改得面目全非, 多半是源端的毛刺"""
    if not spec.jump or base is None:
        return False
    gap = days_between(day, base[0])
    if gap is None or gap < 0 or gap > JUMP_GAP_DAYS[spec.freq] or not base[1]:
        return False
    return abs(value - base[1]) > max(spec.jump * abs(base[1]), spec.jump_abs)


def check_rows(spec: Series, rows, prev=None, today=None) -> tuple:
    """一个序列的一批观测值入库前的检查 → (可以写的, 被拦下的, 认定为新水平放行的个数)。

    可以写的: [(date, value)] 按日期升序; 被拦下的: [(date, value, 原因)]。
    拦的是: 空值、日期不对、未来的日期、超出合理值域、环比跳变。
    同一个日期出现多次时留最后出现的那一个。
    prev: (date, value) 环比闸的基准 — 库里在这批第一个日期之前的最后一个观测值(没有就是 None)。
    调用方(core/fetch_macro._store)按这批的第一个日期去库里查, 不要直接传「库里的最后一期」: 日增的批次比它早,
    与它比不出先后。today: ISO 日期, 默认今天。"""
    today = today or date.today().isoformat()
    by_date, bad = {}, []
    for d, v in rows:
        f = _num(v)
        if f is None:
            bad.append((str(d), v, "空值"))
            continue
        d = str(d)
        if not _ISO_RE.match(d) or days_between(d, d) != 0:
            bad.append((d, f, "日期不对"))
            continue
        if d > today:
            bad.append((d, f, "未来的日期"))
            continue
        if not spec.lo <= f <= spec.hi:
            bad.append((d, f, "超出合理值域"))
            continue
        by_date[d] = f
    ok, pend, shifted = [], [], 0
    last = tuple(prev) if prev else None
    head = None                         # 库里没有上一个值时, 这批的第一个值也先算待证实
    for d in sorted(by_date):
        f = by_date[d]
        if last is None:
            last, head = (d, f), (d, f)
            ok.append((d, f))
            continue
        if not _far(spec, f, last, d):
            if pend:                      # 回到了原来的水平附近: 刚才那些差得远的是毛刺
                bad.extend((bd, bf, "环比跳变") for bd, bf in pend)
                pend = []
            ok.append((d, f))
            last, head = (d, f), None
            continue
        pend.append((d, f))
        k = CONFIRM[spec.freq]
        tail = pend[-k:]
        if len(pend) >= k and all(not _far(spec, tail[i][1], tail[i - 1], tail[i][0]) for i in range(1, k)):
            bad.extend((bd, bf, "环比跳变") for bd, bf in pend[:-k])
            if head is not None and _far(spec, tail[0][1], head, tail[0][0]):
                ok.remove(head)          # 第一个值与证实了的新水平差得远: 它才是毛刺
                bad.append((*head, "环比跳变"))
            ok.extend(tail)               # 新水平被后面的值证实
            shifted += len(tail)
            pend = []
            last, head = tail[-1], None
    bad.extend((bd, bf, "环比跳变") for bd, bf in pend)
    return ok, bad, shifted


def staleness(spec: Series, last_date: str | None, today: str | None = None) -> str:
    """一个序列的健康度: ok / warn(落后)/ bad(异常)/ none(库里没有数据)。规则见 STALE_DAYS 上面的说明"""
    if not last_date:
        return "none"
    today = today or date.today().isoformat()
    warn, bad = spec.stale or STALE_DAYS.get(spec.freq) or (0, 0)
    if spec.freq == M:
        lag = months_between(today[:4] + today[5:7], last_date[:4] + last_date[5:7])
        ready = 1 if int(today[8:]) >= MONTH_READY_DAY else 2      # 今天至少应该有几个月前的
        return "ok" if lag <= ready else "warn" if lag == ready + 1 else "bad"
    if spec.freq == Q:
        y, q = usable_gdp_quarter(today)
        if last_date >= quarter_end(y, q):
            return "ok"
        return "warn" if last_date >= quarter_end(*_prev_quarter(y, q)) else "bad"
    age = days_between(today, last_date)
    if age is None:
        return "bad"
    return "ok" if age <= warn else "warn" if age <= bad else "bad"


def _prev_quarter(y: int, q: int) -> tuple[int, int]:
    return (y, q - 1) if q > 1 else (y - 1, 4)
