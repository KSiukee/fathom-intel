#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fathom · 本地图形界面（仅标准库）。

启动：双击 启动情报台.vbs（无控制台），或 python gui.py
  - 内置一个本地 HTTP 服务（默认 127.0.0.1:5360）
  - 页面是暖纸色，左栏日期 / 中栏情报卡 / 右栏统计
  - 「抓取」按钮在后台跑 intel.py，跑完自动刷新
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta
from pathlib import Path

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
BUNDLE = Path(getattr(sys, "_MEIPASS", ROOT))
DATA = ROOT / "data"
WEB = BUNDLE / "web"
PORT = 5360
STATE = {"running": False, "started": 0.0, "error": "", "took": 0.0,
         "stage": "", "done": 0, "total": 0}
DEEPEN: dict[str, dict] = {}


def deepen_start(cid: str) -> None:
    if DEEPEN.get(cid, {}).get("running"):
        return
    try:
        import deepen as dv
        data = dv.cached(cid)
        if data:
            DEEPEN[cid] = {"running": False, "error": "", "data": data}
            return
    except Exception:  # noqa: BLE001
        pass
    DEEPEN[cid] = {"running": True, "error": ""}

    def job() -> None:
        try:
            import deepen as dv
            data = dv.deepen(cid)
            DEEPEN[cid] = {"running": False, "error": "",
                           "data": data if not data.get("error") else None,
                           "fatal": data.get("error", "")}
        except Exception as exc:  # noqa: BLE001
            DEEPEN[cid] = {"running": False, "error": f"{type(exc).__name__}: {exc}"}

    threading.Thread(target=job, daemon=True).start()


DEEPEN_URL: dict[str, dict] = {}


def deepen_url_start(url: str, title: str, summary: str) -> str:
    """资讯条目的深挖（按 URL）。返回 key，前端拿它轮询。"""
    import hashlib
    key = "u-" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    if DEEPEN_URL.get(key, {}).get("running"):
        return key
    try:
        import deepen as dv
        hit = dv.cached_url(url)
        if hit:
            DEEPEN_URL[key] = {"running": False, "error": "", "data": hit}
            return key
    except Exception:  # noqa: BLE001
        pass
    DEEPEN_URL[key] = {"running": True, "error": ""}

    def job() -> None:
        try:
            import deepen as dv
            data = dv.deepen_url(url, title, summary)
            if data.get("error"):
                DEEPEN_URL[key] = {"running": False, "error": data["error"], "fatal": data["error"]}
            else:
                DEEPEN_URL[key] = {"running": False, "error": "", "data": data}
        except Exception as exc:  # noqa: BLE001
            DEEPEN_URL[key] = {"running": False, "error": f"{type(exc).__name__}: {exc}"}

    threading.Thread(target=job, daemon=True).start()
    return key


def deepen_url_get(key: str) -> dict:
    st = DEEPEN_URL.get(key) or {}
    if st.get("running"):
        return {"status": "running"}
    if st.get("fatal"):
        return {"status": "error", "error": st["fatal"]}
    if st.get("data"):
        return {"status": "done", "data": st["data"]}
    return {"status": "none"}


def deepen_get(cid: str) -> dict:
    st = DEEPEN.get(cid) or {}
    if st.get("running"):
        return {"status": "running"}
    if st.get("fatal"):
        return {"status": "error", "error": st["fatal"]}
    if st.get("error"):
        return {"status": "error", "error": st["error"]}
    try:
        import deepen as dv
        data = dv.cached(cid)
        if data:
            return {"status": "done", "data": data}
    except Exception:  # noqa: BLE001
        pass
    return {"status": "none"}


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(DATA / "intel.db")


def ensure_defaults() -> None:
    """打包版/新目录首次运行：从包内复制默认信源与标签。"""
    for name in ("sources.json", "topics.json"):
        target = ROOT / name
        if target.exists():
            continue
        src = BUNDLE / name
        if src.exists():
            shutil.copy2(src, target)
    # profiles/ 是目录：只在整目录缺失时复制（用户改过的判读标准绝不被覆盖）
    target_dir = ROOT / "profiles"
    if not target_dir.exists():
        src_dir = BUNDLE / "profiles"
        if src_dir.is_dir():
            try:
                shutil.copytree(src_dir, target_dir)
            except OSError:
                pass


