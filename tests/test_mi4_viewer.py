# -*- coding: utf-8 -*-
"""MI-4 情绪图多指数 · 情绪图页面(docs/开发计划-情绪图多指数.md 第 5 节 MI-4; 用户 11-27 确认做板块两融余额、成分股口径广度)

① 页签载荷里新增的两块副图数据(core/viewer.py _index_aux): 板块两融余额(创业板 / 科创板, aux.bmargin / aux.bn)、
   成分股广度(三个指数, aux.breadth = 上涨占比 / 站上 20 日线占比)。深证成指没有板块级两融(深市本来就是交易所口径);
   表还没建、没有这个指数的行、占比的分母为 0 时各项为空, 其余副图与上证的数据不受影响;
② 页面脚本: tests/viewer_behavior.js(手写 ECharts 桩)与 tests/viewer_echarts_real.js(仓库自带的 ECharts, 服务端渲染)
   末尾各有 MI-4 的一节。
夹具沿用 MI-3 的临时库(tests/test_mi3_viewer.py 的 env), 再加上 MI-4 的三张表; 不调真实接口。"""
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))

import board_margin as BM                # noqa: E402
import index_breadth as IB               # noqa: E402
import viewer as VW                      # noqa: E402
from test_mi3_viewer import CFG, CODES, N, _node, _tab, env  # noqa: F401  (env 是夹具)

BM_START, KCB_START, BR_START = 400, 200, 300        # 板块两融 / 成分股广度各有数的日子数(都到最新一天)
BM_MARK_AT = BM_START - 100                         # 创业板两融的标的在第 300 天里扩容(500 → 975 只), 当天余额翻倍
NC = {"0.399001": 500, "0.399006": 100, "1.000688": 52}   # 各指数成分股快照里的只数


def _add_mi4_tables(env):
    """在 MI-3 的临时库上加上 MI-4 的三张表: 板块两融(创业板自 BM_START 天前、科创板自 KCB_START 天前;
    创业板的标的在第 BM_MARK_AT 天里扩容, 扩容前的余额只有一半)、三个指数的成分股广度(自 BR_START 天前;
    每条序列的头 19 天没有 20 日线 — 两只新股)"""
    iso, n = env["iso"], N
    con = sqlite3.connect(str(env["path"]))
    con.executescript(BM.SCHEMA)
    con.executescript(IB.W_SCHEMA + ";" + IB.B_SCHEMA)
    for i in range(n - BM_START, n):                       # 两融余额 = 融资 + 融券; 每天 +1 亿
        half = 0.5 if i < n - BM_MARK_AT else 1.0          # 扩容前只有 500 只是标的: 余额也只有一半
        con.execute("INSERT INTO board_margin VALUES(?,?,?,?,?,?,?)",
                    ("CYB", iso[i], (3.98e11 + i * 1e8) * half, 2.0e9, (4.0e11 + i * 1e8) * half, 2.2e10,
                     500 if i < n - BM_MARK_AT else 975))
    for i in range(n - KCB_START, n):
        con.execute("INSERT INTO board_margin VALUES(?,?,?,?,?,?,?)",
                    ("KCB", iso[i], 2.584e11 + i * 1e8, 1.6e9, 2.6e11 + i * 1e8, 1.5e10, 607))
    for code, nc in NC.items():
        for i in range(n - BR_START, n):
            young = i < n - BR_START + 19
            con.execute("INSERT INTO index_breadth VALUES(?,?,?,?,?,?,?)",
                        (code, iso[i], nc - 2, i % (nc - 2), 0 if young else nc - 4, 0 if young else 7, nc))
    con.commit()
    con.close()


@pytest.fixture()
def env4(env):
    _add_mi4_tables(env)
    return env


# ════════════ ① 页签载荷 ════════════

