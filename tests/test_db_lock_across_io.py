# -*- coding: utf-8 -*-
"""写库时不得拿着写锁去调接口; 行情库与个股日线库的等锁时间要够长。

起因(2026-11-28 22:27 实测): 回测页打开时按需拉取 ETF 份额(core/fetch_etf_flow.refresh), 第一条 executemany
之后 sqlite3 就取得了行情库的写锁, 接着循环 9 只 ETF 逐个调接口, 约 15 秒后才 commit — 同一时刻在跑的
"修复"任务在它第一步 fetch_index 写指数日线时 database is locked 中止(10-16 那次更新失败是同一个签名)。
Python 的 sqlite3 默认在第一条写语句(INSERT / UPDATE / DELETE / REPLACE / executemany)之前隐式 BEGIN 并取得
写锁, 到 commit 才释放: 中间只要去调接口, 别的写入方就被挡住; 等锁的一方默认只等 5 秒。

① 行为: 前五个用例在"假接口"里用另一个连接试着写同一个库 — 写得进去, 说明调接口的时候没人拿着写锁;
② 等锁时间: db.connect() / raw_daily.raw_connect() 从 5 秒改成 30 秒(与 macro / stock / realtime 各库一致):
   另一个连接握着写锁超过 5 秒时, 写入方等得起, 不再直接报错;
③ 静态检查: core/ 与 server/ 里不再有"写了没提交就去调接口"的函数(按语法树扫, 新写的代码也受这一条约束)。
全部跑在临时库上, 不调真实接口。"""
import ast
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))


def writable(path, timeout=0.3) -> bool:
    """此刻另一个连接能不能写 path 这个库 — 写锁没被别人握着才能"""
    con = sqlite3.connect(str(path), timeout=timeout)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS _lock_probe(k INTEGER)")
        con.execute("INSERT INTO _lock_probe VALUES(1)")
        con.commit()
        return True
    except sqlite3.OperationalError as e:
        if "locked" not in str(e):
            raise
        return False
    finally:
        con.close()


def _count(path, sql):
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql).fetchone()[0]
    finally:
        con.close()


# ════════════ ① 行为 ════════════

def test_etf_flow_refresh_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """按需拉取(回测页)与日增链走的都是它: 9 只 ETF 逐个调接口, 接口调用期间行情库必须写得进去"""
    import fetch_etf_flow as EF
    path = tmp_path / "sentiment.db"
    seen = []

    def fake_call(api, fields, **kw):
        seen.append(writable(path))
        return pd.DataFrame({"trade_date": ["202611%02d" % d for d in range(1, 23)],
                             "fd_share": [1e6 + d for d in range(22)]})
    monkeypatch.setattr(EF.T, "call", fake_call)
    monkeypatch.setattr(EF.T, "has_token", lambda: True)
    assert EF.refresh(path=path) == len(EF.ETF_ALL) * 22
    assert len(EF.ETF_ALL) == 9 and seen == [True] * 9, seen       # 第 2 ~ 9 次接口调用期间, 前面的写入已经提交
    assert _count(path, "SELECT COUNT(*) FROM etf_share") == 198
    # 某一只的接口失败: 其余的照常入库(与原来的容错一致)
    seen.clear()

    def flaky(api, fields, **kw):
        if kw["ts_code"] == "510500.SH":
            raise RuntimeError("限频")
        return fake_call(api, fields, **kw)
    monkeypatch.setattr(EF.T, "call", flaky)
    assert EF.refresh(path=path) == 8 * 22 and seen == [True] * 8
    assert _count(path, "SELECT COUNT(*) FROM etf_share") == 198


def test_sectors_refresh_lists_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """更新链每轮都走: 写完行业清单再去取概念清单 — 取的时候行业那一批已经提交"""
    import sectors as SE
    path = tmp_path / "sentiment.db"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE sectors(code TEXT PRIMARY KEY, name TEXT, kind TEXT, enabled INTEGER, "
                "first_date TEXT, last_date TEXT, updated_at TEXT)")
    seen = []

    def fake_list(kind):
        seen.append(writable(path))
        return [{"f12": "BK0001", "f14": "板块一", "f104": 10, "f105": 5},
                {"f12": "BK0002", "f14": "板块二", "f104": 1, "f105": 2}]
    monkeypatch.setattr(SE.em_api, "sector_list", fake_list)
    assert SE.refresh_lists(con) == {"BK0001": (10, 5), "BK0002": (1, 2)}
    con.close()
    assert seen == [True, True], seen
    assert _count(path, "SELECT COUNT(*) FROM sectors") == 2


