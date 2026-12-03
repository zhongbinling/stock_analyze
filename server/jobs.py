# -*- coding: utf-8 -*-
"""任务系统: 单工作线程队列 + 子进程执行(core CLI) + APScheduler 定时 + 种子数据

任务类型:
  update    增量更新行情数据(core/fetch_daily.py + core/score.py + core/score_index.py)
  generate  按生成规则产出视图(core/viewer.py → views_store/)

设计要点:
  - 全局单工作线程串行执行, 内存队列上限20; 手动/定时统一入队
  - Job 行在开始执行时创建, 日志逐行落库(截断最近400行)供页面轮询
  - 调度与数据解耦: 更新(默认16:35)与生成(默认17:00)独立触发;
    定时生成前用"行情最新日期==今天"做守卫, 节假日/更新失败自动跳过;
    手动生成不受守卫限制(便于周末调参)
"""
import collections
import itertools
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

import yaml

from server import db

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
VIEWS_STORE = ROOT / "views_store"
QUEUE_CAP = 20

_q = queue.Queue()
_state_lock = threading.Lock()
_sched_lock = threading.Lock()
_worker_started = False
_scheduler = None
_comp_cache = None

DEFAULT_SETTINGS = {
    "auto_update": "1",
    "update_cron": "16:35",
    "auto_generate": "1",
    "generate_cron": "18:00",   # D1-10 A3: 3次更新重试后生成
    # B1 备份服务化: 类型滚动保留 + 调度策略(数据管理页可改, 热生效)
    "backup_enabled": "1",
    "backup_daily_cron": "18:35",       # 每日备份时刻(收盘任务链后)
    "backup_weekly_cron": "fri 18:45",  # 周备份: 周几 HH:MM
    "backup_daily_n": "14",
    "backup_weekly_n": "8",
    "backup_manual_n": "5",
    # D2-3: 补全后自动重算评分
    "backfill_recalc": "1",
}

SOURCES_SEED = [
    ("ths", "同花顺涨停复盘", "pool", "涨停/跌停/炸板/连板/接力率主源(约一年滚动史)"),
    ("eastmoney", "东方财富", "kline", "指数K线主源(push2his)"),
    ("tencent", "腾讯行情", "kline", "指数K线回退源(ifzq)"),
    ("legu", "乐咕乐股", "breadth", "当日涨跌家数(可选, 需akshare)"),
    ("tushare", "Tushare", "reserve", "预留: 更早涨停史/两融等, 需token"),
]


def _now():
    return datetime.now()          # 本地时间, 任务/生成记录便于直读


def utcnow_str():
    return _now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 设置读写

def get_setting(key, default=None):
    from server.models import AppSetting
    row = db.session.get(AppSetting, key)
    if row:
        return row.value
    return DEFAULT_SETTINGS.get(key, default)


def set_setting(key, value):
    from server.models import AppSetting
    row = db.session.get(AppSetting, key)
    if row:
        row.value = str(value)
    else:
        db.session.add(AppSetting(skey=key, value=str(value)))
    db.session.commit()


def all_settings():
    return {k: get_setting(k) for k in DEFAULT_SETTINGS}


# ---------------------------------------------------------------- 种子数据

