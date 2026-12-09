# -*- coding: utf-8 -*-
"""tests/conftest.py 里「测试不许联网」护栏的自检。
起因(2026-12-01): core/fetch_news.py 的接口替身换了个位置, 三个旧用例没人拦, 真的连到了东财快讯的接口。
护栏在 socket 建连接这一层拦: 连外部地址立刻报错; 本机回环放行; allow_network 夹具可以声明例外;
被测代码把这个错误吞了的时候, 用例收尾时照样判失败。
这里只用不可路由的文档保留地址(TEST-NET-3), 不做域名解析, 不真的往外连。
不另起 pytest、不往 tests/ 里写临时文件: 收尾判定直接在进程内验(嵌套 pytest 会继承调用方的插件和参数,
固定文件名的探针在并行 / 同时跑两份时会互相踩 — 评审意见)。两层都验:
  · 护栏的上下文管理器 _network_guard(装上 → 用例跑 → 收尾判定);
  · 夹具函数 _no_network 本身 — 手动把它的生成器走一遍「开始 → 收尾」。别的用例走的都是上面那层,
    夹具函数要是哪天没再包着它(写成了光 yield 不进 with), 那些用例照样通过, 被吞的联网就又不报了。"""
import socket
import sys
import types
import urllib.request

import pytest

RE = r"这个用例连了外部接口\(203\.0\.113\.1\)"


def _conftest():
    assert "conftest" in sys.modules, "pytest 应当已经把 tests/conftest.py 以 'conftest' 为名导入了"
    return sys.modules["conftest"]


def test_connecting_out_is_blocked_at_once(_no_network):
    """连外部地址: 立刻报「测试里不许联网」(不是等到超时), urllib 这类上层的库一样被拦"""
    with pytest.raises(RuntimeError, match=r"测试里不许联网\(203\.0\.113\.1\)"):
        socket.create_connection(("203.0.113.1", 80), timeout=5)
    with pytest.raises(RuntimeError, match="allow_network"):
        urllib.request.urlopen("http://203.0.113.1/", timeout=5)
    s = socket.socket()
    try:
        with pytest.raises(RuntimeError, match="测试里不许联网"):
            s.connect_ex(("203.0.113.1", 443))
    finally:
        s.close()
    assert _no_network == ["203.0.113.1"] * 3          # 每一次都记下来了
    _no_network.clear()                                 # 这几回是故意触发的


def test_a_swallowed_violation_fails_the_case_at_teardown(monkeypatch):
    """被测代码把错误吞了(取数函数常写成「失败只记一笔」): 用例自己不报错, 护栏在收尾时照样判失败。
    直接拿护栏的上下文管理器走一遍「装上 → 吞掉错误的连接 → 收尾」"""
    C = _conftest()
    outer = socket.socket.connect                      # 这个用例自己的 autouse 护栏装上去的那一层
    violations = []
    guard = C._network_guard(types.SimpleNamespace(fixturenames=[]), monkeypatch, violations)
    inside = None
    with pytest.raises(AssertionError, match=RE):
        with guard:
            inside = socket.socket.connect             # 进到 with 里之后装着的那一层
            try:
                socket.create_connection(("203.0.113.1", 80), timeout=5)
            except RuntimeError:
                pass                                    # 吞掉: 用例自己不报错
            assert violations == ["203.0.113.1"]
    # 按对象认, 不按名字认: 外面那一层也叫 guard, 只看名字的话这里没装上、或者收尾时被卸掉了, 都发现不了
    assert inside is not None and inside is not outer, "进到 with 里时装上了自己的一层护栏"
    assert_still_guarded(inside, outer)


def assert_still_guarded(inside, outer):
    """with 块退出之后这个用例仍然在护栏里: 里层留着(现在的写法), 或者退回到外面那一层(自己卸掉自己那一层也是正当写法) —
    不能变成裸的 connect"""
    assert socket.socket.connect is inside or socket.socket.connect is outer, "收尾之后护栏不见了: 外部连接又拦不住了"


