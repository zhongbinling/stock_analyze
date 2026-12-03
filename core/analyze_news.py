# -*- coding: utf-8 -*-
"""D1-28 N2: 本地AI新闻分析 — news_raw → AI分析 → news_local + macro_events成品"""
import json
import sqlite3
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from fetch_news import SRC_EM, SRC_MN, SRC_SINA, SRC_THS   # noqa: E402  来源名只在 fetch_news 里定义: 这里写死字面量的话, 那边改了名会悄悄对不上(轮着挑的名单里少了它, 不报错)


def ensure_tables(conn):
    # D1-28 N3r: macro_events也在此确保(独立CLI跑时无server/macro建表,
    # UPDATE/INSERT会炸"no such table")
    conn.execute("""CREATE TABLE IF NOT EXISTS macro_events(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      title TEXT, level INTEGER, content TEXT, source TEXT,
      date TEXT, type TEXT, created_at TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS news_local(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      news_id INTEGER NOT NULL,
      status TEXT DEFAULT 'pending',       -- pending|done|fail
      found_title TEXT, found_time TEXT, found_content TEXT,
      level INTEGER, type TEXT, impact TEXT, direction TEXT,
      analysis_json TEXT,
      model TEXT, analyzed_at TEXT,
      UNIQUE(news_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS news_cloud(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      news_id INTEGER NOT NULL, local_id INTEGER,
      status TEXT DEFAULT 'pending',
      found_title TEXT, found_time TEXT, found_content TEXT,
      level INTEGER, type TEXT, impact TEXT, direction TEXT,
      analysis_json TEXT,
      model TEXT, analyzed_at TEXT,
      UNIQUE(news_id))""")
    conn.commit()


def _connect(path):
    # 等锁 30 秒(与 fetch_news / server.macro 一致): macro.db 上还有新闻抓取、夜间修复链、页面上的事件编辑在并发写,
    # sqlite3 默认只等 5 秒, 等不到就 database is locked
    return sqlite3.connect(str(path), timeout=30)


def _cfg(key, default=""):
    """读AppSetting(从macro.db或独立app.db — 这里直接走轻量文件)"""
    import os
    return os.environ.get(f"AI_{key.upper()}", default)


def get_ai_config() -> dict:
    """读AI配置 — 直读app.db的app_settings表(轻量, 不起Flask)"""
    defaults = {"ai_local_base_url": "http://localhost:11434/v1",
                "ai_local_model": "", "ai_local_api_key": "",
                "ai_local_enabled": "0"}
    try:
        import sqlite3 as _sq
        con = _sq.connect(f"file:{ROOT / 'data' / 'app.db'}?mode=ro", uri=True)
        for row in con.execute(
                "SELECT skey, value FROM app_settings WHERE skey LIKE 'ai_local_%'"):
            defaults[row[0]] = row[1]
        con.close()
    except Exception:                                     # noqa: BLE001
        pass
    return {"base_url": defaults["ai_local_base_url"],
            "model": defaults["ai_local_model"],
            "api_key": defaults["ai_local_api_key"],
            "enabled": defaults["ai_local_enabled"] == "1"}

def _is_paused() -> bool:
    """D1-30c: ai_pause标记(AppSetting, 分析循环每批检查)"""
    try:
        import sqlite3 as _sq
        con = _sq.connect(f"file:{ROOT / 'data' / 'app.db'}?mode=ro", uri=True)
        v = con.execute("SELECT value FROM app_settings WHERE skey='ai_pause'").fetchone()
        con.close()
        return v and v[0] == "1"
    except Exception:                                     # noqa: BLE001
        return False


RECENT_DAYS = 7             # 这么多天里的待分析行各来源轮着挑; 更早的积压不参与(名额有富余才轮到, 最新的先)
PICK_ORDER = (SRC_MN, SRC_EM, SRC_THS, SRC_SINA)         # 轮着挑的先后: 官方宏观在前(量少)
_PENDING = ("SELECT n.id, n.title, COALESCE(n.content,''), n.pub_time "
            "FROM news_raw n LEFT JOIN news_local l ON l.news_id = n.id "
            "WHERE (l.id IS NULL OR l.status = 'fail')")


