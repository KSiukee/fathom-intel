# -*- coding: utf-8 -*-
"""助手工具层自检：路由解析、工具校验、信源探测与落盘、失败回执。

跑法：python tests/test_agent.py（退出码 0 = 全过）
不联网：http_get / LLM 调用全打桩。
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agent  # noqa: E402
import intel  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FAIL = []


def ck(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(name)


print("[1] 路由解析（容忍各种包裹）")
cases = [
    ('{"tool":"spend","args":{"days":3},"say":"查一下"}', "spend"),
    ('```json\n{"tool":"archive","args":{"before":"2026-12-01"}}\n```', "archive"),
    ('好的，就这样：{"tool":"fetch","args":{}} 完毕', "fetch"),
]
for text, want in cases:
    got = agent.parse_route(text)
    ck(f"解析出 {want}", got.get("tool") == want, got)
ck("乱码 → 空 dict", agent.parse_route("我不知道该怎么回答") == {})
ck("空串 → 空 dict", agent.parse_route("") == {})

print("\n[2] 工具校验")
ck("未知工具被拒", agent.execute("drop_database", {}, {}).get("ok") is False)
ck("缺参数不崩", isinstance(agent.execute("spend", {}, {}), dict))

print("\n[2.5] URL 白名单（注入防线）")
for bad, why in [("file:///C:/Windows/win.ini", "file"),  # sanitize-allow
                 ("http://127.0.0.1:5360/api/settings", "本机"),
                 ("http://localhost:8099/v1", "localhost"),
                 ("http://192.168.1.1/feed", "内网"),
                 ("http://10.0.0.5/feed", "内网"),
                 ("ftp://example.com/feed", "ftp"),
                 ("", "空")]:
    okflag, reason = agent._safe_url(bad)
    ck(f"拦 {bad or '空串'}", okflag is False, reason)
ck("放行公网 https", agent._safe_url("https://www.theverge.com/rss/index.xml")[0] is True)
ck("放行公网 http", agent._safe_url("http://example.com/feed")[0] is True)
# 探针也要真的拦：file:// 不该走进 http_get
ck("probe 拦 file://", agent.probe_source("file:///C:/x").get("ok") is False,  # sanitize-allow
   agent.probe_source("file:///C:/x"))  # sanitize-allow

print("\n[3] 信源探测（打桩）")
orig_get = intel.http_get
RSS = b"<rss><channel><item><title>a</title></item><item><title>b</title></item></channel></rss>"


def fake_get(url, timeout=25.0):
    if "good" in url:
        return RSS
    if "html" in url:
        return b"<html><body>not a feed</body></html>"
    raise OSError("boom")


intel.http_get = fake_get
try:
    ok = agent.probe_source("https://good.example/feed")
    ck("好源：通", ok.get("ok") is True, ok)
    ck("好源：数出 2 条", ok.get("items") == 2, ok)
    ck("好源：有延时", isinstance(ok.get("ms"), int), ok)
    bad = agent.probe_source("https://html.example/")
    ck("不是 RSS：报错", bad.get("ok") is False and "RSS" in (bad.get("error") or ""), bad)
    dead = agent.probe_source("https://dead.example/feed")
    ck("连不上：报错但不抛", dead.get("ok") is False and dead.get("error"), dead)

    print("\n[4] add_sources：只加通的、跳过重复、如实报不通")
    tmp = Path(tempfile.mkdtemp(prefix="fathom_agent_"))
    (tmp / "sources.json").write_text(json.dumps(
        [{"name": "已有", "url": "https://good.example/feed", "kind": "rss"}], ensure_ascii=False),
        encoding="utf-8")
    orig_root = intel.ROOT
    intel.ROOT = tmp
    try:
        r = agent.execute("add_sources", {"sources": [
            {"name": "好源", "url": "https://good.example/feed", "category": "科技"},
            {"name": "新源", "url": "https://good2.example/feed", "category": "科技"},
            {"name": "坏源", "url": "https://html.example/", "category": "科技"},
            {"name": "死源", "url": "https://dead.example/x", "category": "科技"},
        ]}, {})
        names = [s["name"] for s in json.loads((tmp / "sources.json").read_text(encoding="utf-8"))]
        ck("只加了 1 个新的", names.count("新源") == 1, names)
        ck("重复的没加第二遍", names.count("已有") == 1, names)
        ck("坏源/死源没写进去", "坏源" not in names and "死源" not in names, names)
        ck("回执里如实写了不通", "坏源" in r["summary"] and "死源" in r["summary"], r["summary"])
        ck("回执里写了跳过", "跳过" in r["summary"], r["summary"])
    finally:
        intel.ROOT = orig_root
finally:
    intel.http_get = orig_get

print("\n[4.5] 花费换算（回归：cost_of 要整张价格表，传子表会静默算成 0）")
intel.LAST_USAGE = {"prompt": 1200, "cached": 800, "completion": 300}
c = agent._cost({})
ck("有用量时算出正数", c > 0, c)
intel.LAST_USAGE = {}
ck("没用量时是 0（不估）", agent._cost({}) == 0.0)

print("\n[5] run：路由→执行→回执")
r = agent.run("这周花了多少", {}, ask=lambda p, c: ('{"tool":"spend","args":{"days":7},"say":"查一下"}', "online"))
ck("命中了 spend", r.get("tool") == "spend", r)
ck("有回执文字", bool(r.get("say")), r)
ck("记了 via", r.get("via") == "online", r)

r2 = agent.run("帮我造个核弹", {}, ask=lambda p, c: ('{"tool":"","say":""}', "online"))
ck("听不懂 → 不执行、列出能力", r2.get("tool") == "" and "spend" in r2.get("say", ""), r2)

r3 = agent.run("补抓", {}, ask=lambda p, c: ('{"tool":"backfill","args":{"day":"乱写"}}', "online"))
ck("日期不合法 → 明确拒绝", r3.get("ok") is False and "YYYY-MM-DD" in r3.get("say", ""), r3)

print("\n[6] danger 级不许出现在工具表里")
danger = {"purge", "delete", "remove_day", "set_key", "schtasks", "exec", "shell"}
ck("没有危险工具", not (danger & set(agent.TOOLS)), set(agent.TOOLS))
ck("级别只有三档", {t["level"] for t in agent.TOOLS.values()} <= {"read", "write", "cost"},
   {t["level"] for t in agent.TOOLS.values()})

print()
print(f"FAILED {len(FAIL)}: {FAIL}" if FAIL else "ALL PASS")
raise SystemExit(1 if FAIL else 0)
