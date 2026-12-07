#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""深挖一条资讯：DeepSeek 搜索补料 + 本地模型写一份带引用的中文简报。

由 GUI 的「深挖」按钮调用（后台线程），产物缓存在 data/deepen/<cid>.json。
"""
from __future__ import annotations

import json
import re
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


def cloud_fallback(cfg: dict) -> bool:
    """本地模型不可用时，深挖要不要自动改走云端（默认开）。

    开着：本地没启动/端点连不上，会拿云端 key 把那一次简报写完，用户无感；
    关掉：宁可空手也不花钱（比如流量卡或者不想动云端）。
    """
    v = ((cfg or {}).get("deepen") or {}).get("cloud_fallback")
    return True if v is None else bool(v)


def _cap_cites(text: str, keep: int = 2) -> str:
    """一条事实最多标 keep 个来源编号。

    为什么：搜索补料时同一件事被各站转载，模型会把六个来源全标上，
    读起来像一串数字（`[1][2][3][4][5][6]`），反而看不清说了什么。
    保留前 keep 个（按出现顺序，去重）就够追溯了。
    """
    t = str(text or "")
    nums: list[str] = []

    def repl(m: re.Match) -> str:
        n = m.group(1)
        if n in nums:
            return ""                      # 重复编号直接去掉
        if len(nums) < keep:
            nums.append(n)
            return f"[{n}]"
        return ""

    out = re.sub(r"\[(\d+)\]", repl, t)
    return re.sub(r"\s{2,}", " ", out).strip()


def _local_prompt(item: dict, sources: list[dict]) -> str:
    """给本地小模型用的分节格式。

    实测（Qwen4-35B）：要求严格 JSON 时它给 502（服务端不支持 json_object）或者
    吐 2000 多字散文；换成分节文本就稳了——跟论文简报同一个思路。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    lines = [f"[{i}] {src['title']}\n{src['content']}\nURL: {src['url']}"
             for i, src in enumerate(sources, 1)]
    return (
        f"今天是 {today}。你是研究助理。围绕下面这条资讯，只用给定资料写一份中文简报。\n"
        f"资讯标题：{item.get('title')}\n中文标题：{item.get('title_zh') or '（无）'}\n"
        f"已有摘要：{item.get('summary') or item.get('summary_zh') or '（无）'}\n\n"
        "资料（方括号里的编号就是引用编号）：\n" + "\n\n".join(lines) + "\n\n"
        "严格按下面的分节输出，每节以【】开头，不要写别的解释、不要用代码块：\n"
        "【摘要】一句话结论\n"
        "【事实】换行后每条一行，以 - 开头，句末标来源编号，如 [2]；写 3 到 6 条\n"
        "【角度】资料里的不同说法或争议，每条一行 - 开头；没有就写「无」\n"
        "【影响】为什么重要，一到两句\n"
        "【未知】资料没覆盖或还不确定的，每条一行 - 开头；没有就写「无」\n"
        "【引用】用到的资料编号，逗号分隔，如 1,2,3"
    )


_SECTION_KEYS = {"摘要": "summary", "事实": "facts", "角度": "angles",
                 "影响": "impact", "未知": "unknowns", "引用": "citations"}


def _parse_sections(text: str) -> dict:
    """把【摘要】…【事实】… 解析成 brief dict。解析不出来返回空 dict。"""
    txt = (text or "").strip()
    if not txt:
        return {}
    marks = "|".join(_SECTION_KEYS)
    parts = re.split(rf"[【\[]\s*({marks})\s*[】\]]", txt)
    if len(parts) < 3:
        return {}
    out: dict = {"summary": "", "facts": [], "angles": [], "impact": "",
                 "unknowns": [], "citations": []}
    for i in range(1, len(parts) - 1, 2):
        key = _SECTION_KEYS.get(parts[i].strip())
        body = (parts[i + 1] or "").strip()
        if not key or not body:
            continue
        if key in ("facts", "angles", "unknowns"):
            items = []
            for ln in body.splitlines():
                ln = re.sub(r"^\s*[-*·•\d.、)）]+\s*", "", ln).strip()
                if not ln or ln in ("无", "（无）", "(无)"):
                    continue
                items.append(ln)
            out[key] = items[:6]
        elif key == "citations":
            out[key] = [int(x) for x in re.findall(r"\d+", body)][:10]
        else:
            out[key] = re.sub(r"\s+", " ", body.split("\n")[0]).strip()[:400]
    if not out["summary"] and not out["facts"]:
        return {}
    return out


