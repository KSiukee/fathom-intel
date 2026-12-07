# -*- coding: utf-8 -*-
"""TTS 自检：稿件生成、缓存命中/失效、截断、无 key 降级、防路径穿越、真实 HTTP 路由。"""
import json
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent   # tests/ 的上一层 = 项目根
sys.path.insert(0, str(ROOT))
import tts  # noqa: E402
import ledger  # noqa: E402

# 账本是旁路，但测试**不能**把假账写进真账本（曾经 90 行假 TTS 就是这么来的）
_LEDGER_TMP = Path(tempfile.mkdtemp(prefix="fathom_tts_ledger_"))
ledger.DATA = _LEDGER_TMP
ledger.LEDGER = _LEDGER_TMP / "ledger.jsonl"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FAIL = []


def ck(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(name)


ITEM = {"cid": "abc123", "url": "https://x.test/1",
        "title": "OpenAI ships new model",
        "title_zh": "OpenAI 发布新模型",
        "summary_zh": "这是摘要。详见 https://x.test/1 以及 <b>加粗</b>。",
        "source": "TechCrunch AI", "why": "官方发布", "tier": 1}


print("[1] 稿件")
s = tts.script_for_item(ITEM)
ck("单条含来源", "TechCrunch AI" in s, s)
ck("单条去掉链接", "https://" not in s and "<b>" not in s, s)
ck("单条含判读", "官方发布" in s, s)

items = [dict(ITEM, cid=f"c{i}", title_zh=f"第{i}条标题", why=f"理由{i}") for i in range(1, 9)]
day = tts.script_for_day(items, "2026-12-03", limit=3)
ck("播报含开场日期", "2026-12-03" in day, day[:60])
ck("只念 limit 条", "第3条" in day and "第4条" not in day, day)
ck("播报含收尾", "以上就是今天的要闻" in day, day[-30:])

print("\n[2] 无 key / 无音色的降级")
tmp = Path(tempfile.mkdtemp(prefix="fathom_tts_"))
tts.AUDIO_DIR = tmp
r = tts.speak({"moss": {}}, "x", "测试")
ck("没 key → ok=False", r["ok"] is False, r)
ck("没 key → 提示 MOSS", "MOSS" in r["error"], r.get("error"))
r = tts.speak({"moss": {"api_key": "k"}}, "x", "测试")
ck("没音色 → 提示音色", r["ok"] is False and "音色" in r["error"], r)
r = tts.speak({"moss": {"api_key": "k", "voice_id": "v"}}, "x", "   ")
ck("空稿被拦", r["ok"] is False and "文本" in r["error"], r)

print("\n[3] 合成与缓存（打桩 _request）")
calls = {"n": 0}
orig = tts._request


def fake(url, key, body=None, timeout=120):
    calls["n"] += 1
    assert body["response_format"] == "mp3"
    return b"ID3" + b"\x00" * 4096, "audio/mpeg"


tts._request = fake
try:
    cfg = {"moss": {"api_key": "k", "voice_id": "v1"}}
    a = tts.speak(cfg, "abc123", "第一版稿件")
    ck("首次合成 ok", a["ok"] and a["cached"] is False, a)
    ck("文件落盘", (tmp / "abc123.mp3").exists() and (tmp / "abc123.json").exists())
    ck("返回带版本号 url", a["url"].startswith("/api/audio/abc123.mp3?v="), a["url"])
    b = tts.speak(cfg, "abc123", "第一版稿件")
    ck("同稿再来 → 缓存命中", b["ok"] and b["cached"] is True, b)
    ck("缓存不多调一次", calls["n"] == 1, calls["n"])
    c = tts.speak(cfg, "abc123", "第二版稿件")
    ck("换稿 → 重新合成", c["ok"] and c["cached"] is False and calls["n"] == 2, (c, calls["n"]))
    d = tts.speak(cfg, "abc123", "第二版稿件", force=True)
    ck("force → 强制重合成", d["cached"] is False and calls["n"] == 3, calls["n"])
    e = tts.speak(dict(cfg, moss={"api_key": "k", "voice_id": "v2"}), "abc123", "第二版稿件")
    ck("换音色 → 重新合成", e["cached"] is False and calls["n"] == 4, calls["n"])

    print("\n[4] 超长截断")
    long_text = "字" * (tts.MAX_CHARS + 500)
    f = tts.speak(cfg, "long", long_text)
    ck("标记 truncated", f["ok"] and f["truncated"] is True, f)
    meta = json.loads((tmp / "long.json").read_text(encoding="utf-8"))
    ck("实际只送 MAX_CHARS+2 字", meta["chars"] == tts.MAX_CHARS + 2, meta["chars"])

    print("\n[5] 服务端回 JSON 时不存成 mp3")
    tts._request = lambda *a, **kw: (json.dumps({"error": {"message": "余额不足"}}).encode(),
                                     "application/json")
    g = tts.speak(cfg, "bad", "测试")
    ck("识别成错误", g["ok"] is False and "余额不足" in g["error"], g)
    ck("没生成坏 mp3", not (tmp / "bad.mp3").exists())
finally:
    tts._request = orig

print("\n[6] 防路径穿越")
ck(".. 被拒", tts.audio_file("../../config.json") is None)
ck("非 mp3 被拒", tts.audio_file("abc123.json") is None)
ck("不存在的被拒", tts.audio_file("nope.mp3") is None)
ck("正常的能取到", tts.audio_file("abc123.mp3") is not None)

print("\n[7] 真实 HTTP 路由（临时端口）")
CFG = ROOT / "config.json"
BAK = ROOT / "config.json.bak-tts-test"
shutil.copy2(CFG, BAK)
srv = None
try:
    import gui

    srv = ThreadingHTTPServer(("127.0.0.1", 5398), gui.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(path, body):
        req = urllib.request.Request(f"http://127.0.0.1:5398{path}",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    code, body = post("/api/tts/item", {"cid": "nope"})
    ck("不存在的 cid → 404", code == 404, (code, body))

    with urllib.request.urlopen("http://127.0.0.1:5398/", timeout=10) as r:
        html = r.read().decode("utf-8")
    ck("页面有播报面板", 'id="ttsBar"' in html and 'id="ttsBar"' in html)
    ck("页面有「听今天」", 'id="todayAudio"' in html)
    ck("页面有语音设置", 'id="mossKey"' in html and 'id="mossVoice"' in html)

    with urllib.request.urlopen("http://127.0.0.1:5398/api/settings", timeout=10) as r:
        st = json.loads(r.read().decode("utf-8"))
    ck("settings 带 moss 段", isinstance(st.get("moss"), dict), st.get("moss"))
    ck("moss key 掩码或空", st["moss"].get("api_key") in ("", "****", None),
       st["moss"].get("api_key"))
finally:
    if srv:
        srv.shutdown()
    shutil.move(str(BAK), str(CFG))
    print("  ↺ config.json 已还原")

print()
print(f"FAILED {len(FAIL)}: {FAIL}" if FAIL else "ALL PASS")

# ── 深挖简报的播报稿
_b = {"title": "测试条目", "summary": "这是一段结论。", "facts": ["事实一", "事实二", "事实三"],
      "impact": "很重要。", "unknowns": ["还缺数据"], "sources": [{"url": "https://x"}]}
_sc = tts.script_for_brief(_b)
ck("稿子里有标题", "测试条目" in _sc)
ck("稿子里有结论", "这是一段结论" in _sc)
ck("关键事实按序念", "第1，事实一" in _sc and "第3，事实三" in _sc)
ck("有为什么重要", "为什么重要" in _sc)
ck("有还不确定", "还缺数据" in _sc)
ck("不念 URL", "https://" not in _sc)
ck("空简报返回空", tts.script_for_brief({}) == "")
ck("错误简报返回空", tts.script_for_brief({"error": "x"}) == "")

# ── 离线语音（sherpa-onnx）
import localtts as _lt
_r = _lt.available({"moss": {}})
ck("离线没开时不可用", _r[0] is False and "未开启" in _r[1], _r)
_r2 = _lt.available({"moss": {"offline": True}})
ck("返回 (bool, 原因) 结构", isinstance(_r2, tuple) and isinstance(_r2[0], bool) and isinstance(_r2[1], str), _r2)
ck("中文路径必须被识别出来", _lt._is_ascii(Path("C:/a/b")) is True and _lt._is_ascii(Path("D:/中文目录")) is False)  # sanitize-allow
ck("摆渡目录是纯 ASCII", _lt._is_ascii(_lt.STAGE), str(_lt.STAGE))

raise SystemExit(1 if FAIL else 0)