def test_the_real_fixture_fails_a_case_that_swallowed_a_violation(monkeypatch):
    """夹具函数 _no_network 的收尾路径: 手动把它的生成器走一遍「用例开始 → 吞掉一次连接错误 → 用例结束」,
    收尾必须判失败。pytest 跑用例时也是这样驱动夹具的(收尾 = 再 next 一次; 夹具里抛的错就是用例收尾报错)"""
    C = _conftest()
    fn = getattr(C._no_network, "__wrapped__", None)
    assert fn is not None, "pytest 给夹具函数包了一层对象: 这里要拿到底层那个生成器函数"
    outer = socket.socket.connect                      # 这个用例自己的 autouse 护栏装上去的那一层
    fixture = fn(types.SimpleNamespace(fixturenames=[]), monkeypatch)
    violations = next(fixture)                          # 用例开始
    assert violations == [] and socket.socket.connect is not outer, "夹具开始时装上护栏、交出违规列表"
    try:
        socket.create_connection(("203.0.113.1", 80), timeout=5)
    except RuntimeError:
        pass                                            # 用例把错误吞了: 用例自己不报错
    assert violations == ["203.0.113.1"]
    with pytest.raises(AssertionError, match=RE):
        next(fixture)                                   # 用例结束: 夹具收尾, 把被吞掉的这一笔判出来


def test_the_real_fixture_closes_quietly_without_violations(monkeypatch):
    """同一个夹具函数, 没有违规时收尾正常结束(不抛); 收尾之后这个用例仍在护栏里"""
    C = _conftest()
    outer = socket.socket.connect                      # 这个用例自己的 autouse 护栏装上去的那一层
    fixture = C._no_network.__wrapped__(types.SimpleNamespace(fixturenames=[]), monkeypatch)
    assert next(fixture) == []
    inside = socket.socket.connect
    assert inside is not outer, "夹具开始时装上了护栏"
    with pytest.raises(StopIteration):
        next(fixture)
    assert_still_guarded(inside, outer)


def test_guard_without_violations_closes_quietly(monkeypatch):
    """没有违规: 收尾不报错; 回环连接不算违规; 正常退出之后这个用例仍在护栏里"""
    C = _conftest()
    outer = socket.socket.connect                      # 这个用例自己的 autouse 护栏装上去的那一层
    violations = []
    inside = None
    with C._network_guard(types.SimpleNamespace(fixturenames=[]), monkeypatch, violations):
        inside = socket.socket.connect
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            socket.create_connection(srv.getsockname(), timeout=5).close()
        finally:
            srv.close()
    assert violations == []
    assert inside is not None and inside is not outer, "进到 with 里时装上了自己的一层护栏"
    assert_still_guarded(inside, outer)


def test_declaring_allow_network_lifts_the_guard(allow_network):
    """声明了 allow_network 的用例不装护栏(socket 的 connect 还是原样)"""
    assert socket.socket.connect.__name__ == "connect" and socket.socket.connect_ex.__name__ == "connect_ex"


def test_guard_is_installed_by_default():
    assert socket.socket.connect.__name__ == "guard" and socket.socket.connect_ex.__name__ == "guard_ex"


def test_the_curl_subprocess_helper_is_guarded_too(_no_network, monkeypatch):
    """probe_rt._curl 起的是 curl 子进程, 不经过 socket.socket.connect — 上面那层拦不到。护栏把它换成「外部地址记一笔、
    回 (0, "")」(和断网时的返回一样, 不起 curl); 回环放行; 用例自己再替换 _curl 的照常生效(各 rt 测试文件的夹具就是这样)。
    2026-12-06: tick() 多调一路涨跌家数之后四个旧用例的替身没跟上, 每跑一次就真的连几次东财 — 当时就是从这一层漏的"""
    import subprocess
    import probe_rt
    guarded = probe_rt._curl
    assert guarded.__name__ == "curl_guard"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("护栏没拦住: 真的起了 curl"))
    assert guarded("https://push2.eastmoney.com/api/qt/ulist.np/get?fields=f104", timeout=4) == (0, "")
    assert _no_network == ["push2.eastmoney.com"]
    _no_network.clear()                                    # 这几回是故意触发的
    monkeypatch.setattr(probe_rt, "_curl", lambda url, timeout=8, referer="": (200, "罐头"))   # 用例自己的替身在后
    assert probe_rt._curl("https://x.example/") == (200, "罐头") and _no_network == []


