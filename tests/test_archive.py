# -*- coding: utf-8 -*-
"""归档自检：归档=隐藏、恢复、彻底删除、收藏快照不受影响。

跑法：python tests/test_archive.py（退出码 0 = 全过）
用临时库，不碰真数据。
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import gui  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FAIL = []


def ck(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(name)


TMP = Path(tempfile.mkdtemp(prefix="fathom_arc_"))
save_data = gui.DATA
gui.DATA = TMP
gui.init_db()

print("[1] 造两天的数据")
rows = []
for day, n in (("2026-12-03", 3), ("2026-12-02", 2)):
    for k in range(n):
        cid = f"{day}-{k}"
        payload = json.dumps({"cid": cid, "title_zh": f"标题{day}-{k}",
                              "links": [{"url": f"https://x/{cid}"}]}, ensure_ascii=False)
        rows.append((day, cid, 9.0, payload))
conn = gui.db()
conn.executemany("INSERT INTO digest(day,cid,score,payload) VALUES(?,?,?,?)", rows)
conn.commit()
conn.close()
ck("calendar 读到 2 天", len(gui.calendar_days()) == 2, gui.calendar_days())
ck("dates 读到 2 天", len(gui.dates()) == 2)

print("\n[2] 收藏一条（应写入快照）")
ck("收藏成功", gui.star_toggle("2026-12-02-0", "2026-12-02") is True)
snap = gui.query("SELECT payload FROM star WHERE cid=?", ("2026-12-02-0",))
ck("star 里存了 payload 快照", bool(snap and snap[0][0]), snap)
ck("收藏视图能读出来", [c["cid"] for c in gui.starred_clusters()] == ["2026-12-02-0"])

print("\n[3] 归档 = 从日期列表消失，数据还在")
n = gui.archive_days(["2026-12-02"], reason="测试")
ck("归档返回 1", n == 1, n)
ck("dates 少了那天", [d["day"] for d in gui.dates()] == ["2026-12-03"], gui.dates())
ck("calendar 仍看到它（标记 archived）",
   {d["day"]: d["archived"] for d in gui.calendar_days()} ==
   {"2026-12-03": False, "2026-12-02": True}, gui.calendar_days())
ck("digest 数据没被删", len(gui.query("SELECT cid FROM digest WHERE day=?", ("2026-12-02",))) == 2)

print("\n[4] 恢复")
ck("恢复返回 1", gui.unarchive_days(["2026-12-02"]) == 1)
ck("dates 回来了", len(gui.dates()) == 2, gui.dates())

print("\n[5] 彻底删除：digest 没了，收藏快照还在")
res = gui.purge_days(["2026-12-02"])
ck("删了 2 条", res["items"] == 2, res)
ck("报告里保留 1 条收藏", res["kept_stars"] == 1, res)
ck("digest 里那天空了",
   gui.query("SELECT cid FROM digest WHERE day=?", ("2026-12-02",)) == [])
ck("dates 只剩一天", [d["day"] for d in gui.dates()] == ["2026-12-03"], gui.dates())
stars = gui.starred_clusters()
ck("收藏仍能读出内容（不悬空）", [c["cid"] for c in stars] == ["2026-12-02-0"], stars)
ck("收藏内容完整（标题/链接都在）",
   stars and stars[0]["title_zh"] == "标题2026-12-02-0" and stars[0]["links"][0]["url"],
   stars)

print("\n[6] 归档后补抓会自动恢复可见")
gui.archive_days(["2026-12-03"], reason="测试")
ck("先确认已归档", any(d["archived"] for d in gui.calendar_days() if d["day"] == "2026-12-03"))
conn = gui.db()
conn.execute("DELETE FROM archive WHERE day=?", ("2026-12-03",))   # 模拟 intel 补抓后做的事
conn.commit()
conn.close()
ck("取消归档后回到列表", [d["day"] for d in gui.dates()] == ["2026-12-03"], gui.dates())

print("\n[7] 自动归档截止日")
ck("off → 空", gui.auto_archive_cutoff({"archive": {"mode": "off"}}) == "")
ck("days=30 是个日期", len(gui.auto_archive_cutoff({"archive": {"mode": "days", "days": 30}})) == 10)
mon = gui.auto_archive_cutoff({"archive": {"mode": "monthly"}})
ck("monthly = 上个月最后一天", mon.endswith("-30") or mon.endswith("-31") or mon.endswith("-28") or mon.endswith("-29"), mon)

gui.DATA = save_data
print()
print(f"FAILED {len(FAIL)}: {FAIL}" if FAIL else "ALL PASS")
raise SystemExit(1 if FAIL else 0)
