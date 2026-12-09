# -*- coding: utf-8 -*-
"""实时行情页 · 页面脚本(server/templates/admin/realtime.html, docs/开发计划-实时行情页.md)

① 模板结构: 每张图的容器、指标卡 / 指数概览 / 外围 / 分量面板 / 数据表的容器齐全, 图表容器与图一一对应; 页面和脚本用到的样式类
   都在样式表里(类名是脚本里拼 HTML 时写的, 改名了这里先发现); 配色常量; 窄屏不溢出的几条栅格写法
② 页面脚本 × 手写的 ECharts 桩(tests/rt_page_behavior.js): 交给 ECharts 的配置、各处文字、交互、出错时的样子
③ 页面脚本 × 页面自带的真 ECharts(tests/rt_page_echarts_real.js, 服务端渲染): 柱子画了几根、标注文字有没有被画布边缘裁掉、
   没数据的图写没写原因 — 手写的桩不校验配置, 这些只有真 ECharts 量得到
两个 JS 文件共用 tests/rt_page_sandbox.js 的沙箱与夹具数据; 断言失败退出码 1。不碰任何库、不联网。"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "server" / "templates" / "admin" / "realtime.html"
CSS = REPO / "server" / "static" / "css" / "app.css"
CHARTS = ["chartMain", "chartScore", "chartScoreZoom", "chartEtf", "chartPool", "chartBreadth", "chartLadder"]
CONTAINERS = ["rtKpis", "rtIdxWrap", "rtIdxHead", "rtIdx", "rtGlobalWrap", "rtGlobalHead", "rtGlobal", "rtComp", "rtTable"]
THEME_KEYS = "['ink', 'ink2', 'muted', 'grid', 'axis', 'surface', 'red', 'aqua']"


def _html() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def _script() -> str:
    return max(re.findall(r"<script>([\s\S]*?)</script>", _html()), key=len)


def _run(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用")
    return subprocess.run([node, str(REPO / "tests" / script)], cwd=str(REPO), capture_output=True, text=True,
                         encoding="utf-8", timeout=600)


# ════════════ ① 模板结构 ════════════

def test_every_chart_and_panel_has_its_container():
    """七张图各一个容器(主图 + 两行小图), 指标卡 / 指数概览 / 外围 / 分量面板 / 数据表各一处, 都只出现一次"""
    html = _html()
    assert re.findall(r'<div id="(chart[\w]+)"', html) == CHARTS
    for cid in CHARTS + CONTAINERS:
        assert len(re.findall(rf'id="{cid}"', html)) == 1, cid
    order = ['id="rtKpis"', 'id="rtIdxWrap"', 'id="chartMain"', 'id="chartScore"', 'id="chartPool"', 'id="rtComp"', 'id="rtTable"']
    assert [html.index(x) for x in order] == sorted(html.index(x) for x in order), "自上而下的次序"
    for cid in ("rtIdxWrap", "rtGlobalWrap", "rtTable"):                 # 这三块一开始是藏着的(没数据 / 没点开「数据表」)
        assert re.search(rf'<div[^>]*id="{cid}"[^>]*style="display:none"', html), cid
    assert re.search(r'<div id="chartMain" style="height:660px"></div>', html)


def test_style_classes_exist_in_the_stylesheet():
    html, css = _html(), CSS.read_text(encoding="utf-8")
    for cls in ("rt-head", "rt-tools", "rt-kpi-grid", "rtk", "rtk-l", "rtk-v", "rtk-u", "rtk-x", "rtk-d", "rtk-s", "rtk-b",
                "rt-strip-h", "rt-strip", "rtc", "rtc-h", "rtc-n", "rtc-v", "rtc-s", "rt-row", "rt-comp", "rt-comp-h",
                "rt-comp-grid", "rtc-g", "rtc-gt", "rtr", "rtr-l", "rtr-bar", "rtr-v", "rt-foot", "rt-table"):
        assert re.search(rf"\.{cls}[^\w-]", css), f"样式表里没有 .{cls}"
        assert re.search(rf"""["' ]{cls}["' ]""", html), f"页面里没有用到 .{cls}"


def test_narrow_screens_do_not_overflow():
    """指标卡 / 概览格 / 分量栏的最小列宽都跟着容器收窄(min(…, 100%)): 400px 的视口下不会比卡片宽出去
    (宏观策略页那次 tile 比卡片宽出 80px 就是这种写法漏的)"""
    css = CSS.read_text(encoding="utf-8")
    assert re.search(r"\.rt-kpi-grid \{[^}]*minmax\(min\(176px, 100%\), 1fr\)", css)
    assert re.search(r"\.rt-strip \{[^}]*minmax\(min\(150px, 100%\), 1fr\)", css)
    assert re.search(r"\.rt-comp-grid \{[^}]*minmax\(min\(300px, 100%\), 1fr\)", css)
    assert ".rt-kpi-grid:empty { display: none; }" in css                 # 没数据时整块不占地方
    assert re.search(r"\.rtk-v \{[^}]*font-variant-numeric", css) is None   # 大数用比例数字(不设 tabular)


def test_palette_and_theme_variables():
    """序列配色: 应用现有的五个色相, 固定顺序 蓝 / 红 / 紫 / 琥珀 / 青(宏观策略页用色觉缺陷模拟校验过的那套), 末尾的橙只给
    「V1 对照」用(和紫的分离度另过了校验: 浅色 ΔE 9.2、深色 9.4)。改顺序前重新校验。文字、网格、涨跌的方向色取页面的主题变量"""
    html = _html()
    m = re.search(r"const PAL = \{light: \[([^\]]+)\],\s*dark: \[([^\]]+)\]", html)
    assert m, "页面里找不到配色常量 PAL"
    assert re.findall(r"'(#[0-9a-f]{6})'", m.group(1)) == ["#2a78d6", "#e34948", "#6250d6", "#eda100", "#1baf7a", "#eb6834"]
    assert re.findall(r"'(#[0-9a-f]{6})'", m.group(2)) == ["#3987e5", "#e66767", "#6250d6", "#bf880f", "#199e70", "#d95926"]
    assert THEME_KEYS in html


def test_script_has_no_jinja_placeholder_and_parses(js_syntax):
    """页面脚本里没有 Jinja 占位符(沙箱按原样执行它), 语法过得去(语法门禁用 conftest 共享的 js_syntax)"""
    js = _script()
    assert "{{" not in js and "{%" not in js, "页面脚本里有 Jinja 占位符"
    js_syntax(js)


# ════════════ ②③ 页面脚本的行为 ════════════

@pytest.mark.parametrize("script, least", [("rt_page_behavior.js", 25), ("rt_page_echarts_real.js", 11)])
def test_page_script(script, least):
    r = _run(script)
    out = (r.stdout or "") + (r.stderr or "")
    assert r.returncode == 0 and "ALL TESTS PASS" in out, out[-3000:]
    assert int(re.search(r"ALL TESTS PASS passed (\d+) failed 0", out).group(1)) >= least, out[-300:]
