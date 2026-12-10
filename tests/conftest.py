# -*- coding: utf-8 -*-
"""测试夹具: 用临时 SQLite 构造确定性数据 → build_payload/generate_html 全栈可测"""
import json
import shutil
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(CORE))

SCHEMA = """
CREATE TABLE sectors(code TEXT PRIMARY KEY, name TEXT, kind TEXT,
  enabled INTEGER DEFAULT 1, first_date TEXT, last_date TEXT, updated_at TEXT);
CREATE TABLE sector_scores(date TEXT, code TEXT, score REAL, rank_pct REAL,
  stage TEXT, components TEXT, PRIMARY KEY(date, code));
CREATE TABLE sentiment(date TEXT PRIMARY KEY, score REAL, stage TEXT,
  components TEXT, weights TEXT);
CREATE TABLE sw1_map(bk_code TEXT, bk_name TEXT, sw1_name TEXT, PRIMARY KEY(bk_code));
CREATE TABLE sw2_map(bk_code TEXT, bk_name TEXT, sw1_name TEXT, sw2_name TEXT, PRIMARY KEY(bk_code));
"""


def _dates(n, end=(2026, 9, 30)):
    """n 个连续日历日(倒推), ISO 格式"""
    import datetime
    d = datetime.date(*end)
    out = []
    for _ in range(n):
        out.append(d.isoformat())
        d -= datetime.timedelta(days=1)
    return list(reversed(out))


def build_fixture_db(path: Path):
    """3 BK + 1 SW1 + 1 SW2 板块 × 30 日; sentiment 40 日; 近5日分量; 含 NULL score 行"""
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    dates30 = _dates(30)
    dates40 = _dates(40)

    # D2-2: index_daily(主力指数到最新日, 作评分健康基准)
    conn.execute("""CREATE TABLE index_daily(code TEXT, date TEXT, open REAL, high REAL,
      low REAL, close REAL, amount REAL, PRIMARY KEY(code, date))""")
    for d in dates40:
        conn.execute("INSERT INTO index_daily VALUES('1.000001',?,3000,3010,2990,3005,3e11)", (d,))
    # D1-10 S1: SW底座表(资产注册覆盖)
    for t in ("sw_daily", "sw_index_comp", "sw_breadth", "sw_pool", "sw_fflow"):
        conn.execute(f"CREATE TABLE {t}(index_code TEXT, date TEXT, x REAL)")
    for d in dates30:
        conn.execute("INSERT INTO sw_breadth VALUES('801010.SI',?,10)", (d,))
        conn.execute("INSERT INTO sw_pool VALUES('801010.SI',?,1)", (d,))

    boards = {  # code: (name, 起始分, 每日步长) — BK0001 升温, BK0002 修复, BK0003 含 NULL
        "BK0001": ("半导体", 20, 1.4),
        "BK0002": ("白酒", -40, 0.7),
        "BK0003": ("证券", 10, 0),
    }
    for i, d in enumerate(dates30):
        for c, (_n, s0, step) in boards.items():
            score = None if (c == "BK0003" and i == 10) else round(s0 + step * i, 1)
            conn.execute("INSERT INTO sector_scores VALUES(?,?,?,?,?,?)",
                         (d, c, score, 50.0, "中性", None))
        conn.execute("INSERT INTO sector_scores VALUES(?,?,?,?,?,?)", (d, "SW1_信息技术", 10.0, None, "中性", None))
        conn.execute("INSERT INTO sector_scores VALUES(?,?,?,?,?,?)", (d, "SW2_半导体", 30.0, None, "偏热", None))
    for c, (n, _s0, _step) in boards.items():
        conn.execute("INSERT INTO sectors VALUES(?,?,?,?,?,?,?)",
                     (c, n, "industry", 1, dates30[0], dates30[-1], None))

    # 近5日分量: BK0001 触发缩量上涨背离(chg≥50 且 vol_dir≤-50), BK0002 无 chg(守卫)
    comp1 = json.dumps({"chg": 55, "vol_dir": -60, "rsi": 40, "pos": 80}, ensure_ascii=False)
    comp2 = json.dumps({"vol_dir": -10, "rsi": 30}, ensure_ascii=False)
    for d in dates30[-5:]:
        conn.execute("UPDATE sector_scores SET components=? WHERE date=? AND code='BK0001'", (comp1, d))
        conn.execute("UPDATE sector_scores SET components=? WHERE date=? AND code='BK0002'", (comp2, d))

    # 大盘情绪 40 日, 尾部 -30(冷)
    for i, d in enumerate(dates40):
        conn.execute("INSERT INTO sentiment VALUES(?,?,?,?,?)",
                     (d, round(-30 + i * 0.5, 1), "偏冷", None, None))

    conn.execute("INSERT INTO sw1_map VALUES(?,?,?)", ("BK0001", "半导体", "信息技术"))
    conn.execute("INSERT INTO sw1_map VALUES(?,?,?)", ("BK0002", "白酒", "消费"))
    conn.execute("INSERT INTO sw2_map VALUES(?,?,?,?)", ("BK0001", "半导体", "信息技术", "半导体"))
    conn.execute("INSERT INTO sw2_map VALUES(?,?,?,?)", ("BK0002", "白酒", "消费", "白酒"))
    conn.commit()
    conn.close()


