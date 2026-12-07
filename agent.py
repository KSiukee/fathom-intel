# -*- coding: utf-8 -*-
"""助手工具层（小 agent）：一张工具表 + 一次路由 + 执行。

为什么不是「一堆 skill」也不是「MCP」：
- **skill 只是说明书**：模型"说它做了"和"真做了"在界面上没区别。本项目的动作会花钱
  （补抓一次约一分钱）、会改数据（归档），这个区别不能含糊；参数也没人校验。
- **MCP 是把手伸给外面用的插座**，解决的是"别的 agent 怎么用我"，不解决"我自己怎么把
  自然语言变成动作"；而且要一个常驻 server，跟"零常驻"的设计目标相冲。
- 所以这里做最小可用的工具调用：**白名单 + 参数校验 + 分级权限 + 结构化回执**。
  以后真需要给外部用，再在这张表上包一层 MCP，零重复实现。

铁律：**danger 级永不入表**——彻底删除、改 API key、注册计划任务，一律不暴露。
"""
from __future__ import annotations

import json
import re
import threading
import time

TOOLS: dict[str, dict] = {}


def _reg(name: str, level: str, desc: str, fn) -> None:
    TOOLS[name] = {"level": level, "desc": desc, "fn": fn}


# ---------------------------------------------------------------- 工具实现
# 约定：fn(args: dict, cfg: dict) -> {"ok": bool, "summary": str, "data": dict}
# summary 是给人看的一句话；data 给界面/日志用。

def _spend(args: dict, cfg: dict) -> dict:
    import ledger
    days = max(1, min(365, int(args.get("days") or 7)))
    s = ledger.summary(cfg, days=days, rows=0)
    t = s.get("total") or {}
    parts = " · ".join(f"{k} ¥{v['cost']:.4f}" for k, v in
                       sorted((s.get("by_provider") or {}).items(), key=lambda kv: -kv[1]["cost"]))
    return {"ok": True,
            "summary": f"近 {days} 天共 ¥{t.get('cost', 0):.4f}（{t.get('calls', 0)} 次调用）"
                       + (f"，其中 {parts}" if parts else ""),
            "data": {"total": t, "by_kind": s.get("by_kind"), "by_provider": s.get("by_provider")}}


def _topics() -> tuple[dict, list]:
    import gui
    data = gui.load_topics()
    return data, data.get("categories", [])


def _add_tags(args: dict, cfg: dict) -> dict:
    import gui
    data, cats = _topics()
    category = str(args.get("category") or "").strip() or "未分类"
    tags = [str(t).strip() for t in (args.get("tags") or []) if str(t).strip()]
    if not tags:
        return {"ok": False, "summary": "没给具体关键词", "data": {}}
    target = next((c for c in cats if c.get("name") == category), None)
    if target is None:
        target = {"name": category, "tags": []}
        cats.append(target)
    existing = set(target.get("tags") or [])
    added = [t for t in tags if t not in existing]
    target.setdefault("tags", []).extend(added)
    data["categories"] = cats
    gui.save_topics(data)
    return {"ok": True,
            "summary": f"「{category}」新增 {len(added)} 个关键词"
                       + (f"：{'、'.join(added)}" if added else "（都已存在）"),
            "data": {"category": category, "added": added}}


# ── 板块标签：今日（关键词）/ 资讯（标签+查询）/ 论文（arXiv 分类）
# 助手以前只能给「今日」加关键词，资讯和论文两个板块没有任何入口。
# 这里统一成 board + name，前端/模型都不用记两套。

_BOARD_NAMES = {"today": "今日", "news": "资讯", "papers": "论文"}
_ARXIV_CAT = re.compile(r"^[a-z][a-z\-]{1,12}\.[A-Za-z]{2,8}$")


def _board_of(args: dict) -> str:
    b = str(args.get("board") or args.get("板块") or "news").strip().lower()
    alias = {"今日": "today", "资讯": "news", "论文": "papers",
             "info": "news", "paper": "papers", "news": "news",
             "today": "today", "papers": "papers"}
    return alias.get(b, b if b in _BOARD_NAMES else "news")


def _list_tags(args: dict, cfg: dict) -> dict:
    """列出某个板块现在的标签。"""
    board = _board_of(args)
    if board == "today":
        _, cats = _topics()
        rows = [f"{c.get('name')}：{'、'.join(c.get('tags') or []) or '（空）'}" for c in cats]
        return {"ok": True, "summary": f"今日有 {len(cats)} 个大类：" + "；".join(rows)[:300],
                "data": {"board": board, "categories": cats}}
    if board == "news":
        import newssearch
        tags = newssearch.topics(cfg)
        return {"ok": True,
                "summary": f"资讯标签 {len(tags)} 个：" + "、".join(t[0] for t in tags),
                "data": {"board": board, "topics": [{"name": n, "query": q} for n, q in tags]}}
    cats = list(((cfg.get("papers") or {}).get("categories") or []))
    return {"ok": True, "summary": f"论文分类 {len(cats)} 个：" + ("、".join(cats) or "（空）"),
            "data": {"board": board, "categories": cats}}


