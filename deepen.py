#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""深挖一条资讯：DeepSeek 搜索补料 + 本地模型写一份带引用的中文简报。

由 GUI 的「深挖」按钮调用（后台线程），产物缓存在 data/deepen/<cid>.json。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import intel

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
DATA = ROOT / "data"
DEEPEN_DIR = DATA / "deepen"


def load_item(cid: str) -> dict | None:
    """按 cid 取条目：先 digest，取不到再回退**收藏快照**。

    没有这个回退的话，某天被彻底删除后，收藏里看得见、点「问这篇/朗读/深挖」却全都 404
    —— 收藏就成了一具只能看的尸体。
    """
    import intel
    cid = intel.safe_cid(cid)
    if not cid:
        return None
    conn = sqlite3.connect(DATA / "intel.db")
    try:
        row = conn.execute(
            "SELECT payload FROM digest WHERE cid=? ORDER BY day DESC LIMIT 1", (cid,)
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT payload FROM star WHERE cid=? AND payload IS NOT NULL AND payload!=''",
                (cid,)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    return json.loads(row[0]) if row else None


def search_context(item: dict, cfg: dict, query: str | None = None) -> list[dict]:
    key, base = intel.load_search_key(cfg)
    if not key:
        return []
    query = query or item.get("title_zh") or item.get("title") or ""
    try:
        data = intel.http_post_json(
            base.rstrip("/") + "/v1/tools/search",
            {"query": query, "count": 6, "need_content": True},
            {"Authorization": "Bearer " + key}, 40)
        # 深挖每点一次 = 1 次搜索（按次计费）；原来这里完全不记账，等于白搜
        import ledger as _ledger
        _ledger.record("deepseek_search", "deepen.search", "deepseek-search", calls=1)
    except Exception as exc:  # noqa: BLE001
        intel.log(f"[deepen] search failed: {type(exc).__name__}: {exc}")
        return []
    out, seen = [], set()
    for row in data.get("results", []):
        url = intel.canonical_url(row.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"title": (row.get("title") or "").strip(),
                    "url": url,
                    "content": (row.get("content") or "")[:1800],
                    "date": row.get("date") or "",
                    "site": (row.get("site_name") or "").strip(),
                    "icon": (row.get("site_icon") or "").strip()})
    return out


def build_brief(item: dict, sources: list[dict], cfg: dict) -> dict:
    tr = dict(intel.llm_endpoint(cfg, "deepen"))
    tr["no_think"] = False  # 深挖默认开思考
    today = datetime.now().strftime("%Y-%m-%d")
    lines = []
    for i, src in enumerate(sources, 1):
        lines.append(f"[{i}] {src['title']}\n{src['content']}\nURL: {src['url']}")
    prompt = (
        f"今天是 {today}。你是研究助理。围绕下面这条资讯，基于给定资料写一份更详细的中文简报。\n"
        f"资讯标题：{item.get('title')}\n中文标题：{item.get('title_zh') or '（无）'}\n"
        f"已有摘要：{item.get('summary') or item.get('summary_zh') or '（无）'}\n\n"
        "资料（编号对应 citations）：\n" + "\n\n".join(lines) + "\n\n"
        "要求：只用资料里的信息，不要编造；每条事实后面标来源编号，如 [2]。"
        "如果资料互相矛盾，写进 angles；资料没覆盖的写进 unknowns。\n"
        "只输出 JSON：{\"summary\":\"一句话结论\",\"facts\":[\"事实 [1]\"],"
        "\"angles\":[\"不同说法/争议\"],\"impact\":\"为什么重要\",\"unknowns\":[\"还不确定的\"],"
        "\"citations\":[1,2]}"
    )
    parsed = intel.llm_json(prompt, tr, timeout=600, max_tokens=3500, kind="deepen")
    via = "local"
    if not parsed:
        # 思考模式偶尔把 JSON 撑坏：退回关思考再试一次，宁可快也别空手
        tr_fast = dict(tr, no_think=True)
        parsed = intel.llm_json(prompt, tr_fast, timeout=300, max_tokens=2500, kind="deepen")
    if not parsed:
        online = intel.online_endpoint(cfg)
        if online:
            parsed = intel.llm_json(prompt, online, timeout=600, max_tokens=3500, kind="deepen")
            if parsed:
                via = "online"
    if not parsed:
        parsed = {"summary": "（本地模型没能生成简报，以下是搜索到的原始资料）",
                  "facts": [], "angles": [], "impact": "",
                  "unknowns": [], "citations": []}
    parsed["sources"] = sources
    parsed["via"] = via
    parsed["generated_at"] = datetime.now().isoformat(timespec="seconds")
    parsed["title"] = item.get("title_zh") or item.get("title")
    parsed["orig_title"] = item.get("title")
    parsed["image"] = (item.get("image") or "").strip()   # 条目自带的封面（RSS enclosure）
    return parsed


def deepen(cid: str) -> dict:
    import intel
    cid = intel.safe_cid(cid)
    if not cid:
        return {"error": "cid 不合法"}
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    item = load_item(cid)
    if not item:
        return {"error": "找不到这条资讯"}
    sources = search_context(item, cfg)
    brief = build_brief(item, sources, cfg)
    brief["cid"] = cid
    DEEPEN_DIR.mkdir(parents=True, exist_ok=True)
    (DEEPEN_DIR / f"{cid}.json").write_text(json.dumps(brief, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
    return brief


def _with_item_bits(brief: dict, cid: str) -> dict:
    """旧缓存补齐封面：图在条目里，不在简报里。"""
    if not isinstance(brief, dict) or brief.get("error"):
        return brief
    if not brief.get("image"):
        item = load_item(cid)
        if item:
            brief["image"] = (item.get("image") or "").strip()
    return brief


def cached(cid: str) -> dict | None:
    import intel
    cid = intel.safe_cid(cid)
    if not cid:
        return None
    path = DEEPEN_DIR / f"{cid}.json"
    if not path.exists():
        return None
    try:
        return _with_item_bits(json.loads(path.read_text(encoding="utf-8")), cid)
    except (OSError, ValueError):
        return None


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python deepen.py <cid>")
        raise SystemExit(2)
    out = deepen(sys.argv[1])
    print(json.dumps(out, ensure_ascii=False, indent=2)[:1200])