@pytest.fixture(scope="session")
def fixture_db(tmp_path_factory):
    p = tmp_path_factory.mktemp("db") / "fixture.db"
    build_fixture_db(p)
    return p


@pytest.fixture(scope="session")
def fixture_html(fixture_db, tmp_path_factory):
    """用夹具库生成自包含 HTML(供 Node 前端套件消费)"""
    import sector_viewer as SV
    old_db = SV.DB
    SV.DB = fixture_db
    try:
        out = tmp_path_factory.mktemp("html") / "fixture.html"
        SV.generate_html(years=3, out=out)
    finally:
        SV.DB = old_db
    return out


@pytest.fixture()
def server_app(tmp_path, monkeypatch):
    """共享 Flask 测试应用: 临时配置/app.db + 登录管理员(level 9) 的 test client

    - SA_NO_JOBS=1: 不启动工作线程/调度器, 便于断言队列
    - WTF_CSRF 关闭; session 预置 _user_id
    """
    import server as SV
    data = tmp_path / "data"
    data.mkdir()
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "server.yaml").write_text(
        f"server: {{host: 127.0.0.1, port: 8599}}\n"
        f"app: {{theme_default: light}}\n"
        f"data: {{app_db: '{(data / 'app.db').as_posix()}', "
        f"secret_key_file: '{(data / 'secret.key').as_posix()}'}}\n"
        f"scheduler: {{enabled: false}}\n", encoding="utf-8")
    monkeypatch.setattr(SV, "SERVER_CFG", cfg / "server.yaml")
    monkeypatch.setenv("SA_NO_JOBS", "1")
    app = SV.create_app()
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    # 全局任务队列排空(前序测试自动入队的 recalc 等残留会污染 queue_size 断言)
    # D1-30: 登记簿一并清 — enqueue同键去重后, 跨测试残留的queued条目
    # 会把后续测试的合法入队误判为重复(409/queue_size=0实测)
    from server import jobs as _jobs
    while not _jobs._q.empty():
        _jobs._q.get_nowait()
    _jobs._queue_log.clear()
    _jobs._seq_jobs.clear()                        # 入队序号 → 任务编号的登记也是进程内的状态, 各用例互不串
    _jobs._unrecorded.clear()
    _jobs._pending_close.clear()                   # 等着补记的任务结果(没收尾的那几行)同理
    with app.app_context():
        SV.db.create_all()
        from server.models import User
        u = User(username="admin_t", level=9)
        u.set_password("x")
        SV.db.session.add(u)
        SV.db.session.commit()
        uid = u.id
    client = app.test_client()
    with client.session_transaction() as s:
        s["_user_id"] = str(uid)
    return {"app": app, "client": client, "tmp": tmp_path}