def build_brief(item: dict, sources: list[dict], cfg: dict) -> dict:
    tr = dict(intel.llm_endpoint(cfg, "deepen"))
    tr["no_think"] = False  # 深挖默认开思考
    if intel._local_url(tr.get("base_url") or ""):
        # 本地端点不支持 response_format（实测 502），也不擅长严格 JSON：
        # 改分节文本 + 自己解析，解析失败再退回 JSON 路子。
        parsed = _parse_sections(intel.llm_text(
            _local_prompt(item, sources), tr, max_tokens=1800, timeout=600,
            kind="deepen"))
        if parsed:
            parsed["sources"] = sources
            parsed["via"] = "local"
            parsed["generated_at"] = datetime.now().isoformat(timespec="seconds")
            parsed["title"] = item.get("title_zh") or item.get("title")
            parsed["orig_title"] = item.get("title")
            parsed["image"] = (item.get("image") or "").strip()
            return parsed
        intel.log("[deepen] 本地分节解析失败，退回 JSON 路子")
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
    if not parsed and cloud_fallback(cfg):
        online = intel.online_endpoint(cfg)
        if online:
            parsed = intel.llm_json(prompt, online, timeout=600, max_tokens=3500, kind="deepen")
            if not parsed:
                # 云端开着思考也偶尔把 JSON 撑坏，再试一次关思考
                parsed = intel.llm_json(prompt, dict(online, no_think=True),
                                        timeout=600, max_tokens=3000, kind="deepen")
            if parsed:
                via = "online"
                intel.log("[deepen] 本地不可用，这次简报走了云端")
    if not parsed:
        parsed = {"summary": "（本地模型没能生成简报，以下是搜索到的原始资料）",
                  "facts": [], "angles": [], "impact": "",
                  "unknowns": [], "citations": []}
    for key_name in ("facts", "angles", "unknowns"):
        if isinstance(parsed.get(key_name), list):
            parsed[key_name] = [_cap_cites(x) for x in parsed[key_name]]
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


def _url_key(url: str) -> str:
    import hashlib
    return "url-" + hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:16]


def cached_url(url: str) -> dict | None:
    try:
        blob = json.loads((DEEPEN_DIR / f"{_url_key(url)}.json").read_text(encoding="utf-8"))
        return blob if blob.get("summary") else None
    except (OSError, ValueError):
        return None


def deepen_url(url: str, title: str, summary: str = "") -> dict:
    """给「资讯」板块的条目深挖：它不在数据库里，所以按 URL 走。

    读正文对纯 JS 渲染的站（网易、部分门户）经常抽不出来，
    深挖靠搜索引擎补料反而更稳 —— 所以资讯卡片上深挖优先于读。
    """
    url = (url or "").strip()
    if not url:
        return {"error": "缺 url"}
    hit = cached_url(url)
    if hit:
        return hit
    cfg = load_config_cfg()
    item = {"title": title or "", "title_zh": title or "", "summary": summary or "",
            "url": url, "image": ""}
    query = (title or "").strip()[:120]
    sources = search_context(item, cfg, query=query)
    brief = build_brief(item, sources, cfg)
    brief["url"] = url
    brief["title"] = title or brief.get("summary") or url
    brief["orig_title"] = title or ""
    try:
        DEEPEN_DIR.mkdir(parents=True, exist_ok=True)
        (DEEPEN_DIR / f"{_url_key(url)}.json").write_text(
            json.dumps(brief, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return brief


def load_config_cfg() -> dict:
    import gui
    return gui.load_config()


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