def _add_board_tag(args: dict, cfg: dict) -> dict:
    """给资讯/论文加标签（今日走原来的 add_tags）。"""
    import gui
    board = _board_of(args)
    name = str(args.get("name") or args.get("标签") or "").strip()[:24]
    if not name:
        return {"ok": False, "summary": "没给标签名", "data": {}}
    if board == "news":
        import newssearch
        query = str(args.get("query") or "").strip()[:160] or f"{{date}} {name}"
        cur = [{"name": n, "query": q} for n, q in newssearch.topics(cfg)]
        if len(cur) >= 12:
            return {"ok": False, "summary": "资讯标签最多 12 个（每个都要花一次搜索）", "data": {}}
        if any(t["name"] == name for t in cur):
            return {"ok": True, "summary": f"资讯里已经有「{name}」了", "data": {"board": board}}
        cur.append({"name": name, "query": query})
        gui.merge_settings({"newssearch": {"topics": cur}})
        return {"ok": True,
                "summary": f"资讯新增标签「{name}」（搜索：{query}），下次刷新就带上",
                "data": {"board": board, "added": name, "query": query}}
    if board == "papers":
        if not _ARXIV_CAT.match(name):
            return {"ok": False,
                    "summary": f"「{name}」不像 arXiv 分类（形如 cs.AI / cs.CL / stat.ML）",
                    "data": {}}
        cur = [str(x) for x in ((cfg.get("papers") or {}).get("categories") or [])]
        if name in cur:
            return {"ok": True, "summary": f"论文里已经有「{name}」了", "data": {"board": board}}
        if len(cur) >= 12:
            return {"ok": False, "summary": "论文分类最多 12 个", "data": {}}
        cur.append(name)
        gui.merge_settings({"papers": {"categories": cur}})
        return {"ok": True, "summary": f"论文新增分类「{name}」，下次点论文标签会拉到",
                "data": {"board": board, "added": name}}
    return {"ok": False, "summary": "今日板块请用 add_tags（要指定大类）", "data": {}}


def _remove_board_tag(args: dict, cfg: dict) -> dict:
    """删掉资讯/论文的某个标签。"""
    import gui
    board = _board_of(args)
    name = str(args.get("name") or args.get("标签") or "").strip()
    if not name:
        return {"ok": False, "summary": "没给标签名", "data": {}}
    if board == "news":
        import newssearch
        cur = [{"name": n, "query": q} for n, q in newssearch.topics(cfg)]
        left = [t for t in cur if t["name"] != name]
        if len(left) == len(cur):
            return {"ok": False, "summary": f"资讯里没有「{name}」", "data": {}}
        gui.merge_settings({"newssearch": {"topics": left}})
        return {"ok": True, "summary": f"资讯删掉标签「{name}」，还剩 {len(left)} 个",
                "data": {"board": board, "removed": name}}
    if board == "papers":
        cur = [str(x) for x in ((cfg.get("papers") or {}).get("categories") or [])]
        left = [c for c in cur if c != name]
        if len(left) == len(cur):
            return {"ok": False, "summary": f"论文里没有「{name}」", "data": {}}
        gui.merge_settings({"papers": {"categories": left}})
        return {"ok": True, "summary": f"论文删掉分类「{name}」，还剩 {len(left)} 个",
                "data": {"board": board, "removed": name}}
    return {"ok": False, "summary": "今日板块的关键词请在设置里改", "data": {}}


def _safe_url(url: str) -> tuple[bool, str]:
    """只允许公网 http/https。

    为什么必须拦：`intel.http_get` 就是裸 `urlopen`，`file://` 和内网地址都连得上。
    探针虽然只回"通不通/延时/条数"不回正文，但 `add_sources` 会把 URL **写进
    sources.json 并每轮去拉**——那是一条持久化污染路径，必须先堵。
    """
    import ipaddress
    import urllib.parse as up
    try:
        p = up.urlparse(str(url or "").strip())
    except ValueError:
        return False, "地址解析不了"
    if p.scheme not in ("http", "https"):
        return False, f"只允许 http/https（收到 {p.scheme or '空'}）"
    host = (p.hostname or "").lower()
    if not host:
        return False, "没有主机名"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False, "不连本机/局域网地址"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True, ""                      # 域名，放行
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return False, f"不连内网地址（{host}）"
    return True, ""