def _recent_cut() -> str:
    """「最近」从哪儿算起(发布时间)"""
    from datetime import datetime, timedelta
    return (datetime.now() - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")


def _pick_pending(con, batch_size: int) -> list:
    """挑这一批要分析的行 → [(id, 标题, 正文, 发布时间)]。
    最近 RECENT_DAYS 天里的按来源轮着挑(每个来源里新的在前); 某个来源没有那么多待分析的, 空出来的位置别的来源接着用。
    名额还有富余(最近的全挑完了)才轮到更早的积压 — 全局最新的先(改版前就只有这一条规则)。
    为什么不干脆「全局最新优先」: 三路快讯往前翻页补齐(2026-12-02)之后新浪一天近 2000 条, 每次那一批会被它
    一个来源占满, 东财 / 同花顺 / 官方宏观一条也轮不到"""
    cut = _recent_cut()
    sources = [r[0] for r in con.execute(
        "SELECT DISTINCT n.src FROM news_raw n LEFT JOIN news_local l ON l.news_id = n.id "
        "WHERE (l.id IS NULL OR l.status = 'fail') AND n.pub_time>=?", (cut,))]
    sources.sort(key=lambda s: (PICK_ORDER.index(s) if s in PICK_ORDER else len(PICK_ORDER), s))
    pools = [iter(con.execute(_PENDING + " AND n.src=? AND n.pub_time>=? ORDER BY n.pub_time DESC LIMIT ?",
                              (src, cut, batch_size)).fetchall()) for src in sources]
    out = []
    while len(out) < batch_size:
        took = False
        for pool in pools:                       # 每一轮每个来源各取一条(新的先)
            row = next(pool, None)
            if row is not None:
                out.append(row)
                took = True
                if len(out) >= batch_size:
                    break
        if not took:
            break
    if len(out) < batch_size:
        picked = {r[0] for r in out}
        for row in con.execute(_PENDING + " ORDER BY n.pub_time DESC LIMIT ?", (batch_size,)).fetchall():
            if row[0] not in picked:
                out.append(row)
                if len(out) >= batch_size:
                    break
    return out


def analyze_batch(batch_size: int = 5, db_path=None, cfg: dict = None) -> dict:
    """取N条待分析 → AI调用 → news_local + macro_events成品upsert

    db_path/cfg可选参数供测试注入(生产走默认模块级, 同analyze_cloud_batch)"""
    import ai_client
    cfg = cfg or get_ai_config()
    if not cfg["enabled"]:
        return {"analyzed": 0, "msg": "本地AI未启用"}
    if _is_paused():
        return {"analyzed": 0, "msg": "已暂停"}
    db_path = db_path or BASE / "data" / "macro.db"
    con = _connect(db_path)
    ensure_tables(con)
    # 取待分析(无news_local记录或status=fail): 最近 7 天的各来源轮着挑, 见 _pick_pending
    rows = _pick_pending(con, batch_size)
    if not rows:
        con.close()
        return {"analyzed": 0, "msg": "无待分析"}
    analyzed, failed = 0, 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for news_id, title, content, pub_time in rows:
        try:
            result = ai_client.analyze_news(
                cfg["base_url"], cfg["model"], cfg["api_key"],
                title, content[:2000], timeout=90)
            analysis_json = json.dumps(result, ensure_ascii=False)
            con.execute("""INSERT INTO news_local
                (news_id, status, level, type, impact, direction,
                 analysis_json, model, analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(news_id) DO UPDATE SET
                status='done', level=excluded.level, type=excluded.type,
                impact=excluded.impact, direction=excluded.direction,
                analysis_json=excluded.analysis_json,
                model=excluded.model, analyzed_at=excluded.analyzed_at""",
                (news_id, "done", result["level"], result["type"],
                 result["impact"], result["direction"],
                 analysis_json, cfg["model"], now))
            # upsert到成品库macro_events(先查后插, 不依赖UNIQUE索引)
            date = pub_time[:10] if pub_time else now[:10]
            existing = con.execute(
                "SELECT id FROM macro_events WHERE title=? AND date=?",
                (title, date)).fetchone()
            if existing:
                con.execute(
                    "UPDATE macro_events SET level=?, type=?, source=?, updated_at=? WHERE id=?",
                    (result["level"], result["type"],
                     f"ai_local:{cfg['model']}", now, existing[0]))
            else:
                # D1-30r: content存原始新闻摘要(非AI分析, 避免内容=AI分析)
                con.execute(
                    "INSERT INTO macro_events(title, level, content, source, date, type, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (title, result["level"], content[:500] or title,
                     f"ai_local:{cfg['model']}", date, result["type"], now, now))
            analyzed += 1
        except Exception as e:
            con.execute("""INSERT INTO news_local
                (news_id, status, analysis_json, model, analyzed_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(news_id) DO UPDATE SET
                status='fail', analysis_json=excluded.analysis_json,
                analyzed_at=excluded.analyzed_at""",
                (news_id, "fail", json.dumps({"error": str(e)[:200]}),
                 cfg["model"], now))
            failed += 1
        con.commit()   # 每分析完一条就提交: 下一条要去调模型(可能等一两分钟), 写锁不能横跨它(tests/test_db_lock_across_io.py)
    con.commit()
    # 统计
    pending = con.execute("""
        SELECT COUNT(*) FROM news_raw n
        LEFT JOIN news_local l ON l.news_id = n.id
        WHERE l.id IS NULL OR l.status = 'fail'""").fetchone()[0]
    done = con.execute("SELECT COUNT(*) FROM news_local WHERE status='done'").fetchone()[0]
    con.close()
    return {"analyzed": analyzed, "failed": failed, "pending": pending, "done": done}