def test_curl_guard_in_the_context_manager(monkeypatch):
    """上下文管理器那一层也验: 进去时装上(外部地址不起 curl、记一笔); 回环放行(真的起 curl, 连不上就回 (0, "")); 出来还原"""
    import subprocess
    C = _conftest()
    import probe_rt
    real = probe_rt._curl                                  # 这个用例自己的 autouse 护栏装上去的那一层
    run, calls, seen = subprocess.run, [], []
    with C._network_guard(types.SimpleNamespace(fixturenames=[]), monkeypatch, seen):
        inner = probe_rt._curl
        assert inner is not real
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(1) or pytest.fail("起了 curl"))
        assert inner("https://qt.gtimg.cn/q=sh000001") == (0, "") and calls == [] and seen == ["qt.gtimg.cn"]
        seen.clear()                                       # 这一笔是故意触发的: 出 with 之前清掉, 不然收尾判定会判失败
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(1) or run(*a, **k))
        assert inner("http://127.0.0.1:9/x", timeout=2) == (0, "") and calls == [1] and seen == []
    assert probe_rt._curl.__name__ == "curl_guard"        # 出了 with 这个用例仍在护栏里(这一层到用例收尾才卸)


def test_the_other_curl_subprocess_helper_is_guarded_too(_no_network, monkeypatch):
    """em_api._curl_get(东财行情库在 requests 被挡住时的兜底)也起 curl 子进程: 同样拦 — 外部地址记一笔、抛 RuntimeError
    (和 curl 失败时它自己抛的一样, em_api._get 照走「没取到」的那条路, 不真的出去); 回环放行; 用例自己的替身在后照常生效"""
    import subprocess
    import em_api
    guarded = em_api._curl_get
    assert guarded.__name__ == "em_curl_guard"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("护栏没拦住: 真的起了 curl"))
    with pytest.raises(RuntimeError, match=r"测试里不许联网\(push2his\.eastmoney\.com\)"):
        guarded("https://push2his.eastmoney.com/api/qt/stock/kline/get", {"secid": "1.000001"}, timeout=4)
    assert _no_network == ["push2his.eastmoney.com"]
    _no_network.clear()                                      # 这几回是故意触发的
    monkeypatch.setattr(em_api, "_curl_get", lambda url, params, timeout=12, headers=None: {"罐头": 1})   # 用例自己的替身在后
    assert em_api._curl_get("https://x.example/", {}) == {"罐头": 1} and _no_network == []


def test_an_address_without_a_host_name_counts_as_going_out(monkeypatch):
    """地址里没写协议的(「example.com/x」)、空的: curl 拿它当主机去连, 护栏从地址里取不出主机名 — 不能因为取不出就放行"""
    import subprocess
    C = _conftest()
    import em_api
    import probe_rt
    seen = []
    run = subprocess.run
    with C._network_guard(types.SimpleNamespace(fixturenames=[]), monkeypatch, seen):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("起了 curl"))
        assert probe_rt._curl("example.com/x") == (0, "") and probe_rt._curl("") == (0, "")
        with pytest.raises(RuntimeError, match="测试里不许联网"):
            em_api._curl_get("qt.gtimg.cn/q=sh000001", {})
        assert seen == ["example.com/x", "<空地址>", "qt.gtimg.cn/q=sh000001"], seen
        seen.clear()                                         # 这几笔是故意触发的: 出 with 之前清掉
        monkeypatch.setattr(subprocess, "run", run)
        assert probe_rt._curl("http://localhost:9/x", timeout=1) == (0, "") and seen == []   # 回环照旧放行(连不上就回 (0, ""))
