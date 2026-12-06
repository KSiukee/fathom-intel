#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""开放学术数据源的薄封装：OpenAlex（相关论文）、Unpaywall（免费全文）。

为什么不用 Semantic Scholar：实测 429（不给 key 就限流）。
为什么不用 Crossref 找相关：它只给元数据，没有引用关系。

两者都要求带邮箱进「礼貌池」（能快一点，也不容易被封）：
- OpenAlex: ?mailto=...
- Unpaywall: ?email=...
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

UA = "Fathom/1.0 (personal news brief; mailto:%s)"
# 礼貌池邮箱：两个 API 都要（OpenAlex 用 ?mailto=，Unpaywall 用 ?email=）。
# 实测 example.com 会被 Unpaywall 拒（422），所以用格式正常的占位地址；
# 想填自己的可在 config 里加 papers.mailto（见 set_mail）。
MAIL = "fathom.brief@gmail.com"
TIMEOUT = 25


def _get(url: str, timeout: float = TIMEOUT) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA % MAIL, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


# ── OpenAlex ────────────────────────────────────────────────────────────

def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def abstract_of(work: dict) -> str:
    """OpenAlex 的摘要是倒排索引 {词: [位置...]}，按位置拼回原句。"""
    idx = work.get("abstract_inverted_index") or {}
    if not isinstance(idx, dict):
        return ""
    pos: dict[int, str] = {}
    for word, spots in idx.items():
        for p in spots or []:
            try:
                pos[int(p)] = word
            except (TypeError, ValueError):
                continue
    if not pos:
        return ""
    return " ".join(pos[i] for i in sorted(pos))


def _work_item(w: dict, why: str = "") -> dict:
    locs = (w.get("locations") or [])
    oa_url = ""
    for loc in locs:
        if (loc or {}).get("is_oa") and (loc.get("landing_page_url") or loc.get("pdf_url")):
            oa_url = loc.get("landing_page_url") or loc.get("pdf_url") or ""
            break
    doi = (w.get("doi") or "").replace("https://doi.org/", "")
    primary = (w.get("primary_location") or {})
    venue = ((primary.get("source") or {}).get("display_name")
             or (w.get("host_venue") or {}).get("display_name") or "")
    ids = w.get("ids") or {}
    arxiv = ""
    for key in ("doi",):                      # 10.48550/arXiv.2412.01234
        d = (ids.get(key) or "")
        m = re.search(r"arXiv\.(\d{4}\.\d{4,5})", d, re.I)
        if m:
            arxiv = m.group(1) + "v1"
    m2 = re.search(r"arxiv\.org/abs/(\d{4}\.\d{4,5})", json.dumps(locs), re.I)
    if not arxiv and m2:
        arxiv = m2.group(1) + "v1"
    return {
        "src": "openalex",
        "id": w.get("id") or "",
        "arxiv": arxiv,
        "title": (w.get("title") or w.get("display_name") or "").strip(),
        "published": str(w.get("publication_date") or w.get("publication_year") or ""),
        "cats": [((primary.get("source") or {}).get("type") or "")] if venue else [],
        "venue": venue,
        "doi": doi,
        "oa": bool((w.get("open_access") or {}).get("is_oa")),
        "oa_url": oa_url,
        "cited_by": int(w.get("cited_by_count") or 0),
        "url": (primary.get("landing_page_url") or w.get("id") or ""),
        "abstract": abstract_of(w)[:900],
        "why": why,
        "match": None,
    }


def find_work(title: str) -> dict:
    """按标题找 OpenAlex 里对应的那篇（标题规范化后取最像的）。"""
    if not (title or "").strip():
        return {}
    q = urllib.parse.quote(title[:220])
    url = (f"https://api.openalex.org/works?search={q}"
           f"&per-page=5&mailto={MAIL}")
    try:
        data = _get(url)
    except Exception:  # noqa: BLE001
        return {}
    want = _norm_title(title)
    best, best_score = {}, 0.0
    for w in data.get("results") or []:
        have = _norm_title(w.get("title") or w.get("display_name") or "")
        if not have:
            continue
        if have == want:
            return w
        a, b = set(want.split()), set(have.split())
        score = len(a & b) / max(1, len(a | b))
        if score > best_score:
            best, best_score = w, score
    return best if best_score >= 0.45 else {}


def _concepts(w: dict) -> set[str]:
    out = set()
    for c in (w.get("concepts") or [])[:8]:
        name = (c or {}).get("display_name")
        if name:
            out.add(name.lower())
    for c in (w.get("topics") or [])[:4]:
        name = (c or {}).get("display_name")
        if name:
            out.add(name.lower())
    return out