def progress() -> dict:
    """分析进度"""
    db_path = BASE / "data" / "macro.db"
    if not db_path.exists():
        return {"pending": 0, "done": 0, "fail": 0, "cloud_done": 0,
                "cloud_pending": 0, "total_raw": 0}
    con = _connect(db_path)
    try:
        ensure_tables(con)
        pending = con.execute("""
            SELECT COUNT(*) FROM news_raw n
            LEFT JOIN news_local l ON l.news_id = n.id
            WHERE l.id IS NULL OR l.status = 'fail'""").fetchone()[0]
        done = con.execute("SELECT COUNT(*) FROM news_local WHERE status='done'").fetchone()[0]
        fail = con.execute("SELECT COUNT(*) FROM news_local WHERE status='fail'").fetchone()[0]
        cloud_done = con.execute("SELECT COUNT(*) FROM news_cloud WHERE status='done'").fetchone()[0]
        total_raw = con.execute("SELECT COUNT(*) FROM news_raw").fetchone()[0]
        cloud_pending = con.execute("""
            SELECT COUNT(*) FROM news_local l
            LEFT JOIN news_cloud c ON c.news_id = l.news_id
            WHERE l.status='done' AND l.level >= 3
            AND (c.id IS NULL OR c.status = 'fail')""").fetchone()[0]
    except sqlite3.Error:
        pending = done = fail = cloud_done = total_raw = cloud_pending = 0
    finally:
        con.close()
    return {"pending": pending, "done": done, "fail": fail,
            "cloud_done": cloud_done, "cloud_pending": cloud_pending,
            "total_raw": total_raw}


def main():
    import argparse
    ap = argparse.ArgumentParser(description="本地AI新闻分析(D1-28 N2)")
    ap.add_argument("--batch", type=int, default=5)
    ap.add_argument("--progress", action="store_true")
    a = ap.parse_args()
    if a.progress:
        print(json.dumps(progress(), ensure_ascii=False))
        return 0
    r = analyze_batch(a.batch)
    print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())


