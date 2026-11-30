# -*- coding: utf-8 -*-
"""tests/conftest.py 里「测试不许联网」护栏的自检。
起因(2026-12-01): core/fetch_news.py 的接口替身换了个位置, 三个旧用例没人拦, 真的连到了东财快讯的接口。
护栏在 socket 建连接这一层拦: 连外部地址立刻报错; 本机回环放行; allow_network 夹具可以声明例外;
被测代码把这个错误吞了的时候, 用例收尾时照样判失败。
这里只用不可路由的文档保留地址(TEST-NET-3), 不做域名解析, 不真的往外连。"""
import socket
import urllib.request

import pytest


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


def test_a_swallowed_violation_fails_the_case_anyway():
    """被测代码把错误吞了(取数函数常写成「失败只记一笔」): 用例收尾时照样判失败。
    这里在一个子进程里跑一个会吞错误的用例, 看它的结果"""
    import subprocess
    import sys
    import textwrap
    from pathlib import Path
    probe = Path(__file__).parent / "_guard_probe_test.py"
    body = textwrap.dedent('''
        import socket

        def test_swallows():
            try:
                socket.create_connection(("203.0.113.1", 80), timeout=5)
            except RuntimeError:
                pass                    # 吞掉: 用例自己不报错
        ''').lstrip()
    try:
        probe.write_text(body, encoding="utf-8")
        r = subprocess.run([sys.executable, "-m", "pytest", str(probe), "-q", "-p", "no:cacheprovider", "-x"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    finally:
        probe.unlink(missing_ok=True)
    out = (r.stdout or "") + (r.stderr or "")
    assert r.returncode == 1, "吞掉错误的用例应当被判失败, 实际通过了:\n" + out[-800:]
    assert "这个用例连了外部接口(203.0.113.1)" in out, out[-1200:]


def test_loopback_is_still_allowed():
    """本机回环放行: 起本地服务当替身的用例要连 127.0.0.1"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        c = socket.create_connection(srv.getsockname(), timeout=5)
        c.close()
    finally:
        srv.close()


def test_allow_network_fixture_lifts_the_guard(allow_network):
    """声明了 allow_network 的用例不装护栏(socket 的 connect 还是原样)"""
    assert socket.socket.connect.__name__ == "connect" and socket.socket.connect_ex.__name__ == "connect_ex"


def test_guard_is_installed_by_default():
    assert socket.socket.connect.__name__ == "guard" and socket.socket.connect_ex.__name__ == "guard_ex"
