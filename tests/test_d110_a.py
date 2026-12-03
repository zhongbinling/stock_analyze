# -*- coding: utf-8 -*-
"""D1-10 A1/A2/A3 测试: 重试判定/计数上限/定时repair链/生成默认迁移"""
import datetime as _dtm
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "core"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(CORE))


@pytest.fixture(autouse=True)
def _own_calendar(server_app, monkeypatch):
    """这个文件里的用例都会走到重试判定: 「自动重试不排在交易时段里」要查交易日历 — 行情库换成自己的小库
    (只有一张空的日历表, 要开市日的用例自己插), 不碰生产的行情库"""
    import sqlite3
    import server.market as M
    db = server_app["tmp"] / "cal.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS calendar(cal_date TEXT PRIMARY KEY, is_open INTEGER)")
    con.commit()
    con.close()
    monkeypatch.setattr(M, "SENT_DB", db)


class _FakeSched:
    def __init__(self):
        self.jobs = []

    def add_job(self, fn, trigger, **kw):
        self.jobs.append({"fn": fn, "trigger": trigger, **kw})

    def get_job(self, jid):
        return next((j for j in self.jobs if j.get("id") == jid), None)

    def remove_job(self, jid):
        self.jobs[:] = [j for j in self.jobs if j.get("id") != jid]


def test_post_update_ok_no_retry(server_app, monkeypatch):
    """A1: 数据跟上/非交易日 → 不重试且清零计数"""
    from server import jobs
    with server_app["app"].app_context():
        jobs.set_setting("update_retry_n", "1")
        monkeypatch.setattr(jobs, "_scheduler", _FakeSched())
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: False)
        jobs._post_update_check({"kind": "update"}, 0, None)
        assert jobs.get_setting("update_retry_n") == "0"
        assert jobs._scheduler.jobs == []


def test_success_cancels_a_retry_that_is_still_pending(server_app, monkeypatch, capsys):
    """数据跟上之后, 还没到点的重试撤掉: 不撤的话它到点还会再入队一趟更新链, 白跑半个多小时
    (排着的那个可能是上一趟失败时排的、之后用户手动更新成功了; 也可能是重启 / 休眠之后补排的)"""
    from datetime import datetime
    from server import jobs
    with server_app["app"].app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 24, 17, 0))
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: True)
        monkeypatch.setattr("server.market._mood_latest", lambda: "2026-10-20")
        jobs.set_setting("update_retry_n", "0")
        jobs._post_update_check({"kind": "update"}, 1, None)          # 失败: 排 17:30 的重试
        assert [j["id"] for j in fake.jobs] == ["update_retry_1"]
        monkeypatch.setattr("server.market._mood_latest", lambda: "2026-11-24")
        jobs._post_update_check({"kind": "update"}, 0, None)          # 之后有一趟成功了
        assert fake.jobs == [] and jobs.get_setting("update_retry_n") == "0"
        assert "[retry] 数据已跟上, 撤下还没到点的更新重试(第 1 次)" in capsys.readouterr().out


def test_post_update_fail_schedules_retry(server_app, monkeypatch, capsys):
    """A1: 交易日+数据没跟上 → +30min one-shot重试, 计数+1"""
    from datetime import datetime
    from server import jobs
    with server_app["app"].app_context():
        jobs.set_setting("update_retry_n", "0")
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 24, 17, 0))   # 收盘之后: 「最新一天 < 今天」才是失败
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: True)
        monkeypatch.setattr("server.market._mood_latest", lambda: "2026-10-20")  # 落后
        jobs._post_update_check({"kind": "update"}, 0, None)
        assert jobs.get_setting("update_retry_n") == "1"
        assert len(fake.jobs) == 1 and fake.jobs[0]["id"] == "update_retry_1"
        # 再失败一次 → 计数2, 仍可重试
        jobs._post_update_check({"kind": "update"}, 0, None)
        assert jobs.get_setting("update_retry_n") == "2"
        assert [j["id"] for j in fake.jobs] == ["update_retry_1", "update_retry_2"]
        # 第三次(计数已达2) → 停止并清零; 之前排下、还没到点的重试也撤掉(不撤的话到点照样再跑一趟, 「停止」只是说说)
        jobs._post_update_check({"kind": "update"}, 0, None)
        assert jobs.get_setting("update_retry_n") == "0"
        assert fake.jobs == [] and "[retry] 停止重试, 撤下还没到点的更新重试(第 1 次)" in capsys.readouterr().out