def test_tab_aux_board_margin_and_breadth(env4):
    """板块两融(创业板指 / 科创50): 元 → 亿取一位小数, 对齐本页签的日期轴, 标的只数与扩容日另存; 交易所口径的
    那条照带; 成分股广度(三个指数): 占比 = 只数 ÷ 分母, 一位小数"""
    P = VW.build_payload(CFG)
    a, b, c = (_tab(P, k) for k in CODES)
    n, iso = N, env4["iso"]
    assert len(b["aux"]["bmargin"]) == n and b["aux"]["bmargin"][n - BM_START - 1] is None
    assert b["aux"]["bmargin"][n - BM_START] == pytest.approx((4000 + n - BM_START) * 0.5, abs=0.06)   # 扩容前: 余额只有一半
    assert b["aux"]["bmargin"][-1] == 4819.0 and b["aux"]["bn"][n - BM_START - 1] is None and b["aux"]["bn"][-1] == 975
    assert c["aux"]["bmargin"][n - KCB_START - 1] is None and c["aux"]["bmargin"][-1] == 3419.0 and c["aux"]["bn"][-1] == 607
    # 标的名单变化、余额跳台阶的日子 [日期, 之前只数, 之后只数, 文字行号](图上标出来): 创业板有一次 500 → 975
    # (当天余额翻倍); 科创板的只数没变
    assert b["aux"]["bm_marks"] == [[iso[n - BM_MARK_AT], 500, 975]] and c["aux"]["bm_marks"] == []
    # 深证成指的板块是深市: 交易所口径本来就是它要的, 没有板块级的那条
    assert a["aux"]["bmargin"] == [] and a["aux"]["bn"] == [] and a["aux"]["bm_marks"] == []
    assert (a["aux"]["margin"][-1], b["aux"]["margin"][-1], c["aux"]["margin"][-1]) == (8500.0, 8500.0, 9500.0)
    # 成分股广度: 上涨占比 = 上涨只数 ÷ 有行情只数; 站上 20 日线占比 = 站上的只数 ÷ 有 20 日线的只数
    for t, up_last, ma_last, nc in ((a, 64.5, 1.4, 500), (b, 35.7, 7.3, 100), (c, 38.0, 14.6, 52)):
        br = t["aux"]["breadth"]
        assert set(br) == {"up", "ma20", "n"}
        assert len(br["up"]) == n and len(br["ma20"]) == n and len(br["n"]) == n
        assert br["up"][n - BR_START - 1] is None and br["ma20"][n - BR_START - 1] is None
        assert br["n"][n - BR_START - 1] is None and br["n"][-1] == nc - 2
        assert br["up"][n - BR_START] == round((n - BR_START) % (nc - 2) / (nc - 2) * 100, 1)
        assert br["up"][-1] == up_last                                    # 最新一天: (819 − 520) % (nc − 2) 只上涨
        assert br["ma20"][n - BR_START] is None and br["ma20"][n - BR_START + 18] is None   # 头 19 天没有 20 日线
        assert br["ma20"][n - BR_START + 19] == ma_last == br["ma20"][-1]  # 7 ÷ (nc − 4)


def test_mi4_tables_only_add_their_own_aux_keys(env):
    """加上这三张表前后: 上证的数据逐键相同, 页签里除新增的四个 aux 键外逐键相同"""
    before = VW.build_payload(CFG)
    _add_mi4_tables(env)
    after = VW.build_payload(CFG)
    assert {k: v for k, v in before.items() if k != "tabs"} == {k: v for k, v in after.items() if k != "tabs"}
    new = {"bmargin", "bn", "breadth", "bm_marks"}
    for t0, t1 in zip(before["tabs"], after["tabs"]):
        assert {k: v for k, v in t0.items() if k != "aux"} == {k: v for k, v in t1.items() if k != "aux"}
        assert {k: v for k, v in t0["aux"].items() if k not in new} == {k: v for k, v in t1["aux"].items() if k not in new}
        assert t0["aux"]["bmargin"] == [] and t0["aux"]["bn"] == [] and t0["aux"]["breadth"] is None
    assert _tab(after, "0.399006")["aux"]["bmargin"][-1] == 4819.0


