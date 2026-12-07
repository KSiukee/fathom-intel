# -*- coding: utf-8 -*-
"""补抓自检：日边界、源范围查询、as_of 语义、标记文件、账本 kind 前缀。

跑法：python tests/test_backfill.py（退出码 0 = 全过）
不联网：http_get / ledger.record 全打桩。
"""
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import intel  # noqa: E402
import ledger  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FAIL = []


def ck(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(name)


print("[0.2] cid 白名单（不校验 = 任意文件删除/读取）")
for bad in ("../../config", "../../../etc/passwd", "..\\..\\config",
            "C:\\Windows\\win.ini", "", "zzzz", "0123456789AB"):  # sanitize-allow
    ck(f"拦 {bad!r}", intel.safe_cid(bad) == "", intel.safe_cid(bad))
ck("放行正常 cid", intel.safe_cid("765d53296388") == "765d53296388")
import deepen as _dv
ck("deepen.cached 穿越返回 None", _dv.cached("../../config") is None)
ck("deepen.load_item 穿越返回 None", _dv.load_item("../../config") is None)

print("[0.4] 抓取体积上限（无限流 feed 会把进程读爆）")
class _Big:
    def __init__(self, n): self.n = n
    def read(self, size=-1):
        return b"x" * (self.n if (size is None or size < 0) else min(size, self.n))
    def __enter__(self): return self
    def __exit__(self, *a): return False

# http_get 现在走 intel._open()（要按代理策略选 opener），所以桩要打在 _open 上
_orig_open = intel._open
try:
    intel._open = lambda req, timeout=0: _Big(intel.MAX_HTTP_BYTES + 10)
    try:
        intel.http_get("https://x.example/feed")
        ck("超大响应应被拒", False, "没抛异常")
    except ValueError as exc:
        ck("超大响应被拒", "MB" in str(exc), exc)
    intel._open = lambda req, timeout=0: _Big(1024)
    ck("正常大小放行", len(intel.http_get("https://x.example/feed")) == 1024)
finally:
    intel._open = _orig_open

print("[0] 链接白名单（javascript: 不挡会借用本机 origin 权限）")
for bad in ("javascript:alert(1)", "data:text/html,<script>", "vbscript:x", ""):
    ck(f"拦 {bad or '空串'}", intel.safe_link(bad) == "", intel.safe_link(bad))
ck("放行 https", intel.safe_link("https://a.com/x") == "https://a.com/x")
ck("放行 http + 去空白", intel.safe_link("  http://b.com ") == "http://b.com")

print("[1] 日边界")
s, e = intel.day_bounds("2026-12-02")
ck("起点是那天 00:00", datetime.fromtimestamp(s).strftime("%Y-%m-%d %H:%M") == "2026-12-02 00:00",
   datetime.fromtimestamp(s))
ck("跨度正好一天", int(e - s) == 86400, e - s)
ck("终点是次日 00:00", datetime.fromtimestamp(e).strftime("%Y-%m-%d %H:%M") == "2026-12-03 00:00")

print("\n[2] 源能不能按天查")
calls = []


def fake_get(url, *a, **kw):
    calls.append(url)
    if "hn.algolia" in url:
        return json.dumps({"hits": [{"title": "t", "url": "https://x/1",
                                     "created_at": "2026-12-02T10:00:00Z",
                                     "objectID": "1", "points": 5}]})
    return "<feed xmlns='http://www.w3.org/2005/Atom'></feed>"


orig_get = intel.http_get
intel.http_get = fake_get
try:
    src = {"name": "HN", "kind": "hn", "tier": 2, "lang": "en"}
    intel.fetch_hn(src, {"_backfill_day": "2026-12-02"})
    u = calls[-1]
    ck("HN 走 search_by_date", "search_by_date" in u, u)
    ck("HN 带 created_at_i 区间", "numericFilters=created_at_i>" in u, u)
    ck("HN 区间用的是目标日", str(int(s)) in u and str(int(e)) in u, u)

    calls.clear()
    intel.fetch_hn(src)
    ck("日常 HN 仍是 front_page", "tags=front_page" in calls[-1], calls[-1])

    calls.clear()
    import xml.etree.ElementTree as ET  # noqa: E402
    arxiv_src = {"name": "arXiv", "kind": "arxiv", "tier": 1, "lang": "en"}
    try:
        intel.fetch_arxiv(arxiv_src, {"_backfill_day": "2026-12-02"})
    except ET.ParseError:
        pass
    q = calls[-1]
    ck("arXiv 带 submittedDate 区间", "submittedDate:%5B" in q, q)
    ck("arXiv 区间是目标日", "20261202" in q, q)

    calls.clear()
    try:
        intel.fetch_arxiv(arxiv_src)
    except ET.ParseError:
        pass
    ck("日常 arXiv 不带日期区间", "submittedDate:%5B" not in calls[-1], calls[-1])
finally:
    intel.http_get = orig_get

print("\n[3] 补抓提示词里的「今天」用目标日")
intel.RUN.update(kind="backfill", day="2026-12-02", as_of=None)
ck("RUN.day 就位", intel.RUN["day"] == "2026-12-02")
intel.RUN.update(kind="", day="", as_of=None)

print("\n[4] 账本 kind 加 backfill 前缀")
got = []
orig_rec = ledger.record


def fake_rec(*a, **kw):
    got.append((a[0], a[1]))
    return True


ledger.record = fake_rec
intel.RUN.update(kind="backfill", day="2026-12-02", as_of=0)
intel._log_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 5}},
                 "https://api.deepseek.com/v1", "deepseek-flash", "judge")
ck("kind 变成 backfill.judge", got and got[-1][1] == "backfill.judge", got)
intel.RUN.update(kind="", day="", as_of=None)
got.clear()
intel._log_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 5}},
                 "https://api.deepseek.com/v1", "deepseek-flash", "judge")
ck("日常 kind 不变", got and got[-1][1] == "judge", got)
ledger.record = orig_rec

print("\n[5] 补抓标记文件（不碰 last_run）")
tmp = Path(tempfile.mkdtemp(prefix="fathom_bf_"))
orig_dir, orig_last = intel.DATA_DIR, None
intel.DATA_DIR = tmp
try:
    intel.write_backfill_note("2026-12-02", [[{"a": 1}], [{"b": 2}]], "译 2/2",
                              [("HN", "30 条"), ("搜索", "补抓跳过（无历史）")],
                              ["k"], "判 2/2", skipped_old=7,
                              skipped_sources=["DeepSeek 搜索"])
    p = tmp / "backfill" / "2026-12-02.json"
    ck("标记文件已写", p.exists(), p)
    j = json.loads(p.read_text(encoding="utf-8"))
    ck("标记 partial=true", j["partial"] is True, j)
    ck("记了跳过哪些源", j["skipped_sources"] == ["DeepSeek 搜索"], j["skipped_sources"])
    ck("组数/条数对", j["clusters"] == 2 and j["items"] == 2, (j["clusters"], j["items"]))
    ck("没有写 last_run.json", not (tmp / "last_run.json").exists(),
       sorted(x.name for x in tmp.iterdir()))
finally:
    intel.DATA_DIR = orig_dir

print()
print(f"FAILED {len(FAIL)}: {FAIL}" if FAIL else "ALL PASS")
raise SystemExit(1 if FAIL else 0)
