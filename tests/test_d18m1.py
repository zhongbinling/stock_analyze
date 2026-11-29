# -*- coding: utf-8 -*-
"""D1-18 M1/M2: 宏观事件库 — 建库播种/检索过滤/增删/批量导入/API/页面/备份注册"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))


@pytest.fixture()
def macro_mod(tmp_path, monkeypatch):
    """macro 模块指向临时库(每个测试独立重载, 播种干净)"""
    import server.macro as M
    monkeypatch.setattr(M, "MACRO_DB", tmp_path / "macro.db")
    return M


def test_ensure_db_seeds_each_level(macro_mod):
    macro_mod.ensure_db()
    evs = macro_mod.list_events()
    assert evs['total'] == 5 and len(evs['events']) == 5
    assert {e["level"] for e in evs["events"]} == {1, 2, 3, 4, 5}     # 每级≥1条
    assert all(e["source"] == "模拟样例" for e in evs["events"])       # 可识别删除
    macro_mod.ensure_db()                                    # 幂等不重复播种
    assert macro_mod.list_events()['total'] == 5


def test_list_filters(macro_mod):
    macro_mod.ensure_db()
    assert all(e["level"] == 5 for e in macro_mod.list_events(level=5)['events'])
    evs = macro_mod.list_events(d_from="2024-09-01", d_to="2024-09-30")['events']
    assert {e["date"] for e in evs} == {"2024-09-24", "2024-09-19"}
    assert all(e["type"] == "货币" for e in macro_mod.list_events(type_="货币")['events'])
    assert any("降息" in e["title"] for e in macro_mod.list_events(q="降息")['events'])
    assert macro_mod.list_events(q="绝不存在的词XYZ")['events'] == []
    # 倒序
    dates = [e["date"] for e in macro_mod.list_events()["events"]]
    assert dates == sorted(dates, reverse=True)


def test_add_and_delete(macro_mod):
    macro_mod.ensure_db()
    eid = macro_mod.add_event({"date": "2026-10-29", "title": "测试事件",
                               "level": 2, "type": "政策", "source": "t"})
    assert macro_mod.delete_event(eid) is True
    assert macro_mod.delete_event(eid) is False              # 再删404语义
    with pytest.raises(ValueError):                          # 校验: level越界
        macro_mod.add_event({"date": "2026-10-29", "title": "x", "level": 9})
    with pytest.raises(ValueError):                          # 校验: 日期格式
        macro_mod.add_event({"date": "2026/10/29", "title": "x", "level": 3})


def test_import_batch(macro_mod):
    """批量导入: 合法入库/批内去重/库内去重/非法跳过计数"""
    macro_mod.ensure_db()
    r = macro_mod.import_events([
        {"date": "2026-10-29", "title": "事件A", "level": 3},
        {"date": "2026-10-29", "title": "事件A", "level": 3},    # 批内重复
        {"date": "2026-10-30", "title": "事件B", "level": 6},    # level非法
        {"date": "bad", "title": "事件C", "level": 3},           # 日期非法
        {"date": "2024-09-24",
         "title": "9·24政策组合拳: 降准降息+互换便利(模拟样例)",    # 库内重复(种子)
         "level": 4},
    ])
    assert r["inserted"] == 1 and r["skipped"] == 2
    assert len(r["errors"]) == 2
    assert macro_mod.import_events("notalist")["errors"] == ["events 应为数组"]


# ── API 与页面 ──

def test_macro_api_crud_and_search(server_app, monkeypatch, tmp_path):
    """API闭环(隔离库: 2026-11-10起改tmp — 真库版三次撞analyze_all长事务
    写锁, 环境依赖不可重复; 播种语义已由macro_mod系夹具覆盖)。"""
    import server.macro as M
    monkeypatch.setattr(M, "MACRO_DB", tmp_path / "macro.db")
    c = server_app["client"]
    # 首访自动建库播种
    r = c.get("/admin/api/macro/events")
    assert r.status_code == 200 and "events" in r.get_json()
    r = c.post("/admin/api/macro/events", json={
        "date": "2026-10-29", "title": "API闭环测试事件", "level": 3, "type": "测试"})
    assert r.status_code == 200
    eid = r.get_json()["id"]
    r = c.get("/admin/api/macro/events?q=API闭环测试事件")
    assert any(e["id"] == eid for e in r.get_json()["events"])
    assert c.post("/admin/api/macro/events", json={"date": "x", "title": "", "level": 9}).status_code == 400
    assert c.delete(f"/admin/api/macro/events/{eid}").status_code == 200
    assert c.delete(f"/admin/api/macro/events/{eid}").status_code == 404
    # 批量导入API
    r = c.post("/admin/api/macro/import", json={"events": [
        {"date": "2026-10-29", "title": "导入闭环事件", "level": 2}]})
    assert r.status_code == 200 and r.get_json()["inserted"] == 1
    r2 = c.post("/admin/api/macro/import", json={"events": [
        {"date": "2026-10-29", "title": "导入闭环事件", "level": 2}]})
    assert r2.get_json()["skipped"] == 1                       # 去重
    # 清理闭环残渣
    for e in c.get("/admin/api/macro/events?q=闭环").get_json()["events"]:
        c.delete(f"/admin/api/macro/events/{e['id']}")
    assert c.post("/admin/api/macro/import", json={}).status_code == 400


def test_macro_page_renders(server_app):
    r = server_app["client"].get("/admin/macro")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    for marker in ("宏观舆情事件库", "L5·股灾级", "L4·重大级", "L3·重要级",
                   "L2·关注级", "L1·普通级", "批量导入", "btnImport",
                   "fLevel", "X-CSRFToken"):
        assert marker in body, f"页面缺标记: {marker}"


def _inline_scripts(html):
    """页面里全部内联脚本(不带 src 的 <script>)"""
    return re.findall(r"<script>([\s\S]*?)</script>", html)


def _node_parses(js):
    """node 能不能解析这段脚本: 写临时文件再交给 node(经命令行参数传递有约 32767 字符的上限)"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(js)
        name = f.name
    try:
        r = subprocess.run([node, "-e", 'new Function(require("fs").readFileSync(process.argv[1],"utf8"))', name],
                           capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(name)
    assert r.returncode == 0, f"JS 语法错误: {(r.stderr or '')[:400]}"


def test_macro_html_js_syntax():
    """模板级语法门禁(Jinja表达式占位替换)。页面有两段内联脚本(事件库 / AI 配置; 宏观图表), 每一段都要过"""
    html = (REPO / "server" / "templates" / "admin" / "macro.html").read_text(encoding="utf-8")
    blocks = _inline_scripts(html)
    assert len(blocks) == 2
    for block in blocks:
        _node_parses(re.sub(r"\{\{.*?\}\}", "null", block))
    assert "{{ lv_json | safe }}" in html   # M1r注入必须|safe(自动转义致渲染页JS死块)


def test_macro_rendered_js_parses(server_app):
    """M4实测教训: 渲染后的页面JS必须可解析 — 模板级门禁测不出Jinja
    自动转义(lv_json被转义成&#34;后整页script是语法死块, 巴菲特图/
    事件列表全灭)。以真实渲染产物跑node, 两段内联脚本都跑。"""
    body = server_app["client"].get("/admin/macro").get_data(as_text=True)
    blocks = _inline_scripts(body)
    assert len(blocks) == 2, "渲染页缺 script"
    for block in blocks:
        assert "&#34;" not in block, "Jinja自动转义泄漏进JS"
        _node_parses(block)


def test_macro_registered_in_backup():
    import backup as BK
    from server.routes_admin import BACKUP_BLOCKS, BLOCK_ASSETS
    assert "macro" in BK.ASSETS
    assert "macro" in BLOCK_ASSETS["base"]
    assert BACKUP_BLOCKS["macro"] == "宏观事件"
