#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenReview 评审：给论文找公开的同行评审意见。

接口实况（2026-12 实测，免登录）：
- `GET /notes?forum=X`            → 403（要登录，拿不到整串）
- `GET /notes?id=X`               → 403
- `GET /notes/search?term=...`    → **能用**，返回完整 note（含 rating/strengths/weaknesses）
- `openreview.net/forum?id=X`     → 只有 4.7KB 的空壳 HTML（客户端渲染），抓不到内容

所以只能走搜索：先按标题找到「投稿」note（它的 id 就是 forum），
再把搜索结果里 forum 相同、invitation 是 *Review* 的 note 当作这篇的评审。
局限：搜索只返回**正文里含标题词**的评审，可能不全（实测 ICLR 2024 oral 拿到 2/3 条），
所以界面上必须写清「搜到 N 条，可能不全」，不能假装是全部。
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

UA = "Fathom/1.0 (personal paper reader; mailto:fathom.brief@gmail.com)"
BASE = "https://api2.openreview.net"
TIMEOUT = 30
PAGES = 3          # 每页 50 条，3 页 = 150 条候选


def _get(url: str, timeout: float = TIMEOUT) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def val(note: dict, key: str):
    """v2 的字段是 {"value": ...}，v1 是裸值。"""
    c = (note or {}).get("content") or {}
    v = c.get(key)
    return v.get("value") if isinstance(v, dict) else v


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _num(v):
    """'8: accept, good paper' → 8；'3' → 3；解析不出返回 None。"""
    if isinstance(v, (int, float)):
        return float(v)
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)", str(v or ""))
    return float(m.group(1)) if m else None


def _inv(note: dict) -> str:
    inv = note.get("invitations") or []
    return str(inv[0]) if inv else ""


def search(term: str, pages: int = PAGES) -> list[dict]:
    """按词搜 note，最多翻 pages 页。"""
    out: list[dict] = []
    for page in range(pages):
        url = (f"{BASE}/notes/search?term={urllib.parse.quote(term)}"
               f"&limit=50&offset={page * 50}")
        try:
            got = _get(url).get("notes") or []
        except Exception:  # noqa: BLE001
            break
        out.extend(got)
        if len(got) < 50:
            break
    return out


def find(title: str) -> dict:
    """按标题找投稿 note（forum id + venue）。"""
    want = _norm(title)
    if not want:
        return {}
    notes = search(title)
    for n in notes:
        if not _inv(n).endswith("/Submission"):
            continue
        if _norm(val(n, "title")) == want:
            return {"note": n, "forum": n.get("id"),
                    "venue": str(val(n, "venue") or ""),
                    "decision": str(val(n, "decision") or ""),
                    "notes": notes}
    # 标题没完全一致时，退一步认前缀相同的（会议版标题常带副标题）
    for n in notes:
        if not _inv(n).endswith("/Submission"):
            continue
        have = _norm(val(n, "title"))
        if have and (have.startswith(want[:60]) or want.startswith(have[:60])):
            return {"note": n, "forum": n.get("id"),
                    "venue": str(val(n, "venue") or ""),
                    "decision": str(val(n, "decision") or ""),
                    "notes": notes}
    return {"notes": notes}


def reviews(title: str, limit: int = 10) -> dict:
    """拿这篇论文的公开评审。"""
    hit = find(title)
    if not hit.get("forum"):
        return {"ok": False, "scanned": len(hit.get("notes") or []),
                "error": "OpenReview 上没找到这篇的投稿（可能不是 ICLR/NeurIPS/TMLR 等收录）"}
    forum = hit["forum"]
    rows = []
    for n in hit.get("notes") or []:
        if n.get("forum") != forum:
            continue
        kind = _inv(n).rsplit("/", 1)[-1]
        if "Review" not in kind:
            continue
        rows.append({
            "inv": kind,
            "rating": _num(val(n, "rating")),
            "rating_text": str(val(n, "rating") or ""),
            "confidence": _num(val(n, "confidence")),
            "soundness": _num(val(n, "soundness")),
            "presentation": _num(val(n, "presentation")),
            "contribution": _num(val(n, "contribution")),
            "summary": str(val(n, "summary") or "")[:400],
            "strengths": str(val(n, "strengths") or "")[:600],
            "weaknesses": str(val(n, "weaknesses") or "")[:600],
        })
    rows.sort(key=lambda r: (r["rating"] is None, -(r["rating"] or 0)))
    nums = [r["rating"] for r in rows if r["rating"] is not None]
    return {"ok": True, "forum": forum, "venue": hit.get("venue") or "",
            "decision": hit.get("decision") or "",
            "url": f"https://openreview.net/forum?id={forum}",
            "scanned": len(hit.get("notes") or []),
            "count": len(rows),
            "avg": round(sum(nums) / len(nums), 1) if nums else None,
            "low": min(nums) if nums else None,
            "high": max(nums) if nums else None,
            "reviews": rows[:limit],
            "partial": True}      # 搜索口径必然不全，界面要说清