def test_post_update_rc_fail_also_retries(server_app, monkeypatch):
    """A1: rc=1(任务本身失败)同样触发重试(定在晚上八点: 定时更新已经过了, 半小时后的重试不受「等今天的定时更新」的影响)"""
    from datetime import datetime
    from server import jobs
    with server_app["app"].app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 24, 20, 0))
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: False)
        jobs._post_update_check({"kind": "update"}, 1, None)
        assert len(fake.jobs) == 1
        jobs.set_setting("update_retry_n", "0")


def test_post_update_no_scheduler_no_count(server_app, monkeypatch):
    """D1-10r: 调度器未启用 → 不计数不重试(否则计数空涨到上限)"""
    from server import jobs
    with server_app["app"].app_context():
        monkeypatch.setattr(jobs, "_scheduler", None)
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: True)
        monkeypatch.setattr("server.market._mood_latest", lambda: "2026-01-01")
        jobs._post_update_check({"kind": "update"}, 0, None)
        assert jobs.get_setting("update_retry_n") in ("0", None)


def test_a_retry_whose_chain_has_just_finished_is_not_scheduled_again_while_its_result_is_being_judged(server_app, monkeypatch):
    """重试到点跑了、它入队的更新链刚跑完: 登记簿里那一条已经是 done, 重试判定还没做(隔几毫秒到几秒)。调度线程(每 5 分钟同步一次)
    正好这时候来 → 「计数还在、调度器里没有这个重试、也没有更新链在排队 / 在跑」看着像重试丢了, 会再排一个: 它到点再跑一趟;
    判定要是「停止重试」, 这个多排的还会把循环重新点起来。工作线程正在执行更新链的时候不补排(评审 skill 指出)"""
    from datetime import datetime
    from server import jobs
    app = server_app["app"]
    with app.app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: False)       # 非交易日: 不看数据, 返回码决定成败
        monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 24, 20, 0))
        jobs.set_setting("update_retry_n", "1")                  # 第一次重试到点跑了(调度器里已经没有它), 计数还在
        seen, real = [], jobs._post_update_check

        def judge(item, rc, job):                              # 判定这一下还没做, 调度线程先来同步了
            seen.append((jobs._rearm_update_retry(jobs._now()), [j["id"] for j in fake.jobs]))
            real(item, rc, job)
        monkeypatch.setattr(jobs, "_post_update_check", judge)
        while not jobs._q.empty():                            # 别的用例留在队列里的东西先清掉(这一趟要真的入队)
            jobs._q.get_nowait()
        jobs.enqueue("update", lambda append: 1, trigger="schedule")      # 重试入队的那一趟更新链没成
        jobs._run_item(app, jobs._q.get_nowait())                        # 工作线程执行它的那一步(同 _worker_loop)
        assert seen == [(None, [])], "链刚跑完、还没判: 不能当成重试丢了"
        assert [j["id"] for j in fake.jobs] == ["update_retry_2"]        # 判定照常: 第二次重试排在半小时后
        jobs.set_setting("update_retry_n", "0")


def test_retry_uses_repair_chain(server_app, monkeypatch):
    """D1-10r: 重试job与A2定时一致走task_repair(源码断言)"""
    from datetime import datetime
    from server import jobs
    with server_app["app"].app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 24, 17, 0))
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: True)
        monkeypatch.setattr("server.market._mood_latest", lambda: "2026-01-01")
        jobs._post_update_check({"kind": "update"}, 0, None)
        import inspect
        assert "task_repair(7" in inspect.getsource(jobs._post_update_check)
        jobs.set_setting("update_retry_n", "0")