def _default_params() -> dict:
    with open(CORE / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return {"weights": cfg["weights"], "window": cfg.get("window", 250),
            "pool_min_periods": cfg.get("pool_min_periods", 60), "years": None}


def migrate_old_defaults():
    """D1-10 A3: generate_cron 旧默认 17:00 → 18:00(一次性迁移; 用户之后改回17:00不再动)"""
    if get_setting("generate_cron_migrated", "0") == "1":
        return
    if get_setting("generate_cron") == "17:00":
        set_setting("generate_cron", "18:00")
        print("[jobs] generate_cron 旧默认 17:00 已迁移为 18:00")
    set_setting("generate_cron_migrated", "1")


def seed_defaults():
    from server.models import DataSource, ViewDef
    from sqlalchemy import inspect
    insp = inspect(db.engine)
    if not (insp.has_table("data_sources") and insp.has_table("view_defs")):
        return                      # 迁移未执行(如 flask db migrate 阶段), 跳过
    if DataSource.query.count() == 0:
        for code, name, kind, note in SOURCES_SEED:
            db.session.add(DataSource(code=code, name=name, kind=kind, note=note))
        db.session.commit()
    if ViewDef.query.count() == 0:
        db.session.add(ViewDef(name="情绪视图·产线", env="prod",
                               params_json=json.dumps(_default_params(), ensure_ascii=False),
                               auto_publish=1))
        db.session.commit()


def component_meta():
    """[(key, 中文名, 默认权重)] 供生成页权重编辑器; 标签读 core/metrics(带缓存)"""
    global _comp_cache
    if _comp_cache:
        return _comp_cache
    labels = {}
    try:
        if str(CORE) not in sys.path:
            sys.path.insert(0, str(CORE))
        from metrics import LABELS as _L   # noqa: 首次会拉起pandas, 稍慢
        labels = dict(_L)
    except Exception:  # noqa: BLE001
        pass
    with open(CORE / "config.yaml", encoding="utf-8") as f:
        w = (yaml.safe_load(f) or {}).get("weights", {})
    _comp_cache = [(k, labels.get(k, k), float(v)) for k, v in w.items()]
    return _comp_cache


# ---------------------------------------------------------------- 工作线程与队列

def ensure_worker(app):
    global _worker_started
    with _state_lock:
        if _worker_started:
            return
        _worker_started = True
    threading.Thread(target=_worker_loop, args=(app,), daemon=True, name="sa-jobs").start()


_executing = {"kind": None}         # 工作线程正在执行的是哪一种任务(补排重试的时候要看, 见 _rearm_update_retry)


def _run_item(app, item):
    """工作线程执行一个任务: 记下正在执行的是哪一种 — 更新链跑完了、登记簿里那一条已经是 done, 到重试判定做完之间有个空档,
    那时候调度线程来补排重试会把它当成「重试丢了」"""
    _executing["kind"] = item["kind"]
    try:
        with app.app_context():
            _execute(item)
    finally:
        _executing["kind"] = None


def _worker_loop(app):
    while True:
        item = _q.get()
        while _paused["on"]:                   # 暂停: 挂起取件(已出队的这条照跑)
            time.sleep(2)
        try:
            _run_item(app, item)
        except Exception as e:                 # noqa: BLE001
            # D1-30r: worker线程不可死 — _execute抛错(DB提交失败等)曾直接
            # 杀线程且无日志, 整个任务队列从此停摆(后续任务永queued)
            print(f"[jobs] ✗ 任务执行异常(worker继续): "
                  f"{item['kind']}/{item['target']}: {type(e).__name__}: {e}")


def queue_size() -> int:
    return _q.qsize()


# 任务运行中心: 排队登记簿(镜像内存队列, deque快照) + 暂停开关 + 心跳
_queue_log = collections.deque(maxlen=40)      # 入队序号→条目
_q_seq = itertools.count(1)
_BOOT = format(int(time.time()), "x") + format(os.getpid() & 0xFFFF, "04x")   # 本进程的标识(启动时刻 + 进程号): 入队序号每个进程都从头数, 交给页面的凭据要拼上它, 上一个进程发的才不会被认成新任务
_MISSING = object()
_seq_jobs = collections.OrderedDict()          # 入队序号 → 任务表里的编号(起跑时登记; 行还没建成的那一下是 None, 没跑成是 -1)
_unrecorded = collections.OrderedDict()        # 入队序号 → 任务表里的编号: 任务体跑完了, 但收尾没能记进任务表(那一行停在「运行中」)
_UNRECORDED_KEEP = 100                         # 这张表最多记这么多笔(每次收尾失败多一笔)
_pending_close = collections.OrderedDict()     # 任务表编号 → (状态, 返回码, (用时, 结束时刻), 日志): 跑完了(或者没跑成)但结果两次都
_PENDING_KEEP = 100                            # 没能记进任务表的那几行, 等着库能写了补记(见 _close_pending); 最多记这么多笔
_TAIL_RETRY_WAIT = 1.0                         # 任务收尾落库失败后, 隔多少秒再记一次(库被占着多半是转瞬的事)
_SEQ_KEEP = 400                                # 最多记这么多近期序号(页面一次最多查 15 分钟, 远用不完)
_paused = {"on": False}                        # 暂停: worker挂起取件(排队可见不丢)
HEARTBEAT_FILE = ROOT / "data" / "task_heartbeat.json"
_HEARTBEAT_TTL = 900                           # 心跳有效期(秒): 超时视为进程已死


def _log_entries():
    """登记簿的一份拷贝 — 读登记簿只走这里(tests 里有按语法树的静态检查守着)。
    登记簿会被请求线程、工作线程、调度线程同时读写: 一边逐个取一边被追加会抛「deque mutated during iteration」
    (在工作线程里抛的话这个任务会被丢掉); list() 是一步到位的拷贝, 不会。写入(append)照常直接写"""
    return list(_queue_log)


def enqueue(kind, fn, target="", trigger="manual", _force=False, seq_out=None):
    """入队; 返回 (ok, msg) — 登记簿同步记录(kind/target/序号/时间)
    D1-30: 同(kind,target)去重 — queued/running态的重复入队直接拒。
    曾致冲突: 手动补全与定时链叠加时同任务连跑两遍(全史回补类白烧
    一轮限频调用); 完成态(done)不拦 — 失败重跑/定时重入不受影响。
    _force: 跳过去重 — 仅供任务自身的"让道续排"(运行中给自己排后续片,
    此时自己的登记簿条目必为running, 见 /api/ai/analyze-all)。
    seq_out: 给了一个列表的话, 入队成功后把这一次的凭据放进去 — 调用方(页面)凭它认「哪一个任务才是我这次入队的」(见 ticket)。
    因为同一个任务已经在排队 / 在跑而被拒时, 放进去的是拒我的那一个任务的凭据: 调用方可以接着等它的结果
    (是同一个任务, 等它和等自己入的那个一样), 走的是查状态的同一条路。别的拒绝(队列满了)不放"""
    if not _force:
        for e in _log_entries():                 # 读登记簿只走 _log_entries(): 两个请求同时入队时, 一个在读、一个在写
            if (e.get("kind") == kind and e.get("target") == target
                    and e.get("state") in ("queued", "running")):
                st = "运行" if e.get("state") == "running" else "排队"
                if seq_out is not None:                  # 把拒我的那一个任务的凭据交给调用方(见函数说明)
                    seq_out.append(f"{_BOOT}-{e['seq']}")
                return False, f"同任务正在{st}中, 已忽略重复入队"
    if _q.qsize() >= QUEUE_CAP:
        return False, "任务队列已满(20), 请稍后再试"
    seq = next(_q_seq)
    item = {"kind": kind, "fn": fn, "target": target, "trigger": trigger, "seq": seq}
    # 先登记、再放进队列: 工作线程守在队列上, 放进去的那一下它就可能醒了 — 登记在后的话, 任务都起跑了登记簿里还没有那一条,
    # 「排队 → 在跑」「在跑 → 完成」两条流转都找不到它, 这一笔永远停在「排队」: 同一种任务从此入不了队, 页面查状态也一直说在排队
    _queue_log.append({"seq": seq, "kind": kind, "target": target,
                       "trigger": trigger,
                       "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "state": "queued"})
    _q.put(item)
    if seq_out is not None:                      # 把这一次的凭据交给调用方: 页面凭它认「哪一个任务才是我这次入队的」(见 ticket)
        seq_out.append(f"{_BOOT}-{seq}")
    return True, "已加入队列"


def _seq_of(t):
    """入队凭据 → 入队序号; 不像一个凭据, 或者不是本进程发的: None。
    isdecimal 而不是 isdigit(上标数字 isdigit 也为真, int 不了); 位数也要卡住(int() 对超过 4300 位的串会抛异常)"""
    boot, _, num = str(t).partition("-")
    if not (num.isdecimal() and len(num) <= 9) or boot != _BOOT:
        return None
    return int(num)


def ticket(t):
    """入队凭据(本进程的标识-入队序号, enqueue 交给调用方的那个)→ 它那个任务现在的状态:
    "queued" 还在排队 / "running" 在跑 / "done" | "fail" 跑完了 / "unrecorded" 跑完了但收尾没能记进任务表 /
    None = 这个任务在本进程里没跑成、任务表里也没有它的记录(多半是服务重启过: 排队的任务是内存里的, 重启就丢了;
    起跑了但任务表里的行没建成, 也是 None; 不是本进程发的凭据同样不认)。
    任务表里有它的记录、只是任务体还没轮到执行库就出错了的: 收尾记进去了 → 那一行照常记成「失败」(日志里有经过), 回 "fail";
    收尾也没能记进去的 → None(等于没跑成。那一行等库能写了会补记成「失败」, 这里的答复不变: 页面早就按「没有跑」收尾了,
    叫用户再点一次是对的)。
    给页面认「哪一个任务才是我这次入队的」用 — 入队接口把凭据回给页面, 页面查状态时带上它。
    靠它而不是靠时间或页面记的编号: 凭据是这一个进程发给这一次入队的, 不会认错。
    先看登记簿里是不是还排着队, 再看登记: 工作线程是先登记「起跑了」、再去改登记簿的 —
    顺序反过来的话, 请求正好夹在这两步之间会把一个刚起跑的任务说成「没跑」"""
    seq = _seq_of(t)
    if seq is None:
        return None
    if any(e.get("seq") == seq for e in queue_snapshot()):
        return "queued"
    if seq in _unrecorded:
        return "unrecorded"
    jid = _seq_jobs.get(seq, _MISSING)           # 一步取: 分成「在不在」和「取值」两步的话, 中间被工作线程挤出会抛异常
    if jid is _MISSING:
        return None
    if jid is None:
        return "running"
    if jid < 0:
        return None
    from server.models import Job
    row = db.session.get(Job, jid)
    return row.status if row is not None else None


def _note_unrecorded(seq, job_id):
    """记一笔「任务体跑完了, 但收尾没能记进任务表」。
    先记这一笔、再把登记表里的序号标成没跑成(_execute 里就是这个顺序): 查状态是先看这张表、再看登记表 —
    反过来的话, 两笔之间被请求线程查到, 会把一个跑完了的任务说成「没跑」"""
    _unrecorded[seq] = job_id
    while len(_unrecorded) > _UNRECORDED_KEEP:
        _unrecorded.popitem(last=False)


def unrecorded_ids():
    """任务其实已经结束了、任务表里却还停在「运行中」的那几个任务在任务表里的编号 — 页面接口拿它把卡片上那一行
    如实地标成「已结束」。两种都在内: 任务体跑完了只是没收尾的, 和任务体没跑成、连「失败」都没记进去的"""
    return set(_unrecorded.values()) | set(_pending_close)


def queue_snapshot() -> list:
    """排队簿快照: 仅queued态(登记簿生命周期 queue→running→done 由
    _execute驱动; 旧版running_kinds过滤会误吞同kind+target的后续排队条)"""
    return [e for e in _log_entries() if e.get("state") == "queued"]


def heartbeat(name: str):
    """跨进程心跳: 写入{name: 时间戳}; 外部进程(新闻驱动等)启动/周期调用"""
    try:
        beats = _read_heartbeats()
        beats[name] = time.time()
        HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        HEARTBEAT_FILE.write_text(json.dumps(beats, ensure_ascii=False),
                                  encoding="utf-8")
    except OSError:
        pass


def _read_heartbeats() -> dict:
    try:
        beats = json.loads(HEARTBEAT_FILE.read_text(encoding="utf-8"))
        return {k: v for k, v in beats.items()
                if time.time() - v < _HEARTBEAT_TTL}
    except (OSError, ValueError):
        return {}


def heartbeat_alive(name: str) -> bool:
    """指定进程心跳是否存活(TTL内)"""
    beats = _read_heartbeats()
    return name in beats


def scheduled_jobs_view() -> list:
    """计划任务视图: APScheduler jobstore → cron表达式+下次触发时间"""
    out = []
    if _scheduler is None:
        return out
    try:
        import datetime as _dt
        for job in _scheduler.get_jobs():
            trig = job.trigger
            fields = getattr(trig, "fields", [])
            cron_str = str(trig)
            nxt = job.next_run_time
            if nxt is not None and nxt.tzinfo is not None:
                nxt = nxt.astimezone().replace(tzinfo=None)   # aware→naive本地
            out.append({"id": job.id, "cron": cron_str[:60],
                        "next": nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else None,
                        "next_rel": _fmt_rel(nxt) if nxt else None})
    except Exception as e:                                  # noqa: BLE001
        out.append({"id": "error", "cron": str(e)[:60], "next": None})
    out.sort(key=lambda x: x["next"] or "9999")
    return out


def _fmt_rel(nxt) -> str:
    if nxt.tzinfo is not None:              # APScheduler aware → 转naive本地
        nxt = nxt.astimezone().replace(tzinfo=None)
    delta = nxt - datetime.now()
    sec = int(delta.total_seconds())
    if sec < 0:
        return "已过"
    if sec < 3600:
        return f"{sec // 60}分钟后"
    if sec < 86400:
        return f"{sec // 3600}小时后"
    return f"{sec // 86400}天后"


def set_paused(paused: bool):
    """暂停/恢复队列(worker挂起取件; 排队可见不丢)"""
    _paused["on"] = paused
    return _paused["on"]


def is_paused() -> bool:
    return _paused["on"]


def _set_log_state(kind, target, state, new):
    """登记簿里这个任务的那一条: 把状态从 state 改成 new(只动内存)。
    这是在工作线程里跑的, 请求线程这会儿可能正往登记簿里追加 — 所以读登记簿只走 _log_entries()"""
    for e in _log_entries():
        if e.get("state") == state and e["kind"] == kind and e["target"] == target:
            e["state"] = new
            return


def _execute(item):
    """执行单个任务。D1-30r结构约束:
    - 登记簿条目(queued→running→done)必须无条件终结 — 去重依赖状态机,
      残留running条目会把同键入队死锁到重启;
    - 任何DB层异常不外泄杀worker(循环另有兜底), 任务行收尾失败只打日志"""
    from server.models import Job
    try:
        if _pending_close:                           # 前面有任务跑完了、结果却没能记进任务表: 库多半已经能写了, 先补记上
            _close_pending()
    except Exception as e:                           # noqa: BLE001   它里面碰库的都兜着, 本不该走到这儿; 真走到了也不能搭上这一个任务:
        print(f"[jobs] ⚠ 起跑前补记前面任务的结果时出错: {e}")  # 下面登记簿的那一条还没从「排队」改成「在跑」, 冲出去就永远留在「排队」里
    seq = item.get("seq")
    if seq is not None:                        # 页面凭序号查这个任务(见 ticket): 先记下「起跑了」, 任务表里的行建成后再记编号
        _seq_jobs[seq] = None
        while len(_seq_jobs) > _SEQ_KEEP:
            _seq_jobs.popitem(last=False)
    _set_log_state(item["kind"], item["target"], "queued", "running")     # 任务运行中心: 消费登记簿条目
    t0 = time.time()
    lines = []
    _prog = re.compile(r"\[(\d+)/(\d+)\]")           # D1-10 U2: 从日志 [n/N] 解析进度
    job = None

    def append(line):
        lines.append(str(line)[:2000])
        del lines[:-400]
        if job is not None:
            job.log = "\n".join(lines)
            m = _prog.search(str(line))              # 逐日/分步标记 → progress
            if m and int(m.group(2)) > 0:
                job.progress = round(int(m.group(1)) / int(m.group(2)) * 100, 1)
        db.session.commit()

    rc = 1
    ran = False                                    # 任务体执行过没有(见下面收尾落库失败那一处)
    jid = None                                     # 任务表里那一行的编号: 建行之后马上记下来 — 收尾的提交真的失败时,
    try:                                           # 会话停在「要回滚」的状态, 这时候去读任务对象的属性会抛异常
        job = Job(kind=item["kind"], target=item["target"], trigger=item["trigger"],
                  status="running", started_at=_now())
        db.session.add(job)
        db.session.commit()
        jid = job.id                                    # 任务表里这一行的编号: 不论带不带凭据都要记(后面「有没有这一行可收尾」看它)
        if seq is not None:
            _seq_jobs[seq] = jid
        append(f"[{utcnow_str()}] 开始: {item['kind']} {item['target'] or ''}")
        ran = True                                # 任务体开始执行了: 之后收尾要是没能记进任务表, 和「没跑成」是两回事
        rc = int(item["fn"](append) or 0)
    except Exception as e:  # noqa: BLE001
        try:
            db.session.rollback()                  # 建任务行 / 记日志的那次提交要是失败了, 会话停在「要回滚」的状态: 先清掉。
        except Exception:                          # noqa: BLE001   不然后面一碰库就抛 — 重试判定会被它自己的兜底吞掉
            pass
        try:
            append(f"! 异常: {type(e).__name__}: {e}")
        except Exception:                                    # noqa: BLE001
            try:
                db.session.rollback()                 # 这一行也没记进去(库还被占着): 会话又停在「要回滚」的状态 — 不清掉的话,
            except Exception:                          # noqa: BLE001   下面收尾的第一次提交连库都不碰就抛, 只能靠第二次
                pass                 # 报错append也炸(DB故障): 不再向外抛
        rc = 1
    finally:
        _set_log_state(item["kind"], item["target"], "running", "done")   # 必终结: 去重死锁防线(纯内存操作不炸)
    if seq is not None and _seq_jobs.get(seq) is None:   # 起跑了但任务行没建成(库出错): 不能让页面一直以为它在跑
        _seq_jobs[seq] = -1
    if jid is not None:                                   # 任务表里有这一行才收尾 — 建行的提交就失败了的话没有那一行可写
        end = (round(time.time() - t0, 1), _now())        # 任务体跑完的这一刻: (用时, 结束时刻) 在这里定下来, 之后不再变(见 _stamp_tail)
        try:
            _stamp_tail(job, rc, end)
            append(f"[{utcnow_str()}] 结束: {'成功' if rc == 0 else '失败'} ({end[0]}s)")
            db.session.commit()
        except Exception as e:                              # noqa: BLE001
            print(f"[jobs] ⚠ 任务收尾落库失败({item['kind']}/{item['target']}): {e}")
            if not _close_row_again(job, item, lines, rc, end):   # 回滚之后隔一下再记一次
                if seq is not None:                             # 任务表里的那一行收不收得进去, 页面都不能照着它一直等:
                    if ran:                                     # 任务体跑过了、只是没收尾(先记这一笔, 见 _note_unrecorded)
                        _note_unrecorded(seq, jid)
                    _seq_jobs[seq] = -1                         # 任务体没跑过 = 没跑成
                # 「等着补记」的这一笔最后才记: 调度线程随时可能来补记(_close_pending), 补完会回头改上面两笔 —
                # 这一笔先记、上面两笔记在后的话, 夹在中间被补记掉, 上面两笔就永远留着了(查状态一直说「没收尾」)
                _pending_close[jid] = ("done" if rc == 0 else "fail", rc, end, "\n".join(lines))   # 等库能写了补记(见 _close_pending)
                while len(_pending_close) > _PENDING_KEEP:
                    _pending_close.popitem(last=False)
    if job is not None and item["kind"] == "update":
        _post_update_check(item, rc, job)      # D1-10 A1: 失败重试判定


def _stamp_tail(job, rc, end):
    """把任务的结果记到任务表里那一行上(只改对象上的字段, 不提交)。
    end = (用时(秒), 结束时刻): 任务体跑完的那一刻在 _execute 里算好的那一对, 第一次收尾和失败后的重记用的是同一对 —
    第一次提交要是赶上库被占着, 会先等上几秒才失败, 重记时再算一遍就把等锁的时间也算进了任务的用时
    (任务表里比日志里那行「结束 (Ns)」的大, 卡片上的「成功(N 秒)」跟着偏大)。
    两处都走它: 各写一遍的话, 往后加一个只在收尾时写的字段就会漏掉一边"""
    job.rc = rc
    job.status = "done" if rc == 0 else "fail"
    job.duration_s, job.finished_at = end


def _close_row_again(job, item, lines, rc, end):
    """任务收尾那一次提交失败之后, 再记一次。
    库被占着多半是转瞬的事(别的写入方的提交、回测页在拉数据): 不重记的话, 任务表里的这一行永远停在「运行中」—
    任务中心的轮询按「有没有运行中的行」判断, 从此一直显示运行中, 更新 / 补全按钮被禁用到服务重启。
    end: 同 _stamp_tail
    → True 第二次记进去了; False 还是不行(调用方按「跑完了只是没收进任务表」处理)"""
    try:
        db.session.rollback()                             # 失败的提交会让会话停在「要回滚」的状态: 先清掉
        time.sleep(_TAIL_RETRY_WAIT)
        _stamp_tail(job, rc, end)
        job.log = "\n".join(lines)                        # 「结束」那一行第一次就已经追加进 lines 了
        db.session.commit()
        print(f"[jobs] ✓ 任务收尾第二次才记进去({item['kind']}/{item['target']})")
        return True
    except Exception as e:                                # noqa: BLE001
        print(f"[jobs] ⚠ 任务收尾第二次还是没记进去({item['kind']}/{item['target']}): {e}")
        try:
            db.session.rollback()
        except Exception:                                 # noqa: BLE001
            pass
        return False


def is_finished(jid) -> bool:
    """任务表里还停在「运行中」的这一行, 任务其实早就结束了(结果没能记进任务表, 等着补记)— 页面上各处「运行中」
    都别把它当成在跑(routes_admin._running_jobs 是各处共用的一处)"""
    return jid in _pending_close


def finished_as(jid):
    """这一行的真实状态: 任务结束了、只是结果没能记进任务表的那一行 → "done" | "fail"(补记的时候就是照它写的);
    别的行 → None(照任务表说)"""
    got = _pending_close.get(jid)
    return got[0] if got else None


def _close_pending() -> int:
    """把「跑完了(或者没跑成)、结果却两次都没能记进任务表」的那几行补记上 — 等库能写了之后。
    时机: 下一个任务起跑之前(_execute)、调度器每 5 分钟同步的时候(_safe_sync)。不补的话它们在任务中心里
    一直显示「运行中」, 更新 / 补全按钮被禁用到服务重启。用时和结束时刻用的是任务体跑完那一刻记下来的那一对。
    → 这次记进去的行数"""
    from server.models import Job
    done = 0
    for jid in list(_pending_close):                   # 读一份拷贝: 别的线程(调度器 / 工作线程)可能正在往里记
        got = _pending_close.get(jid)                  # 抄下编号之后它可能已经被另一个线程补完、拿走了: 那就跳过这一行。
        if got is None:                                # 去取一个已经没了的会炸, 炸了会被当成「库还被占着」, 这一趟剩下的行全都不补
            continue
        status, rc, end, log = got
        try:
            row = db.session.get(Job, jid)
            if row is not None and row.status == "running":
                _stamp_tail(row, rc, end)
                row.log = log + f"\n[{utcnow_str()}] ⚠ 收尾当时没能记进任务表(库被占着), 这一行是事后补记的"
                db.session.commit()
                print(f"[jobs] ✓ 任务收尾事后补记进去(任务 {jid}: {status})")
        except Exception as e:                                # noqa: BLE001
            try:
                db.session.rollback()
            except Exception:                                 # noqa: BLE001
                pass
            print(f"[jobs] ⚠ 补记任务结果还是不行(任务 {jid}): {e}")
            break                                     # 库还被占着: 别的行也一样, 下次再试
        _pending_close.pop(jid, None)
        for seq, k in list(_unrecorded.items()):      # 任务体跑完了的那一些: 结果记进去了, 查状态照任务表说
            if k == jid:
                _seq_jobs[seq] = jid                 # 先改登记表、再去掉「跑完了只是没收尾」那一笔(顺序同 _note_unrecorded):
                _unrecorded.pop(seq, None)           # 反过来的话, 夹在中间来查的那一下两头都查不到, 会说「没跑成」
        done += 1
    return done


# ---------------------------------------------------------------- 子进程执行

def _update_cron_spec() -> dict:
    """定时更新的时刻(设置里的 update_cron, 工作日)。_sync_cron_jobs 登记它、_retry_due 看「今天还有没有」用的是同一份"""
    h, m = _parse_hhmm(get_setting("update_cron"), 16, 35)
    return dict(hour=h, minute=m, day_of_week="mon-fri")


def _retry_due(now: datetime):
    """这次更新没成, 自动重试排在什么时候; None = 不另排(今天晚些时候的定时更新就是重试)。
    平时: 半小时后。那个时刻落在交易日的交易时段里(含开盘前 _CATCH_UP_LEAD 分钟)就不在盘中跑抓取链 —
    今天还有一次定时更新(auto_update 开着、时刻还没到)的话不用另排: 那一趟本来就是一整条链, 跑完照样判;
    另排到 15:06 的话收盘刚一分钟, 盘后晚间才发布的数据还没出来, 白跑一趟还占掉一次重试机会。
    收盘之后、定时更新之前没成的(比如 15:10、16:20)同理: 半小时后另跑一趟, 和一个多小时后的定时更新是重复的, 也等它 —
    哪怕半小时后的那个时刻已经落在定时更新之后(16:20 没成 → 16:50): 那时候定时更新那一趟正在跑, 另排的重试也入不了队。
    (夜里和凌晨没成的不等: 上一天的数据这时候该到了, 等到 16:35 就晚了一天 — 半小时后就重试)
    没有定时更新可等(定时更新关着 / 今天的时刻已经过了): 排在盘中的挪到当天 15:06, 其余就是半小时后"""
    when = now + timedelta(minutes=30)
    nxt = _next_trigger(_update_cron_spec(), now) if get_setting("auto_update") == "1" else None
    if nxt is not None and nxt.date() == now.date() and (
            _intraday(when) or when >= now.replace(hour=15, minute=5, second=0, microsecond=0)):
        return None                                  # 今天的定时更新还没跑, 半小时后的重试落在盘中, 或者落在收盘之后: 等它
    return now.replace(hour=15, minute=6, second=0, microsecond=0) if _intraday(when) else when


def _post_update_check(item, rc, job):
    """D1-10 A1: 更新完成后判定是否需要 +30min 自动重试(最多3次)。

    判定: 今日为交易日 且 mood_raw 最新 < 今天(数据没跟上) → 视为失败。
    交易日收盘(15:05)之前不算失败: 今天的行情数据要等收盘之后才有 — 过了午夜才补跑上一天的更新链时
    就是这种情形(2026-12-02 起), 按失败去排重试只会白跑三趟。但上一个交易日的得跟上: 补跑一趟下来它还缺着,
    这一趟就白跑了(说不出上一个是哪天 — 没有交易日历 — 的时候不判)。
    成功或非交易日 → 清零重试计数、撤下还没到点的重试。盘中和收盘之后到定时更新之间的失败不另排重试, 等当天的定时更新(见 _retry_due)。
    """
    try:
        from server import market
        now = _now()
        latest = market._mood_latest() or ""
        due = None                                   # 数据至少要跟上哪一天; None = 不看数据跟没跟上
        if market.is_trading_day_today():
            due = now.strftime("%Y-%m-%d") if now.strftime("%H:%M") >= "15:05" else market.prev_trading_day(now.strftime("%Y-%m-%d"))
        ok = rc == 0 and (due is None or latest >= due)
        if ok:
            if get_setting("update_retry_n", "0") not in ("0",):
                set_setting("update_retry_n", "0")
            _cancel_update_retries()
            return
        if _scheduler is None:                      # D1-10r: 调度器未启用→重试不可能, 不计数
            return
        when = _retry_due(now)
        if when is None:                            # 不计数: 等今天那次定时更新, 它跑完照常判
            spec = _update_cron_spec()
            print(f"[retry] 更新未完成; 不另排重试(盘中, 或者收盘之后到定时更新之前), 等今天 {spec['hour']:02d}:{spec['minute']:02d} 的定时更新")
            return
        n = int(get_setting("update_retry_n", "0") or 0)
        if n >= 2:                                  # 已重试2次 → 第3次总尝试后停
            print(f"[retry] 更新仍未完成(第{n + 1}次尝试), 停止重试")
            set_setting("update_retry_n", "0")
            _cancel_update_retries("停止重试")       # 之前排下、还没到点的重试也撤掉: 不撤的话到点照样再跑一趟, 把循环重新点起来
            return
        set_setting("update_retry_n", str(n + 1))
        from apscheduler.triggers.date import DateTrigger
        _scheduler.add_job(
            lambda: enqueue("update", task_repair(7, "schedule"), trigger="schedule"),
            DateTrigger(run_date=when), id=f"update_retry_{n + 1}",
            replace_existing=True)
        print(f"[retry] 更新未完成(尝试{n + 1}/3), {when.strftime('%H:%M')} 自动重试")
    except Exception as e:  # noqa: BLE001
        print(f"[retry] 重试判定异常(不影响任务): {e}")


def _cancel_update_retries(why="数据已跟上"):
    """数据跟上了(或者已经决定停止重试): 还没到点的更新重试撤掉 — 不撤的话它到点还会再入队一趟更新链, 白跑半个多小时。
    (排着的那个可能是上一趟失败时排的、之后用户手动更新成功了; 也可能是重启 / 休眠之后补排的)"""
    if _scheduler is None:
        return
    for n in (1, 2):
        if _scheduler.get_job(f"update_retry_{n}") is None:
            continue
        try:
            _scheduler.remove_job(f"update_retry_{n}")
        except Exception:                             # noqa: BLE001   查到它和撤它之间正好到点、被调度器拿去执行了: 没什么可撤的
            continue
        print(f"[retry] {why}, 撤下还没到点的更新重试(第 {n} 次)")


def _rearm_update_retry(now: datetime = None):
    """排着的更新重试丢了的时候, 把它接着排上(同步定时任务的时候调: 启动一次 + 每 5 分钟)。
    重试是一次性的定时任务, 只在内存里; 计数 update_retry_n 留在库里。两种情形会把重试弄丢:
    - 服务重启(2026-12-03 实际发生): 电脑一醒来就自动补跑更新链(见 _catch_up), 用户这时候重启服务把链打断,
      30 分钟后的重试跟着没了 — 这一天剩下的步骤要到第二天 16:35 才补上;
    - 到点之前电脑又睡过去了: 过了点的任务调度器直接丢掉(宽限只有 1 秒), 醒来之后没人重试。
    怎么认「丢了」: 计数 > 0(上一次更新没成、重试排过), 调度器里却没有这个编号的任务, 也没有更新链在排队 / 在跑。
    重试刚到点、它入队的那一趟还没跑完的时候计数也还是老样子 — 那时候不用管: 那一趟跑完 _post_update_check 会判。
    那一趟刚跑完、判定还没做的空档里也一样(登记簿里那一条已经是 done 了): 工作线程正在执行更新链的时候不排。
    同一趟同步里 _catch_up 已经补跑了更新链的话同理, 不排。
    (别拿「本进程补排过哪个编号」来记: 补排的那一个要是又被睡过去了, 就永远不再补排了)
    排在什么时候见 _retry_due(半小时后; 落在交易时段里的等当天的定时更新, 没有可等的才排到 15:06)。
    → 排上的时刻; 没排 → None"""
    if _scheduler is None:
        return None
    n = int(get_setting("update_retry_n", "0") or 0)
    alive = _scheduler.get_job(f"update_retry_{n}") is not None or _waiting_in_queue(("update", "repair")) \
        or _executing["kind"] == "update"           # 重试还排着 / 有更新链在排队、在跑、或者刚跑完还没判: 都不用管
    if n <= 0 or alive:
        return None
    when = _retry_due(now or _now())
    if when is None:
        return None
    from apscheduler.triggers.date import DateTrigger
    _scheduler.add_job(
        lambda: enqueue("update", task_repair(7, "schedule"), trigger="schedule"),
        DateTrigger(run_date=when), id=f"update_retry_{n}", replace_existing=True)
    print(f"[retry] 排下的更新重试(第 {n} 次)没跑成, {when.strftime('%m-%d %H:%M')} 接着重试")
    return when


def _run(cmd, append, cwd=CORE, env_extra=None):
    append("$ " + " ".join(str(c) for c in cmd))
    env = None
    if env_extra:
        env = {**os.environ, **{k: str(v) for k, v in env_extra.items()}}
    p = subprocess.Popen([str(c) for c in cmd], cwd=str(cwd),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", env=env)
    for line in p.stdout:
        append(line.rstrip())
    rc = p.wait()
    if rc:
        append(f"! 退出码 {rc}")
    return rc


# ---------------------------------------------------------------- 任务定义

# ---------------------------------------------------------------- D2-1: 更新链分步执行

def _run_steps(append, steps):
    """分步执行: 每步分隔线+耗时+增量计数(pipeline_stats前后差); 失败即中止后续步骤。
    步骤可带第 4 项 soft=True: 失败只记日志、不中止 — 用于与后面步骤无关的辅助步骤"""
    import server.market as market
    pre = market.pipeline_stats()
    n = len(steps)
    for i, step in enumerate(steps, 1):
        name, cmd, keys = step[:3]
        soft = len(step) > 3 and step[3]
        append(f"━━━━ [{i}/{n}] {name} ({' '.join(cmd)}) ━━━━")
        t0 = time.time()
        rc = _run([sys.executable, "-u"] + cmd, append)
        if rc:
            append(f"━━━━ [{i}/{n}] {name} ✗ {'部分完成' if rc == 3 else '失败'}, "
                   f"{'不阻断后续步骤' if soft else '中止后续步骤'} ({time.time() - t0:.1f}s) ━━━━")
            if not soft:
                return rc
        else:
            post = market.pipeline_stats()
            grown = [f"{k} +{post.get(k, {}).get('rows', 0) - pre.get(k, {}).get('rows', 0)}行"
                     f"(最新 {post.get(k, {}).get('last')})"
                     for k in keys
                     if post.get(k, {}).get("rows", 0) > pre.get(k, {}).get("rows", 0)]
            append(f"━━━━ [{i}/{n}] {name} ✓ ({time.time() - t0:.1f}s)"
                   f"{'; ' + ', '.join(grown) if grown else ''} ━━━━")
            pre = post
    return 0


# MI-2: 指数情绪分(情绪图多指数)。它只写自己的表 index_sentiment, 后面的板块温度不依赖它 —
# 所以 soft: 失败也不挡住现役链路的后续步骤(失败原因在日志里, 评分卡会显示它落后)。
# score_index.py 的退出码: 3 = 部分指数失败, 日志行标"部分完成"
_INDEX_SCORE = ("指数情绪评分", ["score_index.py"], ("index_sentiment",), True)


def task_update(append):
    """增量更新四步链(D2-1): 抓取 → 大盘评分 → 指数情绪评分 → 板块温度(含SW聚合)"""
    return _run_steps(append, [
        ("抓取", ["fetch_daily.py"],
         ("index", "index_extra", "board_daily", "board_margin", "index_breadth",
          "mood", "sector_daily", "macro")),
        ("大盘评分", ["score.py"], ("sentiment",)),
        _INDEX_SCORE,
        ("板块温度", ["sector.py", "calc"], ("bk", "sw1", "sw2")),
    ])


def task_recalc(append):
    """D2-3: 评分重算(不抓取): 补全后联动, 保证视图生成用到完整评分"""
    return _run_steps(append, [
        ("大盘评分", ["score.py"], ("sentiment",)),
        _INDEX_SCORE,
        ("板块温度", ["sector.py", "calc"], ("bk", "sw1", "sw2")),
    ])


# ---------------------------------------------------------------- B1 备份任务

def backup_retention() -> dict:
    """类型滚动保留份数(设置热更新)"""
    return {"daily": int(get_setting("backup_daily_n", 14) or 14),
            "weekly": int(get_setting("backup_weekly_n", 8) or 8),
            "manual": int(get_setting("backup_manual_n", 5) or 5),
            "pre": 10}


def task_repair(window_days: int = 7, trigger: str = "manual"):
    """D1-10 U1: 缺口修复 — scan_gaps 找缺失交易日, 串幂等按日链补齐(index/池/SW)"""
    def fn(append):
        from server import market
        gaps = market.scan_gaps(window_days)
        miss_tables = [a for a in gaps["assets"] if a["missing"]]
        total_missing = sum(len(a["missing"]) for a in miss_tables)
        append(f"[repair] 窗口{window_days}天/{gaps['trading_days']}交易日, "
               f"{len(miss_tables)}表缺共{total_missing}日")
        # D1-10A2r: 无真缺口也必须跑fetch链 — 今日(pending)数据靠fetch_daily
        # 拉取, 此前早退致16:35定时更新空跑(11-03实测全表滞留11-02)
        # fetch_daily幂等(已有日秒跳), 非交易日跑一遍也仅秒级
        # D1-10r-review: fetch链各源本就按日幂等跳过已有 — 单趟全链覆盖全部
        # 缺口表(index/池/板块/SW/两融/日历), 修复后重算评分; [k/4]步进度
        rc = _run([sys.executable, "-u", "fetch_daily.py"], append)   # [1/4] 全链补拉
        if rc:
            return rc
        rc = _run([sys.executable, "-u", "score.py"], append)          # [2/4] 大盘评分
        if rc:
            return rc
        # [3/4] 指数情绪评分(MI-2): 只写自己的表, 失败不阻断后面与它无关的板块温度
        rc = _run([sys.executable, "-u", "score_index.py"], append)
        if rc:
            append(f"[repair] 指数情绪评分{'部分完成' if rc == 3 else '失败'}, 继续后续步骤")
        rc = _run([sys.executable, "-u", "sector.py", "calc"], append) # [4/4] 板块温度
        if rc:
            return rc
        after = market.scan_gaps(window_days)
        after_miss = sum(len(a["missing"]) for a in after["assets"] if a["missing"])
        append(f"[repair] 修复后剩余缺口 {after_miss} 日(原 {total_missing})")
        # D1-24b: 闭环诊断 — 剩余缺口按数据集给原因, 终结"修不好但不知为何"
        if after_miss:
            for a in after["assets"]:
                if not a["missing"]:
                    continue
                # D1-33: 只对"真缺口"归因(原先有延迟项就一律说"源端滞后",
                # 掩盖更早的真缺); 本任务只跑更新链不做定向回补 — 原措辞
                # "定向回补零写入—疑源端接口变化"对未回补过的缺口是误诊
                # (11-24 00:43 日志: 实为 T+1 源未发布)
                reason = ("更新链未补上 — 可在数据管理页对该数据集点[补全]做定向回补; "
                          "已回补仍缺再查源端接口与补全任务日志"
                          if a.get("has_path")
                          else "无定向通道(更新链已覆盖, 属链路内自愈范畴)")
                append(f"[repair] ⚠ {a['name']}: 剩{len(a['missing'])}日"
                       f"({','.join(a['missing'][-3:])}) — {reason}")
        return 0
    return fn


def task_analyze_news(batch_size: int = 10):
    """D1-28 N2: AI分析任务(闭包)"""
    def fn(append):
        import analyze_news as AN
        append(f"[{utcnow_str()}] AI分析开始: 批量{batch_size}条")
        r = AN.analyze_batch(batch_size)
        append(f"[{utcnow_str()}] AI分析结束: {r}")
        return 0
    return fn


def task_analyze_cloud(batch_size: int = 5):
    """D1-28 N3: 云端二次分析任务(闭包)"""
    def fn(append):
        import analyze_news as AN
        append(f"[{utcnow_str()}] 云端AI分析开始: 批量{batch_size}条(L3+)")
        r = AN.analyze_cloud_batch(batch_size)
        append(f"[{utcnow_str()}] 云端AI分析结束: {r}")
        return 0
    return fn


def task_stock_daily(weekly: bool = False, trigger: str = "schedule"):
    """A5: 避雷针自选池夜间链 — 日频(日线/两融/估值/事件增量) + 周五季频全史"""
    def fn(append):
        if str(CORE) not in sys.path:
            sys.path.insert(0, str(CORE))
        import fetch_stock as FS
        append(f"[{utcnow_str()}] 个股数据{'(含季频)' if weekly else ''}开始")
        r = FS.run_nightly(weekly=weekly)
        append(f"个股数据结束: {r['stocks']}只 +{r['daily']}日频行")
        return 0
    return fn


def task_stock_full(code: str, trigger: str = "manual"):
    """A5: 单只全量重拉(异步入队)"""
    def fn(append):
        if str(CORE) not in sys.path:
            sys.path.insert(0, str(CORE))
        import fetch_stock as FS
        append(f"[{utcnow_str()}] {code} 全量重拉开始")
        r = FS.full_refresh(code)
        append(f"{code} 全量重拉: {r.get('msg', '')} {r.get('detail', '')}")
        return 0 if r.get("ok") else 1
    return fn


def task_briefing(trigger: str = "manual"):
    """D1-29: 数据简报生成 → ViewRun(复用视图管理)"""
    def fn(append):
        from server.models import ViewDef, ViewRun
        import server.market as market
        data_date = market.latest_index_date()
        if not data_date:
            append("! 行情库无数据")
            return 1
        vd = ViewDef.query.filter_by(type="briefing", enabled=1).first()
        if not vd:
            vd = ViewDef(name="数据简报", type="briefing", env="prod",
                         auto_publish=1, enabled=1)
            db.session.add(vd)
            db.session.commit()
            append(f"> 首次自动创建简报规则 (id={vd.id})")
        run = ViewRun(def_id=vd.id, def_name=vd.name, env=vd.env,
                      vtype="briefing", status="running", data_date=data_date)
        db.session.add(run)
        db.session.commit()
        t0 = time.time()
        out = (VIEWS_STORE / vd.env / "briefing" /
               time.strftime("%Y%m%d") /
               (time.strftime("%H%M%S") + "_briefing.html"))
        out.parent.mkdir(parents=True, exist_ok=True)
        rc = _run([sys.executable, "-u", "briefing.py", "--out", str(out)], append)
        run.status = "done" if rc == 0 else "fail"
        run.generated_at = _now()
        run.duration_s = round(time.time() - t0, 1)
        run.file_path = str(out.relative_to(ROOT)).replace("\\", "/") if out.exists() else None
        run.size_kb = out.stat().st_size // 1024 if out.exists() else 0
        if rc == 0 and vd.env == "prod" and vd.auto_publish:
            run.published = 1
            run.published_at = _now()
        db.session.commit()
        return rc
    return fn


def task_backup(btype: str, trigger: str = "manual", assets: list | None = None):
    """返回备份任务函数(闭包): in-process 调 core/backup.run_all + 落 BackupRun
    D1-11 C3: assets 子集(分块备份), None=全部"""
    def fn(append):
        from server.models import BackupRun
        run = BackupRun(btype=btype, trigger=trigger, status="running", started_at=_now())
        db.session.add(run)
        db.session.commit()
        scope = f"({len(assets)}资产)" if assets else ""
        append(f"[{utcnow_str()}] 备份开始: {btype} ({trigger}){scope}")
        if str(CORE) not in sys.path:
            sys.path.insert(0, str(CORE))
        import backup as bk
        result = bk.run_all(btype, retention=backup_retention(), assets=assets)
        for f in result["files"]:
            append(f"+ {f['file']} ({f['size'] / 1048576:.1f} MB)")
        if result["error"]:
            append(f"! {result['error']}")
        run.status = "done" if result["status"] == "ok" else "fail"
        run.files_n = result["files_n"]
        run.total_mb = result["total_mb"]
        run.duration_s = result["duration_s"]
        run.error = (result["error"] or "")[:255] or None
        run.files_json = json.dumps(result["files"], ensure_ascii=False)
        run.finished_at = _now()
        db.session.commit()
        append(f"[{utcnow_str()}] 备份结束: {result['status']} "
               f"({result['files_n']} 文件, {result['total_mb']} MB, {result['duration_s']}s)")
        return 0 if result["status"] == "ok" else 1
    return fn


def task_verify(target: str = "--all"):
    """D1-11 C2: 异步校验任务 — verify逐条写回manifest, [i/N]供进度解析"""
    label = "全部备份" if target == "--all" else target

    def fn(append):
        if str(CORE) not in sys.path:
            sys.path.insert(0, str(CORE))
        import backup as bk
        append(f"[{utcnow_str()}] 校验开始: {label}")
        rc = bk.verify(target, progress=lambda i, n, f: append(f"[{i}/{n}] {f}"))
        append(f"[{utcnow_str()}] 校验结束: {'全部通过' if rc else '存在异常, 见backup.log'}")
        return 0 if rc else 1
    return fn


def _slug(name: str) -> str:
    return re.sub(r"[^\w\-]+", "_", name).strip("_") or "view"


def task_generate(def_id, scheduled=False):
    """返回生成任务函数(闭包)"""
    def fn(append):
        from server.models import ViewDef, ViewRun
        import server.market as market

        vd = db.session.get(ViewDef, def_id)
        if not vd or not vd.enabled:
            append("! 生成规则不存在或已停用")
            return 1
        if scheduled and not market.is_trading_day_today():
            append(f"[{utcnow_str()}] 今日非交易日或数据未更新, 跳过定时生成")
            return 0

        data_date = market.latest_index_date()
        if not data_date:
            append("! 行情库无数据, 请先执行数据更新")
            return 1

        params = json.loads(vd.params_json or "{}")
        run = ViewRun(def_id=vd.id, def_name=vd.name, env=vd.env,
                      vtype=vd.type or "sentiment", status="running", data_date=data_date)
        db.session.add(run)
        db.session.commit()
        t0 = time.time()
        out = (VIEWS_STORE / vd.env / (vd.type or "sentiment") /
               data_date.replace("-", "") /
               (time.strftime("%H%M%S") + "_" + _slug(vd.name) + ".html"))
        out.parent.mkdir(parents=True, exist_ok=True)
        override = {k: params[k] for k in ("weights", "window", "pool_min_periods") if k in params}
        tmp = ROOT / "data" / f"_gen_{run.id}.yaml"
        tmp.parent.mkdir(exist_ok=True)
        tmp.write_text(yaml.safe_dump(override, allow_unicode=True), encoding="utf-8")

        if vd.type == "sector_heat":
            cmd = [sys.executable, "-u", "sector_viewer.py", "--out", str(out)]
            if params.get("years"):
                cmd += ["--years", str(int(params["years"]))]
        elif vd.type == "briefing":          # 修复: 简报走briefing.py(原落入else生成情绪图)
            cmd = [sys.executable, "-u", "briefing.py", "--out", str(out)]
        else:
            cmd = [sys.executable, "-u", "viewer.py", "--out", str(out)]
            if params.get("years"):
                cmd += ["--years", str(int(params["years"]))]
        append(f"生成规则: {vd.name} [{vd.env}] 数据日期 {data_date}")
        rc = _run(cmd, append, env_extra={"SENTIMENT_OVERRIDE": tmp})
        try:
            tmp.unlink()
        except OSError:
            pass

        run.status = "done" if rc == 0 else "fail"
        run.generated_at = _now()
        run.duration_s = round(time.time() - t0, 1)
        run.file_path = str(out.relative_to(ROOT)).replace("\\", "/") if out.exists() else None
        run.size_kb = out.stat().st_size // 1024 if out.exists() else 0
        if rc == 0 and vd.env == "prod" and vd.auto_publish:
            run.published = 1
            run.published_at = _now()
            append("> 产线+自动发布: 已置为已发布(用户侧 S3 可见)")
        db.session.commit()
        return rc
    return fn


# ---------------------------------------------------------------- D1-2/D1-3: 数据补全

# D1-30: dataset清单与默认起始日单源派生自 core/fetch_daily.py BACKFILLS
# (label=spec[0], def_start=spec[3])。曾为两份独立手维护清单 — etf_flow
# 注册后双双漂移, 修复入口报"dataset 应为 …(无etf_flow)"400实测。
# 懒加载: 首次访问才import fetch_daily(拉起pandas), 保持jobs模块导入零重依赖。
class _LazySpecMap(dict):
    """BACKFILLS派生映射: 键→spec[i]; 首次访问任意方式时构建"""

    def __init__(self, idx: int):
        super().__init__()
        self._idx = idx
        self._loaded = False

    def _ensure(self):
        if not self._loaded:
            import sys as _sys
            if str(CORE) not in _sys.path:
                _sys.path.insert(0, str(CORE))
            import fetch_daily as _FD
            self.update({k: v[self._idx] for k, v in _FD.BACKFILLS.items()})
            self._loaded = True

    def __getitem__(self, k):
        self._ensure()
        return super().__getitem__(k)

    def __contains__(self, k):
        self._ensure()
        return super().__contains__(k)

    def get(self, k, d=None):
        self._ensure()
        return super().get(k, d)

    def __iter__(self):
        self._ensure()
        return super().__iter__()

    def keys(self):
        self._ensure()
        return super().keys()

    def __len__(self):
        self._ensure()
        return super().__len__()


BACKFILL_DATASETS = _LazySpecMap(0)      # dataset → 标签(路由校验/任务label)
# 默认起始日(派生BACKFILLS第4元素): start留空时使用, 避免统一默认20200102
# 让 zt_est(2012-2019)/breadth(2018起) 静默漏掉目标区间
BACKFILL_DEFAULT_START = _LazySpecMap(3)  # dataset → 默认YYYYMMDD

# 补全之后不连带重算评分的数据集: 它们不是评分的输入(MI-4: 板块两融余额、指数成分股快照、成分股广度, 只作情绪图副图;
# 宏观策略页的宏观序列同样不进评分)
NO_RECALC_DATASETS = {"board_margin", "index_weight", "index_breadth", "macro_hist"}


def task_backfill(dataset: str, start: str, trigger: str = "manual",
                  norecalc: bool = False):
    """返回补全任务函数(闭包): subprocess 跑统一CLI, 解析结果JSON → 落 DataBackfillLog

    norecalc: 批处理场景(修复全部缺口)跳过逐项自动重算 — 由收尾更新链统一重算一次,
    避免N项补全触发N次评分重算(每次15~20分钟)。"""
    def fn(append):
        from server.models import DataBackfillLog
        log = DataBackfillLog(dataset=dataset, label=BACKFILL_DATASETS.get(dataset, dataset),
                              status="running", trigger=trigger, started_at=_now())
        db.session.add(log)
        db.session.commit()
        append(f"[{utcnow_str()}] 补全开始: {dataset} 自 {start}")   # dataset代码留痕(target为中文)
        lines = []

        def tee(l):
            lines.append(l)
            append(l)

        rc = _run([sys.executable, "-u", "fetch_daily.py",
                   "--backfill", dataset, "--start", str(start)], tee)
        result = None
        for line in reversed(lines[-5:]):          # 末尾找结果协议行
            if line.startswith("@@BACKFILL@@ "):
                try:
                    result = json.loads(line[len("@@BACKFILL@@ "):])
                except json.JSONDecodeError:
                    pass
                break
        if rc == 0 and result is None:
            rc = 1
            append("! 未找到补全结果行(@@BACKFILL@@)")
        log.status = ("done" if rc == 0 and result and result.get("status") == "ok" else "fail")
        if result:
            log.date_from = result.get("date_from")
            log.date_to = result.get("date_to")
            log.rows_written = result.get("rows_written") or 0
            log.days_json = json.dumps(result.get("days") or [], ensure_ascii=False)
            log.scanned_n = result.get("scanned")        # D1-19 P4: 扫描日数
            log.duration_s = result.get("duration_s")
            log.error = (result.get("error") or "")[:255] or None
            append(f"[{utcnow_str()}] 补全结束: {log.status} "
                   f"(写入 {log.rows_written} 行 / 新增 {len(result.get('days') or [])} 日"
                   f"·扫 {log.scanned_n or 0} 日)")
        log.finished_at = _now()
        db.session.commit()
        # D2-3: 有实际写入且开关开 → 自动入队评分重算(独立job, 历史清晰)
        # 不进评分的数据集(情绪图副图用的): 补全之后不必连带重算评分 — 每次白占 15 ~ 20 分钟队列
        if (log.status == "done" and (log.rows_written or 0) > 0
                and dataset not in NO_RECALC_DATASETS
                and get_setting("backfill_recalc", "1") == "1"
                and not norecalc):   # D1-13r: 批处理补全由收尾更新链统一重算
            ok2, msg2 = enqueue("recalc", task_recalc, target="评分重算", trigger="schedule")
            append(f"> 基础数据已更新({log.rows_written}行), "
                   + (f"已自动入队评分重算" if ok2 else f"⚠ 评分重算入队失败: {msg2}"))
        return 0 if log.status == "done" else 1
    return fn

def _parse_hhmm(s, dh, dm):
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(s or ""))
    if not m:
        return dh, dm
    h, mi = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return h, mi
    return dh, dm


# ---------------------------------------------------------------- 调度器

def scheduler_running() -> bool:
    return _scheduler is not None


def start_scheduler(app):
    global _scheduler
    if _scheduler is not None:
        return
    cfg = app.config.get("SERVER_CFG", {}).get("scheduler", {})
    if not cfg.get("enabled", False):
        return
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        sched = BackgroundScheduler(timezone=cfg.get("timezone", "Asia/Shanghai"), daemon=True)
        sched.add_job(lambda: _safe_sync(app), "interval", seconds=300,
                      id="sync_crons", next_run_time=datetime.now())
        sched.start()
        _scheduler = sched
        _safe_sync(app)
        print(f"[scheduler] 已启动: 定时更新/生成(策略热更新每5分钟)")
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] 启动失败(定时任务不可用, 手动不受影响): {e}")


def _safe_sync(app):
    try:
        with _sched_lock, app.app_context():
            _sync_cron_jobs(app)
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] 同步失败: {e}")
    if _pending_close:                                # 有任务的结果没能记进任务表: 趁这次同步补记上(库多半已经能写了)
        try:
            with app.app_context():
                _close_pending()
        except Exception as e:  # noqa: BLE001
            print(f"[scheduler] 补记任务结果失败: {e}")


# -------------------------------------------- D1-33: 定时任务错过补跑
# 实测(data/service.log 10-18~11-24): 系统休眠把进程挂起数小时, APScheduler
# 对超时触发(misfire_grace_time默认1s)直接跳过且不补 — 16:35定时更新错过
# 10次 / 18:00生成9次 / 22:35日备4次 / 19:30个股链3次, 数据链路连续多日
# 静默停摆。重启同样丢失(队列在内存, cron重挂后只看下一次触发)。
# 机制: 启动与每5分钟同步时, 对每个定时任务比对"最近一次应触发时刻"与
# 任务表 — 自该时刻起该类任务没有有效执行(被服务重启打断的不算)即为错过,
# 立即补跑一次。以任务表为唯一依据, 无额外状态: 排队中丢失/执行中被打断
# 的任务在下次同步/启动时自然重新补上; 准点触发与补跑重复入队由队列去重兜底。
_DOW = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _dow_set(day_of_week) -> set:
    """CronTrigger 的 day_of_week 字面量('mon-fri'/'fri'/None=每天) → weekday集合(周一=0)"""
    if not day_of_week:
        return set(range(7))
    out = set()
    for part in str(day_of_week).split(","):
        lo, _, hi = (x.strip() for x in part.partition("-"))
        a, b = _DOW[lo], _DOW[hi or lo]
        out.update(range(a, b + 1) if a <= b else [*range(a, 7), *range(0, b + 1)])
    return out


def _trigger_at(spec: dict, day) -> datetime:
    return datetime.combine(day, dtime(spec["hour"], spec["minute"]))


def _last_trigger(spec: dict, now: datetime):
    """spec({hour,minute[,day_of_week]}) 在 now 之前(含)的最近一次触发时刻"""
    allowed = _dow_set(spec.get("day_of_week"))
    for back in range(8):
        day = (now - timedelta(days=back)).date()
        if day.weekday() in allowed:
            t = _trigger_at(spec, day)
            if t <= now:
                return t
    return None


def _next_trigger(spec: dict, now: datetime):
    """严格晚于 now 的下一次触发时刻"""
    allowed = _dow_set(spec.get("day_of_week"))
    for fwd in range(8):
        day = (now + timedelta(days=fwd)).date()
        if day.weekday() in allowed:
            t = _trigger_at(spec, day)
            if t > now:
                return t
    return None


def _handled_since(kinds, since, target=None, target_not=None) -> bool:
    """自 since 起该类任务是否已有有效执行记录(运行中/已结束)。
    被服务重启打断的(fail + 中断标记)不算 — 未跑完, 需重新补跑。
    target/target_not: 同kind下按target区分(如 generate 含视图与简报两类)。"""
    from sqlalchemy import or_
    from server.models import Job
    q = Job.query.filter(Job.kind.in_(kinds), Job.started_at >= since)
    if target:
        q = q.filter(Job.target == target)
    if target_not:
        q = q.filter(or_(Job.target.is_(None), Job.target != target_not))
    rows = q.with_entities(Job.status, Job.log).all()
    return any(st == "running" or not (st == "fail" and log and "服务重启, 任务中断" in log)
               for st, log in rows)


def _waiting_in_queue(kinds, target=None, target_not=None) -> bool:
    """该类任务是否已排队/运行中(内存登记簿) — 准点触发后尚未起跑时任务表
    还没有记录, 不算错过(否则每5分钟误报一次"补跑")。"""
    for e in _log_entries():                    # 读登记簿只走 _log_entries(): 请求线程这会儿可能正在写
        if (e.get("state") in ("queued", "running") and e.get("kind") in kinds
                and (target is None or e.get("target") == target)
                and (target_not is None or e.get("target") != target_not)):
            return True
    return False


_caught_up = {}                     # jid → 已补跑过的触发时刻(进程内; 重启后由任务表重判)
# 下一次定时运行离现在不到这么久就不补(等它); 更远的现在就补 — 哪怕当天还有一次。
# 旧规则是「当天还有一次就不补」: 电脑一觉睡过午夜, 上一天 16:35 的更新链就被它拖到当天 16:35, 整整一天没有数据
# (2026-12-01: 周一 16:35 被错过, 周二 00:26 醒来时「今天还会跑」; 用户 12-02 决定改掉)
_CATCH_UP_SOON = timedelta(hours=2)
_CATCH_UP_LEAD = 45                # 分钟: 交易日的交易时段开始前这么久就不补更新链了 — 它要跑半个多小时(任务表里近 60 次:
                                   # 中位数 25 分钟、九成 39 分钟以内), 这会儿起跑会跑进盘中。旧规则「当天还有一次就不补」碰巧
                                   # 把交易日整个早上都挡着; 换成两小时规则之后, 开盘前这一段得自己挡(评审提出)


def _intraday(now: datetime) -> bool:
    """now 是否落在「不该起跑抓取链」的时段: 交易日的交易时段(09:15~15:05), 外加开盘前 _CATCH_UP_LEAD 分钟。
    此刻跑抓取链会把当日盘中快照写成"已有数据"(THS池步骤对已有日跳过), 盘后不再重抓。
    日历无该日记录时按工作日保守处理。"""
    if now.weekday() >= 5:
        return False
    try:
        from server import market
        con = market._conn()
        if con is not None:
            try:
                row = con.execute("SELECT is_open FROM calendar WHERE cal_date=?",
                                  (now.strftime("%Y%m%d"),)).fetchone()
            finally:
                con.close()
            if row is not None and not row[0]:
                return False                       # 日历标注休市
    except Exception:  # noqa: BLE001
        pass
    hm = now.hour * 60 + now.minute
    return 9 * 60 + 15 - _CATCH_UP_LEAD <= hm < 15 * 60 + 5


def _catch_up(jid, spec, fn, kinds, target, target_not, max_late_h,
              skip_if_next_soon, no_intraday, now):
    """错过补跑判定; 满足则补跑一次并记入 _caught_up(同一触发时刻只补一次)。"""
    T = _last_trigger(spec, now)
    if (T is None or _caught_up.get(jid) == T
            or _handled_since(kinds, T, target, target_not)
            or _waiting_in_queue(kinds, target, target_not)):
        return
    if max_late_h is not None and (now - T).total_seconds() > max_late_h * 3600:
        return                        # 过期太久(如晨报): 放弃, 等下一触发
    nxt = _next_trigger(spec, now)
    # 下一次定时运行就在眼前(两小时内)才不补, 等它; 更远的现在就补(当天还有一次也是, 见 _CATCH_UP_SOON)
    if skip_if_next_soon and nxt is not None and nxt - now < _CATCH_UP_SOON:
        return
    # 交易时段内(和开盘前 _CATCH_UP_LEAD 分钟)不跑抓取链(不受上一条限制 — 如定时时刻被改到已过去的时间):
    # 盘中快照一旦写入就被当成当日终值; 15:05后的下一次同步再补
    if no_intraday and _intraday(now):
        return
    print(f"[scheduler] {jid}: 触发时刻 {T:%m-%d %H:%M} 被错过(休眠/停机), 补跑一次")
    _caught_up[jid] = T
    fn()


def _sync_cron_jobs(app, now: datetime = None):
    """同步定时任务(启动/策略变更/每5分钟): 重挂全部cron + 错过补跑判定。"""
    from apscheduler.triggers.cron import CronTrigger
    now = now or datetime.now()
    au = get_setting("auto_update") == "1"
    ag = get_setting("auto_generate") == "1"
    bk = get_setting("backup_enabled") == "1"
    gh, gm = _parse_hhmm(get_setting("generate_cron"), 18, 0)
    bh, bm = _parse_hhmm(get_setting("backup_daily_cron"), 18, 35)
    wd, wh, wm = _parse_weekly(get_setting("backup_weekly_cron"))
    WF = "mon-fri"
    BRIEF = "数据简报"
    pending = []

    def reg(jid, on, spec, fn, kinds, target=None, target_not=None,
            max_late_h=None, skip_if_next_soon=False, no_intraday=False):
        """第一段只做登记(移除+重挂)。补跑判定留到第二段逐项容错:
        某一项判定出错(如DB锁)不能让排在后面的任务停在"已移除未重挂"。"""
        if _scheduler.get_job(jid):
            _scheduler.remove_job(jid)
        if on:
            _scheduler.add_job(fn, CronTrigger(**spec), id=jid)
            pending.append((jid, spec, fn, kinds, target, target_not, max_late_h,
                            skip_if_next_soon, no_intraday))

    # 登记顺序 = 多项同时错过时的入队顺序: 先更新数据 → 再生成 → 最后备份
    reg("daily_update", au, _update_cron_spec(),
        # D1-10 A2: 定时走缺口修复链(近1周扫描, 幂等单趟, 无缺口秒完成);
        # 手动[增量更新]按钮仍走 task_update(当天快速链)
        lambda: enqueue("update", task_repair(7, "schedule"), trigger="schedule"),
        kinds=("update", "repair"), skip_if_next_soon=True, no_intraday=True)
    reg("stock_daily", True, dict(hour=19, minute=30),
        # 避雷针A5: 自选池夜间链(独立调度, 不挂repair长链 — 失败不拖累主链);
        # 回看窗口幂等覆盖, 无盘中快照锁定问题 → 不设盘中保护
        lambda: enqueue("stock_daily", task_stock_daily(False),
                        target="个股数据·日频", trigger="schedule"),
        kinds=("stock_daily",), target="个股数据·日频", skip_if_next_soon=True)
    reg("stock_weekly", True, dict(hour=19, minute=35, day_of_week="fri"),
        lambda: enqueue("stock_daily", task_stock_daily(True),
                        target="个股数据·日频+季频", trigger="schedule"),
        kinds=("stock_daily",), target="个股数据·日频+季频")
    # 生成只读库、无盘中污染风险: 错过即补(数据已更新而视图未刷新时, 不必
    # 等到下一个18:00 — 11-24 00:43 数据已补而产线视图仍停在11-20实测)
    reg("daily_generate", ag, dict(hour=gh, minute=gm, day_of_week=WF),
        _make_sched_generate(app),
        kinds=("generate",), target_not=BRIEF)
    # D1-29: 简报双时刻(晚间 + 次日07:00) — 受auto_generate开关
    # D1-31: 晚间19:00→22:40 — 实测当晚AI事件分析~21:30完成(最新事件
    # created_at 21:32), 19:00版永远缺当天事件(用户观感'只展示到前日')
    # 补跑上限3小时: 过期的晨报/晚报没有阅读价值, 等下一触发即可
    reg("briefing_evening", ag, dict(hour=22, minute=40, day_of_week=WF),
        lambda: enqueue("generate", task_briefing("schedule"),
                        target=BRIEF, trigger="schedule"),
        kinds=("generate",), target=BRIEF, max_late_h=3)
    reg("briefing_morning", ag, dict(hour=7, minute=0),
        lambda: enqueue("generate", task_briefing("schedule"),
                        target=BRIEF, trigger="schedule"),
        kinds=("generate",), target=BRIEF, max_late_h=3)
    # B1: 日备/周备(策略热更新同机制) — 错过即补, 不等下一个定时点
    reg("daily_backup", bk, dict(hour=bh, minute=bm),
        lambda: enqueue("backup", task_backup("daily", "schedule"),
                        target="daily", trigger="schedule"),
        kinds=("backup",), target="daily")
    reg("weekly_backup", bk, dict(day_of_week=wd, hour=wh, minute=wm),
        lambda: enqueue("backup", task_backup("weekly", "schedule"),
                        target="weekly", trigger="schedule"),
        kinds=("backup",), target="weekly")

    # 第二段: 补跑判定(全部登记完成后再逐项做, 单项失败不影响其余)
    for args in pending:
        try:
            _catch_up(*args, now)
        except Exception as e:  # noqa: BLE001
            print(f"[scheduler] {args[0]}: 补跑判定失败(任务已登记, 下次同步再判): {e}")
    try:
        _rearm_update_retry(now)
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] 补排重启前没跑成的更新重试失败(下次同步再判): {e}")