def test_sw_components_build_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """全量构建(约 500 次接口调用): 原先每 40 个指数才提交一次, 写锁横跨其间每一次接口调用"""
    import sw_components as SWC
    path = tmp_path / "sentiment.db"
    monkeypatch.setattr(SWC, "connect", lambda: sqlite3.connect(str(path)))
    seen = []

    def fake_call(api, fields, **kw):
        if api == "index_classify":
            return pd.DataFrame({"index_code": ["801001.SI", "801002.SI", "801003.SI"],
                                 "industry_name": ["一", "二", "三"]})
        seen.append(writable(path))                              # index_member: 每个指数一次
        return pd.DataFrame({"con_code": ["000001.SZ"], "in_date": ["20200101"],
                             "out_date": [None], "is_new": ["Y"]})
    monkeypatch.setattr(SWC.T, "call", fake_call)
    SWC.build(levels=("L1",))
    assert seen == [True, True, True], seen
    assert _count(path, "SELECT COUNT(*) FROM sw_components") == 3


def test_sw_pool_overlay_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """官方涨停结构的覆盖回补: 原先每 50 天才提交一次"""
    import raw_daily as RD
    import sw_pool as SWP
    spath, rpath = tmp_path / "sentiment.db", tmp_path / "raw.db"
    monkeypatch.setattr(SWP, "connect", lambda: sqlite3.connect(str(spath)))
    monkeypatch.setattr(RD, "RAW_DB", rpath)
    monkeypatch.setattr(SWP, "members_on", lambda d, conn=None: {"801010.SI": ["000001.SZ"]})
    con = sqlite3.connect(str(spath))
    con.executescript("""
      CREATE TABLE sw_pool(level TEXT, index_code TEXT, industry_name TEXT, date TEXT, zt_count INTEGER,
        dt_count INTEGER, zb_count INTEGER, lb_max INTEGER, lb2_count INTEGER, source TEXT,
        PRIMARY KEY(level, index_code, date));
      CREATE TABLE sw_components(index_code TEXT, level TEXT, industry_name TEXT, con_code TEXT,
        in_date TEXT, out_date TEXT, is_new TEXT, PRIMARY KEY(index_code, con_code, in_date));
      INSERT INTO sw_components VALUES('801010.SI', 'L1', '一', '000001.SZ', '20200101', NULL, 'Y');""")
    con.commit()
    con.close()
    raw = RD.raw_connect()
    raw.executemany("INSERT INTO daily VALUES(?,?,?,?,?,?,?,?,?,?,?)", [
        ("000001.SZ", d, 10, 11, 10, 11, 10, 1, 10.0, 1, 1) for d in ("20260105", "20260106", "20260107")])
    raw.commit()
    raw.close()
    seen = []

    def fake_limit(d):
        seen.append(writable(spath))
        return pd.DataFrame({"ts_code": ["000001.SZ"], "limit": ["U"], "limit_times": [1]})
    monkeypatch.setattr(SWP.T, "limit_list_d", fake_limit)
    assert SWP.overlay("20260101") is True
    assert seen == [True, True, True], seen
    assert _count(spath, "SELECT COUNT(*) FROM sw_pool WHERE source='official'") == 3


def test_stock_refresh_daily_does_not_hold_the_write_lock_across_api_calls(tmp_path, monkeypatch):
    """自选池日增(每晚 19:30): 原先第一只股票写完要到最后一只才提交, 整轮(约 80 秒)都握着个股库的写锁 —
    这期间页面上往自选池里加股票会报 database is locked"""
    import fetch_stock as FS
    path = tmp_path / "stock.db"
    con = FS._conn(path)
    con.executemany("INSERT INTO stock_pool(ts_code, name) VALUES(?,?)", [("000001.SZ", "甲"), ("000002.SZ", "乙")])
    con.commit()
    con.close()
    seen = []

    def fake_call(api, fields, **kw):
        seen.append(writable(path))
        if api == "daily":
            return pd.DataFrame({"ts_code": [kw["ts_code"]], "trade_date": ["20261126"], "open": [10.0],
                                 "high": [10.5], "low": [9.9], "close": [10.2], "vol": [1.0], "amount": [1.0]})
        return pd.DataFrame({"ts_code": [kw["ts_code"]], "trade_date": ["20261126"], "adj_factor": [1.0]})
    monkeypatch.setattr(FS.T, "has_token", lambda: True)
    monkeypatch.setattr(FS.T, "call", fake_call)
    assert FS.refresh_daily(7, path) == 2
    assert seen == [True] * 4, seen                              # 第 2 只股票的两次接口调用期间, 第 1 只的写入已提交
    assert _count(path, "SELECT COUNT(*) FROM stock_daily") == 2