@pytest.mark.parametrize("clock, latest, prev, retries", [
    ("02:30", "2026-11-23", "2026-11-23", 0),       # 过了午夜才补跑上一天的更新链: 上一个交易日(周一 11-23)的数据跟上了
    ("09:00", "2026-11-23", "2026-11-23", 0), ("14:59", "2026-11-23", "2026-11-23", 0),
    ("02:30", "2026-10-20", "2026-11-23", 1),       # 补跑了一趟, 连上一个交易日的数据都还缺着: 这一趟等于白跑, 要排重试(评审提出)
    ("02:30", "2026-10-20", None, 0),               # 没有交易日历、说不出上一个是哪天: 不判失败(同「最新一天 < 今天」不算失败)
    ("20:00", "2026-10-20", "2026-11-23", 1),       # 收盘之后: 得跟上今天(15:05 ~ 定时更新之间判了失败也不另排, 见下一个用例)
])
def test_post_update_before_the_close_only_needs_the_previous_trading_day(server_app, monkeypatch, clock, latest, prev, retries):
    """过了午夜才补跑上一天的更新链(2026-12-02 起): 跑的时候「今天」还没收盘, 「最新一天 < 今天」是正常的 —
    不能据此判更新失败去排 30 分钟后的重试(排了也是白跑三趟: 今天的行情数据要等收盘之后才有)。
    但上一个交易日的得跟上(评审提出): 补跑一趟下来它还缺着, 没人重试的话要等到今天 16:35"""
    from datetime import datetime
    from server import jobs
    with server_app["app"].app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: True)       # 2026-11-24 周二
        monkeypatch.setattr("server.market._mood_latest", lambda: latest)
        monkeypatch.setattr("server.market.prev_trading_day", lambda day: prev)
        monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 24, int(clock[:2]), int(clock[3:])))
        # 收盘前数据跟上 / 非交易日: 上一轮用掉的重试次数不该带到今天(清零); 判失败: 照常累加
        jobs.set_setting("update_retry_n", "1")
        jobs._post_update_check({"kind": "update"}, 0, None)
        assert [j["id"] for j in fake.jobs] == (["update_retry_2"] if retries else []), (clock, latest, prev)
        assert jobs.get_setting("update_retry_n") == ("2" if retries else "0")


def test_previous_trading_day_comes_from_the_calendar(tmp_path, monkeypatch):
    """上一个交易日: 日历里这一天之前最近的一个开市日('YYYY-MM-DD'); 没有日历库 / 之前没有记录到的开市日 → None"""
    import sqlite3
    import server.market as M
    p = tmp_path / "s.db"
    con = sqlite3.connect(str(p))
    con.execute("CREATE TABLE calendar(cal_date TEXT PRIMARY KEY, is_open INTEGER, pretrade_date TEXT)")
    con.executemany("INSERT INTO calendar VALUES(?, ?, NULL)", [
        ("20261120", 1), ("20261121", 0), ("20261122", 0), ("20261123", 1), ("20261124", 1), ("20261126", 1)])
    con.commit()
    con.close()
    monkeypatch.setattr(M, "SENT_DB", p)
    assert M.prev_trading_day("2026-11-24") == "2026-11-23"        # 周一(跳过周末)
    assert M.prev_trading_day("2026-11-23") == "2026-11-20"        # 这一天本身开不开市都一样: 只看它之前的
    assert M.prev_trading_day("2026-11-26") == "2026-11-24"        # 中间缺了记录的 11-25 不算
    assert M.prev_trading_day("2026-11-20") is None                # 之前没有记录到的开市日
    monkeypatch.setattr(M, "SENT_DB", tmp_path / "none.db")
    assert M.prev_trading_day("2026-11-24") is None                # 没有日历库


@pytest.mark.parametrize("at, armed", [
    (_dtm.datetime(2026, 11, 24, 2, 30), _dtm.datetime(2026, 11, 24, 3, 0)),      # 凌晨补跑的那一趟失败了: 半小时后重试(离开盘还早)
    (_dtm.datetime(2026, 11, 24, 8, 25), _dtm.datetime(2026, 11, 24, 15, 6)),     # 开盘前起跑的(08:30 之前允许补跑)那一趟失败了:
                                                                                # 半小时后是 08:55, 已经进盘中 → 排到收盘后
    (_dtm.datetime(2026, 11, 24, 10, 0), _dtm.datetime(2026, 11, 24, 15, 6)),     # 盘中(比如手动点了更新)失败: 不排在盘中
    (_dtm.datetime(2026, 11, 24, 14, 40), _dtm.datetime(2026, 11, 24, 15, 10)),   # 半小时后已经收盘: 就排在那儿
    (_dtm.datetime(2026, 11, 24, 20, 0), _dtm.datetime(2026, 11, 24, 20, 30)),
    (_dtm.datetime(2026, 11, 28, 10, 0), _dtm.datetime(2026, 11, 28, 10, 30)),    # 周六: 不受限制
])
def test_an_automatic_retry_is_never_placed_in_the_session(server_app, monkeypatch, at, armed):
    """自动排的更新重试不排在交易时段里(含开盘前 45 分钟): 和自动补跑同一个规矩。
    这里是「今天没有定时更新可等」的情形(定时更新关着): 排到当天 15:06。原先 _post_update_check 排的重试就是「半小时后」,
    不看时段 — 开盘前补跑的那一趟 08:55 失败, 重试就排在 09:25 的盘里了(评审发现)"""
    import sqlite3
    from server import jobs
    with server_app["app"].app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr(jobs, "_now", lambda: at)
        con = sqlite3.connect(str(server_app["tmp"] / "cal.db"))
        con.executemany("INSERT OR REPLACE INTO calendar VALUES(?, ?)", [("20261124", 1), ("20261128", 0)])
        con.commit()
        con.close()
        jobs.set_setting("auto_update", "0")
        jobs.set_setting("update_retry_n", "0")
        jobs._post_update_check({"kind": "update"}, 1, None)          # 这一趟更新失败了
        assert [j["id"] for j in fake.jobs] == ["update_retry_1"]
        assert fake.jobs[0]["trigger"].run_date.replace(tzinfo=None) == armed


