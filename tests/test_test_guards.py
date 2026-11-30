# -*- coding: utf-8 -*-
"""tests/conftest.py 里「测试不许联网」护栏的自检。
起因(2026-12-01): core/fetch_news.py 的接口替身换了个位置, 三个旧用例没人拦, 真的连到了东财快讯的接口。
护栏在 socket 建连接这一层拦: 连外部地址立刻报错; 本机回环放行; allow_network 夹具可以声明例外;
被测代码把这个错误吞了的时候, 用例收尾时照样判失败。
这里只用不可路由的文档保留地址(TEST-NET-3), 不做域名解析, 不真的往外连。
不另起 pytest、不往 tests/ 里写临时文件: 收尾判定直接拿护栏的上下文管理器在进程内验(嵌套 pytest 会继承调用方的
插件和参数, 固定文件名的探针在并行 / 同时跑两份时会互相踩 — 评审意见)。"""
import socket
import sys
import types
import urllib.request

import pytest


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
    violations = []
    guard = C._network_guard(types.SimpleNamespace(fixturenames=[]), monkeypatch, violations)
    with pytest.raises(AssertionError, match=r"这个用例连了外部接口\(203\.0\.113\.1\)"):
        with guard:
            try:
                socket.create_connection(("203.0.113.1", 80), timeout=5)
            except RuntimeError:
                pass                                    # 吞掉: 用例自己不报错
            assert violations == ["203.0.113.1"]
    assert socket.socket.connect.__name__ == "guard"     # 收尾之后护栏还在(到用例自己的 monkeypatch 收尾才卸)


def test_guard_without_violations_closes_quietly(monkeypatch):
    """没有违规: 收尾不报错; 回环连接不算违规"""
    C = _conftest()
    violations = []
    with C._network_guard(types.SimpleNamespace(fixturenames=[]), monkeypatch, violations):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            socket.create_connection(srv.getsockname(), timeout=5).close()
        finally:
            srv.close()
    assert violations == []


def test_declaring_allow_network_lifts_the_guard(allow_network):
    """声明了 allow_network 的用例不装护栏(socket 的 connect 还是原样)"""
    assert socket.socket.connect.__name__ == "connect" and socket.socket.connect_ex.__name__ == "connect_ex"


def test_guard_is_installed_by_default():
    assert socket.socket.connect.__name__ == "guard" and socket.socket.connect_ex.__name__ == "guard_ex"