def test_without_mi4_tables_the_aux_keys_are_empty_and_logged(env, capsys):
    """表还没建(回补之前 / 老库): 这两块副图的数据为空、日志里写明跳过, 其余副图与情绪分不受影响"""
    for t in VW.build_payload(CFG)["tabs"]:
        assert t["aux"]["bmargin"] == [] and t["aux"]["bn"] == [] and t["aux"]["bm_marks"] == []
        assert t["aux"]["breadth"] is None
        assert len(t["aux"]["margin"]) == N and len(t["aux"]["mf"]) == N and t["first"] == CFG["window"]
    out = capsys.readouterr().out
    assert out.count("板块两融副图跳过: OperationalError: no such table: board_margin") == 2      # 创业板指、科创50
    assert out.count("成分股广度副图跳过: OperationalError: no such table: index_breadth") == 3
    assert "深证成指 板块两融" not in out                                                   # 深市没有板块级两融这一说: 不去查


def test_board_margin_table_empty_or_all_null(env):
    """表建了还没有行 / 余额全是空: 副图数据为空(页面上回到交易所口径), 不报错"""
    con = sqlite3.connect(str(env["path"]))
    con.executescript(BM.SCHEMA)
    con.executemany("INSERT INTO board_margin VALUES(?,?,?,?,?,?,?)",
                    [("CYB", env["iso"][-1], None, None, None, None, None), ("KCB", env["iso"][-1], 1.0, 0.0, 1.0, 0.0, 1)])
    con.commit()
    con.close()
    P = VW.build_payload(CFG)
    b, c = _tab(P, "0.399006"), _tab(P, "1.000688")
    assert b["aux"]["bmargin"] == [None] * N and b["aux"]["bn"] == [None] * N      # 只有空值: 页面当作没有
    assert b["aux"]["bm_marks"] == [] and c["aux"]["bm_marks"] == []              # 只有一行 / 只数没变: 没有扩容日
    assert c["aux"]["bmargin"][-1] == 0.0 and c["aux"]["bn"][-1] == 1


def test_bm_marks_rule():
    """标的名单变化的标注(_bm_marks): 标的只数有变化、且余额的"超额变化"(板块当日变化 − 所在交易所合计的当日变化)
    ≥ 5 个百分点才标。扩容(向上的台阶)与调出(向下的台阶)都标; 名单变了但余额看不出台阶的不标 — 标注停在台阶
    那天, 不跟着后面新股逐只进来的小增量往后挪; 名单没变的大涨大跌是行情, 不标; 板块跟着交易所同涨同跌的不标;
    没有交易所合计可减的日子只看板块自身; 相邻两个交易日连续命中的并成一条(记后一天); 没记只数 / 余额的日子不参与"""
    d = [f"2024-01-{i:02d}" for i in range(1, 13)]
    exchange = {d[0]: 1000.0, d[1]: 1000.0, d[2]: 1200.0, d[3]: 1200.0, d[4]: 1200.0,
                d[5]: 1308.0, d[6]: 1268.76, d[8]: 1000.0}            # d[7] 这一天没有交易所合计
    rows = [(d[0], 100.0, 50),
            (d[1], 110.0, 60),        # 扩容 50 → 60, 交易所合计没动: 超额 +10 → 标
            (d[2], 160.0, 60),        # 名单没变, +45%(行情): 不标
            (d[3], 161.0, 75),        # 只数 +15, 余额只 +0.6%: 看不出台阶, 不标(上一条仍停在 d[1])
            (d[4], 146.0, 74),        # 调出 1 只, −9.3%: 向下的台阶同样要标
            (d[5], 165.0, 80),        # +13%, 交易所合计当天 +9%: 超额只有 +4 → 不标
            (d[6], 148.0, 80),        # −10%, 交易所 −3%: 名单没变 → 不标
            (d[7], 163.0, 84),        # +10%: 没有这一天的交易所合计 → 只看板块自身 → 标
            (d[8], 176.0, 88),        # +8%, 与上一条首尾相接: 并进上一条
            (d[9], 190.0, 88),        # +8%, 名单没变: 不标
            (d[10], None, 90), (d[11], 250.0, None), ("2024-01-05", 999.0, 0)]      # 没记余额 / 只数: 不参与
    assert VW._bm_marks(rows, exchange, d) == [[d[1], 50, 60], [d[4], 75, 74], [d[8], 80, 88]]
    # 没有交易所合计(老库 / 那一段还没有汇总): 板块自身的变化就是超额
    assert VW._bm_marks(rows[:2], {}, d) == [[d[1], 50, 60]]
    # 阈值: 差在 5 个百分点上下的三种 — 4.9 不算, 5.1 与 5.5 算(生产库上创业板 2019-08-19 那次大扩容超额 +5.4,
    # 阈值再高一点就把它漏了)
    assert VW._bm_marks([(d[0], 100.0, 10), (d[1], 104.9, 12)], {}, d) == []
    assert VW._bm_marks([(d[0], 100.0, 10), (d[1], 105.1, 12)], {}, d) == [[d[1], 10, 12]]
    assert VW._bm_marks([(d[0], 53.0, 53), (d[1], 55.9, 194)], {}, d) == [[d[1], 53, 194]]


