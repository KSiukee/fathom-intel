"""论文：列表（arXiv API，**只在点开「论文」时拉**）+ 全文（HTML 版）+ 分块翻译（磁盘缓存）。

三条设计约束：

1. **不跟日常抓取走**。日报那套（RSS → 聚类 → 判读）跟论文是两种东西：
   论文按提交日期排、量大、正文长。混进去会拖慢每天那一轮，还会把 token 花在没人看的论文上。
   所以这里只有 `list_papers()` 一个入口，而它只由「点论文栏目」这个动作触发。

2. **摘要先翻、全文按需**。实测：摘要 264~387 token（约 0.14 分），
   全文 16k~18k token（约 3 分）。一进页面就翻全文，等于每次开都烧 3 分钱。

3. **全文只认 HTML 版**。纯标准库解不了 PDF，`arxiv.org/html/<id>` 有就用，没有就只给摘要，
   并且如实告诉用户「这篇只有 PDF」。
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = (Path(__import__("sys").executable).resolve().parent
        if getattr(__import__("sys"), "frozen", False) else Path(__file__).resolve().parent)
DATA = ROOT / "data"
PAPERS = DATA / "papers"

API = "http://export.arxiv.org/api/query"
NS = {"a": "http://www.w3.org/2005/Atom"}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Fathom-papers/1.0"
LIST_TTL = 3 * 3600          # 列表缓存 3 小时；点栏目时若过期才真去拉
CHUNK_CHARS = 1200           # 每次翻译的字符上限（按段落边界切）
DEFAULT_CATS = ["cs.AI", "cs.CL", "cs.LG"]

STATE = {"id": "", "running": False, "done": 0, "total": 0, "msg": "", "error": ""}
_LOCK = threading.Lock()


def _dir() -> Path:
    PAPERS.mkdir(parents=True, exist_ok=True)
    return PAPERS


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _stars_path() -> Path:
    return _dir() / "stars.json"


def _seen_path() -> Path:
    return _dir() / "seen.json"


def stars() -> dict:
    """{id: {"title":..., "at": iso}}"""
    return _read_json(_stars_path(), {})


def toggle_star(pid: str, title: str = "") -> dict:
    pid = _safe_id(pid)
    st = stars()
    if pid in st:
        st.pop(pid, None)
    else:
        st[pid] = {"title": title[:200], "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    _write_json(_stars_path(), st)
    return {"ok": True, "starred": pid in st, "count": len(st)}


def seen() -> dict:
    """{id: 首次看到的日期 YYYY-MM-DD}"""
    return _read_json(_seen_path(), {})


def _safe_id(pid: str) -> str:
    """只留字母数字点横线，防路径穿越（cid 那次教训）。

    光过滤字符还不够：`../../etc/passwd` 会变成 `....etcpasswd`——没有斜杠确实穿不出去，
    但一堆前导点看着就脏。这里再把首尾的点和横线剥掉、把连续点折成一个。
    """
    s = "".join(ch for ch in (pid or "") if ch.isalnum() or ch in ".-_")[:60]
    s = s.strip(".-_")
    while ".." in s:
        s = s.replace("..", ".")
    if not s or set(s) <= set(".-_"):
        raise ValueError("论文 id 不合法")
    return s


def _get(url: str, timeout: float = 25.0, max_bytes: int = 4_000_000) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/atom+xml,text/html,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(max_bytes)


def _cfg_cats(cfg: dict) -> list[str]:
    c = ((cfg.get("papers") or {}).get("categories") or DEFAULT_CATS)
    return [str(x) for x in c if str(x).strip()] or DEFAULT_CATS


def _cfg_max(cfg: dict) -> int:
    try:
        n = int((cfg.get("papers") or {}).get("max") or 25)
    except (TypeError, ValueError):
        n = 25
    return max(5, min(60, n))


# ------------------------------------------------------------------ 列表

def _parse_feed(xml: bytes) -> list[dict]:
    out = []
    root = ET.fromstring(xml)
    for e in root.findall("a:entry", NS):
        aid = (e.findtext("a:id", default="", namespaces=NS) or "").strip()
        m = re.search(r"abs/([^v]+)v(\d+)", aid)
        if not m:
            continue
        pid = f"{m.group(1)}v{m.group(2)}"
        title = re.sub(r"\s+", " ", e.findtext("a:title", default="", namespaces=NS) or "").strip()
        summary = re.sub(r"\s+", " ", e.findtext("a:summary", default="", namespaces=NS) or "").strip()
        pub = (e.findtext("a:published", default="", namespaces=NS) or "")[:10]
        cats = [c.get("term") for c in e.findall("a:category", NS) if c.get("term")]
        authors = [a.findtext("a:name", default="", namespaces=NS)
                   for a in e.findall("a:author", NS)][:4]
        out.append({"id": pid, "title": title, "abstract": summary, "published": pub,
                    "cats": cats[:3], "authors": [a for a in authors if a],
                    "url": f"https://arxiv.org/abs/{pid}"})
    return out


def _decorate(items: list[dict], include_old: bool = False) -> dict:
    """给每条打上 星标 / 是否今天第一次见，并把「以前看过的」过滤掉。

    跨天去重就靠 `seen.json`：第一次见到某篇时记下当天日期；
    之后再出现、且不是今天第一次见、也没打星 → 不显示（省得每天翻同样 25 篇）。
    """
    today = time.strftime("%Y-%m-%d")
    st = stars()
    sn = seen()
    touched = False
    out: list[dict] = []
    hidden = 0
    for it in items:
        pid = str(it.get("id") or "")
        if not pid:
            continue
        first = sn.get(pid)
        if first is None:
            sn[pid] = today
            touched = True
            first = today
        row = dict(it)
        row["starred"] = pid in st
        row["is_new"] = (first == today)
        row["first_seen"] = first
        if not include_old and not row["is_new"] and not row["starred"]:
            hidden += 1
            continue
        out.append(row)
    if touched:
        _write_json(_seen_path(), sn)
    absm = abs_cache()
    for x in out:
        pid = str(x.get("id")) or ""
        z = absm.get(pid, "")
        if not z:                      # 早期版本把摘要译文存在全文缓存里，兼容一下别重复收费
            z = (load_paper(pid).get("abstract_zh") or "") if pid else ""
        x["zh"] = _clean_zh(z)
    return {"items": out, "hidden_old": hidden, "starred": len(st),
            "new_count": sum(1 for x in out if x["is_new"]), "auto": None}


def list_papers(cfg: dict, force: bool = False, include_old: bool = False) -> dict:
    """拉列表（有 3 小时缓存）。**只由「点论文栏目」触发，不在日常抓取里。**"""
    path = _dir() / "list.json"
    if not force and path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - float(cached.get("at") or 0) < LIST_TTL:
                _d = _decorate(cached.get("items") or [], include_old)
                _d["auto"] = auto_enabled(cfg)
                return {"ok": True, "cached": True, "at": cached.get("at"),
                        **_d, "error": ""}
        except (OSError, ValueError):
            pass
    cats = _cfg_cats(cfg)
    q = " OR ".join(f"cat:{c}" for c in cats)
    url = (f"{API}?search_query={urllib.parse.quote(q)}"
           f"&sortBy=submittedDate&sortOrder=descending&max_results={_cfg_max(cfg)}")
    try:
        items = _parse_feed(_get(url, timeout=30))
    except Exception as exc:  # noqa: BLE001
        # 拉不到就退回旧缓存，别让栏目变白板
        if path.exists():
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
                _d2 = _decorate(old.get("items") or [], include_old)
                _d2["auto"] = auto_enabled(cfg)
                return {"ok": True, "cached": True, "stale": True, "at": old.get("at"),
                        **_d2, "error": f"{type(exc).__name__}：拉取失败，显示上次的"}
            except (OSError, ValueError):
                pass
        return {"ok": False, "items": [], "error": f"{type(exc).__name__}：拉取失败"}
    if not items:
        return {"ok": False, "items": [], "error": "arXiv 没返回条目"}
    blob = {"at": time.time(), "cats": cats, "items": items}
    _write_json(path, blob)
    _d3 = _decorate(items, include_old)
    _d3["auto"] = auto_enabled(cfg)
    return {"ok": True, "cached": False, "at": blob["at"],
            **_d3, "error": ""}


# ------------------------------------------------------------------ 正文

def _paper_path(pid: str) -> Path:
    return _dir() / f"{_safe_id(pid)}.json"


def load_paper(pid: str) -> dict:
    try:
        return json.loads(_paper_path(pid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_paper(pid: str, data: dict) -> None:
    try:
        _paper_path(pid).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _title_terms(title: str, limit: int = 6) -> list[str]:
    """标题里的实词，用来拼 arXiv 的检索式。"""
    STOP = {"the", "and", "for", "with", "from", "that", "this", "into", "via", "are",
            "not", "but", "its", "our", "you", "all", "can", "how", "why", "what",
            "toward", "towards", "using", "based", "under", "over", "when", "which"}
    words = re.findall(r"[A-Za-z][A-Za-z\-]{3,}", title or "")
    out = []
    for w in words:
        wl = w.lower()
        if wl in STOP or wl in out:
            continue
        out.append(wl)
        if len(out) >= limit:
            break
    return out


def related(pid: str, cfg: dict | None = None, limit: int = 6) -> dict:
    """找相关论文：优先 OpenAlex（有引用关系），失败退回 arXiv 标题检索。"""
    pid = _safe_id(pid)
    cache_path = _dir() / f"{pid}.related.json"
    cached = _read_json(cache_path, {})
    if cached.get("items") and (time.time() - float(cached.get("at") or 0) < 7 * 86400):
        return {"ok": True, "cached": True, **cached}
    item = _item_of(pid)
    title = (item.get("title") or "").strip()
    res = {}
    if title:
        try:
            import openalex
            if cfg:
                openalex.set_mail(((cfg.get("papers") or {}).get("mailto") or ""))
            res = openalex.related(title, limit=limit)
        except Exception as exc:  # noqa: BLE001
            log_quiet(f"[papers] openalex 失败 {type(exc).__name__}，退回 arXiv")
            res = {}
    if not (res.get("ok") and res.get("items")):
        res = _related_arxiv(pid, limit)
        res["fallback"] = "arxiv"
    if res.get("ok"):
        blob = {"at": time.time(), "src": res.get("src") or "arxiv",
                "items": res.get("items") or [], "matched": res.get("matched") or {}}
        if res.get("terms"):
            blob["terms"] = res["terms"]
        _write_json(cache_path, blob)
        return {"ok": True, "cached": False, **blob}
    if cached.get("items"):
        return {"ok": True, "cached": True, "stale": True, **cached,
                "error": "这次没取到，显示上次的"}
    return res


def log_quiet(msg: str) -> None:
    try:
        import intel
        intel.log(msg)
    except Exception:  # noqa: BLE001
        pass


def _related_arxiv(pid: str, limit: int = 6) -> dict:
    """找相关论文：arXiv 自己的检索接口，纯 API、不花 token。

    检索式用标题里的实词做 AND，排序按相关度；排除自己。
    """
    pid = _safe_id(pid)
    cache_path = _dir() / f"{pid}.related.json"
    cached = _read_json(cache_path, {})
    if cached.get("items") and (time.time() - float(cached.get("at") or 0) < 7 * 86400):
        return {"ok": True, "cached": True, **cached}
    item = _item_of(pid)
    title = (item.get("title") or "").strip()
    if not title:
        paper = load_paper(pid) or detail(pid)
        title = (paper.get("title") or "").strip()
    terms = _title_terms(title)
    if not terms:
        return {"ok": False, "error": "这篇没有标题，没法找相关"}
    # 检索式：标题词 OR（短语检索太严，只能命中自己；AND 太宽，混进大量无关老论文）
    q = " OR ".join(f"ti:{t}" for t in terms)
    url = (f"{API}?search_query={urllib.parse.quote(q)}"
           f"&sortBy=relevance&sortOrder=descending&max_results=25")
    try:
        rows = _parse_feed(_get(url, timeout=30))
    except Exception as exc:  # noqa: BLE001
        if cached.get("items"):
            return {"ok": True, "cached": True, "stale": True, **cached,
                    "error": f"{type(exc).__name__}：拉取失败，显示上次的"}
        return {"ok": False, "error": f"{type(exc).__name__}：arXiv 检索失败"}

    base = pid.split("v")[0]
    mine = set(_title_terms(title, limit=20)) | set(_title_terms(
        (item.get("abstract") or ""), limit=40))
    year_now = int(time.strftime("%Y"))

    def score(r: dict) -> tuple:
        words = set(_title_terms(r.get("title") or "", limit=20)) | set(
            _title_terms(r.get("abstract") or "", limit=40))
        overlap = len(mine & words) / max(1, len(mine) or 1)
        try:
            year = int((r.get("published") or "9999")[:4])
        except ValueError:
            year = 9999
        return (round(overlap, 3), -abs(year_now - year))

    cand = [r for r in rows if not str(r.get("id", "")).startswith(base)]
    # 近 4 年优先：读论文的人要的是「最近谁在做」，不是 2018 年的老文
    recent = [r for r in cand if (r.get("published") or "") >= f"{year_now - 4}-01-01"]
    pool = recent if len(recent) >= 3 else cand
    items = sorted(pool, key=score, reverse=True)[:limit]
    for r in items:
        r["match"] = round(score(r)[0] * 100)
    blob = {"at": time.time(), "terms": terms, "items": items}
    _write_json(cache_path, blob)
    return {"ok": True, "cached": False, **blob}


# ── 精读队列：把要读的论文排成一条线，逐篇走「结论→方法→结果→相关→评审→听」
def _queue_path() -> Path:
    return _dir() / "queue.json"


def queue_get() -> dict:
    blob = _read_json(_queue_path(), {})
    items = [x for x in (blob.get("items") or []) if isinstance(x, str)]
    return {"ok": True, "items": items, "at": blob.get("at") or 0}


def queue_add(pid: str) -> dict:
    pid = _safe_id(pid)
    blob = _read_json(_queue_path(), {})
    items = [x for x in (blob.get("items") or []) if isinstance(x, str)]
    if pid in items:
        return {"ok": True, "items": items, "dup": True}
    items.append(pid)
    _write_json(_queue_path(), {"items": items, "at": time.time()})
    return {"ok": True, "items": items, "dup": False}


def queue_remove(pid: str) -> dict:
    pid = _safe_id(pid)
    blob = _read_json(_queue_path(), {})
    items = [x for x in (blob.get("items") or []) if isinstance(x, str) and x != pid]
    _write_json(_queue_path(), {"items": items, "at": time.time()})
    return {"ok": True, "items": items}


def queue_next(pid: str = "") -> dict:
    """队列里下一篇（跳过当前这篇）。"""
    items = queue_get()["items"]
    if not items:
        return {"ok": True, "next": ""}
    if pid and pid in items:
        i = items.index(pid)
        nxt = items[i + 1] if i + 1 < len(items) else ""
    else:
        nxt = items[0]
    return {"ok": True, "next": nxt, "items": items}


def reviews(pid: str, limit: int = 10) -> dict:
    """这篇的 OpenReview 公开评审（30 天缓存）。"""
    pid = _safe_id(pid)
    cache_path = _dir() / f"{pid}.reviews.json"
    cached = _read_json(cache_path, {})
    if cached and (time.time() - float(cached.get("at") or 0) < 30 * 86400):
        return {"cached": True, **cached}
    item = _item_of(pid)
    title = (item.get("title") or "").strip()
    if not title:
        title = (load_paper(pid).get("title") or "").strip()
    if not title:
        return {"ok": False, "error": "没有标题，查不了评审"}
    try:
        import openreview
        res = openreview.reviews(title, limit=limit)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": f"{type(exc).__name__}：查评审失败"}
    res["at"] = time.time()
    res["title"] = title
    _write_json(cache_path, res)
    return {"cached": False, **res}


def free_copy(doi: str, cfg: dict | None = None) -> dict:
    """查这篇有没有合法的免费全文（Unpaywall）。"""
    try:
        import openalex
        if cfg:
            openalex.set_mail(((cfg.get("papers") or {}).get("mailto") or ""))
        return openalex.free_copy(doi)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}：{exc}"}


def detail(pid: str) -> dict:
    """取正文：优先 HTML 版全文；没有就退回摘要。结果落盘。"""
    pid = _safe_id(pid)
    cached = load_paper(pid)
    if cached.get("paras"):
        return {"ok": True, "cached": True, **cached}
    import reader

    meta = {"id": pid, "title": "", "abstract": "", "paras": [], "has_html": False,
            "at": time.time(), "url": f"https://arxiv.org/abs/{pid}"}
    # ① 摘要页：标题 + abstract
    try:
        r = reader.extract(meta["url"], timeout=20)
        if r.get("ok"):
            meta["title"] = r.get("title") or ""
            for p in r.get("paras") or []:
                if p.lower().startswith("abstract"):
                    meta["abstract"] = p
                    break
            if not meta["abstract"] and (r.get("paras") or []):
                meta["abstract"] = r["paras"][0]
    except Exception:  # noqa: BLE001
        pass
    # ② HTML 全文（有就上，没有就算了）；顺手取第一张插图当封面
    try:
        h = reader.extract(f"https://arxiv.org/html/{pid}", timeout=30)
        if h.get("ok") and (h.get("chars") or 0) > 3000:
            meta["paras"] = h.get("paras") or []
            try:
                img = reader.first_image(f"https://arxiv.org/html/{pid}")
                if img:
                    meta["image"] = img
            except Exception:  # noqa: BLE001
                pass
            meta["has_html"] = True
            meta["title"] = meta["title"] or h.get("title") or ""
    except Exception:  # noqa: BLE001
        pass
    if not meta["paras"] and not meta["abstract"]:
        return {"ok": False, "error": "取不到这篇（可能只有 PDF）", "id": pid}
    save_paper(pid, meta)
    return {"ok": True, "cached": False, **meta}


# ------------------------------------------------------------------ 翻译

def _chunks(paras: list[str]) -> list[list[int]]:
    """按段落切成 ≤CHUNK_CHARS 的块，返回每块的段落下标。"""
    out, cur, size = [], [], 0
    for i, p in enumerate(paras):
        n = len(p)
        if cur and size + n > CHUNK_CHARS:
            out.append(cur)
            cur, size = [], 0
        cur.append(i)
        size += n
    if cur:
        out.append(cur)
    return out


def estimate(paper: dict, scope: str) -> dict:
    """粗估 token 与花费（英文 4 字符≈1 token；中文输出按 1.2 倍算）。"""
    if scope == "abstract":
        chars = len(paper.get("title") or "") + len(paper.get("abstract") or "")
    else:
        chars = sum(len(p) for p in (paper.get("paras") or []))
    tin = max(1, chars // 4)
    tout = int(tin * 1.2)
    cost = tin * 0.5 / 1e6 + tout * 2 / 1e6      # 与 config.prices.deepseek 一致
    return {"chars": chars, "tokens_in": tin, "tokens_out": tout,
            "cost": round(cost, 4), "minutes": max(1, round(tout / 600))}


def _translate_block(text: str, tr: dict) -> str:
    """正文在前、指令在后。

    实测（3 篇 arXiv 摘要，9B 与 Qwen4 对比）：
    - 「5 条规则 + 长正文」这种前置长指令，小模型容易直接抄原文（9B 3/3 复现），
      大模型也会被规则带着走（"括号给中文"那条让 Qwen4 加了 6 处括号注释）。
    - 「正文 + 一句短指令」在两边都稳定，括号注释降到 1 处。
    """
    import intel
    prompt = (
        text
        + "\n\n把上面的内容翻译成简体中文，只输出译文。"
          "专业术语（harness、benchmark 这类）保留英文，不要加括号注释；"
          "公式、变量名、引用编号原样保留；不要总结、不要翻译标题、不要输出任何前缀。"
    )
    # 用 _post_chat 而不是 llm_text：前者对 DeepSeek / 本地两套 thinking 参数都处理了，
    # 还会把 usage 记进账本（论文翻译花多少能看见）。
    # 论文才要 low：实测盲评 low 40 分 vs off 30 分。但 low 会让推理占 token，
    # 新闻那种短批量翻译用它会空回，所以只在这里按请求提升，不改服务端默认。
    extra = {"reasoning_effort": "low"} if intel._local_url(tr.get("base_url") or "") else None
    return (intel._post_chat([{"role": "user", "content": prompt}], tr,
                             temperature=0.2, max_tokens=2600, timeout=300,
                             kind="paper-translate", extra=extra) or "").strip()


def translate(pid: str, cfg: dict, scope: str = "abstract") -> dict:
    """翻译摘要或全文（同步调用；全文由 gui 起线程）。结果写回同一份缓存文件。"""
    pid = _safe_id(pid)
    paper = load_paper(pid)
    if not paper:
        paper = detail(pid)
        if not paper.get("ok"):
            return paper
    import intel
    tr = intel.llm_endpoint(cfg, "translate")
    if not (tr.get("base_url") or "").strip():
        return {"ok": False, "error": "没有可用的翻译端点（设置里配本地模型或 key）"}

    if scope == "abstract":
        head = (paper.get("title") or "").strip()
        body = (paper.get("abstract") or "").strip()
        if not body:
            return {"ok": False, "error": "这篇没有摘要"}
        out = _translate_block(f"Title: {head}\n\nAbstract: {body}", tr)
        if not out:
            return {"ok": False, "error": "模型没有返回译文"}
        paper["abstract_zh"] = out
        paper["model"] = tr.get("model") or ""
        paper["translated_at"] = time.time()
        save_paper(pid, paper)
        return {"ok": True, "scope": scope, "zh": out}

    paras = paper.get("paras") or []
    if not paras:
        return {"ok": False, "error": "这篇没有可翻的全文（只有 PDF）"}
    blocks = _chunks(paras)
    zh = paper.get("paras_zh") or {}
    with _LOCK:
        STATE.update(id=pid, running=True, done=len(zh), total=len(paras),
                     msg="开始翻译", error="")
    for bi, idxs in enumerate(blocks):
        todo = [i for i in idxs if str(i) not in zh]
        if not todo:
            continue
        text = "\n\n".join(paras[i] for i in todo)
        if len(text) < 40:
            for i in todo:
                zh[str(i)] = paras[i]
            continue
        got = _translate_block(text, tr)
        if not got:
            with _LOCK:
                STATE.update(running=False, error=f"第 {bi + 1}/{len(blocks)} 块没返回")
            paper["paras_zh"] = zh
            save_paper(pid, paper)
            return {"ok": False, "error": f"第 {bi + 1} 块翻译失败，已完成的保留着"}
        # 一块里多段时按空行切回
        parts = [x.strip() for x in re.split(r"\n\s*\n", got) if x.strip()]
        if len(parts) == len(todo):
            for i, t in zip(todo, parts):
                zh[str(i)] = t
        else:
            for i in todo:            # 段落数对不上就整块落在第一段，别丢内容
                zh[str(i)] = ""
            zh[str(todo[0])] = got
        paper["paras_zh"] = zh
        paper["model"] = tr.get("model") or ""
        save_paper(pid, paper)
        done = sum(1 for i in range(len(paras)) if zh.get(str(i)))
        with _LOCK:
            STATE.update(done=done, msg=f"{bi + 1}/{len(blocks)} 块")
    with _LOCK:
        STATE.update(running=False, done=len(paras), msg="完成")
    paper["paras_zh"] = zh
    paper["model"] = tr.get("model") or ""
    paper["translated_at"] = time.time()
    save_paper(pid, paper)
    return {"ok": True, "scope": scope, "paras_zh": zh}


def _clean_zh(text: str) -> str:
    """模型有时会把标题也翻进来、或加个「摘要：」前缀。标题卡上已经有了，摘要里不要。"""
    t = (text or "").strip()
    t = re.sub(r"^\s*标\s*题\s*[:：].*?(?=\n|$)", "", t).strip()
    t = re.sub(r"^\[[^\]]*\]\s*", "", t).strip()      # 开头的 [2612.06321v1]
    for _ in range(3):
        t2 = re.sub(r"^\s*摘\s*要\s*[:：]\s*", "", t)
        if t2 == t:
            break
        t = t2
    return t.strip()


def _abs_path() -> Path:
    return _dir() / "abs.json"


def abs_cache() -> dict:
    """{id: 中文摘要}。摘要译文单独存，列表渲染时直接用，不用去读全文缓存。"""
    return _read_json(_abs_path(), {})


def auto_enabled(cfg: dict) -> bool:
    return bool((cfg.get("papers") or {}).get("auto_abstract", True))


def _item_of(pid: str) -> dict:
    """从 list.json 里取这一条（标题 + 英文摘要），不碰全文缓存。"""
    lst = _read_json(_dir() / "list.json", {})
    for it in lst.get("items") or []:
        if str(it.get("id")) == pid:
            return it
    return {}


def translate_abstract(pid: str, cfg: dict) -> dict:
    """翻一条摘要（同步）。已经翻过的直接回缓存。"""
    pid = _safe_id(pid)
    cache = abs_cache()
    if cache.get(pid):
        return {"ok": True, "id": pid, "zh": cache[pid], "cached": True}
    item = _item_of(pid)
    if not item:
        return {"ok": False, "id": pid, "error": "列表里没有这条"}
    import intel
    tr = intel.llm_endpoint(cfg, "translate")
    if not (tr.get("base_url") or "").strip():
        return {"ok": False, "id": pid, "error": "没有可用的翻译端点"}
    # 只送摘要正文：标题卡上已经有，送进去模型就会翻一遍、还加「标题：/摘要：」前缀
    text = (item.get("abstract") or "").strip()
    if not text:
        return {"ok": False, "id": pid, "error": "这条没有摘要"}
    out = _clean_zh(_translate_block(text, tr))
    if not out:
        return {"ok": False, "id": pid, "error": "模型没有返回译文"}
    cache[pid] = out
    _write_json(_abs_path(), cache)
    return {"ok": True, "id": pid, "zh": out, "cached": False}


def translate_abstracts(ids: list[str], cfg: dict) -> dict:
    """批量翻摘要（并发 4）。已翻过的跳过，返回 {id: 译文}。"""
    cache = abs_cache()
    todo = []
    for pid in ids or []:
        try:
            pid = _safe_id(pid)
        except ValueError:
            continue
        if pid not in cache and pid not in todo:
            todo.append(pid)
    if not todo:
        return {"ok": True, "zh": cache, "translated": 0, "skipped": len(ids or [])}
    from concurrent.futures import ThreadPoolExecutor

    got, failed = {}, 0

    def one(pid: str) -> None:
        nonlocal failed
        try:
            r = translate_abstract(pid, cfg)
            if r.get("ok"):
                got[r["id"]] = r["zh"]
            else:
                failed += 1
        except Exception:  # noqa: BLE001
            failed += 1

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(one, todo))
    return {"ok": True, "zh": abs_cache(), "translated": len(got), "failed": failed}


BRIEF = {"id": "", "running": False, "started": 0.0, "msg": "", "error": ""}


def _brief_input(paper: dict, cap: int = 8000) -> str:
    """拼简报输入：摘要 + Intro 前两段 + 结论段。

    不用全文（16k token 太贵、也太慢）；论文的主要结论摘要里就有，
    方法细节靠 Intro，局限/总结靠 Conclusion。
    """
    paras = paper.get("paras") or []
    picked: list[str] = []
    abstract = (paper.get("abstract") or "").strip()
    if abstract:
        picked.append(abstract if abstract.lower().startswith("abstract") else "Abstract: " + abstract)
    body = [x for x in paras if (x or "").strip()]
    # Intro：摘要之后的前两段
    if body:
        picked.extend(body[:2])
    # 结论：找 Conclusion/Discussion 段落，找不到就取最后两段
    tail = []
    for i, x in enumerate(body):
        if re.match(r"^\W*(Conclusion|Conclusions|Discussion|Summary)\b", x, re.I):
            tail = body[i:i + 2]
            break
    if not tail and len(body) >= 3:
        tail = body[-2:]
    for t in tail:
        if t not in picked:
            picked.append(t)
    text = "\n\n".join(picked)
    return text[:cap]


def _brief_prompt(text: str) -> str:
    return (
        text
        + "\n\n上面是一篇论文的摘要、开头与结论。请用简体中文写一份给工程师看的简报，"
          "严格按下面四段输出，每段以方括号标题开头，不要加别的解释：\n"
          "【一句话结论】读完这句就知道这篇做了什么、结果如何\n"
          "【方法】两三句，说清核心做法\n"
          "【关键结果】列出 2~4 条带数字的结果（数字必须来自原文，没有就写“原文未给”）\n"
          "【局限】作者承认的或明显存在的局限，一到两句"
    )


def _parse_brief(raw: str) -> dict:
    """把【标题】分段解成 dict；解不出来就整段留着。"""
    out = {"tldr": "", "method": "", "results": "", "limits": "", "raw": ""}
    txt = (raw or "").strip()
    if not txt:
        return out
    marks = {"一句话结论": "tldr", "方法": "method", "关键结果": "results", "局限": "limits"}
    pat = re.compile(r"[【\[]\s*(一句话结论|方法|关键结果|局限)\s*[】\]]")
    parts = pat.split(txt)
    if len(parts) < 3:
        out["raw"] = txt
        return out
    for i in range(1, len(parts) - 1, 2):
        key = marks.get(parts[i].strip())
        if key:
            out[key] = parts[i + 1].strip()
    if not any(out[k] for k in ("tldr", "method", "results", "limits")):
        out["raw"] = txt
    return out


def cloud_fallback(cfg: dict) -> bool:
    """本地模型不可用时，论文简报要不要改走云端。

    跟深挖共用同一个开关（设置→模型 里那条），
    免得两个功能各有一个「兜底」勾选框。
    """
    import deepen
    return deepen.cloud_fallback(cfg)


def brief(pid: str, cfg: dict) -> dict:
    """生成论文简报（同步）。已生成过直接回缓存。"""
    pid = _safe_id(pid)
    paper = load_paper(pid) or detail(pid)
    if not paper.get("ok", True):
        return paper
    if paper.get("brief"):
        return {"ok": True, "cached": True, "brief": paper["brief"]}
    text = _brief_input(paper)
    if len(text) < 200:
        return {"ok": False, "error": "正文太少，生成不了简报"}
    import intel
    prompt = _brief_prompt(text)
    tr = intel.llm_endpoint(cfg, "translate")
    extra = {"reasoning_effort": "low"} if intel._local_url(tr.get("base_url") or "") else None
    raw = intel._post_chat([{"role": "user", "content": prompt}], tr,
                           temperature=0.3, max_tokens=1200, timeout=600,
                           kind="paper-brief", extra=extra)
    via = "local" if intel._local_url(tr.get("base_url") or "") else "online"
    if not raw and cloud_fallback(cfg):
        # 本地模型没启动/连不上：这次简报改走云端，别让用户空手（跟深挖同一个开关）
        # 必须关思考：云端开思考时 1200 token 会全被 reasoning 吃光，content 返回空
        online = intel.online_endpoint(cfg, think=False)
        if online:
            raw = intel._post_chat([{"role": "user", "content": prompt}], online,
                                   temperature=0.3, max_tokens=1600, timeout=600,
                                   kind="paper-brief")
            if raw:
                tr, via = online, "online"
                intel.log("[paper-brief] 本地不可用，这次简报走了云端")
    if not raw:
        with _LOCK:
            BRIEF.update(running=False, error="模型没有返回内容")
        return {"ok": False, "error": "模型没有返回内容"}
    parsed = _parse_brief(raw)
    parsed["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    parsed["model"] = tr.get("model") or ""
    parsed["via"] = via
    paper["brief"] = parsed
    save_paper(pid, paper)
    return {"ok": True, "cached": False, "brief": parsed}


def start_brief(pid: str, cfg: dict) -> dict:
    """起线程生成简报；同一时刻只跑一篇。"""
    with _LOCK:
        if BRIEF["running"]:
            return {"ok": False, "error": f"正在生成 {BRIEF['id']} 的简报，等它完成"}
        BRIEF.update(id=pid, running=True, started=time.time(), msg="读取论文", error="")

    def run() -> None:
        try:
            with _LOCK:
                BRIEF["msg"] = "模型生成中"
            r = brief(pid, cfg)
            with _LOCK:
                BRIEF.update(running=False, msg="完成" if r.get("ok") else "失败",
                             error="" if r.get("ok") else str(r.get("error") or ""))
        except Exception as exc:  # noqa: BLE001
            with _LOCK:
                BRIEF.update(running=False, error=f"{type(exc).__name__}：{exc}")

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "started": True, "id": pid}


def brief_status() -> dict:
    with _LOCK:
        st = dict(BRIEF)
    st["secs"] = round(time.time() - st["started"]) if st.get("running") and st.get("started") else 0
    return st


def progress() -> dict:
    with _LOCK:
        st = dict(STATE)
    st["pct"] = round(100 * st["done"] / st["total"]) if st.get("total") else 0
    return st


def start_full(pid: str, cfg: dict) -> dict:
    """起线程翻全文；同一时刻只跑一篇。"""
    with _LOCK:
        if STATE["running"]:
            return {"ok": False, "error": f"正在翻 {STATE['id']}，等它完成"}
    paper = load_paper(pid) or detail(pid)
    if not paper.get("ok"):
        return paper
    est = estimate(paper, "full")

    def run() -> None:
        try:
            translate(pid, cfg, "full")
        except Exception as exc:  # noqa: BLE001
            with _LOCK:
                STATE.update(running=False, error=f"{type(exc).__name__}：{exc}")

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "est": est}