def probe_source(url: str, timeout: float = 12.0) -> dict:
    """探一个 RSS/Atom：通不通、延时、能解析出几条。**不写任何东西。**"""
    import intel
    ok, why = _safe_url(url)
    if not ok:
        return {"ok": False, "ms": 0, "error": why}
    t0 = time.time()
    try:
        raw = intel.http_get(url, timeout)
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "error": f"{type(exc).__name__}"}
    ms = int((time.time() - t0) * 1000)
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(raw)
    except Exception:                              # noqa: BLE001
        return {"ok": False, "ms": ms, "error": "不是有效的 RSS/Atom"}
    # **光能解析成 XML 不算 feed**：随便一个 HTML 页面也是合法 XML，
    # 所以必须看根标签是不是 rss / feed / rdf:rdf。
    kind = root.tag.split("}")[-1].lower()
    if kind == "rdf":
        kind = "rss"
    if kind not in ("rss", "feed"):
        return {"ok": False, "ms": ms, "error": "不是有效的 RSS/Atom"}
    if kind == "feed":
        items = root.findall("{http://www.w3.org/2005/Atom}entry")
    else:
        items = root.findall(".//item")
    return {"ok": True, "ms": ms, "items": len(items), "kind": kind}


def _probe_many(sources: list) -> list[dict]:
    out = []
    for s in sources:
        if not isinstance(s, dict) or not s.get("url"):
            continue
        p = probe_source(str(s["url"]).strip())
        p["name"] = str(s.get("name") or s["url"])[:60]
        p["url"] = str(s["url"]).strip()
        p["category"] = str(s.get("category") or "")
        out.append(p)
    return out


def _fmt_probe(rows: list[dict]) -> str:
    bits = []
    for r in rows:
        if r.get("ok"):
            bits.append(f"{r['name']} {r['ms']}ms/{r['items']}条")
        else:
            bits.append(f"{r['name']} ✗{r.get('error', '')}")
    return " · ".join(bits)


def _check_sources(args: dict, cfg: dict) -> dict:
    rows = _probe_many(args.get("sources") or [])
    if not rows:
        return {"ok": False, "summary": "没给要检测的地址", "data": {}}
    ok = sum(1 for r in rows if r.get("ok"))
    return {"ok": True, "summary": f"检测 {len(rows)} 个：{ok} 通 / {len(rows) - ok} 不通。{_fmt_probe(rows)}",
            "data": {"results": rows}}


