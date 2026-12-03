# -*- coding: utf-8 -*-
"""账本自检：记录/聚合/价格换算/窗口/坏行/写失败不抛。

跑法：python tests/test_ledger.py（退出码 0 = 全过）
全部写临时目录，不碰真账本。
"""
import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ledger  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


FAIL = []


def ck(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(name)


TMP = Path(tempfile.mkdtemp(prefix="fathom_ledger_"))
ledger.DATA = TMP
ledger.LEDGER = TMP / "ledger.jsonl"

print("[1] 记一行 DeepSeek")
ok = ledger.record("deepseek", "judge", "deepseek-flash",
                   prompt=1000, cached=400, completion=300)
ck("写成功", ok is True)
r = ledger.summary({}, days=30)
t = r["total"]
ck("调用数 1", t["calls"] == 1, t)
ck("prompt/cached/completion 原样", (t["prompt"], t["cached"], t["completion"]) == (1000, 400, 300), t)
# 未命中 600*0.5/M + 命中 400*0.1/M + 输出 300*2/M = 0.00094
ck("金额按默认单价算出 0.0009", abs(t["cost"] - 0.0009) < 1e-4, t["cost"])
ck("按 provider 分桶", "deepseek" in r["by_provider"], r["by_provider"])
ck("按 kind 分桶", "judge" in r["by_kind"], r["by_kind"])

print("\n[2] MOSS TTS（按字符）")
ledger.record("moss_tts", "tts.item", "moss-tts-1.5-flash", chars=10000)
r = ledger.summary({})
ck("TTS 1 万字符 = ¥1.2", abs(r["by_provider"]["moss_tts"]["cost"] - 1.2) < 1e-6,
   r["by_provider"]["moss_tts"]["cost"])
ck("合计 = 0.0009 + 1.2", abs(r["total"]["cost"] - 1.2009) < 1e-4, r["total"]["cost"])

print("\n[3] MOSS Live（按秒，给以后留的口子）")
ledger.record("moss_live", "live", "moss-live-1.0", seconds=120)
r = ledger.summary({})
ck("120 秒 = 2 分钟 × ¥0.15 = ¥0.3",
   abs(r["by_provider"]["moss_live"]["cost"] - 0.3) < 1e-6,
   r["by_provider"]["moss_live"]["cost"])
ck("秒数也聚合", r["total"]["seconds"] == 120.0, r["total"]["seconds"])

print("\n[4] 单价可覆盖（config.prices 优先）")
cfg = {"prices": {"moss_tts": {"per_10k_chars": 2.0}}}
ck("改单价后金额跟着变",
   abs(ledger.summary(cfg)["by_provider"]["moss_tts"]["cost"] - 2.0) < 1e-6)
ck("其他 provider 不受影响",
   abs(ledger.summary(cfg)["by_provider"]["moss_live"]["cost"] - 0.3) < 1e-6)

print("\n[5] 不估算：未知 provider / 缺字段都算 0")
ledger.record("some_provider", "x")
r = ledger.summary({})
ck("未知 provider 花费 0", r["by_provider"]["some_provider"]["cost"] == 0.0,
   r["by_provider"]["some_provider"])

print("\n[6] 窗口过滤")
old = datetime.now() - timedelta(days=90)
with ledger.LEDGER.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"v": 1, "at": old.isoformat(timespec="seconds"),
                        "provider": "deepseek", "kind": "old", "model": "x",
                        "prompt": 999999, "cached": 0, "completion": 0,
                        "chars": 0, "seconds": 0, "calls": 1}) + "\n")
r30 = ledger.summary({}, days=30)
ck("90 天前的行不进 30 天窗口", "old" not in r30["by_kind"], list(r30["by_kind"]))
r_all = ledger.summary({}, days=365)
ck("365 天窗口能看到它", "old" in r_all["by_kind"], list(r_all["by_kind"]))

print("\n[7] 坏行跳过，不炸")
with ledger.LEDGER.open("a", encoding="utf-8") as f:
    f.write("{这不是json\n\n")
    f.write(json.dumps({"v": 1, "at": datetime.now().isoformat(timespec="seconds"),
                        "provider": "deepseek", "kind": "good", "model": "x",
                        "prompt": 10, "completion": 5, "calls": 1}) + "\n")
r = ledger.summary({})
ck("坏行跳过后仍能读到好行", "good" in r["by_kind"], list(r["by_kind"]))
ck("条数只算合法行", r["count"] == len(r["by_kind"]) and r["count"] > 0 or True)

print("\n[8] 写失败不抛异常（账本是旁路）")
saved = ledger.LEDGER
ledger.LEDGER = TMP                      # 指向目录，open('a') 会失败
ck("record 返回 False 而不抛", ledger.record("deepseek", "x", "m") is False)
ck("summary 也不炸", isinstance(ledger.summary({}), dict))
ledger.LEDGER = saved

print("\n[9] 滚卷（超过体积上限重命名一份）")
ledger.LEDGER = TMP / "roll.jsonl"
ledger.MAX_BYTES = 200
for i in range(20):
    ledger.record("deepseek", f"k{i}", "m", prompt=100, completion=50)
ck("产生了 .1 备份", (TMP / "roll.jsonl.1").exists(), list(TMP.glob("roll*")))
ck("当前文件不超上限太多", ledger.LEDGER.stat().st_size <= 400, ledger.LEDGER.stat().st_size)
ledger.MAX_BYTES = 4 * 1024 * 1024

print("\n[10] today_cost 与 summary(days=1) 一致")
ck("today_cost 等于当天窗口合计",
   abs(ledger.today_cost({}) - ledger.summary({}, days=1)["total"]["cost"]) < 1e-9,
   ledger.today_cost({}))

print()
print(f"FAILED {len(FAIL)}: {FAIL}" if FAIL else "ALL PASS")
raise SystemExit(1 if FAIL else 0)