def test_bm_marks_drops_days_not_on_the_tab_axis():
    """不在本页签日期轴上的日子画不出来: 不带进载荷(科创50 页签自 2019-12-31 起, 科创板 2019 年那 4 处都在它之前);
    连续几天并成的一条, 后面的日子跑到轴外去了, 就记在轴上的最后那一天(不能连前面那条也带没了)"""
    dates = ["D0000", "D0001", "D0002", "D0003"]
    rows = [("X9999", 100.0, 10), ("D0000", 110.0, 20),          # X9999 排在日期轴之后: 与 D0000 之间的一步不在轴上, 不标
            ("D0001", 121.0, 30), ("D0002", 121.0, 31), ("D0003", 133.1, 40)]
    assert VW._bm_marks(rows, {}, dates) == [["D0001", 20, 30], ["D0003", 31, 40]]
    assert VW._bm_marks([("D0000", 100.0, 10), ("D0001", 110.0, 20), ("X9999", 121.0, 30)], {}, ["D0000", "D0001"]) \
        == [["D0001", 10, 20]]                                     # D0001 与 X9999 首尾相接: 记 D0001, 只数取它那天的
    assert VW._bm_marks([("2019-11-05", 41.0, 41), ("2019-11-06", 46.0, 50)], {}, ["2019-12-31", "2020-01-02"]) == []


def test_marks_follow_exchange_totals_in_payload(env):
    """页签载荷里的标注按同一套规则算, 减掉的交易所合计就是两融副图用的那一份: 板块跟着交易所同涨同跌的日子不标,
    交易所口径那份读不到(老库没有 margin_daily)时只看板块自身"""
    con = sqlite3.connect(str(env["path"]))
    con.executescript(BM.SCHEMA)
    iso = env["iso"]
    con.executemany("INSERT INTO board_margin VALUES(?,?,?,?,?,?,?)", [
        ("CYB", iso[-4], 1.0e10, 0.0, 1.0e10, 0.0, 50), ("CYB", iso[-3], 1.1e10, 0.0, 1.1e10, 0.0, 60),
        ("CYB", iso[-2], 1.1e10, 0.0, 1.1e10, 0.0, 60), ("CYB", iso[-1], 1.2e10, 0.0, 1.2e10, 0.0, 70)])
    con.commit()
    con.close()
    marks = lambda: _tab(VW.build_payload(CFG), "0.399006")["aux"]["bm_marks"]     # noqa: E731
    assert marks() == [[iso[-3], 50, 60], [iso[-1], 60, 70]]                          # 交易所合计是平的: +10 / +9 都看得见
    con = sqlite3.connect(str(env["path"]))
    con.execute("UPDATE margin_daily SET szse_rzrqye=? WHERE date=?", (8.5e11 * 1.10, iso[-3]))
    con.execute("UPDATE margin_daily SET szse_rzrqye=? WHERE date=?", (8.5e11 * 1.10, iso[-2]))
    con.execute("UPDATE margin_daily SET szse_rzrqye=? WHERE date=?", (8.5e11 * 1.20, iso[-1]))
    con.commit()
    con.close()
    assert marks() == []                                                            # 交易所同比例在涨: 板块没有台阶
    con = sqlite3.connect(str(env["path"]))
    con.execute("DROP TABLE margin_daily")
    con.commit()
    con.close()
    assert marks() == [[iso[-3], 50, 60], [iso[-1], 60, 70]]                          # 没有交易所合计: 回到板块自身的变化