def _add_sources(args: dict, cfg: dict) -> dict:
    """先检测再落盘：只加通的，不通的如实报回来。"""
    import intel
    rows = _probe_many(args.get("sources") or [])
    if not rows:
        return {"ok": False, "summary": "没给要加的地址", "data": {}}
    path = intel.ROOT / "sources.json"
    try:
        srcs = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(srcs, list):
            srcs = []
    except (OSError, ValueError):
        srcs = []
    have = {str(s.get("url") or "") for s in srcs if isinstance(s, dict)}
    added, skipped = [], []
    for r in rows:
        if not r.get("ok"):
            continue
        if r["url"] in have:
            skipped.append(r["name"] + "(已存在)")
            continue
        # 助手加的源一律 **tier=3（社区线索）**：
        # 打分里 tier1=12 / tier2=6 / tier3=2，严格模式还会丢掉 tier>2。
        # 既然没人（包括你）能判断一个陌生 feed 有没有恶意，那就**别让它进要闻**——
        # 最坏情况只是多了几条低权重噪音，而不是简报被污染。
        srcs.append({"name": r["name"][:60], "kind": "rss", "url": r["url"],
                     "tier": 3, "lang": "en",
                     "category": str(r.get("category") or "")[:20],
                     "added_by": "助手", "added_at": time.strftime("%Y-%m-%d")})
        added.append(f"{r['name']}({r['ms']}ms)")
    if added:
        try:
            path.write_text(json.dumps(srcs, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "summary": f"写 sources.json 失败：{exc}", "data": {}}
    bad = [r["name"] for r in rows if not r.get("ok")]
    parts = []
    if added:
        parts.append(f"加了 {len(added)} 个：{'、'.join(added)}")
    if skipped:
        parts.append(f"跳过：{'、'.join(skipped)}")
    if bad:
        parts.append(f"不通：{'、'.join(bad)}")
    return {"ok": True, "summary": "；".join(parts) or "没有可加的", "data": {"results": rows}}


def _archive(args: dict, cfg: dict) -> dict:
    import gui
    days = [str(d) for d in (args.get("days") or []) if d]
    before = str(args.get("before") or "").strip()
    if before:
        rows = gui.query("SELECT DISTINCT day FROM digest WHERE day <= ? "
                         "AND day NOT IN (SELECT day FROM archive)", (before,))
        days.extend(d for (d,) in rows)
    days = sorted(set(days))
    if not days:
        return {"ok": False, "summary": "没指定要归档哪些天", "data": {}}
    n = gui.archive_days(days, reason="助手")
    return {"ok": True,
            "summary": f"归档了 {n} 天（{days[0]} ~ {days[-1]}），随时可在「归档」页恢复",
            "data": {"days": days, "changed": n}}


def _backfill(args: dict, cfg: dict) -> dict:
    import argparse
    import intel
    day = str(args.get("day") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return {"ok": False, "summary": "日期要写成 YYYY-MM-DD", "data": {}}
    if intel.acquire_fetch_lock() is False:
        return {"ok": False, "summary": "已有一轮抓取在跑，等它结束", "data": {}}
    intel.release_fetch_lock()

    def work() -> None:
        intel.run_locked(argparse.Namespace(hours=0, no_translate=False, no_judge=False,
                                            category="", backfill=day, all_days=False))
    threading.Thread(target=work, daemon=True).start()
    return {"ok": True,
            "summary": f"开始补抓 {day}，约 20 秒（RSS 那几天多半已刷没，HN/arXiv 能补回来）",
            "data": {"day": day, "running": True}}


def _fetch(args: dict, cfg: dict) -> dict:
    import gui
    if gui.STATE.get("running"):
        return {"ok": False, "summary": "已经在抓了", "data": {}}
    cat = str(args.get("category") or "").strip()
    threading.Thread(target=gui.run_pipeline, args=(cat,), daemon=True).start()
    return {"ok": True, "summary": f"开始抓一轮{'（' + cat + '）' if cat else ''}，约 20 秒",
            "data": {"category": cat, "running": True}}


_reg("spend", "read", "查最近 N 天花了多少钱。args: {days:int=7}", _spend)
_reg("add_tags", "write", "给「今日」某个大类加关键词。args: {category:str, tags:[str]}", _add_tags)
_reg("list_tags", "read",
     "列出某个板块现有标签。args: {board:\"today|news|papers\"}", _list_tags)
_reg("add_board_tag", "write",
     "给「资讯」或「论文」加标签。资讯 args: {board:\"news\", name:str, query?:str}；"
     "论文 args: {board:\"papers\", name:\"cs.AI\"}", _add_board_tag)
_reg("remove_board_tag", "write",
     "删掉「资讯」或「论文」的某个标签。args: {board:str, name:str}", _remove_board_tag)
_reg("check_sources", "read",
     "只检测 RSS 通不通/延时/条目数，不写入。args: {sources:[{name,url}]}", _check_sources)
_reg("add_sources", "write",
     "检测后把通的加进信源（不通的不会加）。args: {sources:[{name,url,category}]}", _add_sources)
_reg("archive", "write", "归档某些日期（可恢复）。args: {days:[YYYY-MM-DD]} 或 {before:YYYY-MM-DD}",
     _archive)
_reg("backfill", "cost", "补抓某一天（会花钱，约 0.01 元）。args: {day:YYYY-MM-DD}", _backfill)
_reg("fetch", "cost", "立刻抓一轮（会花钱）。args: {category:str=空}", _fetch)


# ---------------------------------------------------------------- 路由
def specs() -> str:
    lines = []
    for name, t in TOOLS.items():
        lines.append(f"- {name}{'（花钱）' if t['level'] == 'cost' else ''}：{t['desc']}")
    return "\n".join(lines)


def build_prompt(message: str, cfg: dict = None) -> str:
    import time as _t
    today = _t.strftime("%Y-%m-%d")
    return (
        "你是「情报台」的执行助手。根据用户这句话，**选一个工具**并填好参数。\n"
        f"今天是 {today}（用户说“12 月 2 号”这类，年份按今年推）。\n\n"
        "可用工具：\n" + specs() + "\n\n"
        "硬规矩：\n"
        "1. 只输出 JSON：{\"tool\":\"工具名\",\"args\":{...},\"say\":\"给用户看的一句话\"}\n"
        "2. **听不懂就输出 {\"tool\":\"\",\"say\":\"…\"}**，不要编工具、不要瞎猜参数。\n"
        "3. 要加信源时，把你认为可靠的具体 RSS 地址写进 sources，name 用站点名。\n"
        "3b. 「标签」分三个板块：今日=大类下的关键词（add_tags）；"
        "资讯=搜索标签（add_board_tag board=news，可带 query，缺省用 {date} 标签名）；"
        "论文=arXiv 分类（add_board_tag board=papers，name 形如 cs.AI）。"
        "不知道现在有哪些就先调 list_tags。\n"
        "4. 不要一次干多件事，挑最直接的那一个。\n\n"
        f"用户说：{message}"
    )


def parse_route(text: str) -> dict:
    """从模型输出里抠 JSON（容忍 ```json 包裹与前后废话）。"""
    if not text:
        return {}
    raw = text.strip()
    m = re.search(r"```(?:json)?\s*(.+?)```", raw, re.S)
    if m:
        raw = m.group(1).strip()
    else:
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            raw = raw[i:j + 1]
    try:
        obj = json.loads(raw)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _as_list(v, limit: int = 20) -> list[str]:
    """模型常把数组写成字符串；直接迭代会把 "摄影" 拆成 "摄","影"。"""
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [str(x).strip() for x in v if str(x).strip()][:limit]


def _clean_args(name: str, args: dict) -> dict:
    """按工具收口参数：类型、长度、条数。不合法就丢，不猜。"""
    a = dict(args)
    if name == "archive":
        a["days"] = [d for d in _as_list(a.get("days")) if _DAY_RE.fullmatch(d)][:400]
        b = str(a.get("before") or "").strip()
        a["before"] = b if _DAY_RE.fullmatch(b) else ""
    elif name in ("add_tags",):
        a["tags"] = _as_list(a.get("tags"), 20)
        a["category"] = str(a.get("category") or "").strip()[:20]
    elif name in ("list_tags", "add_board_tag", "remove_board_tag"):
        a["board"] = str(a.get("board") or "").strip().lower()[:10]
        a["name"] = str(a.get("name") or "").strip()[:24]
        a["query"] = str(a.get("query") or "").strip()[:160]
    elif name in ("add_sources", "check_sources"):
        rows = a.get("sources")
        rows = rows if isinstance(rows, list) else []
        a["sources"] = [r for r in rows if isinstance(r, dict)][:5]   # 串行探测，别给太多
    elif name == "backfill":
        d = str(a.get("day") or "").strip()
        a["day"] = d if _DAY_RE.fullmatch(d) else ""
    return a


def execute(name: str, args: dict, cfg: dict) -> dict:
    tool = TOOLS.get(str(name or ""))
    if not tool:
        return {"ok": False, "summary": f"没有这个工具：{name}", "data": {}}
    if not isinstance(args, dict):
        args = {}
    args = _clean_args(str(name), args)
    try:
        return tool["fn"](args, cfg)
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "summary": f"{type(exc).__name__}: {exc}", "data": {}}


def run(message: str, cfg: dict, ask=None) -> dict:
    """路由一次 → 执行 → 回执。ask(prompt, cfg) 负责那次 LLM 调用并返回文本。"""
    import intel
    intel.LAST_USAGE = {}
    text, via = ask(build_prompt(message, cfg), cfg)
    routed = parse_route(text)
    say = str(routed.get("say") or "").strip()
    name = str(routed.get("tool") or "").strip()
    args = routed.get("args") if isinstance(routed.get("args"), dict) else {}
    if not name:
        return {"ok": True, "tool": "", "args": {}, "level": "",
                "say": say or "这个我还不会做。我能做的是：" + "、".join(TOOLS.keys()),
                "result": {}, "via": via, "cost": _cost(cfg)}
    res = execute(name, args, cfg)
    reply = (say + "。" if say else "") + (res.get("summary") or "")
    return {"ok": bool(res.get("ok")), "tool": name, "args": args,
            "level": TOOLS[name]["level"], "say": reply.strip(),
            "result": res.get("data") or {}, "via": via, "cost": _cost(cfg)}


def _cost(cfg: dict) -> float:
    """这次路由调用花了多少钱（借账本里的现价算）。"""
    try:
        import intel
        import ledger
        u = getattr(intel, "LAST_USAGE", None) or {}
        if not u:
            return 0.0
        return round(ledger.cost_of(
            {"provider": "deepseek", "prompt": u.get("prompt", 0),
             "cached": u.get("cached", 0), "completion": u.get("completion", 0)},
            # 注意：cost_of 要的是**整张价格表**（它按 provider 自己取子表），别传子表
            ledger.prices(cfg)), 6)
    except Exception:                              # noqa: BLE001
        return 0.0


if __name__ == "__main__":
    print("工具表：")
    for n, t in TOOLS.items():
        print(f"  {n:<14} [{t['level']:<5}] {t['desc']}")