def init_db() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA / "intel.db")
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS digest(day TEXT, cid TEXT, score REAL, payload TEXT,
                                          PRIMARY KEY(day, cid));
        CREATE TABLE IF NOT EXISTS judge(url TEXT PRIMARY KEY, fresh INT, credible INT,
                                         news INT, why TEXT, checked TEXT);
        CREATE TABLE IF NOT EXISTS star(cid TEXT PRIMARY KEY, day TEXT, created TEXT);
        CREATE TABLE IF NOT EXISTS seen(url TEXT PRIMARY KEY, title TEXT, first_seen TEXT);
        CREATE TABLE IF NOT EXISTS archive(day TEXT PRIMARY KEY, at TEXT, reason TEXT);
        CREATE TABLE IF NOT EXISTS archive_exempt(day TEXT PRIMARY KEY, at TEXT);
        """)
        conn.commit()
        # 收藏快照：归档/删除某天之后，收藏的条目还要能看能读（不能只剩一个悬空 cid）
        cols = [r[1] for r in conn.execute("PRAGMA table_info(star)")]
        if "payload" not in cols:
            conn.execute("ALTER TABLE star ADD COLUMN payload TEXT")
            conn.commit()
    finally:
        conn.close()


def query(sql: str, args: tuple = ()) -> list[tuple]:
    conn = db()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def dates() -> list[dict]:
    """日期列表：已归档的不显示（归档页里能看能恢复）。"""
    rows = query("SELECT day, COUNT(*) FROM digest "
                 "WHERE day NOT IN (SELECT day FROM archive) GROUP BY day ORDER BY day DESC")
    out = []
    for d, c in rows:
        out.append({"day": d, "count": c,
                    "backfill": (DATA / "backfill" / f"{d}.json").exists()})
    return out


def digest(day: str | None) -> dict:
    init_db()
    if not day:
        got = (query("SELECT day FROM digest WHERE day NOT IN (SELECT day FROM archive) "
                     "ORDER BY day DESC LIMIT 1")
               or query("SELECT day FROM digest ORDER BY day DESC LIMIT 1"))
        day = got[0][0] if got else ""
    rows = query("SELECT payload FROM digest WHERE day=? ORDER BY score DESC", (day,))
    clusters = [json.loads(p) for (p,) in rows]
    last = {}
    try:
        last = json.loads((DATA / "last_run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    cfg = load_config()
    # 打开界面时也检查一次自动归档（纯 SQL，很快；抓取结束时还会再跑一次）
    try:
        apply_auto_archive(cfg)
    except Exception:  # noqa: BLE001  归档出问题不许影响看新闻
        pass
    today = time.strftime("%Y-%m-%d")
    # 冷却：抓取失败不会写 last_run，别让刷新页面反复触发自动抓取
    try:
        last_try = time.time() - (DATA / ".fetch_at").stat().st_mtime
    except OSError:
        last_try = 1e9
    should_fetch = (bool((cfg.get("fetch") or {}).get("on_open", True))
                    and (last.get("day") != today or not clusters)
                    and last_try > 600)
    arch = archived_days()
    try:
        import intel as _intel
        model_kind = _intel.model_ready_hint(cfg)
    except Exception:  # noqa: BLE001
        model_kind = ""
    return {"day": day, "clusters": clusters, "last_run": last, "model": model_kind,
            "dates": dates(), "stars": star_cids(), "should_fetch": should_fetch,
            "archived": day in arch, "archived_at": (arch.get(day) or {}).get("at", ""),
            "archived_count": len(arch), "stale": day != today}


CONFIG_PATH = ROOT / "config.json"


def seed_config() -> bool:
    """首次启动：没有 config.json 就从 config.example.json 复制一份。

    绿色版解压后直接双击是最自然的动作；不给个模板文件，用户看到的是空信源列表，
    会以为坏了。复制出来的只是模板（key 为空），填不填由用户决定。
    """
    if CONFIG_PATH.exists():
        return False
    example = ROOT / "config.example.json"
    if not example.exists():
        return False
    try:
        CONFIG_PATH.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        return True
    except OSError:
        return False


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def detect_models(api_key: str = "", base_url: str = "") -> dict:
    """列端点可用模型（GET /v1/models）。key/base 为空或是掩码时，用配置里的。

    前端「检测」按钮和 DS Key 输入框失焦都会调它；返回 {ok, models, default, error}。
    """
    import intel
    cfg = load_config()
    key = (api_key or "").strip()
    base = (base_url or "").strip()
    if (not key) or key.startswith("****"):
        cfg_key, cfg_base = intel.load_search_key(cfg)
        # 只有"用配置里的端点"才允许回退到配置里的 key。
        # 否则调用者随便给个 base_url 就能把真 key 发送到任意主机。
        same_endpoint = (not base) or (base.rstrip("/") == (cfg_base or "").rstrip("/"))
        if same_endpoint and (not key or key.startswith("****")):
            key = cfg_key
        base = base or cfg_base
    base = (base or "https://api.deepseek.com").rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    if not key:
        return {"ok": False, "error": "没有 API key", "models": []}
    req = urllib.request.Request(base + "/models",
                                 headers={"Authorization": "Bearer " + key,
                                          "User-Agent": "Fathom"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "models": []}
    models = sorted(m["id"] for m in (data.get("data") or [])
                    if isinstance(m, dict) and m.get("id"))
    want = (cfg.get("deepseek") or {}).get("model") or ""
    return {"ok": True, "models": models,
            "default": want if want in models else (models[0] if models else ""),
            "error": ""}


def public_settings() -> dict:
    cfg = load_config()
    ds = dict(cfg.get("deepseek", {}))
    key = ds.get("api_key") or ""
    if not key:
        try:
            import intel
            key, _ = intel.load_search_key(cfg)
        except Exception:  # noqa: BLE001
            key = ""
    ds["api_key"] = ("****" + key[-4:]) if len(key) > 8 else ("****" if key else "")
    cfg["deepseek"] = ds
    # 前端只用 translate 的 batch，不需要 base_url/api_key；顺手掩掉（原来 sk-local 是明文，
    # 但用户把 translate 指向云端时就会变成真 key）。
    tr = dict(cfg.get("translate", {}))
    if tr.get("api_key"):
        tr["api_key"] = "****"
    cfg["translate"] = tr
    moss = dict(cfg.get("moss") or {})
    if moss.get("api_key"):
        moss["api_key"] = "****"
    cfg["moss"] = moss
    # 这两处也会被 load_search_key / judge 当真 key 用，之前漏掩了
    srch = dict(cfg.get("search") or {})
    if srch.get("api_key"):
        srch["api_key"] = "****"
    cfg["search"] = srch
    judge = dict(cfg.get("judge") or {})
    jllm = dict(judge.get("llm") or {})
    if jllm.get("api_key"):
        jllm["api_key"] = "****"
    if jllm:
        judge["llm"] = jllm
    cfg["judge"] = judge
    arc = dict(cfg.get("archive") or {})
    cfg["archive"] = arc
    cfg["archive"]["cutoff"] = auto_archive_cutoff(cfg)
    try:
        import intel as _intel
        cfg["_key_source"] = _intel.key_source(cfg)
        _intel.set_proxy((cfg.get("network") or {}).get("proxy") or "")
        cfg["_proxy"] = _intel.proxy_status()
    except Exception:  # noqa: BLE001
        cfg["_key_source"] = ""
        cfg["_proxy"] = {}
    cfg["_local_alive"] = local_alive()
    return cfg


def merge_settings(body: dict) -> dict:
    cfg = load_config()
    # papers / newssearch 是 0.32/0.39 新加的设置；漏在白名单外会导致「改了没保存」——
    # 论文的自动翻译开关就一直存不进去（每次读回默认值）。
    for section in ("deepseek", "local_model", "judge", "online_llm", "dedupe", "moss",
                    "archive", "network", "papers", "newssearch", "deepen"):
        incoming = body.get(section)
        if not isinstance(incoming, dict):
            continue
        cur = cfg.setdefault(section, {})
        for k, v in incoming.items():
            if k == "api_key" and (not v or str(v).startswith("****")):
                continue  # 掩码/空 = 不改
            cur[k] = v
    # 批次：judge/translate 的 batch 单独收，夹在 0~200（0 = 全部一次）。
    # judge 上面那轮已原样写进过，这里统一覆盖成校验后的值。
    for section in ("judge", "translate"):
        incoming = body.get(section)
        if not isinstance(incoming, dict) or "batch" not in incoming:
            continue
        try:
            val = int(incoming["batch"])
        except (TypeError, ValueError):
            continue
        cfg.setdefault(section, {})["batch"] = max(0, min(200, val))
    dp = cfg.get("deepen")
    if isinstance(dp, dict) and "cloud_fallback" in dp:
        dp["cloud_fallback"] = bool(dp["cloud_fallback"])
    pp = cfg.get("papers")
    if isinstance(pp, dict):
        if "auto_abstract" in pp:
            pp["auto_abstract"] = bool(pp["auto_abstract"])
        cats = pp.get("categories")
        if isinstance(cats, list):
            pp["categories"] = [str(x).strip()[:24] for x in cats if str(x).strip()][:12]
        try:
            pp["max"] = max(5, min(60, int(pp.get("max") or 25)))
        except (TypeError, ValueError):
            pp["max"] = 25
        pp["mailto"] = str(pp.get("mailto") or "").strip()[:80]
    nn = cfg.get("newssearch")
    if isinstance(nn, dict) and "mode" in nn:
        nn["mode"] = nn["mode"] if str(nn.get("mode")) in ("smart", "plain") else "smart"
    if isinstance(nn, dict) and "images" in nn:
        nn["images"] = bool(nn["images"])
    if isinstance(nn, dict) and isinstance(nn.get("topics"), list):
        clean = []
        for item in nn["topics"][:12]:          # 最多 12 个标签：每个都要花一次搜索
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                query = str(item.get("query") or "").strip()
            elif isinstance(item, str) and "=" in item:
                name, query = [x.strip() for x in item.split("=", 1)]
            else:
                continue
            if name and query:
                clean.append({"name": name[:12], "query": query[:160]})
        nn["topics"] = clean
    arc = cfg.setdefault("archive", {})
    if str(arc.get("mode")) not in ("off", "monthly", "days"):
        arc["mode"] = "off"
    try:
        arc["days"] = max(1, min(3650, int(arc.get("days") or 90)))
    except (TypeError, ValueError):
        arc["days"] = 90
    save_config(cfg)
    # 只有"跟着本地端口走"的配置才同步端口与关思考；
    # 指向云端时不许被覆盖（否则用户一按保存，云端端点就被改回本地，白配）。
    lm = cfg.get("local_model", {})
    tr = cfg.setdefault("translate", {})
    cur = (tr.get("base_url") or "")
    tracking_local = ("127.0.0.1" in cur) or ("localhost" in cur) or not cur
    if tracking_local:
        if lm.get("port"):
            tr["base_url"] = f"http://127.0.0.1:{lm['port']}/v1"
        if "no_think" in lm:
            tr["no_think"] = bool(lm["no_think"])
    save_config(cfg)
    return cfg


def local_alive() -> bool:
    """0.3s TCP 探测（只探一次），避免设置页被 2s×2 的 HTTP 超时拖住。"""
    import socket
    cfg = load_config()
    base = cfg.get("translate", {}).get("base_url", "")
    port = 8099
    try:
        parsed = urllib.parse.urlparse(base)
        if parsed.port:
            port = parsed.port
    except ValueError:
        pass
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.05):
            return True
    except OSError:
        return False


def test_settings(target: str) -> dict:
    import time as _t
    cfg = load_config()
    ds = cfg.get("deepseek", {})
    import intel
    key, base = intel.load_search_key(cfg)
    base = base.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    if target == "search":
        if not key:
            return {"ok": False, "error": "没有填 API key"}
        t0 = _t.time()
        try:
            data = intel.http_post_json(base + "/v1/tools/search",
                                        {"query": "DeepSeek Harness", "count": 1, "need_content": True},
                                        {"Authorization": "Bearer " + key}, 25)
            n = len(data.get("results", []))
            return {"ok": True, "ms": int((_t.time() - t0) * 1000), "detail": f"搜索通了，返回 {n} 条"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if target == "chat":
        if not key:
            return {"ok": False, "error": "没有填 API key"}
        t0 = _t.time()
        try:
            body = {"model": ds.get("model") or "deepseek-chat", "max_tokens": 8,
                    "messages": [{"role": "user", "content": "只回复 OK"}]}
            data = intel.http_post_json(base + "/v1/chat/completions", body,
                                        {"Authorization": "Bearer " + key}, 40)
            reply = data["choices"][0]["message"]["content"].strip()
            return {"ok": True, "ms": int((_t.time() - t0) * 1000), "detail": f"模型回复：{reply[:40]}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if target == "local":
        import urllib.request
        base_url = cfg.get("translate", {}).get("base_url", "")
        t0 = _t.time()
        try:
            with urllib.request.urlopen(base_url.rstrip("/") + "/models", timeout=5) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            name = (data.get("data") or [{}])[0].get("id", "")
            return {"ok": True, "ms": int((_t.time() - t0) * 1000), "detail": f"本地模型在跑：{name}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": False, "error": "未知测试目标"}


ASK_DIR = DATA / "ask"


def ask_history(cid: str) -> list[dict]:
    import intel
    cid = intel.safe_cid(cid)
    if not cid:
        return []
    path = ASK_DIR / f"{cid}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("history", [])
    except (OSError, ValueError):
        return []


def ask_save(cid: str, history: list[dict]) -> None:
    ASK_DIR.mkdir(parents=True, exist_ok=True)
    (ASK_DIR / f"{cid}.json").write_text(
        json.dumps({"cid": cid, "history": history[-30:]}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def star_conn() -> sqlite3.Connection:
    conn = db()
    conn.execute("CREATE TABLE IF NOT EXISTS star(cid TEXT PRIMARY KEY, day TEXT, created TEXT)")
    return conn


def _snapshot_payload(conn: sqlite3.Connection, cid: str) -> str:
    """收藏那一刻把条目内容存一份，之后那天的 digest 被删也不影响收藏。"""
    try:
        row = conn.execute(
            "SELECT payload FROM digest WHERE cid=? ORDER BY day DESC LIMIT 1", (cid,)).fetchone()
        return row[0] if row else ""
    except sqlite3.Error:
        return ""


def star_toggle(cid: str, day: str = "") -> bool:
    conn = star_conn()
    try:
        row = conn.execute("SELECT cid FROM star WHERE cid=?", (cid,)).fetchone()
        if row:
            conn.execute("DELETE FROM star WHERE cid=?", (cid,))
            conn.commit()
            return False
        conn.execute("INSERT INTO star(cid,day,created,payload) VALUES(?,?,?,?)",
                     (cid, day, json.dumps(time.time()), _snapshot_payload(conn, cid)))
        conn.commit()
        return True
    finally:
        conn.close()


def star_cids() -> list[str]:
    conn = star_conn()
    try:
        return [r[0] for r in conn.execute("SELECT cid FROM star ORDER BY created DESC")]
    finally:
        conn.close()


def starred_clusters() -> list[dict]:
    conn = star_conn()
    try:
        # 优先用收藏自带的快照；老收藏没快照就回 digest 补一次并写回
        rows = conn.execute("SELECT cid, payload FROM star ORDER BY created DESC").fetchall()
        out = []
        for cid, snap in rows:
            if not snap:
                snap = _snapshot_payload(conn, cid)
                if snap:
                    conn.execute("UPDATE star SET payload=? WHERE cid=?", (snap, cid))
                    conn.commit()
            if snap:
                try:
                    out.append(json.loads(snap))
                except ValueError:
                    pass
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------- 归档
# 语义：归档 = 打标记 + 从日期列表隐藏（**不搬数据、不省空间**）。
# 彻底删除才是真删，而且收藏的快照不受影响。

def archived_days() -> dict[str, dict]:
    rows = query("SELECT day, at, reason FROM archive")
    return {d: {"at": at or "", "reason": r or ""} for d, at, r in rows}


def archive_days(days: list[str], reason: str = "手动") -> int:
    if not days:
        return 0
    conn = db()
    try:
        at = time.strftime("%Y-%m-%d %H:%M:%S")
        n = 0
        for d in days:
            cur = conn.execute("INSERT OR IGNORE INTO archive(day,at,reason) VALUES(?,?,?)",
                               (d, at, reason))
            n += cur.rowcount if cur.rowcount > 0 else 0
        conn.commit()
        return n
    finally:
        conn.close()


def unarchive_days(days: list[str]) -> int:
    """恢复这些天，并**记一条豁免**——否则下一次 /api/digest 的自动归档会立刻又把它收回去。"""
    if not days:
        return 0
    conn = db()
    try:
        n = 0
        at = time.strftime("%Y-%m-%d %H:%M:%S")
        for d in days:
            n += conn.execute("DELETE FROM archive WHERE day=?", (d,)).rowcount
            conn.execute("INSERT OR IGNORE INTO archive_exempt(day,at) VALUES(?,?)", (d, at))
        conn.commit()
        return n
    finally:
        conn.close()


def purge_days(days: list[str]) -> dict:
    """彻底删除这些天的 digest。收藏的快照在 star 表里，不受影响。

    ⚠️ 老收藏可能是 `payload IS NULL`（payload 列是后加的）。删 digest 前必须**先补快照**，
    否则删完就永远补不回来，收藏变幽灵，而 `kept_stars` 还会报"保留了 N 条"。
    """
    if not days:
        return {"ok": True, "days": 0, "items": 0, "kept_stars": 0}
    conn = db()
    try:
        total = 0
        kept = 0
        for d in days:
            cids = [r[0] for r in conn.execute("SELECT cid FROM digest WHERE day=?", (d,))]
            if cids:
                marks = ",".join("?" * len(cids))
                # ① 先给缺快照的收藏补上（趁 digest 还在），② 只数**补完仍可读**的那部分
                conn.execute(
                    "UPDATE star SET payload=(SELECT payload FROM digest "
                    "WHERE digest.cid=star.cid ORDER BY digest.day DESC LIMIT 1) "
                    "WHERE (payload IS NULL OR payload='') AND cid IN (" + marks + ")", cids)
                kept += conn.execute(
                    "SELECT COUNT(*) FROM star WHERE cid IN (" + marks + ") "
                    "AND payload IS NOT NULL AND payload!=''", cids).fetchone()[0]
            total += conn.execute("DELETE FROM digest WHERE day=?", (d,)).rowcount
            conn.execute("DELETE FROM archive WHERE day=?", (d,))
        conn.commit()
        return {"ok": True, "days": len(days), "items": total, "kept_stars": kept}
    finally:
        conn.close()


def calendar_days() -> list[dict]:
    """日历用：每一天 + 组数 + 收藏数 + 是否补抓 + 是否归档。一次给全，前端自己翻月。"""
    arch = archived_days()
    rows = query("SELECT day, COUNT(*) FROM digest GROUP BY day ORDER BY day DESC")
    star_by_day = {d: c for d, c in query(
        "SELECT day, COUNT(*) FROM star WHERE day != '' GROUP BY day")}
    out = []
    for d, c in rows:
        out.append({
            "day": d, "count": c,
            "stars": star_by_day.get(d, 0),
            "backfill": (DATA / "backfill" / f"{d}.json").exists(),
            "archived": d in arch,
            "archived_at": (arch.get(d) or {}).get("at", ""),
        })
    return out


def auto_archive_cutoff(cfg: dict) -> str:
    """按设置算出"这条线以前的日子该归档"，返回截止日（含）。空串 = 不归档。"""
    arc = cfg.get("archive") or {}
    mode = str(arc.get("mode") or "off").lower()
    if mode == "monthly":
        first = datetime.now().replace(day=1)
        return (first - timedelta(days=1)).strftime("%Y-%m-%d")
    if mode == "days":
        try:
            n = int(arc.get("days") or 90)
        except (TypeError, ValueError):
            n = 90
        n = max(1, min(3650, n))
        return (datetime.now() - timedelta(days=n)).strftime("%Y-%m-%d")
    return ""


def apply_auto_archive(cfg: dict | None = None) -> int:
    """抓取后/打开时各跑一次；纯 SQL，很快。"""
    cfg = cfg if cfg is not None else load_config()
    cutoff = auto_archive_cutoff(cfg)
    if not cutoff:
        return 0
    days = [d for (d,) in query(
        "SELECT DISTINCT day FROM digest WHERE day <= ? "
        "AND day NOT IN (SELECT day FROM archive) "
        "AND day NOT IN (SELECT day FROM archive_exempt)",   # 手动恢复过的别再自动归档
        (cutoff,))]
    if not days:
        return 0
    n = archive_days(days, reason=f"自动（{(cfg.get('archive') or {}).get('mode')}）")
    if n:
        print(f"[archive] 自动归档 {n} 天（截止 {cutoff}）")
    return n


def ask_article(cid: str, question: str) -> dict:
    """问这篇：多路搜索补料 + 多轮历史 + 开思考，答案与来源落盘。"""
    import time as _t
    import intel
    import deepen as dv
    t0 = _t.time()
    cfg = load_config()
    item = dv.load_item(cid)
    if not item:
        return {"ok": False, "error": "找不到这条资讯"}

    sources: list[dict] = []
    seen: set[str] = set()

    def add(src: dict) -> None:
        url = src.get("url") or ""
        if not url or url in seen:
            return
        seen.add(url)
        sources.append({"title": src.get("title") or url, "url": url,
                        "content": (src.get("content") or "")[:1400]})

    cached = dv.cached(cid) or {}
    for src in cached.get("sources") or []:
        add(src)

    queries = []
    title = (item.get("title_zh") or item.get("title") or "").strip()
    if title:
        queries.append(title[:60])
    q_short = re.sub(r"\s+", " ", question).strip()[:60]
    if q_short and q_short != title:
        queries.append(q_short)
    for q in queries[:2]:
        for src in dv.search_context(item, cfg, q) or []:
            add(src)
    if not sources:
        for l in (item.get("links") or [])[:5]:
            add({"title": l.get("title") or "", "url": l.get("url") or "", "content": ""})

    parts = [
        "标题：" + title,
        "原文标题：" + (item.get("title") or ""),
        "摘要：" + (item.get("summary_zh") or item.get("summary") or ""),
    ]
    for i, src in enumerate(sources[:8], 1):
        parts.append(f"[{i}] {src['title']}\n{src['content']}\nURL: {src['url']}")

    system = (
        "你是资讯研究助理。只根据下面提供的资料回答，不要编造；资料里没有的就明确说“资料里没有找到”。\n"
        "如果问题涉及数字计算，先把单位（万/亿/万亿）换算成数字再算，写出算式。\n"
        "回答时在关键句后标来源编号，如 [2]；区分哪些是资料说的、哪些是你的推断。\n\n"
        + "\n\n".join(parts)
    )
    history = ask_history(cid)
    messages = [{"role": "system", "content": system}]
    for h in history[-6:]:
        messages.append({"role": "user", "content": h.get("q", "")})
        messages.append({"role": "assistant", "content": h.get("a", "")})
    messages.append({"role": "user", "content": question})

    tr = dict(intel.llm_endpoint(cfg, "ask"))
    tr["no_think"] = False
    answer = intel.llm_messages(messages, tr, max_tokens=6000, timeout=600, kind="ask")
    via = "local"
    if not answer:
        # 思考把 token 吃光时 content 会是空的：退回关思考再答一次
        tr_fast = dict(tr, no_think=True)
        answer = intel.llm_messages(messages, tr_fast, max_tokens=2000, timeout=400, kind="ask")
    if not answer:
        online = intel.online_endpoint(cfg)
        if online:
            online = dict(online, timeout=300)
            answer = intel.llm_messages(messages, online, max_tokens=4000, timeout=300, kind="ask")
            if answer:
                via = "online"
    if not answer:
        return {"ok": False, "error": "模型没有返回内容（本地/云端都没成）"}

    entry = {"q": question, "a": answer,
             "sources": [{"title": x["title"], "url": x["url"]} for x in sources[:8]],
             "t": round(_t.time() - t0, 1)}
    history.append(entry)
    ask_save(cid, history)
    return {"ok": True, "answer": answer, "sources": entry["sources"],
            "took": entry["t"], "turns": len(history), "via": via}


TOPICS_PATH = ROOT / "topics.json"
ONBOARD_PATH = DATA / "onboarded.json"


def onboarding_needed() -> bool:
    """已 dismiss、已有 last_run、或库里已有条目 → 都不算首次。"""
    if ONBOARD_PATH.exists() or (DATA / "last_run.json").exists():
        return False
    try:
        conn = sqlite3.connect(DATA / "intel.db")
        try:
            n = conn.execute("SELECT COUNT(*) FROM digest").fetchone()[0]
        finally:
            conn.close()
        if n:
            return False
    except sqlite3.Error:
        pass
    return True
ASSIST_PATH = DATA / "assistant.json"


def load_config_sources() -> list[dict]:
    try:
        return json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def load_topics() -> dict:
    try:
        return json.loads(TOPICS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"categories": []}


def save_topics(data: dict) -> None:
    TOPICS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_sources() -> list[dict]:
    try:
        data = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def assistant_history() -> list[dict]:
    try:
        return json.loads(ASSIST_PATH.read_text(encoding="utf-8")).get("history", [])
    except (OSError, ValueError):
        return []


def assistant_save(history: list[dict]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    ASSIST_PATH.write_text(json.dumps({"history": history[-40:]}, ensure_ascii=False, indent=2),
                           encoding="utf-8")


def _assistant_ask(prompt: str, cfg: dict) -> tuple[str, str]:
    """一次路由调用：先按用途选端点，失败再退回云端一次。"""
    import intel
    tr = dict(intel.llm_endpoint(cfg, "assistant"))
    tr["no_think"] = True
    text = intel.llm_text(prompt, tr, max_tokens=700, timeout=90, kind="assistant")
    if text:
        return text, ("online" if intel.is_deepseek(tr.get("base_url", ""),
                                                    tr.get("model", "")) else "local")
    if cfg.get("online_llm", {}).get("fallback", True):
        key, base = intel.load_search_key(cfg)
        if key:
            base = base.rstrip("/")
            if not base.endswith("/v1"):
                base += "/v1"
            online = {"base_url": base,
                      "model": cfg.get("deepseek", {}).get("model") or "deepseek-flash",
                      "api_key": key, "timeout": 90, "no_think": True}
            text = intel.llm_text(prompt, online, max_tokens=700, timeout=90, kind="assistant")
            if text:
                return text, "online"
    return "", "none"


def assistant_chat(message: str) -> dict:
    """助手：一次路由 → 调工具 → 回执（工具层见 agent.py）。"""
    import agent
    cfg = load_config()
    out = agent.run(message, cfg, ask=_assistant_ask)
    history = assistant_history()
    history.append({"q": message, "reply": out.get("say") or "",
                    "tool": out.get("tool") or "", "args": out.get("args") or {},
                    "level": out.get("level") or "", "via": out.get("via") or "",
                    "cost": out.get("cost") or 0})
    assistant_save(history)
    out["topics"] = load_topics()
    out["sources"] = load_sources()
    return out


MAX_RUN_SECONDS = 1800      # 一轮抓取的硬上限：超过就认为卡死，强制解锁


def mark_fetch_started() -> None:
    """记"这一轮真的开始了"。自动补抓的 10 分钟冷却看它——被占让路时不该刷新。"""
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        (DATA / ".fetch_at").write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass


def guard_stuck_run() -> None:
    """给 STATE["running"] 一个服务端兜底。

    原来它只能靠 run_pipeline 的 finally 清；那种路径一旦走不到（端点接了连接慢慢吐字节，
    `urlopen(timeout=)` 只管单次 socket 读写），线程永远不返回 → running 永久为真 →
    之后点抓取全被拒、助手永远回"已经在抓了"，只能杀进程。
    """
    if not STATE.get("running"):
        return
    started = STATE.get("started") or 0
    if started and (time.time() - started) > MAX_RUN_SECONDS:
        STATE["error"] = (STATE.get("error")
                          or f"抓取超过 {MAX_RUN_SECONDS // 60} 分钟，已强制解锁")
        STATE["running"] = False


def status() -> dict:
    last = {}
    try:
        last = json.loads((DATA / "last_run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    guard_stuck_run()
    return {"running": STATE["running"], "started": STATE["started"],
            "error": STATE["error"], "took": STATE["took"],
            "busy": STATE.get("busy", False),
            "stage": STATE.get("stage", ""), "done": STATE.get("done", 0),
            "total": STATE.get("total", 0),
            "llm": STATE.get("llm", ""), "last_run": last}


def _local_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def source_host(name: str) -> str:
    """源名 → 域名（冷却表是按域名存的）。"""
    try:
        raw = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else (raw.get("sources") or [])
    except (OSError, ValueError):
        return ""
    import intel as _intel
    for s in items:
        if s.get("name") == name:
            return _intel.host_of(str(s.get("url") or ""))
    return ""


def health_info() -> dict:
    """每个源当前状态：成功条数 / 失败原因 / 还在冷却多久（分钟）。"""
    try:
        last = json.loads((DATA / "last_run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    try:
        import intel as _intel
        cd = _intel.load_cooldown()
    except Exception:  # noqa: BLE001
        cd = {}
    out = []
    for h in last.get("health") or []:
        name = str(h.get("name") or "")
        st = str(h.get("state") or "")
        host = source_host(name)
        left = 0
        if host and host in cd:
            try:
                import intel as _intel
                left = int(_intel.cooldown_left(cd, host))
            except Exception:  # noqa: BLE001
                left = 0
        out.append({"name": name, "state": st, "ok": not ("失败" in st or "未知" in st),
                    "host": host, "cool_min": round(left / 60) if left else 0})
    return {"sources": out}

def about_info() -> dict:
    """关于页：版本 + 每条能力现在走本地还是在线 + 路径 + 机器。"""
    import platform as _pf
    import version as _v

    cfg = load_config()
    tr = cfg.get("translate") or {}
    base = str(tr.get("base_url") or "")
    tr_local = _local_url(base)
    tr_host = (urllib.parse.urlsplit(base).hostname or base or "未配置") if base else "未配置"

    lm = cfg.get("local_model") or {}
    port = int(lm.get("port") or 8099)
    alive = False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=0.8) as r:
            alive = r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        alive = False

    ol = cfg.get("online_llm") or {}
    # 深挖到底走本地还是在线：按**真实端点**判。
    # 以前只看 online_llm 标志 —— 标志开着但 deepseek.api_key 是空的，
    # 实际早就在走本地了，关于页却写「在线 LLM」。
    try:
        import intel as _intel      # gui 顶部没导 intel，都是函数内延迟导入
        _dep = _intel.llm_endpoint(cfg, "deepen")
        _deepen_local = _intel._local_url(_dep.get("base_url") or "")
        _m = re.search(r":(\d{2,5})", _dep.get("base_url") or "")
        _deepen_port = int(_m.group(1)) if _m else port
    except Exception:  # noqa: BLE001
        _deepen_local, _deepen_port = False, port
    deepen_online = not _deepen_local

    moss = cfg.get("moss") or {}
    tts_mode, tts_detail = "cloud", ""
    voice = str(moss.get("voice_id") or "")
    try:
        import localtts
        ok, why = localtts.available(cfg)
    except Exception:  # noqa: BLE001
        ok, why = False, "本地语音模块不可用"
    if moss.get("offline") and ok:
        tts_mode = "local"
        tts_detail = f"本地 sherpa-onnx · {localtts.VOICE_DIR.name}"
    elif moss.get("offline"):
        tts_detail = f"云端 MOSS（离线已开但不可用：{why}）"
    else:
        tts_detail = f"云端 MOSS · 音色 {voice[:8]}…" if voice else "云端 MOSS（未选音色）"

    try:
        srcs = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
        src_list = srcs if isinstance(srcs, list) else (srcs.get("sources") or [])
        src_on = sum(1 for x in src_list if x.get("on", True))
    except (OSError, ValueError):
        src_on = 0

    try:
        import sysinfo
        hw = sysinfo.probe()
    except Exception:  # noqa: BLE001
        hw = {}

    return {
        "version": getattr(_v, "VERSION", "?"),
        "python": _pf.python_version(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "root": str(ROOT),
        "data": str(DATA),
        "config": str(ROOT / "config.json"),
        "system": hw,
        "routes": [
            {"k": "推理 · 翻译", "local": tr_local,
             "v": (f"本地 127.0.0.1:{port}" + ("（在跑）" if alive else "（未起）")) if tr_local
                  else f"云端 {tr_host}"},
            {"k": "推理 · 判别", "local": tr_local,
             "v": (f"本地 127.0.0.1:{port}") if tr_local else f"云端 {tr_host}"},
            {"k": "深挖简报", "local": _deepen_local,
             "v": (f"本地 127.0.0.1:{_deepen_port}" + ("（在跑）" if alive else "（未起）"))
                  if _deepen_local else "在线 LLM"},
            {"k": "朗读 TTS", "local": tts_mode == "local", "v": tts_detail},
            {"k": "抓取信源", "local": False, "v": f"在线 · 启用 {src_on} 个信源"},
            {"k": "搜索补料", "local": False, "v": "在线 DeepSeek 搜索"},
        ],
    }


def ensure_llm() -> str:
    """确保本地翻译服务在跑；没跑就按 config.local_model 拉起来。返回一句状态。"""
    import urllib.request
    import urllib.error

    def alive() -> bool:
        # 端口必须跟"要拉起的那个"一致：原来硬编码 8081、启动却用配置里的 8099，
        # 本地模式下每轮都会以为没起、再拉一个模型起来并空等 90 秒。
        try:
            cfg0 = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            tr0 = (cfg0.get("translate") or {}).get("base_url") or ""
            m0 = re.search(r":(\d{2,5})", str(tr0))
            # 优先用 translate 端点的端口：端点可能不是 llama-server（比如 Strata），
            # 拿 local_model.port 去探会对错地方
            port0 = int(m0.group(1)) if m0 else int((cfg0.get("local_model") or {}).get("port") or 8099)
        except (OSError, ValueError, TypeError):
            port0 = 8099
        for cand in {port0, 8081}:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cand}/v1/models", timeout=2) as r:
                    if r.status == 200:
                        return True
            except (urllib.error.URLError, OSError):
                continue
        return False

    if alive():
        return "翻译服务已在运行"
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        lm = cfg.get("local_model", {})
        if not lm.get("auto_start", True):
            return "本地自动拉起已关闭（走云端）"
        exe, model = lm.get("exe"), lm.get("model")
        if not exe or not model or not Path(exe).exists() or not Path(model).exists():
            return "未配置本地模型（跳过翻译）"
        flags = 0
        if sys.platform == "win32":
            flags = 0x08000000  # CREATE_NO_WINDOW，别弹黑框
        args = [exe, "-m", model, "-c", str(lm.get("ctx", 4096)),
                "-ngl", str(lm.get("ngl", 99)), "--host", "127.0.0.1",
                "--port", str(lm.get("port", 8099)), "--jinja", "-np", "1"]
        if lm.get("kv_type"):
            args += ["-ctk", str(lm["kv_type"]), "-ctv", str(lm["kv_type"])]
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
        for _ in range(60):
            time.sleep(1.5)
            if alive():
                return "已拉起本地翻译服务"
        return "翻译服务启动超时（本轮不翻译）"
    except Exception as exc:  # noqa: BLE001
        return f"翻译服务启动失败：{type(exc).__name__}"


def run_pipeline(category: str = "") -> None:
    if STATE["running"]:
        return
    STATE.update(running=True, started=time.time(), error="", took=0.0,
                 stage="", done=0, total=0, busy=False, note="")
    try:
        try:
            ONBOARD_PATH.parent.mkdir(parents=True, exist_ok=True)
            ONBOARD_PATH.write_text('{"done": true}', encoding="utf-8")
        except OSError:
            pass
        if not load_config_sources():
            STATE["error"] = "没有信源：先在设置里加 RSS，或恢复 sources.json"
            return
        # 端点指云端时**不要**去拉本地模型：白等几分钟、白占十几 GB 显存。
        # 本地端点也**不要同步等**——以前 ensure_llm() 会阻塞到模型加载完（最长 90s），
        # 抓源干等着。现在改成：后台唤醒 + 并发抓源，判读/翻译前再等（intel.wait_warm）。
        _tr_base = (load_config().get("translate") or {}).get("base_url", "")
        if ("127.0.0.1" in _tr_base) or ("localhost" in _tr_base):
            import intel as _intel
            cfg_now = load_config()
            _intel.warm_llm_async(cfg_now)

            def _wake() -> None:
                try:
                    STATE["llm"] = ensure_llm()
                except Exception as exc:  # noqa: BLE001
                    STATE["llm"] = f"唤醒失败：{type(exc).__name__}"

            threading.Thread(target=_wake, daemon=True).start()
            STATE["llm"] = "本地模型唤醒中（抓取不等它）"
        else:
            STATE["llm"] = "云端端点，跳过本地模型"
        if getattr(sys, "frozen", False):
            # 打包版没有 python.exe 可调：直接进程内跑（也因此能拿到阶段进度）
            import argparse
            import intel
            intel.set_progress_hook(
                lambda s, d, t: STATE.update(
                    stage=s, done=d, total=t,
                    note=(f"已等 {d}s" if s == "warm" else "")))
            try:
                code = intel.run_locked(argparse.Namespace(hours=0, no_translate=False,
                                                           no_judge=False,
                                                           category=category))
            finally:
                intel.set_progress_hook(None)
            if code == 3:
                # 让路：另一轮在跑。不是失败，也**不写** .fetch_at（否则会顶掉自动补抓冷却）
                STATE["busy"] = True
            else:
                mark_fetch_started()
                if code != 0:
                    STATE["error"] = "抓取失败（详见 data/fathom.log）"
        else:
            cmd = [sys.executable, str(ROOT / "intel.py")]
            if category:
                cmd += ["--category", category]
            proc = subprocess.run(cmd, cwd=ROOT,
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=900)
            if proc.returncode != 0:
                STATE["error"] = (proc.stderr or proc.stdout or "抓取失败")[-600:]
    except Exception as exc:  # noqa: BLE001
        STATE["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        STATE["took"] = round(time.time() - STATE["started"], 1)
        STATE["running"] = False
        if not STATE.get("error"):
            try:
                apply_auto_archive()
            except Exception:  # noqa: BLE001  归档失败不许影响抓取结果
                pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:  # 安静点
        pass

    def send_json(self, obj, code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            raw = (WEB / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path in ("/feed.xml", "/rss"):
            # 简报订阅：任何阅读器都能订（手机端也能直接用）
            out_dir = ROOT / "out"
            feed = out_dir / "feed.xml"
            if not feed.exists():
                # 回退到最新一天的 <day>.xml——首次装好还没跑抓取时也能订上
                daily = sorted(out_dir.glob("*.xml"), reverse=True) if out_dir.exists() else []
                feed = daily[0] if daily else feed
            if not feed.exists():
                self.send_json({"ok": False, "error": "还没有生成过简报"}, 404)
                return
            raw = feed.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/digest":
            day = urllib.parse.parse_qs(parsed.query).get("date", [""])[0]
            self.send_json(digest(day or None))
            return
        if parsed.path == "/api/papers":
            import papers as _papers
            qs = urllib.parse.parse_qs(parsed.query)
            force = qs.get("force", [""])[0] == "1"
            allp = qs.get("all", [""])[0] == "1"
            self.send_json(_papers.list_papers(load_config(), force=force, include_old=allp))
            return
        if parsed.path == "/api/papers/detail":
            import papers as _papers
            pid = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            try:
                self.send_json(_papers.detail(pid) if pid
                               else {"ok": False, "error": "缺 id"})
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
            return
        if parsed.path == "/api/newssearch":
            # 默认走「智能体式」：软件只说一句"取今日资讯"，模型自己按标签规划搜索、
            # 读回结果、写简报。?legacy=1 退回固定流水线（省钱/无模型时用）。
            import newssearch as _ns
            qs = urllib.parse.parse_qs(parsed.query)
            force = (qs.get("force") or [""])[0] in ("1", "true", "yes")
            legacy = (qs.get("legacy") or [""])[0] in ("1", "true", "yes")
            cfg = load_config()
            want = (qs.get("mode") or [""])[0].strip().lower()
            smart = (want in ("smart", "高级", "智能")) if want else (_ns.mode(cfg) == "smart")
            if legacy:
                smart = False
            res = (_ns.agentic_fetch(cfg, force=force) if smart
                   else _ns.fetch(cfg, force=force, summarize=False))
            self.send_json(res)
            return
        if parsed.path == "/api/papers/queue":
            import papers as _papers
            qs = urllib.parse.parse_qs(parsed.query)
            pid = (qs.get("pid") or [""])[0]
            action = (qs.get("action") or ["list"])[0]
            if action == "add" and pid:
                self.send_json(_papers.queue_add(pid))
            elif action == "remove" and pid:
                self.send_json(_papers.queue_remove(pid))
            elif action == "next":
                self.send_json(_papers.queue_next(pid))
            else:
                self.send_json(_papers.queue_get())
            return
        if parsed.path == "/api/papers/reviews":
            import papers as _papers
            pid = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            try:
                self.send_json(_papers.reviews(pid) if pid else {"ok": False, "error": "缺 id"})
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
            return
        if parsed.path == "/api/papers/oa":
            import papers as _papers
            doi = urllib.parse.parse_qs(parsed.query).get("doi", [""])[0]
            self.send_json(_papers.free_copy(doi, load_config()) if doi
                           else {"ok": False, "error": "缺 doi"})
            return
        if parsed.path == "/api/papers/related":
            import papers as _papers
            pid = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            try:
                self.send_json(_papers.related(pid, load_config()) if pid
                               else {"ok": False, "error": "缺 id"})
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
            return
        if parsed.path == "/api/papers/brief/status":
            import papers as _papers
            self.send_json(_papers.brief_status())
            return
        if parsed.path == "/api/papers/progress":
            import papers as _papers
            self.send_json(_papers.progress())
            return
        if parsed.path == "/api/read":
            import reader as _reader
            target = urllib.parse.parse_qs(parsed.query).get("url", [""])[0]
            self.send_json(_reader.extract(target) if target
                           else {"ok": False, "error": "缺 url", "url": ""})
            return
        if parsed.path == "/api/health":
            self.send_json(health_info())
            return
        if parsed.path == "/api/about":
            self.send_json(about_info())
            return
        if parsed.path == "/api/models/status":
            import downloader as dl
            self.send_json(dl.status())
            return
        if parsed.path == "/api/settings":
            self.send_json(public_settings())
            return
        if parsed.path in ("/icon.svg", "/icon-256.png", "/favicon.ico"):
            name = {"favicon.ico": "icon.ico"}.get(parsed.path, parsed.path.lstrip("/"))
            path = WEB / name
            if not path.exists():
                self.send_error(404)
                return
            raw = path.read_bytes()
            ctype = {"png": "image/png", "svg": "image/svg+xml", "ico": "image/x-icon"}[
                name.rsplit(".", 1)[-1]]
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache, max-age=0")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/status":
            self.send_json(status())
            return
        if parsed.path == "/api/ask":
            cid = urllib.parse.parse_qs(parsed.query).get("cid", [""])[0]
            self.send_json({"history": ask_history(cid) if cid else []})
            return
        if parsed.path == "/api/sources":
            self.send_json({"sources": load_config_sources()})
            return
        if parsed.path == "/api/onboarding":
            self.send_json({"show": onboarding_needed()})
            return
        if parsed.path == "/api/topics":
            self.send_json(load_topics())
            return
        if parsed.path == "/api/assistant":
            self.send_json({"history": assistant_history()})
            return
        if parsed.path == "/api/stars":
            self.send_json({"cids": star_cids(), "clusters": starred_clusters()})
            return
        if parsed.path == "/api/deepen-url":
            qs = urllib.parse.parse_qs(parsed.query)
            key = (qs.get("key") or [""])[0]
            self.send_json(deepen_url_get(key) if key
                           else {"status": "error", "error": "缺 key"})
            return
        if parsed.path == "/api/deepen":
            cid = urllib.parse.parse_qs(parsed.query).get("cid", [""])[0]
            if not cid:
                self.send_json({"status": "error", "error": "缺 cid"}, 400)
            else:
                self.send_json(deepen_get(cid))
            return
        if parsed.path.startswith("/api/audio/"):
            import tts as _tts
            name = urllib.parse.unquote(parsed.path[len("/api/audio/"):])
            path = _tts.audio_file(name)
            if not path:
                self.send_error(404)
                return
            raw = path.read_bytes()
            self.send_response(200)
            _ct = "audio/wav" if path.suffix.lower() == ".wav" else "audio/mpeg"
            self.send_header("Content-Type", _ct)
            self.send_header("Cache-Control", "public, max-age=604800")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/tts/voices":
            import tts as _tts
            self.send_json(_tts.voices(load_config()))
            return
        if parsed.path == "/api/ledger":
            import ledger
            days = 30
            try:
                days = int((urllib.parse.parse_qs(parsed.query).get("days") or ["30"])[0])
            except (TypeError, ValueError):
                pass
            self.send_json(ledger.summary(load_config(), days=max(1, min(365, days))))
            return
        if parsed.path == "/api/calendar":
            self.send_json({"ok": True, "days": calendar_days(),
                            "cutoff": auto_archive_cutoff(load_config()),
                            "mode": (load_config().get("archive") or {}).get("mode", "off")})
            return
        self.send_error(404)

    timeout = 30          # 慢连接不许无限占线程（Content-Length: -1 那种）

    MAX_BODY = 1 << 20    # 1MB：设置/归档/工具参数都用不了更多

    def _body(self) -> bytes:
        """统一读 body：长度必须可解析、非负、不超上限。坏请求直接当空 body。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return b"{}"
        if n <= 0 or n > self.MAX_BODY:
            return b"{}"
        try:
            return self.rfile.read(n) or b"{}"
        except OSError:
            return b"{}"

    def _json(self) -> dict:
        try:
            obj = json.loads(self._body().decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return {}
        return obj if isinstance(obj, dict) else {}

    def _post_ok(self) -> bool:
        """只接受本页发出的 JSON 请求。

        为什么卡这么死：浏览器对 `text/plain` 表单不做预检，服务端原来也不看
        Content-Type / Origin / Host，于是任意网页都能把合法 JSON 塞进本机 5360，
        改 base_url 把 key 送走、purge 删数据、taskkill 杀本地模型。
        三道一起看：Content-Type 必须是 JSON（表单做不到）、Origin 必须是本页、
        Host 必须是本机名（挡 DNS rebinding 把"读不到"变成"同源读得到"）。
        """
        ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ct != "application/json":
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin not in (f"http://127.0.0.1:{PORT}",
                                     f"http://localhost:{PORT}"):
            return False
        host = (self.headers.get("Host") or "").strip().split(":")[0].lower()
        if host and host not in ("127.0.0.1", "localhost"):
            return False
        return True

    def do_POST(self) -> None:
        if not self._post_ok():
            self.send_json({"ok": False, "error": "拒绝跨站请求"}, 403)
            return
        if self.path == "/api/ping":
            PING["at"] = time.time()
            self.send_json({"ok": True})
            return
        if self.path == "/api/quit":
            # 绿色版：关窗口不等于退出，这里给一个明确的退出口（否则只能进任务管理器）
            self.send_json({"ok": True})

            def _bye() -> None:
                time.sleep(0.3)
                close_windows()        # 连窗口一起关，不然任务栏会攒一排
                time.sleep(0.5)
                os._exit(0)

            threading.Thread(target=_bye, daemon=True).start()
            return
        if self.path == "/api/deepen-url":
            try:
                payload = json.loads(self._body().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            url = str(payload.get("url") or "").strip()
            if not url:
                self.send_json({"ok": False, "error": "缺 url"}, 400)
                return
            key = deepen_url_start(url, str(payload.get("title") or ""),
                                   str(payload.get("summary") or ""))
            self.send_json({"ok": True, "key": key})
            return
        if self.path == "/api/deepen":
            body = self._body()
            try:
                cid = json.loads(body.decode("utf-8") or "{}").get("cid", "")
            except ValueError:
                cid = ""
            if not cid:
                self.send_json({"ok": False, "error": "缺 cid"}, 400)
                return
            deepen_start(cid)
            self.send_json({"ok": True, "running": True})
            return
        if self.path == "/api/ask/clear":
            body = self._body()
            import intel
            cid = intel.safe_cid(json.loads(body.decode("utf-8") or "{}").get("cid", ""))
            if cid:
                try:
                    (ASK_DIR / f"{cid}.json").unlink()
                except OSError:
                    pass
            self.send_json({"ok": True})
            return
        if self.path == "/api/sources":
            body = self._body()
            try:
                srcs = json.loads(body.decode("utf-8") or "{}").get("sources")
            except ValueError:
                srcs = None
            if isinstance(srcs, list):
                import agent as _agent
                clean = []
                for src in srcs:
                    if not isinstance(src, dict) or not src.get("url"):
                        continue
                    # 和助手那条路用**同一个**白名单：只放行公网 http(s)。
                    # 不然"agent 有校验、HTTP API 没有"就是一条不对称的旁路。
                    ok_url, _why = _agent._safe_url(src["url"])
                    if not ok_url:
                        continue
                    clean.append({
                        "name": str(src.get("name") or src["url"])[:60],
                        "kind": src.get("kind") or "rss",
                        "url": str(src["url"]).strip(),
                        "tier": int(src.get("tier") or 2),
                        "lang": src.get("lang") or "en",
                        "category": src.get("category") or "科技",
                    })
                (ROOT / "sources.json").write_text(
                    json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
            self.send_json({"ok": True, "sources": load_config_sources()})
            return
        if self.path == "/api/onboarding":
            DATA.mkdir(parents=True, exist_ok=True)
            ONBOARD_PATH.write_text('{"done": true}', encoding="utf-8")
            self.send_json({"ok": True})
            return
        if self.path == "/api/topics":
            body = self._body()
            try:
                data = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                data = {}
            if isinstance(data.get("categories"), list):
                save_topics({"categories": data["categories"]})
            self.send_json({"ok": True, "topics": load_topics()})
            return
        if self.path == "/api/assistant":
            body = self._body()
            try:
                msg = str(json.loads(body.decode("utf-8") or "{}").get("message", "")).strip()
            except ValueError:
                msg = ""
            if not msg:
                self.send_json({"ok": False, "error": "说点什么"}, 400)
                return
            self.send_json(assistant_chat(msg))
            return
        if self.path == "/api/star":
            body = self._body()
            payload = json.loads(body.decode("utf-8") or "{}")
            cid = str(payload.get("cid", ""))
            if not cid:
                self.send_json({"ok": False, "error": "缺 cid"}, 400)
                return
            on = star_toggle(cid, str(payload.get("day", "")))
            self.send_json({"ok": True, "starred": on, "cids": star_cids()})
            return
        if self.path == "/api/archive":
            body = self._body()
            payload = json.loads(body.decode("utf-8") or "{}")
            action = str(payload.get("action") or "")
            days = [str(d) for d in (payload.get("days") or []) if d]
            if action == "archive":
                n = archive_days(days, reason="手动")
                self.send_json({"ok": True, "changed": n, "days": calendar_days()})
            elif action == "restore":
                n = unarchive_days(days)
                self.send_json({"ok": True, "changed": n, "days": calendar_days()})
            elif action == "purge":
                if payload.get("confirm") is not True:
                    self.send_json({"ok": False, "error": "彻底删除需要 confirm=true"}, 400)
                    return
                res = purge_days(days)
                res["days"] = calendar_days()
                self.send_json(res)
            else:
                self.send_json({"ok": False, "error": "未知 action"}, 400)
            return
        if self.path == "/api/ask":
            body = self._body()
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            cid = str(payload.get("cid", ""))
            question = str(payload.get("question", "")).strip()
            if not cid or not question:
                self.send_json({"ok": False, "error": "缺 cid 或问题"}, 400)
                return
            self.send_json(ask_article(cid, question))
            return

        if self.path == "/api/settings/models":
            body = self._body()
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            self.send_json(detect_models(str(payload.get("api_key") or ""),
                                         str(payload.get("base_url") or "")))
            return
        if self.path in ("/api/settings", "/api/settings/test"):
            body = self._body()
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            if self.path == "/api/settings":
                merge_settings(payload)
                self.send_json({"ok": True, "settings": public_settings()})
            else:
                self.send_json(test_settings(str(payload.get("target", ""))))
            return
        if self.path == "/api/model/stop":
            try:
                r = subprocess.run(["taskkill", "/IM", "llama-server.exe", "/F"],
                                   capture_output=True, text=True, timeout=20)
                out = (r.stdout or r.stderr or "").strip()
            except Exception as exc:  # noqa: BLE001
                out = f"{type(exc).__name__}: {exc}"
            self.send_json({"ok": True, "output": out[-300:]})
            return
        if self.path == "/api/refresh":
            body = self._body()
            try:
                category = str(json.loads(body.decode("utf-8") or "{}").get("category", ""))
            except ValueError:
                category = ""
            if not STATE["running"]:
                threading.Thread(target=run_pipeline, args=(category,), daemon=True).start()
            self.send_json({"ok": True, "running": True, "category": category})
            return
        if self.path == "/api/retry":
            # 针对某个失败源：清掉它的域名冷却，然后重跑一轮
            # （抓取是一整条流水线，单源抓出来没法独立判读/翻译，这点如实写在界面上）
            body = self._body()
            try:
                name = str(json.loads(body.decode("utf-8") or "{}").get("name", ""))
            except ValueError:
                name = ""
            host = source_host(name)
            if host:
                import intel as _intel
                state = _intel.load_cooldown()
                if state.pop(host, None):
                    _intel.save_cooldown(state)
            running = bool(STATE["running"])
            if not running:
                threading.Thread(target=run_pipeline, args=("",), daemon=True).start()
            self.send_json({"ok": True, "host": host, "cleared": bool(host),
                            "running": running or True})
            return
        if self.path == "/api/papers/abstracts":
            import papers as _papers
            try:
                payload = json.loads(self._body().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            ids = payload.get("ids") or []
            if not isinstance(ids, list):
                ids = []
            self.send_json(_papers.translate_abstracts([str(x) for x in ids][:60],
                                                       load_config()))
            return
        if self.path == "/api/read/translate":
            # 「读」的正文翻译：**按段落内容哈希**缓存。
            # 按整篇比对太脆——同一页两次抓取的段落集合会变（广告/推荐位），
            # 整篇不一致就整篇重翻，白花钱。按段落存，新段落才翻。
            import hashlib
            import json as _json
            import intel as _intel
            try:
                payload = _json.loads(self._body().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            url = str(payload.get("url") or "")
            paras = [str(x) for x in (payload.get("paras") or [])][:80]
            if not url or not paras:
                self.send_json({"ok": False, "error": "缺 url 或正文"}, 400)
                return

            def h(t: str) -> str:
                return hashlib.sha1(t.encode("utf-8")).hexdigest()[:16]

            cache_dir = DATA / "read_zh"
            cache_dir.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
            cache_file = cache_dir / f"{key}.json"
            mapping: dict = {}
            if cache_file.exists():
                try:
                    mapping = (_json.loads(cache_file.read_text(encoding="utf-8"))
                               .get("map") or {})
                except (OSError, ValueError):
                    mapping = {}
            if payload.get("force"):
                mapping = {}

            zh = [mapping.get(h(p), "") for p in paras]
            miss = [i for i, p in enumerate(paras) if not zh[i]]
            if not miss:
                self.send_json({"ok": True, "cached": True, "zh": zh,
                                "hit": len(paras), "total": len(paras), "secs": 0})
                return

            cfg = load_config()
            tr = _intel.llm_endpoint(cfg, "translate")
            t0 = time.time()
            try:
                got = _intel.translate_paras([paras[i] for i in miss], tr, kind="read")
            except Exception as exc:  # noqa: BLE001
                self.send_json({"ok": False, "error": f"{type(exc).__name__}：{exc}"})
                return
            for i, val in zip(miss, got):
                if val:
                    zh[i] = val
                    mapping[h(paras[i])] = val
            hit = sum(1 for x in zh if x)
            if not hit:
                self.send_json({"ok": False,
                                "error": "翻译没出结果（本地模型没启动，或端点连不上）"})
                return
            try:
                cache_file.write_text(_json.dumps({"url": url, "map": mapping,
                                                   "at": time.time()},
                                                  ensure_ascii=False),
                                      encoding="utf-8")
            except OSError:
                pass
            self.send_json({"ok": True, "cached": False, "zh": zh, "hit": hit,
                            "total": len(paras), "new": len(miss),
                            "secs": round(time.time() - t0, 1)})
            return
        if self.path == "/api/papers/brief":
            import papers as _papers
            try:
                payload = json.loads(self._body().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            pid = str(payload.get("id") or "")
            try:
                self.send_json(_papers.start_brief(pid, load_config()) if pid
                               else {"ok": False, "error": "缺 id"})
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
            return
        if self.path == "/api/papers/star":
            import papers as _papers
            try:
                payload = json.loads(self._body().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            try:
                self.send_json(_papers.toggle_star(str(payload.get("id") or ""),
                                                  str(payload.get("title") or "")))
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
            return
        if self.path == "/api/papers/translate":
            import papers as _papers
            try:
                payload = json.loads(self._body().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            pid = str(payload.get("id") or "")
            scope = str(payload.get("scope") or "abstract")
            cfg = load_config()
            try:
                if scope == "full":
                    out = _papers.start_full(pid, cfg)
                else:
                    out = _papers.translate_abstract(pid, cfg)
            except ValueError as exc:
                out = {"ok": False, "error": str(exc)}
            self.send_json(out, 200 if out.get("ok") else 400)
            return
        if self.path in ("/api/models/download", "/api/models/reset"):
            import downloader as dl
            if self.path == "/api/models/reset":
                dl.reset()
                self.send_json({"ok": True})
                return
            try:
                payload = json.loads(self._body().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            out = dl.start(str(payload.get("id") or ""))
            self.send_json(out, 200 if out.get("ok") else 409)
            return
        if self.path in ("/api/tts/item", "/api/tts/day", "/api/tts/deepen",
                          "/api/tts/paper"):
            import tts as _tts
            body = self._body()
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            force = bool(payload.get("force"))
            cfg = load_config()
            if self.path == "/api/tts/paper":
                import papers as _papers
                pid = str(payload.get("id", ""))
                if not pid:
                    self.send_json({"ok": False, "error": "缺 id"}, 400)
                    return
                paper = _papers.load_paper(pid) or _papers.detail(pid)
                brief = paper.get("brief") or {}
                if not brief:
                    self.send_json({"ok": False, "error": "这篇还没生成简报，先点「生成简报」"}, 404)
                    return
                script = _tts.script_for_paper(paper, brief)
                if not script:
                    self.send_json({"ok": False, "error": "简报里没有可念的文字"}, 400)
                    return
                out = _tts.speak(cfg, "paper-" + pid, script, force=force, kind="tts.paper")
                _t = re.sub(r"^\[[^\]]{4,}\]\s*", "", paper.get("title") or "")
                out["title"] = "论文简报 · " + _t[:24]
            elif self.path == "/api/tts/deepen":
                cid = str(payload.get("cid", ""))
                if not cid:
                    self.send_json({"ok": False, "error": "缺 cid"}, 400)
                    return
                import deepen as dv
                brief = dv.cached(cid)
                if not brief:
                    self.send_json({"ok": False, "error": "这条还没深挖过，先生成简报再听"}, 404)
                    return
                script = _tts.script_for_brief(brief)
                if not script:
                    self.send_json({"ok": False, "error": "简报里没有可念的文字"}, 400)
                    return
                out = _tts.speak(cfg, "deepen-" + cid, script, force=force, kind="tts.deepen")
                out["title"] = "深挖 · " + (brief.get("title") or "")[:24]
            elif self.path == "/api/tts/item":
                cid = str(payload.get("cid", ""))
                if not cid:
                    self.send_json({"ok": False, "error": "缺 cid"}, 400)
                    return
                import deepen as dv
                item = dv.load_item(cid)
                if not item:
                    self.send_json({"ok": False, "error": "找不到这条资讯"}, 404)
                    return
                out = _tts.speak(cfg, cid, _tts.script_for_item(item), force=force, kind="tts.item")
                out["title"] = item.get("title_zh") or item.get("title") or ""
            else:
                day = str(payload.get("day", ""))
                data = digest(day or None)
                clusters = data.get("clusters") or []
                if not clusters:
                    self.send_json({"ok": False, "error": "这天没有条目"}, 404)
                    return
                moss = cfg.get("moss") or {}
                # limit=0 表示"全部念"（由 limit 推导；标题也按实际条数算）
                limit = int(payload.get("limit") if payload.get("limit") is not None
                            else (0 if moss.get("all") else (moss.get("day_count") or 6)))
                script = _tts.script_for_day(clusters, data.get("day") or "", limit)
                out = _tts.speak(cfg, "day-" + (data.get("day") or "today"), script, force=force, kind="tts.day")
                n = len(clusters) if limit <= 0 else min(limit, len(clusters))
                out["title"] = f"{data.get('day') or ''} 今日播报（{n} 条）"
            self.send_json(out)
            return
        self.send_error(404)


# 关窗口自杀：Edge 应用窗口是独立进程，关掉时我们收不到通知。
# 所以页面每 N 秒打一次心跳，超过阈值没心跳 = 窗口没了 → 退出。
PING = {"at": time.time(), "enabled": False, "idle": 120.0}
WINDOW_TITLE_PREFIX = "Fathom ·"          # 简报窗口的标题长这样，别用裸 "Fathom"（会误伤 DSH）
WINDOW_TITLE_DENY = ("deepseek harness", "harness")
MUTEX_NAME = "Local\\Fathom_single_instance"
_mutex_handle = None      # 必须保住引用，否则 GC 掉 = 互斥量释放


IDLE_MIN = 30.0          # 心跳 10 秒一次，至少容得下 3 次（否则窗口开着也会被误杀）


def clamp_idle(seconds: float) -> float:
    try:
        return max(IDLE_MIN, float(seconds))
    except (TypeError, ValueError):
        return IDLE_MIN


def start_idle_watchdog(idle_seconds: float) -> None:
    """页面不再心跳就退出（关窗口 = 自杀）。命令行模式（--fetch/--backfill）不调它。"""
    PING["at"] = time.time()
    PING["enabled"] = True
    PING["idle"] = clamp_idle(idle_seconds)

    def loop() -> None:
        while True:
            time.sleep(min(10.0, PING["idle"] / 3))
            if PING["enabled"] and (time.time() - PING["at"]) > PING["idle"]:
                try:
                    with (DATA / "fathom.log").open("a", encoding="utf-8") as fh:
                        fh.write(f"{datetime.now().isoformat(timespec='seconds')} "
                                 "窗口已关闭，退出\n")
                except OSError:
                    pass
                os._exit(0)

    threading.Thread(target=loop, daemon=True).start()


def _win32_single_instance() -> bool:
    """拿到实例锁返回 True；已经有别的实例在跑返回 False。非 Windows 一律 True。"""
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        h = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not h:
            return True                      # 建不出来就别拦着，宁可多开也别起不来
        _mutex_handle = h
        return ctypes.get_last_error() != 183   # 183 = ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001
        return True


def close_windows() -> int:
    """把属于本程序的 Edge 应用窗口全部关掉（WM_CLOSE，不是杀进程）。

    为什么需要：以前「退出程序」只 os._exit 杀服务进程，窗口还留在任务栏上；
    反复启动就攒成一排窗口（踩过：刷出 8 个）。窗口标题是 `Fathom · 个人简报`。
    """
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        WM_CLOSE = 0x0010
        hit = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _lp):
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            t = buf.value
            if t.startswith("Fathom ·") and "harness" not in t.lower():
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                hit.append(hwnd)
            return True

        user32.EnumWindows(cb, 0)
        return len(hit)
    except Exception:  # noqa: BLE001
        return 0


def _find_window() -> int:
    """找标题里带 Fathom 的顶层窗口（Edge 应用窗口就是它）。0 = 没找到。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value.strip()
            low = title.lower()
            if (title.startswith(WINDOW_TITLE_PREFIX)
                    and not any(d in low for d in WINDOW_TITLE_DENY)):
                found.append(hwnd)
                return False                 # 找到一个就够
            return True

        user32.EnumWindows(cb, 0)
        return found[0] if found else 0
    except Exception:  # noqa: BLE001
        return 0


def _focus_window(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        import ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow(hwnd, 9)            # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def focus_or_open(url: str) -> None:
    """已有窗口就前置，没有才新开——否则每双击一次就多一个窗口。"""
    if _focus_window(_find_window()):
        return
    open_window(url)


def _place_window(hwnd: int, want: tuple[int, int] = (1460, 1000)) -> bool:
    """把窗口摆到固定大小与位置。

    为什么要主动摆：Edge 会把上次的窗口尺寸写进自己的配置并在下次恢复，
    `--window-size` 未必压得住（开发时用 headless 截过小图，正式窗口就被记成小尺寸）。
    尺寸按**工作区**截断，别比屏幕还大。
    """
    if not hwnd or os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        work = RECT()
        user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0)  # SPI_GETWORKAREA
        avail_w = max(640, work.right - work.left - 60)
        avail_h = max(480, work.bottom - work.top - 60)
        w = min(want[0], avail_w)
        h = min(want[1], avail_h)
        x = work.left + max(0, (work.right - work.left - w) // 2)
        y = work.top + max(0, (work.bottom - work.top - h) // 2)
        user32.ShowWindow(hwnd, 9)                                   # SW_RESTORE
        user32.MoveWindow(hwnd, x, y, w, h, True)
        return True
    except Exception:  # noqa: BLE001
        return False


def _place_window_later(seconds: float = 15.0) -> None:
    """开窗口是异步的：轮询等它出现，再摆正（只摆一次，之后用户自己拖）。"""
    import threading
    import time as _t

    def run() -> None:
        deadline = _t.time() + seconds
        while _t.time() < deadline:
            hwnd = _find_window()
            if hwnd:
                _place_window(hwnd)
                return
            _t.sleep(0.4)

    threading.Thread(target=run, daemon=True).start()


def open_window(url: str) -> None:
    """优先用 Edge 的应用窗口（看起来像桌面软件），没有就用默认浏览器。

    关于窗口尺寸：**不能靠 --window-size**。Edge 会把上次的窗口尺寸写进配置，
    下次直接恢复，参数压不住（开发时用 headless 截过小图，正式窗口就被带窄了）。
    所以真正兜底的是 _place_window_later()：开完窗口再由本程序摆正。

    也**不要**给独立的 --user-data-dir：空白配置会让 Edge 弹「登录/同步你的浏览数据」，
    对用户是纯打扰。共用默认配置反而安静（本来就已经登录了）。
    """
    import os
    candidates = []
    env = os.environ.get("EDGE_PATH", "").strip()
    if env:
        candidates.append(Path(env))
    # 常见安装位置（也可用 EDGE_PATH 指向别处）
    for base in (r"C:\Program Files (x86)", r"C:\Program Files"):  # sanitize-allow
        candidates.append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    for exe in candidates:
        if exe.exists():
            subprocess.Popen([
                str(exe), f"--app={url}",
                "--window-size=1460,1000",
                "--no-first-run", "--no-default-browser-check",
            ])
            _place_window_later()
            return
    webbrowser.open(url)


def main() -> int:
    import argparse
    if seed_config():
        print("[首次启动] 已从 config.example.json 生成 config.json，按需填写 key 或本地模型路径")
    parser = argparse.ArgumentParser(prog="Fathom")
    parser.add_argument("--fetch", action="store_true",
                        help="只跑一轮抓取然后退出（给计划任务用：不起服务、不开窗口、不留常驻）")
    parser.add_argument("--category", default="")
    parser.add_argument("--backfill", default="", metavar="YYYY-MM-DD",
                        help="补抓某一天，跑完退出（不起服务、不开窗口）")
    parser.add_argument("--idle-exit", type=float, default=120.0, metavar="SEC",
                        help="窗口关闭多久后自动退出（秒，默认 120；页面每 20 秒心跳一次）")
    parser.add_argument("--no-open", action="store_true",
                        help="不起窗口（当纯服务用，或做自动化测试）")
    parser.add_argument("--no-idle-exit", action="store_true",
                        help="关窗口也不退出（当常驻服务用）")
    parser.add_argument("--all-days", action="store_true",
                        help="补抓时和所有其它日期查重")
    cli = parser.parse_args()

    ensure_defaults()
    init_db()
    try:
        import intel as _i0
        _i0.set_proxy((load_config().get("network") or {}).get("proxy") or "")
    except Exception:  # noqa: BLE001
        pass
    if getattr(sys, "frozen", False):
        DATA.mkdir(parents=True, exist_ok=True)
        log = open(DATA / "fathom.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = log
        sys.stderr = log
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if cli.backfill:
        # 补抓一律进程内跑（一次性任务，不走子进程、不拉本地模型）
        import argparse as _ap
        import intel
        print(f"\n[backfill] {time.strftime('%Y-%m-%d %H:%M:%S')} 补抓 {cli.backfill}")
        code = intel.run_locked(_ap.Namespace(hours=0, no_translate=False, no_judge=False,
                                              category=cli.category,
                                              backfill=cli.backfill,
                                              all_days=cli.all_days))
        print(f"[backfill] 结束，退出码 {code}")
        return code
    if cli.fetch:
        print(f"\n[fetch] {time.strftime('%Y-%m-%d %H:%M:%S')} 计划任务/命令行触发")
        run_pipeline(cli.category)
        err = STATE.get("error") or ""
        print(f"[fetch] 结束，用时 {STATE.get('took')}s" + (f"；错误：{err}" if err else ""))
        return 1 if err else 0
    url = f"http://127.0.0.1:{PORT}/"
    if not _win32_single_instance():
        # 已有实例在跑：把它的窗口叫到前面；找不到窗口（服务在跑但窗口被关了）才新开
        focus_or_open(url)
        return 0
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        focus_or_open(url)
        return 0
    print(f"Fathom GUI：{url}")
    # 关窗口就退出（--no-idle-exit 可关；命令行模式压根不开）
    if getattr(cli, "no_idle_exit", False) is False:
        start_idle_watchdog(getattr(cli, "idle_exit", 120.0))
    if not getattr(cli, "no_open", False):
        threading.Thread(target=lambda: (time.sleep(0.6), open_window(url)),
                         daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
