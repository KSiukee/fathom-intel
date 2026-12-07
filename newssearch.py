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
_JUNK_TITLE = re.compile(r"(《[^》]{2,12}》\s*\d{6,}|节目官网|节目预告|直播回放|在线观看|高清直播|"
                         r"回看|重播|收视率|节目单)")
# 汇总/导读类：一条里塞十条标题，当"资讯"没意义（实测占了一大半）
_ROUNDUP = re.compile(r"(晨报|早报|晚报|快报|早知道|必读|速递|回顾|盘点|一览|简讯|"
                      r"8点见|盘前|盘后|午间|收盘|午评|收评|要闻|日报|早新闻|今日环球|"
                      r"一句话看|资讯|观察\b|周报|月报)")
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
        + "\n\n请挑 6 到 9 条真正值得看的，每条一句简体中文，**开头用【板块】标注**，"
          "句末用方括号标依据编号（可多个，如 [2][5]）。"
          "不要编造资料里没有的事；只写「晨报/导读/汇总」的不要选；"
          "**每条只讲一件事**，不要把几条不相关的塞进一句。"
          "严格按下面格式输出，不要别的内容：\n- 【科技】某公司发布新芯片 [2]\n- 【财经】某市场创高 [5]"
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
        out.append({"text": body, "bucket": bucket, "sources": srcs})
        if len(out) >= 9:
            break
    if not out:
        return {"ok": False, "error": "模型输出没有可解析的条目"}
    return {"ok": True, "briefs": out}


def fetch(cfg: dict, scope: str = "domestic", force: bool = False,
          per_query: int = 8) -> dict:
    """拉某个板块的今日资讯。返回 {ok, items, calls, cost, at, cached}。"""
    tags = topics(cfg)
    scope = "all"
    cache = _cache_path(scope + "-" + "-".join(t[0] for t in tags)[:40])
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
                "summary": (row.get("summary") or row.get("snippet") or "")[:260],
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
    brief = {"ok": False, "error": "候选太少"}
    if len(items) >= 3:
        brief = _summarize(items, cfg, scope)
    cost_llm = max(0.0, round(_ledger_today(cfg) - cost_before, 4))
    blob = {"at": time.time(), "scope": scope, "day": day, "items": items,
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