@pytest.mark.parametrize("at, cron, auto, armed", [
    (_dtm.datetime(2026, 11, 24, 8, 25), "16:35", "1", None),                       # 开盘前补跑的那一趟失败了: 今天 16:35 还有定时更新
    (_dtm.datetime(2026, 11, 24, 10, 0), "16:35", "1", None),                        # 盘中失败: 同上
    (_dtm.datetime(2026, 11, 24, 15, 10), "16:35", "1", None),                       # 收盘之后、定时更新之前: 也等它(最多一个多小时, 不另跑一趟)
    (_dtm.datetime(2026, 11, 24, 15, 40), "16:35", "1", None),
    (_dtm.datetime(2026, 11, 24, 16, 40), "16:35", "1", _dtm.datetime(2026, 11, 24, 17, 10)),   # 定时更新过了: 照旧半小时后
    (_dtm.datetime(2026, 11, 24, 16, 20), "16:35", "1", None),                       # 定时更新还有一刻钟: 半小时后的重试会撞上它(它正在跑, 入不了队) — 也等它
    (_dtm.datetime(2026, 11, 24, 10, 0), "09:00", "1", _dtm.datetime(2026, 11, 24, 15, 6)),    # 今天的定时时刻(09:00)已经过了: 排到收盘后
    (_dtm.datetime(2026, 11, 24, 15, 10), "16:35", "0", _dtm.datetime(2026, 11, 24, 15, 40)),  # 定时更新关着: 半小时后
])
def test_no_separate_retry_while_the_regular_update_is_still_coming_today(server_app, monkeypatch, capsys, at, cron, auto, armed):
    """今天的定时更新还没跑: 它之前的失败(盘中, 或收盘之后到它之间 — 哪怕半小时后的重试会落在它之后)不另排重试 — 那一趟本来就是
    一整条链, 跑完照样判。
    盘中的失败排到 15:06 另跑一趟的话, 收盘刚一分钟、盘后晚间才发布的数据还没出来, 白跑一趟还占掉一次重试机会;
    收盘之后的失败(14:36 ~ 16:35)半小时后另跑一趟, 和一个多小时后的定时更新是重复的(两道评审都指出)。
    计数不动: 之前排过又丢了的那一次重试也跟着一起等定时更新"""
    import sqlite3
    from server import jobs
    with server_app["app"].app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr(jobs, "_now", lambda: at)
        con = sqlite3.connect(str(server_app["tmp"] / "cal.db"))
        con.execute("INSERT OR REPLACE INTO calendar VALUES('20261124', 1)")
        con.commit()
        con.close()
        jobs.set_setting("auto_update", auto)
        jobs.set_setting("update_cron", cron)
        jobs.set_setting("update_retry_n", "1")                  # 之前排过一次重试(丢了, 还没跑)
        jobs._post_update_check({"kind": "update"}, 1, None)      # 这一趟更新失败了
        assert jobs.get_setting("update_retry_n") == ("1" if armed is None else "2")
        if armed is None:
            assert fake.jobs == [] and f"等今天 {cron} 的定时更新" in capsys.readouterr().out
        else:
            assert [j["id"] for j in fake.jobs] == ["update_retry_2"]
            assert fake.jobs[0]["trigger"].run_date.replace(tzinfo=None) == armed