# ── D1-33r: 测试与真实备份彻底隔离 ──
# 事故复盘(11-06 / 11-18 / 11-24 三次"备份清单只剩几份、磁盘上一堆文件却不可见"):
#   ① tests/test_d27 把夹具条目写进真实 backups/manifest.json — 自10-30起
#      每跑一次测试套件就清空一次真实清单;
#   ② 有测试在进程内调 fetch_daily.run_backfill, 顺带对真实 sentiment.db
#      (1.4GB) 做了一次真实的 pre-backfill 快照(03:22:39 实测)。
# 此前两次都误判为"并发覆盖/旧进程", 真正的写入方是测试套件自己。
_REAL_BACKUPS = REPO / "backups"


def _manifest_files() -> set:
    """真实清单里在册的备份文件键集合(读不到/非法JSON → 空集)"""
    try:
        m = json.loads((_REAL_BACKUPS / "manifest.json").read_text(encoding="utf-8"))
        return {e["file"] for e in m.get("entries", [])
                if isinstance(e, dict) and e.get("file")}
    except (OSError, ValueError, AttributeError):
        return set()


def _backup_file_exists(f: str) -> bool:
    if "/" not in f:
        return (_REAL_BACKUPS / f).exists()
    root, name = f.split("/", 1)
    return (_REAL_BACKUPS / root).exists() or (_REAL_BACKUPS / root / name).exists()


@pytest.fixture(autouse=True)
def _isolate_backups(tmp_path, monkeypatch):
    """每个测试默认把 core/backup.py 指向临时目录, 资产源指向不存在的路径
    (未隔离的 snapshot() 直接"不存在跳过", 零I/O)。
    需要真实备份行为的测试用自己的夹具覆盖 — autouse先执行, 后设置的生效。"""
    import backup as BK
    root = tmp_path / "backups"
    empty = tmp_path / "no_such_assets"
    monkeypatch.setattr(BK, "BACKUP_DIR", root)
    monkeypatch.setattr(BK, "MANIFEST", root / "manifest.json")
    monkeypatch.setattr(BK, "LOG_FILE", root / "backup.log")
    monkeypatch.setattr(BK, "ASSETS", {
        k: (kind, empty / f"{k}.dat") for k, (kind, _p) in BK.ASSETS.items()})


@pytest.fixture(scope="session", autouse=True)
def _real_manifest_canary():
    """守卫: 测试期间真实备份清单不得丢失"在册且磁盘文件仍在"的条目
    (服务端正常操作删除条目时连同文件一起删; 只有被整档覆盖才会出现
    文件在而条目丢)。套件结束时任选失败 — 防止再有测试绕过 backup 模块
    直接写 backups/ 下的文件。"""
    before = _manifest_files()
    yield
    lost = sorted(f for f in before
                  if _backup_file_exists(f) and f not in _manifest_files())
    assert not lost, (
        f"真实备份清单在测试期间被改写: {len(lost)}/{len(before)} 条在册条目丢失"
        f"(如 {lost[:3]}) — 有测试未隔离, 直接写了 backups/ 下的文件")


# ── D1-35: 测试与生产个股库(core/data/stock.db)隔离 ──
# 事故复盘(11-24): 新写的避雷针页面渲染测试带了server_app却没带env(各stock测试
# 文件里把FS.STOCK_DB指到临时库的夹具) — server_app只隔离app.db, FS._conn()连的
# 是生产库, 一条INSERT OR REPLACE往生产自选池塞了14只假股票、覆盖了茅台那一行
# (已按事前快照逐行恢复)。此前个股库的隔离全靠每个测试自己记得带env。
_REAL_STOCK_DB = CORE / "data" / "stock.db"