def related(title: str, limit: int = 6, abstract: str = "") -> dict:
    """相关论文：引文相近 → 谁引用了它 → 同主题检索 → 它引用的基础工作。

    实测教训：新论文（被引 0）既没有 related_works 也没人引用，只能靠「同主题检索」；
    而它的参考文献几乎全是 Matplotlib/PPO 这类工具与经典，直接列出来没用。
    """
    work = find_work(title)
    if not work:
        return {"ok": False, "error": "OpenAlex 里没找到这篇"}
    me = work.get("id")
    seen = {me}
    mine = _concepts(work)
    out: list[dict] = []

    titles: set[str] = set()

    def add(w: dict, why: str) -> None:
        if len(out) >= limit or w.get("id") in seen:
            return
        title_n = _norm_title(w.get("title") or "")
        if not title_n or title_n in titles:      # 同一工作的多个版本别列两次
            return
        seen.add(w.get("id"))
        titles.add(title_n)
        out.append(_work_item(w, why))

    # ① related_works：OpenAlex 用引文耦合算的「最相近」
    rel = [x for x in (work.get("related_works") or []) if x and x not in seen][:limit]
    if rel:
        try:
            flt = "|".join(i.rsplit("/", 1)[-1] for i in rel)
            for w in (_get(f"https://api.openalex.org/works?filter=openalex_id:{flt}"
                           f"&per-page={limit}&mailto={MAIL}").get("results") or []):
                add(w, "引文相近")
        except Exception:  # noqa: BLE001
            pass

    # ② 谁引用了它（对这个领域更新）
    if len(out) < limit and work.get("cited_by_api_url"):
        try:
            for w in (_get(f"{work['cited_by_api_url']}&per-page={limit}"
                           f"&sort=publication_date:desc&mailto={MAIL}").get("results") or []):
                add(w, "引用了这篇")
        except Exception:  # noqa: BLE001
            pass

    # ③ 同主题检索：新论文只能靠这个（按标题 + 摘要关键词）
    if len(out) < limit:
        q = urllib.parse.quote((title or "")[:200])
        try:
            rows = (_get(f"https://api.openalex.org/works?search={q}"
                         f"&per-page=20&sort=relevance_score:desc&mailto={MAIL}")
                    .get("results") or [])
        except Exception:  # noqa: BLE001
            rows = []
        want = set(_norm_title(title).split())
        this_year = int(work.get("publication_year") or 0)

        def sim(w: dict) -> float:
            have = set(_norm_title(w.get("title") or "").split())
            overlap = len(have & want) / max(1, len(want))
            concept = len(mine & _concepts(w))
            try:
                year = int(str(w.get("publication_year") or 0))
            except ValueError:
                year = 0
            fresh = 1.0 if (this_year and year >= this_year - 3) else 0.0
            return overlap + 0.2 * concept + 0.25 * fresh

        picked = []
        for w in sorted([x for x in rows if x.get("id") not in seen],
                        key=sim, reverse=True):
            concept = len(mine & _concepts(w))
            try:
                year = int(str(w.get("publication_year") or 0))
            except ValueError:
                year = 0
            # 老论文只有在概念重合够多时才算相关，否则就是标题撞词
            if this_year and year and year < this_year - 8 and concept < 2:
                continue
            picked.append(w)
            if len(picked) >= limit:
                break
        for w in picked:
            add(w, "同主题")

    # ④ 它引用的基础工作（只补到够数，且要求概念重合，避免 Matplotlib 那类工具）
    if len(out) < limit and mine:
        refs = [x for x in (work.get("referenced_works") or []) if x not in seen][:30]
        if refs:
            try:
                flt = "|".join(r.rsplit("/", 1)[-1] for r in refs)
                rows = (_get(f"https://api.openalex.org/works?filter=openalex_id:{flt}"
                             f"&per-page=30&mailto={MAIL}").get("results") or [])
            except Exception:  # noqa: BLE001
                rows = []
            rows.sort(key=lambda w: len(mine & _concepts(w)), reverse=True)
            for w in rows:
                if len(mine & _concepts(w)) < 2:      # 概念至少重合两个才算"同领域基础"
                    break
                add(w, "引用过的基础工作")

    return {"ok": True, "src": "openalex", "items": out[:limit],
            "matched": {"title": work.get("title"),
                        "cited_by": int(work.get("cited_by_count") or 0),
                        "oa": bool((work.get("open_access") or {}).get("is_oa")),
                        "doi": (work.get("doi") or "").replace("https://doi.org/", ""),
                        "id": me}}


# ── Unpaywall ───────────────────────────────────────────────────────────

def free_copy(doi: str) -> dict:
    """给一个 DOI，问 Unpaywall：有没有合法的免费全文？"""
    doi = (doi or "").strip()
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi)
    if not doi:
        return {"ok": False, "error": "缺 DOI"}
    m = re.search(r"10\.48550/arxiv\.(\d{4}\.\d{4,5})", doi, re.I)
    if m:                                  # arXiv 的 DOI：它本身就是免费的，不用查
        aid = m.group(1)
        return {"ok": True, "is_oa": True, "doi": doi, "host": "arxiv",
                "title": f"arXiv:{aid}", "url": f"https://arxiv.org/abs/{aid}",
                "pdf": f"https://arxiv.org/pdf/{aid}", "count": 1,
                "journal": "arXiv", "year": ""}
    url = f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}?email={MAIL}"
    try:
        d = _get(url)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}：查不到这个 DOI"}
    best = d.get("best_oa_location") or {}
    locs = [x for x in (d.get("oa_locations") or []) if x]
    pdf = best.get("url_for_pdf") or ""
    page = best.get("url") or best.get("url_for_landing_page") or ""
    return {"ok": True, "is_oa": bool(d.get("is_oa")), "doi": doi,
            "title": d.get("title") or "",
            "journal": d.get("journal_name") or "",
            "year": d.get("year") or "",
            "pdf": pdf, "url": page,
            "host": (best.get("host_type") or ""),
            "count": len(locs)}


def set_mail(addr: str) -> None:
    """允许用配置覆盖礼貌池邮箱（config: papers.mailto）。"""
    global MAIL
    a = (addr or "").strip()
    if "@" in a and "." in a.split("@")[-1]:
        MAIL = a