_WEEKDAYS = {"mon": "mon", "tue": "tue", "wed": "wed", "thu": "thu", "fri": "fri",
             "sat": "sat", "sun": "sun", "周一": "mon", "周二": "tue", "周三": "wed",
             "周四": "thu", "周五": "fri", "周六": "sat", "周日": "sun"}


def _parse_weekly(s, dd="fri", dh=18, dm=45):
    """解析 "fri 18:45" / "周五 18:45" → (day_of_week, h, m); 非法回落默认"""
    m = re.match(r"^(\S+)\s+(\d{1,2}):(\d{2})$", str(s or "").strip())
    if m and m.group(1).lower() in _WEEKDAYS:
        h, mi = int(m.group(2)), int(m.group(3))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return _WEEKDAYS[m.group(1).lower()], h, mi
    return dd, dh, dm


def _make_sched_generate(app):
    def fn():
        from server.models import ViewDef
        with app.app_context():
            defs = ViewDef.query.filter_by(enabled=1).order_by(ViewDef.id).all()
            items = [(vd.id, vd.name) for vd in defs]
        for def_id, name in items:
            enqueue("generate", task_generate(def_id, scheduled=True),
                    target=name, trigger="schedule")
    return fn


def reschedule():
    """策略保存后立即生效"""
    if _scheduler is not None and _app_ref is not None:
        _safe_sync(_app_ref)


_app_ref = None


def ensure_started(app):
    """种子数据 + 中断任务标记 + 工作线程 + 调度器(一次)"""
    global _app_ref
    _app_ref = app
    with app.app_context():
        seed_defaults()
        migrate_old_defaults()
        _mark_interrupted()
    ensure_worker(app)
    start_scheduler(app)


def _mark_interrupted():
    """D1-4: 进程重启后, 上一进程遗留的 running 任务标记为失败(否则永久残留running)"""
    from server.models import BackupRun, DataBackfillLog, Job
    now = _now()
    for j in Job.query.filter_by(status="running").all():
        j.status = "fail"
        j.finished_at = now
        j.log = (j.log or "") + f"\n[{utcnow_str()}] ⚠ 服务重启, 任务中断"
    for r in DataBackfillLog.query.filter_by(status="running").all():
        r.status = "fail"
        r.error = "服务重启, 任务中断"
        r.finished_at = now
    for b in BackupRun.query.filter_by(status="running").all():
        b.status = "fail"
        b.error = "服务重启, 任务中断"
        b.finished_at = now
    db.session.commit()
