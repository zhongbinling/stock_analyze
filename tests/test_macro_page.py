# -*- coding: utf-8 -*-
"""宏观策略页 · 页面脚本(server/templates/admin/macro.html 第二段内联脚本, docs/开发计划-宏观策略页.md 第 3.3 节)

① 模板结构: 每张图的容器齐全、图表容器与图一一对应、页内导航的锚点都在、用到的样式类都在样式表里;
② 页面脚本 × 手写的 ECharts 桩(tests/macro_page_behavior.js): 交给 ECharts 的配置、各处文字、交互、出错时的样子;
③ 页面脚本 × 页面自带的真 ECharts(tests/macro_page_echarts_real.js, 服务端渲染): 手写的桩不校验配置, 「真实 ECharts
   画出来是什么样」只有这里量得到 — 其中「巴菲特指标的横轴右端 = 最新交易日、末端标注画在画布之内」就是用户反馈的
   「图只能显示到 11-23」的回归用例。
两个 JS 文件各用 tests/macro_page_sandbox.js 的沙箱与夹具数据; 断言失败退出码 1。不碰任何库。"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "server" / "templates" / "admin" / "macro.html"
CSS = REPO / "server" / "static" / "css" / "app.css"
TILES = ["buffett", "pe_all", "pb_all", "pe300", "erp",
         "cn_gov", "us_gov", "spread", "rates", "on", "fx",
         "money", "m1m2", "sf", "sfyoy",
         "pmi", "pmi_sub", "price", "gdp",
         "global", "us_term", "gold", "crude"]
SECTIONS = ["overview", "valuation", "rates", "money", "activity", "overseas", "float", "events", "tools"]


def _html() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


# ════════════ ① 模板结构 ════════════

def test_every_chart_tile_is_complete():
    """每张图一个 tile: 标题行里有「表」按钮, 下面依次是说明文字、图表容器、(一开始藏着的)表格视图"""
    html = _html()
    assert re.findall(r'<div class="mtile" id="tile-([\w]+)">', html) == TILES
    for t in TILES:
        # 巴菲特指标那张是通栏: 说明文字是标题行里的 bfState、图表容器叫 chartBuffett(都是改版前就有的 id)
        sub = "bfState" if t == "buffett" else f"sub-{t}"
        chart = "chartBuffett" if t == "buffett" else f"ch-{t}"
        assert f'id="{sub}"' in html and f'id="{chart}"' in html, f"{t} 缺说明文字或图表容器"
        assert f'id="tbl-{t}"' in html and f'data-tbl="{t}"' in html, t
        assert re.search(rf'<div class="mtable" id="tbl-{t}" style="display:none">', html), t + " 的表格视图初始应隐藏"
        assert re.search(rf'<div class="mtable" id="tbl-{t}" style="display:none">', html), t + " 的表格视图初始应隐藏"
    charts = re.findall(r'<div class="mchart[^"]*" id="([^"]+)"', html)
    assert charts == ["chartBuffett"] + ["ch-" + t for t in TILES if t != "buffett"] + ["chartFloat"]


def test_page_navigation_and_style_classes():
    """页内导航指向的区块都在; 页面和脚本用到的样式类都在样式表里(类名是脚本里拼 HTML 时写的, 改名了这里先发现)"""
    html = _html()
    assert re.findall(r'<a href="#sec-([\w]+)">', html) == SECTIONS
    for s in SECTIONS:
        assert f'<section class="card" id="sec-{s}">' in html, s
    assert html.index('id="sec-events"') < html.index('id="sec-tools"') < html.index("const CSRF")
    css = CSS.read_text(encoding="utf-8")
    for cls in ("mnav", "mkpi-grid", "mkpi", "mkpi-l", "mkpi-v", "mkpi-u", "mkpi-x", "mkpi-d", "mkpi-e",
                "mk-up", "mk-down", "mk-date", "mk-delta", "mrange", "mgrid", "mtile", "mtile-h", "mtile-t",
                "mtile-s", "mchart", "mtable", "mfilter", "mk-nowrap"):
        assert re.search(rf"\.{cls}[^\w-]", css), f"样式表里没有 .{cls}"
        assert (cls in html), f"页面里没有用到 .{cls}"
    assert "repeat(8, minmax(0, 1fr))" in css and "repeat(4, minmax(0, 1fr))" in css   # 指标卡: 宽屏一行八张, 窄屏两行四张
    # 窄屏(实测 400px 视口): 指标卡四列时每张只有 81px、数值被截断 → 两列; 图表格的最小列宽不跟着容器收窄时 tile 比卡片宽出 80px
    assert re.search(r"@media \(max-width: 600px\) \{ \.mkpi-grid \{ grid-template-columns: repeat\(2, minmax\(0, 1fr\)\); \} \}", css)
    assert re.search(r"\.mgrid \{[^}]*minmax\(min\(390px, 100%\), 1fr\)", css), "图表格的最小列宽要能跟着容器收窄"


def test_chart_palette_is_the_validated_order():
    """序列配色: 应用现有的五个色相, 固定顺序 蓝 / 红 / 紫 / 琥珀 / 青。这个顺序是用色觉缺陷模拟校验过的
    (全部 120 种排法里挑的: 相邻两色的分离度在浅、深两种底色上都 ≥ 8, 深色主题的琥珀另取一档); 改顺序前重新校验"""
    html = _html()
    m = re.search(r"const PAL = \{light: \[([^\]]+)\],\s*dark: \[([^\]]+)\]\}", html)
    assert m, "页面里找不到配色常量 PAL"
    light = re.findall(r"'(#[0-9a-f]{6})'", m[1])
    dark = re.findall(r"'(#[0-9a-f]{6})'", m[2])
    assert light == ["#2a78d6", "#e34948", "#6250d6", "#eda100", "#1baf7a"]
    assert dark == ["#3987e5", "#e66767", "#6250d6", "#bf880f", "#199e70"]
    assert "['ink', 'ink2', 'muted', 'grid', 'axis', 'surface', 'red', 'aqua']" in html   # 文字、网格取页面的主题变量
    for var in ("--ink", "--ink2", "--muted", "--grid", "--axis", "--surface", "--red", "--aqua"):
        assert re.search(rf"{re.escape(var)}:", CSS.read_text(encoding="utf-8")), var


# ════════════ ②③ 页面脚本 ════════════

def _run(js: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用")
    r = subprocess.run([node, str(REPO / "tests" / js)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    return r, (r.stdout or "") + (r.stderr or "")


def _n_cases(js: str) -> int:
    return len(re.findall(r"(?m)^\s+test\(", (REPO / "tests" / js).read_text(encoding="utf-8")))


def test_page_behavior_with_a_stub_echarts():
    r, out = _run("macro_page_behavior.js")
    assert r.returncode == 0, "页面行为测试失败:\n" + out[-3000:]
    n = _n_cases("macro_page_behavior.js")
    assert n >= 27 and f"ALL TESTS PASS passed {n} failed 0" in out, out[-600:]


def test_page_on_the_real_echarts():
    if not (REPO / "server" / "static" / "js" / "echarts.min.js").exists():
        pytest.skip("页面自带的 echarts.min.js 不存在")
    r, out = _run("macro_page_echarts_real.js")
    assert r.returncode == 0, "真实 ECharts 下的页面测试失败:\n" + out[-3000:]
    n = _n_cases("macro_page_echarts_real.js")
    assert n >= 13 and f"ALL TESTS PASS passed {n} failed 0" in out, out[-600:]