def test_post_update_on_a_non_trading_day_does_not_look_at_the_data(server_app, monkeypatch):
    """非交易日(周末 / 节假日)跑更新: 和以前一样不看数据跟没跟上 — 这时候「上一个交易日」的数据本来就可能还没到齐"""
    from datetime import datetime
    from server import jobs
    with server_app["app"].app_context():
        fake = _FakeSched()
        monkeypatch.setattr(jobs, "_scheduler", fake)
        monkeypatch.setattr("server.market.is_trading_day_today", lambda: False)
        monkeypatch.setattr("server.market._mood_latest", lambda: "2026-01-01")          # 很旧
        monkeypatch.setattr("server.market.prev_trading_day", lambda day: "2026-11-23")
        monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 28, 17, 0))         # 周六
        jobs.set_setting("update_retry_n", "0")
        jobs._post_update_check({"kind": "update"}, 0, None)
        assert fake.jobs == [] and jobs.get_setting("update_retry_n") == "0", "非交易日不看数据跟没跟上: 不排重试"


def test_a_row_that_could_not_be_created_still_gets_its_retry_decision(server_app, monkeypatch, capsys):
    """更新任务建任务行的那次提交就失败(库被占着): 任务体没跑成, 该排 30 分钟后的重试。原先会话停在「要回滚」的状态,
    后面的重试判定一碰库就被自己的兜底吞掉(服务日志里一句「重试判定异常」), 这次没跑成的更新就没人补(既有行为,
    用户 12-02 决定优化)。用真的写锁: 第二个连接占着 app.db"""
    import sqlite3 as sq
    from datetime import datetime
    from sqlalchemy import text
    from server import db, jobs
    from server.models import Job
    app_db = str(server_app["tmp"] / "data" / "app.db")
    ran = []
    fake = _FakeSched()
    monkeypatch.setattr(jobs, "_scheduler", fake)
    monkeypatch.setattr("server.market.is_trading_day_today", lambda: False)
    monkeypatch.setattr(jobs, "_now", lambda: datetime(2026, 11, 24, 2, 30))
    with server_app["app"].app_context():
        jobs.set_setting("update_retry_n", "0")
        db.session.execute(text("PRAGMA busy_timeout=200"))            # 建行的提交等 0.2 秒就放弃
        jobs.enqueue("update", lambda append: ran.append(1) or 0, trigger="schedule")
    holder = sq.connect(app_db, isolation_level=None)                  # 另一个写入方: 从这会儿起占着写锁
    holder.execute("BEGIN IMMEDIATE")
    real, noted = jobs._set_log_state, []

    def release_then_note(*a):                      # 第二次是任务体那一段结束时(finally): 没跑成也走到这儿了, 判定之前把库放开
        noted.append(a)
        if len(noted) == 2:
            holder.close()
        return real(*a)
    monkeypatch.setattr(jobs, "_set_log_state", release_then_note)
    try:
        with server_app["app"].app_context():
            db.session.execute(text("PRAGMA busy_timeout=200"))
            jobs._execute(jobs._q.get_nowait())                        # 不抛
            out = capsys.readouterr().out
            assert ran == [] and "重试判定异常" not in out, out         # 判定走通了
            assert [j["id"] for j in fake.jobs] == ["update_retry_1"], out
            assert jobs.get_setting("update_retry_n") == "1" and Job.query.count() == 0   # 库能用了; 没有留下半截的任务行
    finally:
        holder.close()


def test_scheduled_update_uses_repair(monkeypatch):
    """A2: 定时更新任务为task_repair(近1周)而非task_update"""
    import inspect
    from server import jobs
    src = inspect.getsource(jobs._sync_cron_jobs)
    assert "task_repair(7" in src and "task_update, trigger" not in src


def test_generate_cron_default_1800_and_migrate(server_app):
    """A3: 默认18:00; 旧默认17:00一次性迁移; 之后用户改回17:00不再被重置"""
    from server import jobs
    assert jobs.DEFAULT_SETTINGS["generate_cron"] == "18:00"
    with server_app["app"].app_context():
        jobs.set_setting("generate_cron", "17:00")
        jobs.set_setting("generate_cron_migrated", "0")
        jobs.migrate_old_defaults()
        assert jobs.get_setting("generate_cron") == "18:00"
        # 迁移后用户改回17:00 → 标志已立, 不再重置(D1-10r)
        jobs.set_setting("generate_cron", "17:00")
        jobs.migrate_old_defaults()
        assert jobs.get_setting("generate_cron") == "17:00"