def test_breadth_edge_rows(env):
    """分母为 0 的行占比为空(不除零); 不在日期轴上的行忽略"""
    con = sqlite3.connect(str(env["path"]))
    con.executescript(IB.B_SCHEMA)
    iso = env["iso"]
    con.executemany("INSERT INTO index_breadth VALUES(?,?,?,?,?,?,?)", [
        ("0.399006", iso[10], 0, 0, 0, 0, 100),          # 有行情只数为 0
        ("0.399006", iso[11], 100, 37, 0, 0, 100),       # 有行情、没有 20 日线
        ("0.399006", iso[12], 100, 37, 98, 50, 100),
        ("0.399006", "2099-01-01", 100, 1, 100, 1, 123),  # 不在这个页签的日期轴上
        ("0.399001", iso[5], 500, 250, 500, 250, 500)])
    con.commit()
    con.close()
    br = _tab(VW.build_payload(CFG), "0.399006")["aux"]["breadth"]
    assert br["up"][9] is None and br["n"][9] is None
    assert (br["n"][10], br["up"][10], br["ma20"][10]) == (0, None, None)
    assert (br["up"][11], br["ma20"][11]) == (37.0, None)
    assert (br["up"][12], br["ma20"][12]) == (37.0, pytest.approx(51.0))            # 50 ÷ 98
    assert br["up"][13] is None                                                    # 2099 年那行不进载荷
    other = _tab(VW.build_payload(CFG), "0.399001")["aux"]["breadth"]
    assert other["up"][5] == 50.0 and other["ma20"][5] == 50.0 and other["n"][4] is None


def test_template_and_generated_page_carry_mi4(env4, tmp_path, monkeypatch):
    monkeypatch.setattr(VW, "get_echarts_inline", lambda: "/*echarts*/")
    tpl = VW.HTML
    for frag in ('id="ckBreadth"', 'id="ckBreadthWrap" style="display:none"', '<span id="lbBreadth">成分股广度</span>',
                 "function breadthSeries(", "const BREADTH_PANEL", "PANELS.concat(MF_PANEL, BREADTH_PANEL)",
                 "breadth: true", "if (p.key === 'breadth') return !D.breadth;",
                 "show('ckBreadthWrap', D.isIdx && !!D.breadth)",
                 "bmMarks: hasBM ? (t.aux.bm_marks || null) : null", "if (D.bmMarks && D.bmMarks.length)",
                 "const s = { id: 'margin:' + D.key, name: D.t.margin + '(亿)'",   # 标注的文字朝向 / 行号按像素位置排(fitBmMarks)
                 "function fitBmMarks(ev)", "chart.on('datazoom', scheduleBmFit);",
                 "for (let row = 0; row < BM_ROWS && !pick; row++)", "r[0] - BM_GAP < span[1] && span[0] < r[1] + BM_GAP",
                 "return bmMarkItem(m, [pick.side < 0 ? 0 : w, 12 + pick.row * BM_ROW_H]);",   # 左侧偏移 0; 右侧把文字右端挪到线的右边
                 "if (x < left - 1 || x > right + 1) return bmMarkItem(m, [0, 12]);",          # 不在可见窗口里的不占位
                 "  bmGi = null;",                                                            # 每次重排先忘掉上一次的两融面板
                 "if (zs) chart.dispatchAction({ type: 'dataZoom', start: zs.s, end: zs.e });\n  fitBmMarks();",
                 "window.addEventListener(\"resize\", () => { chart.resize(); fitBmMarks(); });",
                 "top: (top - (D.isIdx ? 20 : 14)) + 'px'",                         # 指数页签的面板标题抬 6px, 上证不动
                 "Object.assign({}, PANELS[5], { yaxis: pctAxisIdx }), Object.assign({}, PANELS[6], { yaxis: pctAxisIdx })",
                 "formatter: '{value}%', showMaxLabel: false }"):                   # 指数页签: 定域 0 ~ 100 的轴不画最高一档
        assert frag in tpl, frag
    assert tpl.count("showMaxLabel: false") == 1 and "const pctAxis = (gi) => ({ type: 'value', gridIndex: gi, min: 0, max: 100,\n  axisLabel: { color: C.muted, formatter: '{value}%' }," in tpl   # 上证页签的分位轴原样
    out = VW.generate_html(CFG, out=tmp_path / "v.html")
    text = out.read_text(encoding="utf-8")
    P = json.loads(re.search(r"const BASE = (\{.*?\});\n", text, re.S).group(1))
    assert _tab(P, "0.399006")["aux"]["bmargin"][-1] == 4819.0
    assert _tab(P, "0.399006")["aux"]["breadth"]["up"][-1] == 35.7
    assert _tab(P, "0.399001")["aux"]["bmargin"] == []
    assert 'id="ckBreadthWrap" style="display:none"' in text and "成分股广度</span>" in text