def get_cloud_config() -> dict:
    """读云端AI配置 — 直读app.db(同get_ai_config轻量模式)"""
    defaults = {"ai_cloud_base_url": "", "ai_cloud_model": "",
                "ai_cloud_api_key": "", "ai_cloud_enabled": "0"}
    try:
        import sqlite3 as _sq
        con = _sq.connect(f"file:{ROOT / 'data' / 'app.db'}?mode=ro", uri=True)
        for row in con.execute(
                "SELECT skey, value FROM app_settings WHERE skey LIKE 'ai_cloud_%'"):
            defaults[row[0]] = row[1]
        con.close()
    except Exception:                                     # noqa: BLE001
        pass
    return {"base_url": defaults["ai_cloud_base_url"],
            "model": defaults["ai_cloud_model"],
            "api_key": defaults["ai_cloud_api_key"],
            "enabled": defaults["ai_cloud_enabled"] == "1"}


def analyze_cloud_batch(batch_size: int = 5, cfg: dict = None,
                         db_path=None) -> dict:
    """N3: 云端二次分析 — 仅L3+本地分析过的, 控成本;
    输入=新闻+本地AI结果, 输出可修正等级; 成品库以云端为准
    cfg/db_path可选参数供测试注入(生产走默认模块级)"""
    import ai_client
    if _is_paused():
        return {"analyzed": 0, "msg": "已暂停"}
    cfg = cfg or get_cloud_config()
    if not cfg["enabled"] or not cfg["base_url"] or not cfg["model"]:
        return {"analyzed": 0, "msg": "云端AI未配置或未启用"}
    db_path = db_path or BASE / "data" / "macro.db"
    con = _connect(db_path)
    ensure_tables(con)
    # 取L3+且有本地done分析、无cloud记录的
    rows = con.execute("""
        SELECT l.news_id, l.id, n.title, COALESCE(n.content,''),
               n.pub_time, l.level, l.type, l.impact, l.direction
        FROM news_local l
        JOIN news_raw n ON n.id = l.news_id
        LEFT JOIN news_cloud c ON c.news_id = l.news_id
        WHERE l.status='done' AND l.level >= 3
        AND (c.id IS NULL OR c.status = 'fail')
        ORDER BY l.level DESC, n.pub_time DESC LIMIT ?""", (batch_size,)).fetchall()
    if not rows:
        con.close()
        return {"analyzed": 0, "msg": "无待云端分析(L3+)"}
    analyzed, failed = 0, 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for (news_id, local_id, title, content, pub_time,
         l_level, l_type, l_impact, l_direction) in rows:
        local = {"level": l_level, "type": l_type,
                 "impact": l_impact, "direction": l_direction}
        try:
            result = ai_client.analyze_news_cloud(
                cfg["base_url"], cfg["model"], cfg["api_key"],
                title, content[:2000], local, timeout=120)
            analysis_json = json.dumps(result, ensure_ascii=False)
            con.execute("""INSERT INTO news_cloud
                (news_id, local_id, status, level, type, impact, direction,
                 analysis_json, model, analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(news_id) DO UPDATE SET
                status='done', level=excluded.level, type=excluded.type,
                impact=excluded.impact, direction=excluded.direction,
                analysis_json=excluded.analysis_json,
                model=excluded.model, analyzed_at=excluded.analyzed_at""",
                (news_id, local_id, "done", result["level"], result["type"],
                 result["impact"], result["direction"],
                 analysis_json, cfg["model"], now))
            # 成品库以云端结果覆盖(等级可能修正)
            date = pub_time[:10] if pub_time else now[:10]
            existing = con.execute(
                "SELECT id FROM macro_events WHERE title=? AND date=?",
                (title, date)).fetchone()
            if existing:
                con.execute(
                    "UPDATE macro_events SET level=?, type=?, source=?, updated_at=? WHERE id=?",
                    (result["level"], result["type"],
                     f"ai_cloud:{cfg['model']}", now, existing[0]))
            analyzed += 1
        except Exception as e:
            con.execute("""INSERT INTO news_cloud
                (news_id, local_id, status, analysis_json, model, analyzed_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(news_id) DO UPDATE SET
                status='fail', analysis_json=excluded.analysis_json,
                analyzed_at=excluded.analyzed_at""",
                (news_id, local_id, "fail",
                 json.dumps({"error": str(e)[:200]}), cfg["model"], now))
            failed += 1
        con.commit()   # 每分析完一条就提交(同 analyze_batch)
    con.commit()
    pending = con.execute("""
        SELECT COUNT(*) FROM news_local l
        LEFT JOIN news_cloud c ON c.news_id = l.news_id
        WHERE l.status='done' AND l.level >= 3
        AND (c.id IS NULL OR c.status = 'fail')""").fetchone()[0]
    con.close()
    return {"analyzed": analyzed, "failed": failed, "pending": pending}


