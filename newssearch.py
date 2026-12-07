#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""国内 / 国际资讯：不走 RSS，用在线搜索现拉。

为什么这样拼查询词：实测
- 「今日国内重大新闻」→ 返回门户**首页聚合页**（date 为空、url 是 m.thepaper.cn?xxx），
  标题都是站点名，没法当条目用；
- 「2026年12月7日 国内重要新闻 报道」→ 返回**单篇文章**（央视网/光明网/腾讯新闻…），带 date。
所以查询里必须写死具体日期，并且要过滤掉首页类 URL。

花费：搜索按次计费（¥0.005/次，进账本 kind=newssearch）。
每个板块 3 条查询 × 8 条结果，一次刷新约 ¥0.015。
"""
from __future__ import annotations

import html as html_mod
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import intel
import ledger

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
DATA = ROOT / "data"
CACHE_DIR = DATA / "newssearch"
PRICE_PER_CALL = 0.005          # 与 ledger 里记录的单价一致
TTL = 1800                      # 30 分钟：同一板块反复点不再花钱

CST = timezone(timedelta(hours=8))

# 分主题桶查询（照「继忆」助手的做法：一个桶一条查询，比一句「今日国内新闻」准得多）
# 实测：2 条泛查询过滤后可用 8/7 条；5 个分桶查询可用 3/3/7/7/6 条，且题材更分明。
# 代价：多 3 次搜索 ≈ +¥0.015。
# 默认标签（用户可在 设置 → 资讯 里改成自己关心的，例如 娱乐圈 / 养生 / 足球）
DEFAULT_TOPICS = [
    ("国内", "{date} 国内重要新闻 报道"),
    ("国际", "{date} 国际重大事件 报道"),
    ("科技", "{date} AI 芯片 科技 发布"),
    ("财经", "{date} A股 美股 财经 市场"),
    ("社会", "{date} 社会 民生 事件"),
]


MODES = ("smart", "plain")       # smart=模型自己规划搜索；plain=固定流水线


def mode(cfg: dict) -> str:
    """资讯取数模式。默认 smart（效果明显好），但模型没开时会自己退回 plain。"""
    m = str(((cfg or {}).get("newssearch") or {}).get("mode") or "").strip().lower()
    return m if m in MODES else "smart"


def topics(cfg: dict) -> list[tuple[str, str]]:
    """读用户自定义标签；没配就用默认。

    配置形如 {"newssearch": {"topics": [{"name": "娱乐圈", "query": "{date} 娱乐圈 热搜"}]}}。
    查询里的 {date} 会替换成今天（不写 {date} 也可以，原样发出去）。
    """
    raw = ((cfg or {}).get("newssearch") or {}).get("topics")
    out: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                query = str(item.get("query") or "").strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                name, query = str(item[0]).strip(), str(item[1]).strip()
            elif isinstance(item, str) and "=" in item:
                name, query = [x.strip() for x in item.split("=", 1)]
            else:
                continue
            if name and query:
                out.append((name[:12], query[:160]))
    return out or list(DEFAULT_TOPICS)

_SCOPE_NAME = {"domestic": "国内", "world": "国际"}

# 门户首页/频道页：url 只有一段路径，或标题就是站点名
_HOME_PATH = re.compile(r"^https?://[^/]+/?(?:\?.*)?$")
_SITE_TITLE = re.compile(r"(新闻|资讯|首页|频道|滚动)[_\-—]?\s*(网|站)?$")


def _today() -> str:
    return datetime.now(CST).strftime("%Y年%-m月%-d日") if sys.platform != "win32" \
        else datetime.now(CST).strftime("%Y年%m月%d日").replace("年0", "年").replace("月0", "月")


def _cache_path(scope: str) -> Path:
    day = datetime.now(CST).strftime("%Y-%m-%d")
    return CACHE_DIR / f"{scope}-{day}.json"


# 电视节目单/直播回放这类不是"资讯"
_JUNK_TITLE = re.compile(r"(《[^》]{2,12}》|\[[^\]]{2,12}\]\s*\d{0,4}|节目官网|节目预告|直播回放|"
                         r"在线观看|高清直播|回看|重播|收视率|节目单)")
# 汇总/导读类：一条里塞十条标题，当"资讯"没意义（实测占了一大半）
_ROUNDUP = re.compile(r"(晨报|早报|晚报|快报|早餐|早知道|必读|速递|速览|回顾|盘点|一览|简讯|"
                      r"8点见|盘前|盘后|午间|收盘|午评|收评|要闻|日报|早新闻|今日环球|"
                      r"一句话看|带您观|观天下|看天下|播报|周报|月报)")
# 繁体常见的"只在繁体里出现"的字，用来判断要不要排后面
_TRAD_CHARS = set("個這會學國產們來時對開為與經發現處電視聞網際說麼樣還點數"
                  "員報紙張專題體發佈國際財經")

# 主流媒体：命中就排前面；UGC 聚合号直接丢（百家号/头条号这类内容质量参差）
_TRUSTED = re.compile(
    r"(央视|新华|人民|光明|中国新闻|中新|澎湃|界面|财新|第一财经|财联社|观察者|环球|"
    r"参考消息|中国日报|央广|经济日报|科技日报|新浪财经|腾讯新闻|网易|凤凰|联合早报|"
    r"BBC|路透|纽约时报|华尔街见闻|36氪|钛媒体|量子位|机器之心|Solidot|品玩|爱范儿)")
_UGC = re.compile(r"(百家号|今日头条|头条号|搜狐号|网易号|企鹅号|大风号|一点资讯|"
                  r"个人图书馆|简书|知乎|微博|tuanjiew|VOV|feilong|chineseineurope)")


def _og_image(url: str, timeout: float = 6) -> str:
    """抓文章页的 og:image 当封面（搜索接口本身不给配图）。"""
    try:
        import urllib.request as _rq
        req = _rq.Request(url, headers={"User-Agent": "Mozilla/5.0 Fathom/1.0",
                                        "Accept": "text/html"})
        with _rq.urlopen(req, timeout=timeout) as resp:
            head = resp.read(60000).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', head, re.I)
    if not m:
        m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', head, re.I)
    if not m:
        return ""
    img = html_mod.unescape(m.group(1).strip())[:500]
    if re.search(r"(logo|icon|banner|default|placeholder|watermark|share|qrcode|avatar)",
                 img, re.I):
        return ""                      # 台标/默认图当封面很难看（实测央视给的就是台标）
    if img.startswith("//"):        # 央视这类站给的是协议相对地址，safeHref 会拦掉
        img = "https:" + img
    return img if img.lower().startswith(("http://", "https://")) else ""


def _attach_images(items: list[dict], limit: int = 6) -> None:
    """给前几条补封面（并发抓，失败就算了，不影响主流程）。"""
    todo = [it for it in items if it.get("url")][:limit]
    if not todo:
        return
    from concurrent.futures import ThreadPoolExecutor
    def one(it: dict) -> None:
        it["image"] = _og_image(it["url"]) or ""
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(one, todo))


def _clean_summary(text: str, limit: int = 160) -> str:
    """搜索摘要里常带网页残渣：`# 标题_站点 显示图片 2026-12-07 12:47:05 来源: xx`。

    这些都清掉再展示，否则卡片摘要像一串抓取日志。
    """
    t = str(text or "").strip()
    if not t:
        return ""
    t = re.sub(r"[#*]+", " ", t)                                  # markdown 井号/星号
    t = re.sub(r"_[^_\s]{2,14}(?=\s|$)", " ", t)                  # 结尾或词后的 _站点名
    t = re.sub(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?", " ", t)   # 抓取时间戳
    t = re.sub(r"(显示图片|查看图片|点击图片|图片来源|\[图片\]|分享到|扫一扫)", "", t)
    t = re.sub(r"来源[:：]\s*\S{1,20}", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" _-|·")
    return t[:limit].strip()


def _cjk_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if "\u4e00" <= c <= "\u9fff") / len(letters)


def _is_trad(text: str) -> bool:
    return sum(1 for c in text if c in _TRAD_CHARS) >= 3


def _is_article(row: dict) -> bool:
    url = (row.get("url") or "").strip()
    title = (row.get("title") or "").strip()
    if not url or not title:
        return False
    if _HOME_PATH.match(url):
        return False
    if len(title) < 8:                       # "澎湃新闻" 这种就是站点名
        return False
    if _SITE_TITLE.search(title) and len(title) <= 14:
        return False
    if title.lower().startswith("http"):
        return False
    if _JUNK_TITLE.search(title):
        return False
    if _ROUNDUP.search(title):            # 汇总/导读类不要
        return False
    if _cjk_ratio(title) < 0.35:          # 越南语/英语条目直接丢
        return False
    return True


def _norm_title(t: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (t or "").lower())


def _score(row: dict) -> float:
    """排序：权威度 > 相关度 > 是否有日期。"""
    try:
        auth = float(row.get("authority") or 0)
    except (TypeError, ValueError):
        auth = 0.0
    try:
        rel = float(row.get("rerank_score") or 0)
    except (TypeError, ValueError):
        rel = 0.0
    dated = 1.0 if row.get("date") else 0.0
    return auth * 2 + rel + dated


def _when(row: dict) -> str:
    """搜索给的 date 是 UTC 零点，东八区要 +8 小时才是当天。"""
    d = str(row.get("date") or "")
    if not d:
        return ""
    try:
        dt = datetime.fromisoformat(d.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CST).strftime("%m-%d %H:%M")
    except ValueError:
        return d[:16]


def _ledger_today(cfg: dict) -> float:
    """今天到目前为止花了多少（元）。用来算这次汇总的模型成本。"""
    try:
        return float(ledger.summary(cfg, days=1)["total"]["cost"])
    except Exception:  # noqa: BLE001
        return 0.0


def _title_core(title: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (title or "").lower())


def _grams(title: str) -> set[str]:
    """中文字符 bigram：比"前 18 字相同"稳得多。

    实测同一件事的转载标题会长这样：
      地瓜机器人明年将新推三款芯片
      地瓜机器人CEO王丛：芯片出货破1000万
      地瓜机器人CEO王丛：芯片累计出货破1000万，明年将发三款"旭日7"系列芯片
    取前缀比不出来，bigram 重合度能。
    """
    t = _title_core(title)
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _similar(a: dict, b: dict, thresh: float = 0.32) -> bool:
    ga, gb = a.get("_g") or _grams(a.get("title") or ""), b.get("_g") or _grams(b.get("title") or "")
    if not ga or not gb:
        return False
    return len(ga & gb) / min(len(ga), len(gb)) >= thresh


def _fmt_rows(rows: list[dict]) -> str:
    """把一次搜索结果压成几行给模型看（标题 + 站点，不带正文，省 token）。"""
    out = []
    for r in rows[:10]:
        title = (r.get("title") or "").strip()
        if not title:
            continue
        site = (r.get("site_name") or "").strip()
        out.append(f"- {title}" + (f"（{site}）" if site else ""))
    return "\n".join(out) or "（这次没搜到可用结果）"


def _search_once(cfg: dict, query: str, count: int = 10) -> tuple[list[dict], str]:
    """执行一次搜索，返回 (原始结果, 给模型看的文本)。"""
    key, base = intel.load_search_key(cfg)
    if not key:
        return [], "（没有搜索 key）"
    try:
        data = intel.http_post_json(
            base.rstrip("/") + "/v1/tools/search",
            {"query": query, "count": count, "need_content": False},
            {"Authorization": "Bearer " + key}, 45)
        ledger.record("deepseek_search", "newssearch.search", "deepseek-search", calls=1)
    except Exception as exc:  # noqa: BLE001
        return [], f"（搜索失败：{type(exc).__name__}）"
    rows = data.get("results") or []
    return rows, _fmt_rows(rows)


def _interest_line() -> str:
    """今日板块的关键词（topics.json）：告诉模型用户平时在关心什么。"""
    try:
        import gui
        data = gui.load_topics()
        rows = []
        for c in (data.get("categories") or [])[:6]:
            tags = [str(t) for t in (c.get("tags") or [])][:8]
            if tags:
                rows.append(f"{c.get('name')}（{'、'.join(tags)}）")
        return "；".join(rows)
    except Exception:  # noqa: BLE001
        return ""


def _agent_prompt(tags: list[tuple[str, str]], day: str, rounds_left: int,
                  searches_left: int, history: str) -> str:
    tag_line = "、".join(f"{n}" for n, _ in tags)
    hints = "\n".join(f"- {n}：可用查询 {q.format(date=day)}" for n, q in tags)
    interest = _interest_line()
    return (
        "你是「情报台」的资讯编辑。用户只说了「获取今日资讯」，具体查什么由你决定。\n"
        f"今天是 {day}。**资讯标签**：{tag_line}\n"
        f"每个标签建议的查询写法：\n{hints}\n"
        + (f"用户平时在关心的方向（今日板块关键词）：{interest}\n"
           "写简报时优先挑这些方向的新闻；确实没有相关新闻，就按标签常规处理。\n" if interest else "")
        + "\n"
        "你可以调用联网搜索（一次一行，可一次给多行）：\n"
        "SEARCH: <查询词>\n\n"
        "规则：\n"
        f"- 已经搜过 {history.count('SEARCH:')} 次，还能搜 {searches_left} 次；\n"
        "- 同一标签搜到能写就停，别重复搜同一句；\n"
        "- 汇总页/晨报/节目单不算资讯，别写进简报；同一件事多个站点报道只写一条；\n"
        "- 资料够了就停止搜索，直接输出最终结果，格式：\n"
        "FINAL:\n- 【标签】一句话（来源站点）\n- 【标签】另一条（来源站点）\n\n"
        f"到目前为止的搜索结果：\n{history or '（还没有）'}"
    )


def _parse_final(text: str) -> list[dict]:
    """从 FINAL 段里解析简报行。"""
    body = text.split("FINAL:", 1)[-1] if "FINAL:" in text else text
    out = []
    for line in body.splitlines():
        line = line.strip()
        m = re.match(r"^[-*•\d.、)\s]+(.+)$", line)
        if not m:
            continue
        s = m.group(1).strip()
        if len(s) < 6:
            continue
        bucket = ""
        mb = re.match(r"^[【\[](..{0,5})[】\]]\s*(.+)$", s)
        if mb:
            bucket, s = mb.group(1).strip(), mb.group(2).strip()
        out.append({"text": s, "bucket": bucket, "sources": []})
        if len(out) >= 10:
            break
    return out


def _match_sources(text: str, rows: list[dict], limit: int = 3) -> list[dict]:
    """把简报里写的「（央视网）」对回真实条目。

    智能体模式下模型不带编号，只在句尾写站点名；不接这一步，
    界面上的来源就是纯文字、点不了，也没有 URL。
    """
    out: list[dict] = []
    g_text = _grams(text)
    seen: set[str] = set()          # 按 URL 去重
    seen_site: set[str] = set()     # 再按站点去重：同一条要闻挂三个"央视网"没意义
    for r in rows:
        url = (r.get("url") or "").strip()
        if not url or url in seen:
            continue
        site = (r.get("site_name") or "").strip()
        title = (r.get("title") or "").strip()
        hit = (site and site in text) or False
        if not hit and title:
            g = _grams(title)
            if g and len(g & g_text) / max(1, len(g)) >= 0.5:
                hit = True
        if hit:
            if site and site in seen_site:
                continue
            seen.add(url)
            if site:
                seen_site.add(site)
            out.append({"site": site, "url": url, "title": title})
            if len(out) >= limit:
                break
    return out


def agentic_fetch(cfg: dict, force: bool = False, max_search: int = 6,
                  max_rounds: int = 4) -> dict:
    """智能体式取资讯：软件只说一句「取今日资讯」，模型自己规划搜索。

    比固定流水线好在：查什么、查几次、哪条值得写，由模型按标签自己判断；
    我们只负责执行 SEARCH、把结果喂回去、最后解析 FINAL。
    花钱上限是死的：最多 max_search 次搜索 + max_rounds 次模型调用。
    """
    tags = topics(cfg)
    day = _today()
    cache = _cache_path("agent-" + "-".join(t[0] for t in tags)[:40])
    if cache.exists() and not force:
        try:
            blob = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - float(blob.get("at") or 0) < TTL and blob.get("briefs"):
                return {"ok": True, "cached": True, **blob}
        except (OSError, ValueError):
            pass

    import intel
    tr = intel.llm_endpoint(cfg, "translate")
    cost0 = _ledger_today(cfg)
    searches = 0
    rounds = 0
    history = ""
    all_rows: list[dict] = []
    final = ""
    while rounds < max_rounds:
        rounds += 1
        prompt = _agent_prompt(tags, day, max_rounds - rounds, max_search - searches, history)
        text = intel.llm_text(prompt, tr, max_tokens=1200, timeout=300, kind="newssearch")
        if not text:
            break
        if "FINAL:" in text or not re.search(r"^\s*SEARCH\s*[:：]", text, re.M):
            final = text
            break
        queries = [q.strip() for q in re.findall(r"^\s*SEARCH\s*[:：]\s*(.+)$", text, re.M)]
        queries = [q for q in queries if q][:max(0, max_search - searches)]
        if not queries:
            final = text
            break
        for q in queries:
            rows, pretty = _search_once(cfg, q[:120])
            searches += 1
            all_rows.extend(rows)
            history += f"\nSEARCH: {q}\n{pretty}\n"
            if searches >= max_search:
                break

    briefs = _parse_final(final) if final else []
    for b in briefs:                     # 把站点名对回 URL，来源才点得动
        b["sources"] = _match_sources(b.get("text") or "", all_rows)
    # 模型没给出可用简报：退回一次性搜索+总结，别让页面空着
    fallback = ""
    if not briefs:
        fallback = "模型没响应，已退回普通列表（不再调模型）"
        base = fetch(cfg, force=True, summarize=False)
        return {"ok": base.get("ok"), "cached": False, "agentic": True, "fallback": True,
                "rounds": rounds, "searches": searches,
                "briefs": base.get("briefs") or [], "items": base.get("items") or [],
                "evidence": base.get("evidence") or [],
                "topics": [t[0] for t in tags], "day": day,
                "cost": base.get("cost", 0), "cost_search": base.get("cost_search", 0),
                "cost_llm": base.get("cost_llm", 0),
                "calls": base.get("calls", 0), "note": fallback,
                "brief_error": base.get("brief_error") or fallback}

    cost_search = round(searches * PRICE_PER_CALL, 4)
    cost_llm = max(0.0, round(_ledger_today(cfg) - cost0 - cost_search, 4))
    blob = {"at": time.time(), "day": day, "agentic": True, "rounds": rounds,
            "searches": searches, "briefs": briefs,
            "items": all_rows[:40], "evidence": _evidence(all_rows, []),
            "topics": [t[0] for t in tags], "calls": searches,
            "cost_search": cost_search, "cost_llm": cost_llm,
            "cost": round(cost_search + cost_llm, 4), "note": "", "brief_error": ""}
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return {"ok": True, "cached": False, **blob}


def _evidence(items: list[dict], cited: list[int]) -> list[dict]:
    """给界面用的来源清单：只要被要闻引用过的，同一件事只留一条。

    以前直接把搜索原始列表甩给界面 —— 同一事件四五个转载、加上漏网的晨报，
    看着就很脏。模型合并过之后，它引用到的才是"有出处的那些"。
    """
    picked = [items[i - 1] for i in cited if 1 <= i <= len(items)] if cited else []
    pool = picked or items
    out = []
    for it in pool:
        if any(_similar(it, prev) for prev in out):     # 同一件事只留第一条
            continue
        out.append(it)
        if len(out) >= 12:
            break
    return out


def _summarize(items: list[dict], cfg: dict, scope: str) -> dict:
    """让模型从搜索结果里挑出今日要闻，每条带来源编号。

    为什么不让它直接列搜索结果的标题：搜索返回大量「晨报/早知道/门户频道页」，
    原样列出来就是一堆导读；模型挑一遍，噪声能被压下去，且每条挂 [n] 可点回原文。
    模型不可用时**不假装成功**：返回空，调用方退回原始列表。
    """
    if not items:
        return {"ok": False, "error": "没有候选"}
    lines = []
    for i, it in enumerate(items[:22], 1):
        lines.append(f"[{i}]({it.get('bucket') or '综合'}) {it['title']}"
                     + (f"（{it['site']}）" if it.get("site") else ""))
    prompt = (
        f"下面是「{_SCOPE_NAME.get(scope, '今日')}」相关的搜索结果，每条带编号、来源与板块。\n"
        + "\n".join(lines)
        + "\n\n请挑 6 到 9 条真正值得看的资讯，规则：\n"
          "1) **同一件事的多条（不同站点转载）合并成一条**，句末把所有依据编号都标上，如 [2][5][7]；\n"
          "2) 「晨报/早餐/导读/速览/带您观天下」这类**汇总页一律不要**；\n"
          "3) 每条只讲一件事，不要几条不相关的塞进一句；\n"
          "4) 每条一句简体中文，**开头用【板块】标注**；不要编造资料里没有的事。\n"
          "严格按下面格式输出，不要别的内容：\n- 【科技】某公司发布新芯片 [2][5]\n- 【财经】某市场创高 [7]"
    )
    import intel
    tr = intel.llm_endpoint(cfg, "translate")
    text = intel.llm_text(prompt, tr, max_tokens=900, timeout=300, kind="newssearch")
    if not text:
        return {"ok": False, "error": "模型没返回（本地没启动/端点不通）"}
    out = []
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"^[-*•\d.、)\s]+(.+)$", line)
        if not m:
            continue
        body = m.group(1).strip()
        cites = [int(x) for x in re.findall(r"\[(\d+)\]", body)]
        body = re.sub(r"\[\d+\]", "", body).strip(" 　")
        bucket = ""
        mb = re.match(r"^[【\[]([^】\]]{1,6})[】\]]\s*(.+)$", body)
        if mb:
            bucket, body = mb.group(1).strip(), mb.group(2).strip()
        if len(body) < 6:          # 中文标题 6 个字也可能是完整一条，别切太狠
            continue
        srcs = []
        for c in cites[:3]:
            if 1 <= c <= len(items):
                it = items[c - 1]
                srcs.append({"site": it.get("site") or "", "url": it.get("url") or "",
                             "title": it.get("title") or ""})
        out.append({"text": body, "bucket": bucket, "sources": srcs,
                    "_idx": [c for c in cites if 1 <= c <= len(items)]})
        if len(out) >= 9:
            break
    if not out:
        return {"ok": False, "error": "模型输出没有可解析的条目"}
    deduped = []
    for b in out:
        if any(_similar(b, prev) for prev in deduped):
            continue
        deduped.append(b)
    out = deduped
    cited = []
    for b in out:
        for src_i in b.get("_idx") or []:
            if 1 <= src_i <= len(items) and src_i not in cited:
                cited.append(src_i)
    for b in out:
        b.pop("_idx", None)
    return {"ok": True, "briefs": out, "cited": cited}


def fetch(cfg: dict, scope: str = "domestic", force: bool = False,
          per_query: int = 8, summarize: bool = True) -> dict:
    """拉某个板块的今日资讯。返回 {ok, items, calls, cost, at, cached}。"""
    tags = topics(cfg)
    scope = "all"
    cache = _cache_path(scope + ("-sum" if summarize else "-plain")
                        + "-" + "-".join(t[0] for t in tags)[:34])
    if cache.exists() and not force:
        try:
            blob = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - float(blob.get("at") or 0) < TTL and blob.get("items"):
                return {"ok": True, "cached": True, **blob}
        except (OSError, ValueError):
            pass

    key, base = intel.load_search_key(cfg)
    if not key:
        return {"ok": False, "error": "没有搜索 key（config / 环境变量 / 继忆的设置都没有）"}

    day = _today()
    items: list[dict] = []
    seen: set[str] = set()
    calls = 0
    errors = []
    for bucket, tpl in topics(cfg):
        query = tpl.format(date=day)
        try:
            data = intel.http_post_json(
                base.rstrip("/") + "/v1/tools/search",
                {"query": query, "count": per_query, "need_content": True},
                {"Authorization": "Bearer " + key}, 45)
            calls += 1
            ledger.record("deepseek_search", "newssearch.search", "deepseek-search", calls=1)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        for row in data.get("results") or []:
            if not _is_article(row):
                continue
            url = intel.canonical_url(row.get("url") or "")
            nt = _norm_title(row.get("title") or "")
            if not url or url in seen or (nt and nt in seen):
                continue
            seen.add(url)
            if nt:
                seen.add(nt)
            title = (row.get("title") or "").strip()
            if "big5" in url.lower():     # 央视等站的繁体镜像
                continue
            site = (row.get("site_name") or "").strip()
            if _UGC.search(site) or _UGC.search(url):
                continue
            items.append({
                "title": title,
                "bucket": bucket,
                "trad": _is_trad(title),
                "url": url,
                "site": (row.get("site_name") or "").strip(),
                "date": _when(row),
                "summary": _clean_summary(row.get("summary") or row.get("snippet") or ""),
                "icon": (row.get("site_icon") or "").strip(),
                "authority": row.get("authority"),
                "score": round(_score(row), 2),
            })

    # 排序：主流媒体 > 简体 > 权威度/相关度
    items.sort(key=lambda x: (_TRUSTED.search(x.get("site") or "") is not None,
                              not x.get("trad"), x["score"]), reverse=True)
    items = items[:24]
    for it in items:
        it.pop("trad", None)
    cost_search = round(calls * PRICE_PER_CALL, 4)
    cost_before = _ledger_today(cfg)
    brief = {"ok": False, "error": "普通模式：不调用模型"}
    if summarize and len(items) >= 3:
        brief = _summarize(items, cfg, scope)
    cost_llm = max(0.0, round(_ledger_today(cfg) - cost_before, 4))
    evidence = _evidence(items, brief.get("cited") or [])   # 普通模式也去重（转载合并）
    # 封面默认不开：搜索接口本身不返回配图，抓 og:image 十有八九是台标/横幅
    # （实测央视返回整张 "CCTV.com" 台标）。想要可在 config 里开 newssearch.images。
    if ((cfg or {}).get("newssearch") or {}).get("images"):
        _attach_images(evidence)
    blob = {"at": time.time(), "scope": scope, "day": day, "items": items,
            "evidence": evidence,
            "topics": [t[0] for t in tags],
            "briefs": brief.get("briefs") or [],
            "brief_error": "" if brief.get("ok") else (brief.get("error") or ""),
            "calls": calls, "cost_search": cost_search, "cost_llm": cost_llm,
            "cost": round(cost_search + cost_llm, 4),
            "errors": errors[:3]}
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return {"ok": True, "cached": False, **blob}