def _stock_pool_rows():
    """生产自选池成员(代码/名称/行业/入池时间); 库不存在或读失败 → None"""
    if not _REAL_STOCK_DB.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{_REAL_STOCK_DB.as_posix()}?mode=ro", uri=True,
                              timeout=30)
        rows = con.execute("SELECT ts_code, name, industry, added_at FROM stock_pool "
                           "ORDER BY ts_code").fetchall()
        con.close()
        return rows
    except sqlite3.Error:
        return None


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_stock_db: 该用例接触生产个股库(仅T3端到端: 读生产真数据+真模型)")


@pytest.fixture(autouse=True)
def _isolate_stock_db(request, tmp_path, monkeypatch):
    """每个测试默认把 fetch_stock.STOCK_DB 指到空的临时库 — 测试里任何不带path的
    FS._conn()/刷新函数都落不到生产库。需要真实数据的用例显式打 real_stock_db
    标记; 各文件自带的env夹具在其后执行(同为monkeypatch, 后设置的生效), 行为不变。"""
    if request.node.get_closest_marker("real_stock_db"):
        return
    import fetch_stock as FS
    monkeypatch.setattr(FS, "STOCK_DB", tmp_path / "_isolated_stock.db")


@pytest.fixture(autouse=True)
def _isolate_macro_db(tmp_path, monkeypatch):
    """每个测试默认把 core/fetch_macro.py 的库路径指到临时库 — 宏观序列(macro_data: 利率 / 汇率 / 货币 / 物价 /
    景气度 / GDP / 海外市场)的采集、回补、status 都按这个常量找库, 连接一建立就会建表:
    不带 path 的调用落不到生产的 macro.db。各测试文件自带的夹具在其后执行, 行为不变。"""
    import fetch_macro as FM
    monkeypatch.setattr(FM, "DB_PATH", tmp_path / "_isolated_macro.db")


@pytest.fixture(autouse=True)
def _isolate_views_store(tmp_path, monkeypatch):
    """每个测试默认把生成类任务的输出目录(server.jobs.VIEWS_STORE)与它的"仓库根"(jobs.ROOT)指到临时目录 —
    server_app 夹具只隔离了 app.db, 生成任务按这两个常量往仓库里写文件: 视图落在 views_store/,
    生成规则的临时覆盖文件落在 data/。此前每跑一次全套就在生产的 views_store/ 里留下 3 个占位视图文件
    (11-02 起累计 40 多个)。"""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    import server.jobs as jobs
    monkeypatch.setattr(jobs, "ROOT", tmp_path)
    monkeypatch.setattr(jobs, "VIEWS_STORE", tmp_path / "views_store")


@pytest.fixture(autouse=True)
def _isolate_realtime(tmp_path, monkeypatch):
    """每个测试默认把实时行情采集(server/rt.py)的两个落点指到临时目录 — rt.RT_DB 是采集线程写的实时库
    core/data/realtime.db; rt.CORE 下面是行情库 data/sentiment.db(只读打开)和 config.yaml。
    2026-12-06 起「昨日曲线」会去读前一交易日的存档和交易日历: 用例不带夹具直接调 rt 的函数, 读到的就是生产库里的东西,
    结果跟着生产数据走(那天的存档有没有、全不全), 换一天跑就换一个结果。各测试文件自带的夹具在其后执行, 行为不变。
    顺带把三个「上一次取数」的状态清成开头的样子(分钟线取不到之后一分钟内不再要、涨跌家数取不到之后 45 秒内不再问、行情概览的缓存),
    以及「盘中部署那一天重启前那一段的 ETF 累计额还要不要补」的标记: 它们是模块级的, 一个用例里取失败了 / 读回了改版前的存档,
    要是带进下一个用例, 那边的取数就被「退避」跳过去, 结果看跑的顺序"""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    import server.rt as rt
    monkeypatch.setattr(rt, "RT_DB", tmp_path / "_isolated_realtime.db")
    core = tmp_path / "_isolated_core"
    (core / "data").mkdir(parents=True)
    shutil.copy(CORE / "config.yaml", core / "config.yaml")
    monkeypatch.setattr(rt, "CORE", core)
    for name, fresh in (("_mk_fail", {}), ("_mk_fail_all", {"at": None}), ("_breadth_last", {"at": None, "v": None, "fail": None}),
                        ("_q_cache", {"at": None, "v": None, "fail": []}), ("_etf_refill", {"date": None, "tries": 0}),
                        ("_mem_from", {"date": None, "old": False}),
                        ("_prev_amt2_cache", {}),                 # 前一交易日存档里采到的深市全天成交额(读的是实时库, 换了库就得清)
                        ("_flat_cache", {"sig": None, "days": {}})):   # 个股日线库里各天的平盘家数(签名里带着库的路径, 这里清掉是双保险)
        monkeypatch.setattr(rt, name, fresh, raising=False)