def level_counts() -> dict:
    """N4: 成品库按等级计数(AI/手工分列)"""
    db_path = BASE / "data" / "macro.db"
    if not db_path.exists():
        return {"ai": {}, "manual": {}}
    con = _connect(db_path)
    try:
        ensure_tables(con)
        out = {"ai": {}, "manual": {}}
        for lv, src, n in con.execute(
                "SELECT level, source LIKE 'ai_%', COUNT(*) FROM macro_events "
                "GROUP BY level, source LIKE 'ai_%'"):
            key = "ai" if src else "manual"
            out[key][str(lv)] = n
    except sqlite3.Error:
        out = {"ai": {}, "manual": {}}
    finally:
        con.close()
    return out


def sync_event_content(path=None) -> int:
    """macro_events内容对齐: content==title(薄回退)且news_raw已有富文本 → 更新。
    事件详情页"内容与标题相同"的治理 — major_news轻量层经refresh(with_content)
    富化后, 已分析过的事件内容同步跟上。幂等(富化后不再命中)。"""
    db_path = Path(path or BASE / "data" / "macro.db")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = _connect(db_path)
    try:
        ensure_tables(con)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        cur = con.execute("""
            UPDATE macro_events SET content = (
                SELECT nr.content FROM news_raw nr
                WHERE nr.title = macro_events.title
                  AND COALESCE(nr.content, '') != ''
                  AND nr.content != nr.title
                LIMIT 1), updated_at = ?
            WHERE content = title AND EXISTS (
                SELECT 1 FROM news_raw nr
                WHERE nr.title = macro_events.title
                  AND COALESCE(nr.content, '') != ''
                  AND nr.content != nr.title)""", (now,))
        n = cur.rowcount
        con.commit()
        return n
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def dedup_events(path=None) -> int:
    """macro_events按(title,date)去重(组内保留最新id=云端覆盖态)。
    根因: 清洗前em【主题】全文与sina纯文本为异题各成事件, 标题清洗后
    收敛同题 → 情绪图同一事件显示多个菱形标记。跨源去重已防新增,
    本函数清存量并挂夜间链自愈。幂等。"""
    db_path = Path(path or BASE / "data" / "macro.db")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = _connect(db_path)
    try:
        ensure_tables(con)
        cur = con.execute(
            "DELETE FROM macro_events WHERE id NOT IN "
            "(SELECT MAX(id) FROM macro_events GROUP BY title, date)")
        n = cur.rowcount
        con.commit()
        return n
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def auto_analyze(local_batch: int = 100, cloud_batch: int = 10) -> dict:
    """N4: 自动分析(夜间链挂载) — 先本地, 后云端L3+
    AI分析批量控制: 20→100/晚(em快讯日增~200, 20/晚会积压饿死新新闻;
    27B口径100条≈17分钟, 夜间窗口可承受)"""
    sync_event_content()                          # 内容对齐(富化后事件详情跟上)
    dedup_events()                                # (title,date)去重(清洗收敛暴露的存量)
    r1 = analyze_batch(local_batch)
    r2 = analyze_cloud_batch(cloud_batch)
    return {"local": r1, "cloud": r2}