# ════════════ ② 页面脚本 ════════════

def test_viewer_page_behavior_including_mi4(tmp_path):
    """页面脚本放进 node 沙箱实跑(tests/viewer_behavior.js, 手写的 ECharts 桩): MI-4 的 6 条覆盖 —
    有板块级数据时两融线与名字换成板块口径、没有时回到交易所口径、悬停框与右侧面板的写法、
    成分股广度副图的两条线 / 轴 / 参照线 / 标题图例 / 开关记忆 / 上证没有"""
    tpl = tmp_path / "viewer.html"
    tpl.write_text(VW.HTML, encoding="utf-8")
    r, out = _node("viewer_behavior.js", tpl)
    assert r.returncode == 0, "页面行为测试失败:\n" + out[-2500:]
    js = (REPO / "tests" / "viewer_behavior.js").read_text(encoding="utf-8")
    n_cases = len(re.findall(r"^test\(", js, flags=re.M))
    n_mi4 = len(re.findall(r"(?m)^test\(.+(?:板块两融余额:|标的名单变化的标注:|没有板块级数据时|板块两融与成分股广度的悬停框|板块数据只有余额|成分股广度副图:|成分股广度的开关:)", js))
    assert n_mi4 == 7 and n_cases == 39 and "ALL TESTS PASS passed 39" in out, out[-600:]


def test_viewer_page_on_real_echarts_with_mi4(env4, tmp_path, monkeypatch):
    """生成出来的页面 × 仓库自带的 ECharts(服务端渲染模式, tests/viewer_echarts_real.js 的第三个参数):
    板块两融线、成分股广度的两条线(同一根 0 ~ 100 的轴)与标题里的彩色图例都要被真实 ECharts 接受并画进 SVG"""
    if not (CORE / "vendor" / "echarts.min.js").exists():
        pytest.skip("ECharts 本地缓存不存在(core/vendor/echarts.min.js)")
    monkeypatch.setattr(VW, "get_echarts_inline", lambda: "")
    iso = env4["iso"]
    con = sqlite3.connect(str(env4["path"]))
    con.execute("DELETE FROM index_daily WHERE code='0.399006' AND date < ?", (iso[300],))   # 与 MI-3 的测试同一种夹具:
    con.commit()                                                                           # 创业板指少 300 天, 页签日期轴长短不同
    con.close()
    monkeypatch.setattr(VW, "_read_events", lambda level_min=None: [      # 与 MI-3 的真实 ECharts 测试相同的两条事件
        {"date": iso[N - 211], "level": 3, "title": "MI3-EVENT-OUT", "type": "", "source": "", "content": ""},
        {"date": iso[N - 200], "level": 3, "title": "MI3-EVENT-IN", "type": "", "source": "", "content": ""}])
    full = VW.generate_html(CFG, out=tmp_path / "mi4_full.html")
    two = VW.generate_html(CFG, years=2, out=tmp_path / "mi4_y2.html")
    r, out = _node("viewer_echarts_real.js", full, two, full)
    assert r.returncode == 0, "真实 ECharts 下的页面测试失败:\n" + out[-3000:]
    assert len(re.findall(r"(?m)^ok   MI-4 ", out)) == 2 and "ALL TESTS PASS passed 12" in out, out[-600:]