def _check_no_violations(violations):
    """护栏的收尾判定: 这一轮里有连外部地址的记录就判失败 — 被测代码把错误吞了的时候, 只有这里报得出来"""
    assert not violations, (f"这个用例连了外部接口({violations[0]}): 外部接口一律用替身 — "
                            "被测代码多半把这个错误吞了, 所以用例自己没报错")


@contextmanager
def _network_guard(request, monkeypatch, violations):
    """装上护栏 → 用例跑 → 收尾时判有没有违规(说明见 _no_network)。单独做成上下文管理器是为了能在进程内自检:
    不必另起一个 pytest(它会继承调用方的插件和参数), 也不必往 tests/ 里写临时文件"""
    if "allow_network" in request.fixturenames:
        yield
        return
    import socket
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex
    local = ("127.0.0.1", "localhost", "::1")

    def host_of(address):
        return address[0] if isinstance(address, tuple) else getattr(address, "ip", None)

    def guard(self, address, *a, **k):
        host = host_of(address)
        if host not in local:
            violations.append(host)
            raise RuntimeError(f"测试里不许联网({host}): 外部接口一律用替身; "
                               "确实要联网的用例声明 allow_network 夹具")
        return connect(self, address, *a, **k)

    def guard_ex(self, address, *a, **k):
        guard(self, address, *a, **k)
        return connect_ex(self, address, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket.socket, "connect_ex", guard_ex)
    # 起 curl 子进程的两个取数入口都不经过 socket.socket.connect, 上面那层拦不到: probe_rt._curl(实时行情的快照 / 涨跌家数 / 腾讯分钟线)
    # 和 em_api._curl_get(东财行情库在 requests 被挡住时的兜底)。都换成「外部地址记一笔、当没取到」的替身: _curl 回 (0, ""),
    # _curl_get 抛 RuntimeError(各和断网时一样, 被测代码照走它「取不到」的那条路)。用例自己替换它们的(各 rt 测试文件的夹具)在后, 照常生效。
    # 2026-12-06 实测: tick() 多调一路涨跌家数之后, 四个旧用例的替身没跟上, 每跑一次就真的连几次东财
    import em_api
    import probe_rt
    real_curl, real_em_curl = probe_rt._curl, em_api._curl_get

    def outside(url):
        """这个地址是不是要出本机: 是 → 记进违规列表的那一个名字; 回环 → None。
        地址里取不出主机名的(没写协议的「example.com/x」、空的)也算出去: curl 拿它当主机去连, 不能因为取不出主机名就放行"""
        host = (urlsplit(str(url)).hostname or "").lower()
        return None if host and host in local else (host or str(url) or "<空地址>")

    def curl_guard(url, timeout=8, referer=""):
        bad = outside(url)
        if bad:
            violations.append(bad)
            return 0, ""
        return real_curl(url, timeout=timeout, referer=referer)

    def em_curl_guard(url, params, timeout=12, headers=None):
        bad = outside(url)
        if bad:
            violations.append(bad)
            raise RuntimeError(f"测试里不许联网({bad}): 外部接口一律用替身; "
                               "确实要联网的用例声明 allow_network 夹具")
        return real_em_curl(url, params, timeout=timeout, headers=headers)

    monkeypatch.setattr(probe_rt, "_curl", curl_guard)
    monkeypatch.setattr(em_api, "_curl_get", em_curl_guard)
    try:
        yield
    finally:
        _check_no_violations(violations)


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """每个测试默认不许联网 — 在 socket 建连接这一层拦住: 外部连接立刻报错, 不是慢慢等超时, 更不是悄悄打进真实接口。
    2026-12-01 实测: 抓取模块里接口替身的位置换了一下, 三个旧用例没人拦, 真的连到了东财快讯的接口(结果写进了临时库,
    8 个文件跑了 196 秒)。本机回环(127.0.0.1 / ::1)放行: 起本地服务当替身的用例要用。
    确实需要联网的用例声明 allow_network 夹具。
    被测代码要是把这个错误吞了(取数函数常常「失败只记一笔」), 用例自己不一定报错 — 所以这里记下每一次违规,
    用例收尾时再判一次。
    拦不到的(要靠替身): curl_cffi 这类不走 Python socket 的请求; Windows 上 asyncio 的连接
    (ProactorEventLoop 不经过 socket.socket.connect, 2026-12-01 实测护栏一次都没被调到); 开了回环代理
    (HTTP(S)_PROXY=127.0.0.1:… 这类)时 requests 先连代理, 代理是回环、放行, 护栏等于没有; 别的模块自己起的子进程。
    2026-12-06 起 probe_rt._curl、2026-12-07 起 em_api._curl_get(都是 curl 子进程)也拦: 护栏把它们换成
    「外部地址记一笔、当没取到」的替身。仓库里起 curl 取数的入口就这两个(搜「"curl"」); 新加一个的话这里要跟上。
    → (夹具的返回值)这次用例里的违规地址列表"""
    violations = []
    with _network_guard(request, monkeypatch, violations):
        yield violations