# ════════════ ② 等锁时间 ════════════

def test_db_connect_and_raw_connect_wait_out_a_long_lock_holder(tmp_path, monkeypatch):
    """另一个连接握着写锁 5.6 秒(比 sqlite3 默认的等锁时间 5 秒长): 行情库与个股日线库的写入方要等得到它放开,
    而不是报 database is locked 中止整条链"""
    import db as DB
    import raw_daily as RD
    spath, rpath = tmp_path / "sentiment.db", tmp_path / "raw.db"
    monkeypatch.setattr(DB, "DB_PATH", spath)
    monkeypatch.setattr(DB, "DATA_DIR", tmp_path)
    monkeypatch.setattr(RD, "RAW_DB", rpath)
    con = DB.connect()
    assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 30000     # 秒 → 毫秒
    con.close()
    raw = RD.raw_connect()
    assert raw.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    raw.close()
    HOLD = 5.6
    ready = {}

    def hold(path):
        c = sqlite3.connect(str(path))
        c.execute("BEGIN IMMEDIATE")                       # 取得写锁, 握着
        ready[path].set()
        time.sleep(HOLD)
        c.commit()
        c.close()

    threads = []
    for path in (spath, rpath):
        ready[path] = threading.Event()
        threads.append(threading.Thread(target=hold, args=(path,), daemon=True))
    for th in threads:
        th.start()
    assert all(ready[p].wait(10) for p in (spath, rpath))
    t0 = time.time()
    conn = DB.connect()
    assert DB.upsert_index(conn, "1.000001", "2026-11-27", 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0) == 1
    conn.close()
    raw = RD.raw_connect()
    raw.execute("INSERT INTO daily VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("600001.SH", "20260105", 10, 11, 10, 10.5, 10, 0.5, 5.0, 1, 1))
    raw.commit()
    raw.close()
    assert time.time() - t0 >= HOLD - 0.5                    # 确实等了握锁的那几秒
    for th in threads:
        th.join()


# ════════════ ③ 静态检查 ════════════

# 接口调用怎么认: tushare_api / em_api 两个客户端模块的取数函数(名字对得上就算), 以及 requests / urlopen。
# 漏认的代价只是这道检查对新写法不响, 行为用例(①)照常管着已知的几处
_TS = ("call", "pull_frames", "trade_cal", "index_daily", "limit_list_d", "margin")
_EM = ("index_kline", "sector_list", "sector_kline", "sector_fundflow", "ths_pool_stats", "topic_pool", "em_pool_stats")
_NET_ATTRS = {"T": _TS, "tushare_api": _TS, "em_api": _EM, "requests": ("get", "post")}
_NET_NAMES = {"urlopen"}


def _is_net(call) -> bool:
    f = call.func
    if isinstance(f, ast.Attribute):
        base = f.value.id if isinstance(f.value, ast.Name) else None
        return (f.attr in _NET_ATTRS[base]) if base in _NET_ATTRS else (f.attr in _NET_NAMES)
    return isinstance(f, ast.Name) and f.id in _NET_NAMES


def _lit(a):
    if isinstance(a, ast.Constant) and isinstance(a.value, str):
        return a.value
    if isinstance(a, ast.JoinedStr) and a.values and isinstance(a.values[0], ast.Constant):
        return str(a.values[0].value)
    if isinstance(a, ast.BinOp) and isinstance(a.op, ast.Add):
        return (_lit(a.left) or "") + (_lit(a.right) or "")
    return None


def network_calls_with_uncommitted_write(path: Path) -> list:
    """按语法树扫一个文件: 执行了写语句之后、commit / rollback 之前, 又去调接口的地方 → [(行号, 函数名, 调用)]。
    顺序执行, 不看条件分支; 循环体走两遍(第二遍带着上一轮留下的未提交写) — "循环里先调接口再写库"也要抓。
    启发式: 写语句 = execute 的第一个参数以 INSERT / UPDATE / DELETE / REPLACE 开头, 或 executemany。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    consts = {t.id for node in tree.body if isinstance(node, ast.Assign) and _lit(node.value) is not None
              and _lit(node.value).strip().lower().startswith(("insert", "update", "delete", "replace"))
              for t in node.targets if isinstance(t, ast.Name)}
    hits = []

    def is_dml(call):
        f = call.func
        name = f.attr if isinstance(f, ast.Attribute) else None
        if name == "executemany":
            return True
        if name != "execute" or not call.args:
            return False
        s = _lit(call.args[0])
        return s.strip().lower().startswith(("insert", "update", "delete", "replace")) if s is not None \
            else isinstance(call.args[0], ast.Name) and call.args[0].id in consts

    def walk(stmts, is_open, fn):
        for st in stmts:
            if isinstance(st, (ast.For, ast.AsyncFor, ast.While)):
                end = walk(st.body, is_open, fn)
                if end or is_open:
                    walk(st.body, True, fn)
                is_open = is_open or end
                if st.orelse:
                    is_open = walk(st.orelse, is_open, fn)
                continue
            if isinstance(st, ast.If):
                is_open = walk(st.body, is_open, fn) or (walk(st.orelse, is_open, fn) if st.orelse else is_open)
                continue
            if isinstance(st, (ast.With, ast.AsyncWith, ast.Try)):
                a = walk(st.body, is_open, fn)
                h = any(walk(hd.body, is_open, fn) for hd in getattr(st, "handlers", None) or [])
                o = walk(st.orelse, a, fn) if getattr(st, "orelse", None) else a
                if getattr(st, "finalbody", None):
                    is_open = walk(st.finalbody, a or h or o, fn)
                else:
                    is_open = o or h
                continue
            for node in sorted((n for n in ast.walk(st) if isinstance(n, ast.Call)),
                               key=lambda n: (n.lineno, n.col_offset)):
                if is_open and _is_net(node):
                    hits.append((node.lineno, fn, ast.unparse(node.func)))
                if is_dml(node):
                    is_open = True
                elif (isinstance(node.func, ast.Attribute) and node.func.attr in ("commit", "rollback", "close")):
                    is_open = False
        return is_open

    for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        walk(fn.body, False, fn.name)
    return hits


def test_the_scan_itself_catches_the_pattern(tmp_path):
    """静态检查的自检: 拿着写锁调接口(直线 / 循环 / 条件提交)都算命中; 先提交再调、只读不写的不算"""
    def scan(src):
        p = tmp_path / "x.py"
        p.write_text(src, encoding="utf-8")
        return [h[2] for h in network_calls_with_uncommitted_write(p)]
    bad = [
        "def f(con):\n con.executemany(U, rows)\n df = T.call('a', '')\n con.commit()",
        "def f(con):\n for c in codes:\n  df = T.call('a', '')\n  con.executemany(U, rows)\n con.commit()",
        "def f(con):\n for i, c in enumerate(codes):\n  df = T.call('a', '')\n  con.executemany(U, rows)\n"
        "  if i % 40 == 0:\n   con.commit()\n con.commit()",
        "def f(con):\n con.execute(\"INSERT INTO t VALUES(1)\")\n rows = em_api.sector_list('concept')\n con.commit()",
    ]
    for src in bad:
        assert scan(src) in (["T.call"], ["em_api.sector_list"]), src
    good = [
        "def f(con):\n con.executemany(U, rows)\n con.commit()\n df = T.call('a', '')",
        "def f(con):\n for c in codes:\n  df = T.call('a', '')\n  con.executemany(U, rows)\n  con.commit()",
        "def f(con):\n df = T.call('a', '')\n rows = con.execute('SELECT 1').fetchall()\n"
        " con.executemany(U, rows)\n con.commit()",
        "def f(con):\n con.execute('CREATE TABLE IF NOT EXISTS t(x)')\n df = T.call('a', '')",
    ]
    for src in good:
        assert scan(src) == [], src


def test_no_function_calls_the_api_with_an_uncommitted_write():
    """core/ 与 server/ 的全部模块: 调接口的时候手里不能有没提交的写(见文件头的说明)"""
    hits = []
    for d in ("core", "server"):
        hits += [(p.name,) + h for p in sorted((REPO / d).glob("*.py"))
                 for h in network_calls_with_uncommitted_write(p)]
    assert hits == [], "\n".join(f"{f}:{ln}  {fn}() 写了没提交就去调 {call}" for f, ln, fn, call in hits) + \
        "\n把 commit 挪到下一条接口调用之前(见 tests/test_db_lock_across_io.py 文件头)"