@pytest.fixture()
def allow_network():
    """声明这个用例确实要联网(慎用: 结果随网络和外部接口变, 本机还会间歇性连不上 tushare.pro / github.com)"""


@pytest.fixture(scope="session", autouse=True)
def _real_stock_pool_canary():
    """守卫: 测试期间生产自选池成员不得变化 — 没有测试应该增删改池成员(页面上
    正常入池是用户操作, 与跑测试同时发生才会误报)。套件结束时任选失败。"""
    before = _stock_pool_rows()
    yield
    after = _stock_pool_rows()
    if before is None or after is None or after == before:
        return
    gone = [r for r in before if r not in after]
    new = [r for r in after if r not in before]
    raise AssertionError(
        f"生产自选池在测试期间被改写: 新增{len(new)}条(如 {new[:3]})、"
        f"丢失或变更{len(gone)}条(如 {gone[:3]}) — 有测试未隔离, 直接写了生产 stock.db")


# ── JS语法门禁(共享): 脚本写临时文件再交给node ──
# 原各测试内联 `node -e "new Function(process.argv[1])" <整段脚本>` — 脚本经
# 命令行参数传递, Windows命令行上限约32767字符; 避雷针页脚本涨到33076字符时
# 5个门禁同时报 WinError 206(文件名或扩展名太长), 被误读成页面脚本有语法错。
def _main_script(html: str) -> str:
    """模板里最长的一段内联<script>(无src的才是页面逻辑)"""
    import re
    blocks = re.findall(r"<script>([\s\S]*?)</script>", html)
    assert blocks, "模板中没有内联<script>"
    return max(blocks, key=len)


@pytest.fixture()
def js_syntax(tmp_path):
    """返回校验函数: js_syntax(source) / js_syntax.check_html(html)"""
    import os
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("node不可用")

    def check(source: str) -> None:
        if "<script>" in source:                 # 传入整份模板 → 取最长内联脚本
            source = _main_script(source)
        p = tmp_path / "_gate.js"
        p.write_text(source, encoding="utf-8")
        r = subprocess.run(
            [node, "-e",
             'new Function(require("fs").readFileSync(process.argv[1],"utf8"))', str(p)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        assert r.returncode == 0, f"JS语法错误: {(r.stderr or '')[:300]}"

    check.check_html = lambda html: check(_main_script(html))
    return check
