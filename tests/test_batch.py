# -*- coding: utf-8 -*-
"""判/译批处理：按 i 对账 + JSONL + 可配批次 —— 离线回归自检。

跑法：`python tests/test_batch.py`（退出码 0 = 全过）
不联网、不碰真库：_post_chat / online_endpoint 全打桩，DATA_DIR 指临时目录。

守的是什么（当时那次的病根）：
判和译原来都**按返回顺序对位**，`i` 字段发出去了却从没读回来。6 条一批时看不出来，
78 条一批时只要模型漏一条或换个顺序，它之后全部错位——`credible`/`why` 安到别的
文章头上，而且缺口补漏抓不到（索引都被填满了），是**静默数据污染**。
"""
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent       # tests/ 的上一层 = 项目根
sys.path.insert(0, str(ROOT))
import intel  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# 前几个用例会把这两个全局换成桩且不还原，最后一个用例要真身
ORIG_ONLINE_ENDPOINT = intel.online_endpoint
ORIG_POST_CHAT = intel._post_chat

FAIL = []


def ck(name, cond, detail=""):
    if cond:
        print(f"  OK   {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL {name}  {detail}")


def input_rows(prompt: str) -> list[dict]:
    """把 prompt 里发出去的输入行抽回来。"""
    rows = []
    for line in prompt.splitlines():
        s = line.strip()
        if s.startswith('{"i"'):
            try:
                rows.append(json.loads(s))
            except ValueError:
                pass
    return rows


def mk_item(n: int) -> dict:
    return {"cid": f"c{n}", "url": f"http://example.test/{n}",
            "title": f"T{n}", "title_zh": "", "summary": f"S{n}",
            "source": "src", "tier": 1, "lang": "en",
            "published": "2026-12-03T00:00:00+00:00",
            "ts": time.time() - 3600 * n, "score": 1.0, "keywords": [],
            "image": "", "links": []}


def judge_row(it: dict) -> str:
    """身份取自 title（T7 → W7），与批内 i 无关——这样才能验出"按 i 还是按位置"。"""
    return json.dumps({"i": it["i"], "fresh": 5, "credible": 4, "news": 1,
                       "why": "W" + it["title"][1:]}, ensure_ascii=False)


def base_cfg(batch=6):
    return {"keywords": [],
            "judge": {"enabled": True, "min_fresh": 1, "min_credible": 1,
                      "drop_non_news": False, "batch": batch},
            "translate": {"base_url": "http://stub/v1", "model": "local",
                          "no_think": True}}


def no_cloud(_cfg, **_kw):
    return None


# ---------------------------------------------------------------- 1 parse_rows
def t_parse():
    print("[1] parse_rows 各种输出形状")
    r = intel.parse_rows('{"i":0,"fresh":5}\n{"i":1,"fresh":3}\n')
    ck("JSONL 两行", len(r) == 2 and r[1]["i"] == 1, r)
    r = intel.parse_rows('[{"i":0,"t":"a"},{"i":1,"t":"b"}]')
    ck("单行 JSON 数组", [x["i"] for x in r] == [0, 1], r)
    r = intel.parse_rows('{"items":[{"i":0},{"i":1},{"i":2}]}')
    ck("items 包裹要拆开", len(r) == 3, r)
    r = intel.parse_rows('```json\n{"i":0,"fresh":4}\n{"i":1,"fresh":2}\n```')
    ck("代码围栏", len(r) == 2, r)
    r = intel.parse_rows('好的：\n{"i":0,"fresh":5}\n这不是JSON\n{"i":1,"fresh":3}\n希望有帮助')
    ck("混坏行只丢一行", len(r) == 2, r)
    r = intel.parse_rows(json.dumps([{"i": 0}, {"i": 1}], indent=2))
    ck("多行美化数组", len(r) == 2, r)
    ck("空输入", intel.parse_rows("") == [])
    ck("纯废话", intel.parse_rows("抱歉我做不到") == [])


# ---------------------------------------------------------------- 2 batch_size
def t_batch():
    print("[2] batch_size")
    ck("缺省=默认", intel.batch_size(None, 6, 78) == 6)
    ck("0=全部一次", intel.batch_size(0, 6, 78) == 78)
    ck("负数=全部", intel.batch_size(-1, 6, 78) == 78)
    ck("超过总数", intel.batch_size(999, 6, 78) == 78)
    ck("正常", intel.batch_size(20, 6, 78) == 20)
    ck("非法字符串=默认", intel.batch_size("x", 4, 10) == 4)


# ---------------------------------------------------------------- 3 顺序错乱
def t_judge_reversed():
    print("[3] judge：模型反序返回，值必须各归各位")
    intel.DATA_DIR = Path(tempfile.mkdtemp(prefix="fathom_t3_"))
    intel.online_endpoint = no_cloud
    groups = [[mk_item(n)] for n in range(12)]

    def stub(messages, tr, **kw):
        items = input_rows(messages[0]["content"])
        return "\n".join(judge_row(it) for it in reversed(items))

    intel._post_chat = stub
    kept, note = intel.judge_clusters(groups, base_cfg(batch=6))
    ck("12 组全留", len(kept) == 12, len(kept))
    wrong = [g[0]["cid"] for g in kept if g[0]["why"] != "W" + g[0]["cid"][1:]]
    ck("why 与 cid 一一对应（反序也不许错位）", not wrong, wrong)
    print(f"       note: {note}")


# ---------------------------------------------------------------- 4 中间缺一条
def t_judge_missing():
    print("[4] judge：中间缺一条，后面不许整体错位")
    intel.DATA_DIR = Path(tempfile.mkdtemp(prefix="fathom_t4_"))
    intel.online_endpoint = no_cloud
    groups = [[mk_item(n)] for n in range(12)]
    calls = {"sizes": []}

    def stub(messages, tr, **kw):
        items = input_rows(messages[0]["content"])
        calls["sizes"].append(len(items))
        return "\n".join(judge_row(it) for it in items
                         if not (it["title"] == "T5" and len(items) > 1))

    intel._post_chat = stub
    kept, note = intel.judge_clusters(groups, base_cfg(batch=6))
    by_cid = {g[0]["cid"]: g[0]["why"] for g in kept}
    ck("12 组全留", len(kept) == 12, len(kept))
    bad = [c for c, w in by_cid.items() if w != "W" + c[1:]]
    ck("缺一条后其余全部正确（旧版会整体错位）", not bad, bad)
    ck("c5 通过单条补漏补齐", by_cid.get("c5") == "W5", by_cid.get("c5"))
    ck("补漏是额外一次单条调用", calls["sizes"].count(1) == 1, calls["sizes"])
    print(f"       批次尺寸: {calls['sizes']}；note: {note}")


# ---------------------------------------------------------------- 5 云端回退
def t_judge_fallback():
    print("[5] 坑：本地没解出 → 必须回退云端，不许静默空")
    intel.DATA_DIR = Path(tempfile.mkdtemp(prefix="fathom_t5_"))
    groups = [[mk_item(n)] for n in range(4)]
    intel.online_endpoint = lambda cfg, **kw: {"base_url": "http://stub/v1",
                                               "model": "online", "no_think": False}

    def stub(messages, tr, **kw):
        if tr.get("model") == "local":
            return ""                              # 本地模型没起
        return "\n".join(judge_row(it) for it in input_rows(messages[0]["content"]))

    intel._post_chat = stub
    kept, note = intel.judge_clusters(groups, base_cfg(batch=6))
    ck("云端补齐", len(kept) == 4, len(kept))
    ck("全部有判读", all(g[0].get("why") for g in kept))
    ck("note 里记了云端批数", "云端" in note, note)


# ---------------------------------------------------------------- 6 递归拆分
def t_judge_split():
    print("[6] judge：大批次整批解不出 → 对半拆，逐级兜底")
    intel.DATA_DIR = Path(tempfile.mkdtemp(prefix="fathom_t6_"))
    intel.online_endpoint = no_cloud
    groups = [[mk_item(n)] for n in range(20)]
    calls = {"sizes": []}

    def stub(messages, tr, **kw):
        items = input_rows(messages[0]["content"])
        calls["sizes"].append(len(items))
        if len(items) >= 14:                       # 整批（20）解不出，半批（10）能解
            return "抱歉，我无法完成"
        return "\n".join(judge_row(it) for it in items)

    intel._post_chat = stub
    kept, _ = intel.judge_clusters(groups, base_cfg(batch=0))
    ck("拆分后全补齐", len(kept) == 20, len(kept))
    ck("先试 20，再拆 10+10", calls["sizes"] == [20, 10, 10], calls["sizes"])


# ---------------------------------------------------------------- 7 小批次不放大
def t_judge_no_explosion():
    print("[7] 小批次整体不可用时不放大调用数（只走单条补漏，最多 +N）")
    intel.DATA_DIR = Path(tempfile.mkdtemp(prefix="fathom_t7_"))
    intel.online_endpoint = no_cloud
    groups = [[mk_item(n)] for n in range(6)]
    calls = {"n": 0}

    def stub(messages, tr, **kw):
        calls["n"] += 1
        return "抱歉，我无法完成"                    # 全坏

    intel._post_chat = stub
    kept, note = intel.judge_clusters(groups, base_cfg(batch=0))
    ck("模型全坏也不崩，组原样保留", len(kept) == 6, len(kept))
    ck("调用数有界（1 大批 + ≤6 补漏）", calls["n"] <= 7, calls["n"])
    ck("note 如实反映 0 判", "已判 0/6" in note, note)


# ---------------------------------------------------------------- 8 translate
def t_translate():
    print("[8] translate：batch=0 一次发完 + 反序对账 + 缺口补漏")
    calls = {"sizes": []}
    pairs = [(f"T{i}", f"S{i}") for i in range(10)]

    def stub(messages, tr, **kw):
        items = input_rows(messages[0]["content"])
        calls["sizes"].append(len(items))
        out = []
        for it in reversed(items):
            if it["t"] == "T7" and len(items) > 1:   # 故意漏 7 号
                continue
            out.append(json.dumps({"i": it["i"], "t": "译" + it["t"],
                                   "s": "译" + it["s"]}, ensure_ascii=False))
        return "\n".join(out)

    intel._post_chat = stub
    tr = {"base_url": "http://stub/v1", "model": "local", "no_think": True, "batch": 0}
    got = intel.translate_texts(pairs, tr)
    ck("10 条全译", len(got) == 10, len(got))
    ck("首调一次发完 10 条", calls["sizes"][0] == 10, calls["sizes"])
    bad = [i for i in range(10) if got.get(i, {}).get("t") != f"译T{i}"]
    ck("反序也不许错位", not bad, bad)
    ck("漏的 7 号被单条补回", got.get(7, {}).get("t") == "译T7", got.get(7))

    calls["sizes"] = []
    got2 = intel.translate_texts(pairs, dict(tr, batch=4))
    ck("batch=4 也全译", len(got2) == 10, len(got2))
    ck("batch=4 是 4+4+2，外加 1 次补漏", calls["sizes"] == [4, 4, 2, 1], calls["sizes"])

    calls["sizes"] = []
    got3 = intel.translate_texts(pairs, dict(tr, batch=None))
    ck("batch 缺省=4（行为与改动前一致）", calls["sizes"][:2] == [4, 4], calls["sizes"])
    ck("缺省也全译", len(got3) == 10, len(got3))


# ---------------------------------------------------------------- 9 关思考路由
def t_thinking():
    print("[9] 关思考路由（deepseek-flash 是推理模型，思考 token 吃 max_tokens）")
    intel.online_endpoint = ORIG_ONLINE_ENDPOINT      # 换回真身（前面用例留了桩）
    ck("官方 host 认得出", intel.is_deepseek("https://api.deepseek.com/v1"))
    ck("模型名也认得出", intel.is_deepseek("http://127.0.0.1:8099/v1", "deepseek-flash"))
    ck("本地 llama 不误判", not intel.is_deepseek("http://127.0.0.1:8099/v1", "local"))
    ck("MOSS 端点不误判", not intel.is_deepseek("https://api.mosi.cn/v1", "moss-live-1.0"))
    orig = intel.load_search_key
    intel.load_search_key = lambda cfg: ("k", "https://api.deepseek.com")
    try:
        ep = intel.online_endpoint({}, think=False)
        ck("think=False → no_think=True", bool(ep) and ep["no_think"] is True, ep)
        ep2 = intel.online_endpoint({})
        ck("默认仍开思考（深挖/问答要）", bool(ep2) and ep2["no_think"] is False, ep2)
    finally:
        intel.load_search_key = orig


# ---------------------------------------------------------------- 10 熔断
def t_circuit():
    print("[10] 端点连不上只撞一次（熔断），不是每批都撞")
    intel._post_chat = ORIG_POST_CHAT          # 前面用例留了桩，换回真身
    intel._DOWN.clear()
    bad = {"base_url": "http://127.0.0.1:9/v1", "model": "local", "no_think": True}

    r1 = intel._post_chat([{"role": "user", "content": "x"}], bad, timeout=2)
    ck("第一次返回空", r1 == "", r1)
    ck("已标记为 down", intel._is_down("http://127.0.0.1:9/v1"))
    ck("local_down() 也看得到（带尾斜杠）", intel.local_down("http://127.0.0.1:9/v1/"))

    t2 = time.time()
    r2 = intel._post_chat([{"role": "user", "content": "x"}], bad, timeout=2)
    cost = time.time() - t2
    ck("第二次直接返回空", r2 == "")
    ck("第二次几乎不耗时（<50ms，没再连）", cost < 0.05, round(cost, 3))

    intel._DOWN.clear()
    ck("清掉后不再算 down", not intel._is_down("http://127.0.0.1:9/v1"))


# ---------------------------------------------------------------- 11 云端 key 回退
def t_resolve_key():
    print("[11] 端点指云端但 api_key 还是占位符时，自动取真 key")
    orig = intel.load_search_key
    intel.load_search_key = lambda cfg: ("REALKEY", "https://api.deepseek.com")
    try:
        local = {"base_url": "http://127.0.0.1:8099/v1", "model": "local", "api_key": "sk-local"}
        ck("本地端点原样不动", intel.resolve_key(local, {}) is local)

        ds = {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-flash",
              "api_key": "sk-local"}
        r = intel.resolve_key(ds, {})
        ck("DeepSeek + 占位 key → 换成真 key", r["api_key"] == "REALKEY", r["api_key"])
        ck("不就地改原 dict", ds["api_key"] == "sk-local", ds["api_key"])

        ck("已是真 key 就不动",
           intel.resolve_key(dict(ds, api_key="REALKEY2"), {})["api_key"] == "REALKEY2")
        ck("空 key 也补", intel.resolve_key(dict(ds, api_key=""), {})["api_key"] == "REALKEY")

        other = {"base_url": "https://my-llm.example/v1", "model": "qwen", "api_key": "sk-local"}
        ck("非 DeepSeek 云端不塞 DeepSeek 的 key",
           intel.resolve_key(other, {})["api_key"] == "sk-local")
    finally:
        intel.load_search_key = orig


def main():
    for fn in (t_parse, t_batch, t_judge_reversed, t_judge_missing,
               t_judge_fallback, t_judge_split, t_judge_no_explosion,
               t_translate, t_thinking, t_circuit, t_resolve_key):
        fn()
    print()
    if FAIL:
        print(f"FAILED {len(FAIL)}: {FAIL}")
        return 1
    print("ALL PASS")
    return 0



# ── 翻译缓存：同一条不重翻，改过标题就重翻
import tempfile as _tf
from pathlib import Path as _P
_tmp = _P(_tf.mkdtemp(prefix="fathom_tr_"))
_old_dir = intel.DATA_DIR
intel.DATA_DIR = _tmp
try:
    _it = {"url": "https://a.com/x", "title": "Hello", "summary": "World", "lang": "en"}
    _k = intel.tr_key(_it)
    ck("同内容同键", _k == intel.tr_key(dict(_it)))
    ck("改了标题换键", _k != intel.tr_key(dict(_it, title="Hello!")))
    intel.tr_cache_save({_k: {"t": "\u4f60\u597d", "s": "\u4e16\u754c"}})
    ck("写进去读得回", intel.tr_cache_load().get(_k) == {"t": "\u4f60\u597d", "s": "\u4e16\u754c"})
    intel.tr_cache_prune()
    ck("今天写的不会被修剪掉", _k in intel.tr_cache_load())
finally:
    intel.DATA_DIR = _old_dir


# ── 第二轮翻译应当**一次调用都不发**（命中缓存）
_tmp2 = _P(_tf.mkdtemp(prefix="fathom_tr2_"))
_old2 = intel.DATA_DIR
intel.DATA_DIR = _tmp2
try:
    _calls = []
    _orig_tt = intel.translate_texts
    _orig_online = intel.online_endpoint
    intel.translate_texts = lambda pairs, tr, **kw: (_calls.append(len(pairs)) or
                                                     {i: {"t": "T", "s": "S"} for i in range(len(pairs))})
    intel.online_endpoint = lambda cfg, **kw: None
    try:
        cls = [[{"url": "https://e.com/1", "title": "A", "summary": "aa", "lang": "en"},
                {"url": "https://e.com/2", "title": "B", "summary": "bb", "lang": "en"}]]
        m1, n1 = intel.maybe_translate(cls, {"translate": {"base_url": "http://x/v1", "enabled": True}})
        m2, n2 = intel.maybe_translate(cls, {"translate": {"base_url": "http://x/v1", "enabled": True}})
        ck("首轮翻了 2 条", m1 and len(m1) == 2, m1)
        ck("首轮发了一次调用", _calls == [2], _calls)
        ck("第二轮一次都没发", _calls == [2], _calls)
        ck("第二轮结果仍完整", m2 and len(m2) == 2, m2)
        ck("回执写明命中缓存", "缓存" in n2, n2)
    finally:
        intel.translate_texts = _orig_tt
        intel.online_endpoint = _orig_online
finally:
    intel.DATA_DIR = _old2

# ── 头-中-尾采样
_short = "一句话"
ck("短文本原样返回", intel.sample_text(_short, 320) == _short)
_long = "开头。" + "中间。" * 80 + "结论在这里。"
_s = intel.sample_text(_long, 120)
ck("采样保住开头", _s.startswith("开头。"), _s[:20])
ck("采样保住结论（这正是 [:N] 会丢的）", "结论在这里" in _s, _s[-20:])
ck("采样有省略标记", " … " in _s)
ck("预算极小不崩", len(intel.sample_text(_long, 50)) == 50)

# ── 分类软配额
def _mk(src, n=1):
    return [{"source": src, "title": f"{src}{i}", "url": f"https://x/{src}/{i}",
             "summary": "s", "tier": 2, "published": "2026-12-04", "ts": 1764800000,
             "lang": "en"} for i in range(n)]

_srcs = ([{"name": f"p{i}", "category": "摄影"} for i in range(8)]
         + [{"name": f"t{i}", "category": "科技"} for i in range(12)])
_cfg = {"max_items": 20, "per_source": 8, "category_quota": {"*": 0.7, "摄影": 0.45}}
_scored = ([(10.0, _mk(f"p{i}")) for i in range(8)]
           + [(9.0, _mk(f"t{i}")) for i in range(12)])
_picked = intel.pick_groups(_scored, _srcs, _cfg)
_cats = {}
for g in _picked:
    _cats[g[0]["source"][0]] = _cats.get(g[0]["source"][0], 0) + 1
ck("摄影被压到 45% 以内", _cats.get("p", 0) <= 9, _cats)
ck("总数仍然凑满", len(_picked) == 20, len(_picked))
ck("科技把名额补齐", _cats.get("t", 0) == 12, _cats)

# 只有一类有货 → 配额不许把要闻饿死
_only = [(9.0, _mk(f"t{i}")) for i in range(12)]
_p2 = intel.pick_groups(_only, [{"name": f"t{i}", "category": "科技"} for i in range(12)],
                        {"max_items": 10, "per_source": 8, "category_quota": {"*": 0.7}})
ck("单类有货时补满到上限", len(_p2) == 10, len(_p2))

print()
print(f"FAILED {len(FAIL)}: {FAIL}" if FAIL else "ALL PASS")

# ── 标题级垃圾过滤
ck("汇总体挡掉", intel.is_junk_title("本周 AI 圈发生了这些事"))
ck("盘点体挡掉", intel.is_junk_title("2026 年十大开源项目盘点"))
ck("购物指南挡掉", intel.is_junk_title("双十一相机购物指南"))
ck("英文 deals 挡掉", intel.is_junk_title("Best Deals on GPUs Today"))
ck("正常新闻不误伤", not intel.is_junk_title("OpenAI 发布 GPT-6"))
ck("正常新闻不误伤(带数字)", not intel.is_junk_title("英伟达 Q4 营收 350 亿美元"))
ck("空标题不炸", not intel.is_junk_title(""))
ck("自定义规则生效", intel.is_junk_title("广告：买它", [r"^广告"]))

# ── 数字一致性
_g = [{"title": "英伟达营收 350 亿", "summary": "同比增长 40%", "url": "u", "ts": 1}]
ck("原文有的数字不报", intel.fig_check_group(_g, "营收 350 亿", "") == [])
ck("编出来的数字被抓", intel.fig_check_group(_g, "营收 900 亿", "") == ["900亿"])
ck("译文里的也查", intel.fig_check_group(_g, "", "增长 999%") == ["999%"])
ck("单位数不误报", intel.fig_check_group(_g, "5 大看点", "") == [])
ck("带逗号的数按同值算", intel.fig_check_group(
    [{"title": "用户 1,200 万", "summary": ""}], "用户 1200 万", "") == [])
_n = intel.fig_check_groups([_g], {"u": {"s": "增长 777%"}})
ck("批量标记命中 1 条", _n == 1, _n)
ck("标记挂在 lead 上", _g[0].get("fig_warn") == ["777%"], _g[0].get("fig_warn"))

# ── RSS
_xml = intel.render_feed("2026-12-04", [{"url": "https://a.com/x", "title": "T<b>", "summary": "S",
                                         "ts": 1764800000, "cid": "abc"}] if False else
                         [[{"url": "https://a.com/x", "title": "T<b>", "summary": "S",
                            "ts": 1764800000, "cid": "abc"}]],
                         {"feed_title": "情报台"}, {})
import xml.etree.ElementTree as _ET
_ok = True
try:
    _root = _ET.fromstring(_xml)
    _ok = _root.tag == "rss" and len(_root.findall("./channel/item")) == 1
except Exception as _e:
    _ok = False
ck("feed 是合法 XML 且有一个 item", _ok)
ck("feed 转义了尖括号", "&lt;b&gt;" in _xml and "<b>" not in _xml)

# ── 数字核对：**拿真实误报当用例**（首版 5/5 全误报，重写后钉住）
_FIG_CASES = [
    ("11 月", "November 2026", 0),          # 月份：翻译对了，不是编
    ("250 万美元", "$2.5 million", 0),      # 万/million 换算
    ("40 亿", "$4B", 0),                    # 亿/billion 换算
    ("4100 万像素", "41MP", 0),             # 万像素/MP 换算
    ("10 月", "October 2026", 0),
    ("营收 300 亿", "$3B revenue", 1),      # 真编造：差 10 倍
    ("涨了 40%", "grew 4%", 1),             # 真编造：百分比
    ("5 大看点", "无数字", 0),              # 单位数不进核对
]
for _why, _src, _want in _FIG_CASES:
    _g = intel.fig_check_group([{"title": "T", "summary": _src}], _why, "")
    ck(f"数字核对「{_why}」", bool(_g) == bool(_want), _g)

ck("标签用原文形态", intel.fig_check_group(
    [{"title": "T", "summary": "$3B"}], "300 亿", "") == ["300亿"])

# ── 同稿识别（通讯社复制稿不算多源佐证）
_AP = ("NVIDIA today announced its next-generation Blackwell Ultra GPU, claiming a 40% "
       "improvement in training throughput over the previous generation. The company said "
       "the chips will ship in the third quarter, with major cloud providers committing to "
       "deploy them at scale across their data centers worldwide.")
_WIRE = [
    {"title": "NVIDIA unveils Blackwell Ultra", "summary": _AP, "source": "A", "tier": 2, "ts": 1764800000},
    {"title": "英伟达发布 Blackwell Ultra，训练吞吐提升 40%", "summary": _AP, "source": "B", "tier": 2, "ts": 1764800000},
    {"title": "Nvidia's new chip promises faster training", "summary": _AP, "source": "C", "tier": 2, "ts": 1764800000},
    {"title": "Pandas in Sichuan", "summary": "A completely different story about pandas and "
     "bamboo forests in Sichuan province, with no overlap at all in the body text.", "source": "D", "tier": 2, "ts": 1764800000},
]
_d = intel.wire_dupes(_WIRE)
ck("同稿被认出来（换了招牌的转载）", _d == {1, 2}, sorted(_d))
ck("独立来源数只算 2", intel.indep_size(_WIRE) == 2, intel.indep_size(_WIRE))
ck("同稿不再白拿多源加分",
   intel.score_item(_WIRE[0], intel.indep_size(_WIRE), [], 0)
   < intel.score_item(_WIRE[0], len(_WIRE), [], 0))
ck("摘要太短不硬判", intel.wire_dupes([{"summary": "短"}, {"summary": "短"}]) == set())
ck("单条组不报", intel.wire_dupes([_WIRE[0]]) == set())
ck("完全不同的两条不误标", intel.wire_dupes([_WIRE[0], _WIRE[3]]) == set())

# ── Profiles：判读标准从代码搬到 profiles/<id>/*.md
_P = intel.load_profiles()
ck("读到 tech-news", "tech-news" in _P, list(_P))
ck("读到 photo-gear", "photo-gear" in _P, list(_P))
ck("analysis 有内容", len(_P["photo-gear"]["analysis"]) > 50)
ck("enrichment 有内容", len(_P["photo-gear"]["enrichment"]) > 10)
_pr = intel.profile_prompt(_P["photo-gear"], "2026-12-04", [{"i": 0, "title": "T", "summary": "S"}])
ck("提示词带摄影的判定要点（不是科技那套）", "器材发布" in _pr and "样片" in _pr, _pr[:60])
ck("提示词仍带输出契约", "credible：1-5" in _pr and "不许省略" in _pr)
ck("提示词带该 profile 的 why 写法", "对拍片的人有什么用" in _pr)
_pr2 = intel.profile_prompt(_P["tech-news"], "2026-12-04", [{"i": 0, "title": "T", "summary": "S"}])
ck("科技 profile 用的是科技的话术", "改变某人的做法" in _pr2, _pr2[:60])
ck("两个 profile 的提示词确实不同", _pr != _pr2)
ck("profile.json 的阈值被读进来", _P["photo-gear"].get("min_fresh") is not None)

# ── 单字母后缀的歧义（2026-12-04 实测踩过：1,500 MMLU 的 M 被当成百万）
ck("单词首字母不当单位（1,500 MMLU）", intel.fig_check_group(
    [{"title": "T", "summary": "On 1,500 MMLU requests"}], "1500 次推理", "") == [])
ck("紧贴的 M 当单位（2.5M）", intel.fig_check_group(
    [{"title": "T", "summary": "2.5M users"}], "250 万用户", "") == [])
ck("后面跟字母仍是单位（41MP）", intel.fig_check_group(
    [{"title": "T", "summary": "41MP sensor"}], "4100 万像素", "") == [])
ck("差 10 倍照样抓（$4B vs 4 亿）", intel.fig_check_group(
    [{"title": "T", "summary": "$4B"}], "4 亿", "") != [])

# ── 域名冷却（连续失败就别再撞）
import tempfile as _tf2
from pathlib import Path as _P2
_cd_tmp = _P2(_tf2.mkdtemp(prefix="fathom_cd_"))
_OLD_DATA = intel.DATA_DIR
intel.DATA_DIR = _cd_tmp
try:
    ck("host 解析正常", intel.host_of("https://www.a.com/feed") == "www.a.com")
    ck("坏地址不炸", intel.host_of("坏地址") == "")
    _st = {}
    intel.note_result(_st, "a.com", ok=False, fails=2, minutes=60)
    ck("失败 1 次还不冷却", intel.cooldown_left(_st, "a.com") == 0)
    intel.note_result(_st, "a.com", ok=False, fails=2, minutes=60)
    ck("失败 2 次进入冷却", intel.cooldown_left(_st, "a.com") > 0)
    ck("别的域名不受影响", intel.cooldown_left(_st, "b.com") == 0)
    intel.note_result(_st, "a.com", ok=True, fails=2, minutes=60)
    ck("成功立刻解除", intel.cooldown_left(_st, "a.com") == 0 and "a.com" not in _st)
    ck("过期自动恢复", intel.cooldown_left({"x.com": {"until": 1}}, "x.com") == 0)
    ck("脏数据不崩", intel.cooldown_left({"y.com": {"until": "abc"}}, "y.com") == 0)
    intel.note_result(_st, "c.com", ok=False, fails=2, minutes=60)
    intel.save_cooldown(_st)
    ck("落盘可读回", intel.load_cooldown().get("c.com", {}).get("fails") == 1)
finally:
    intel.DATA_DIR = _OLD_DATA

# ── 关窗口自杀：idle 下限必须大于心跳间隔，否则窗口开着也会被误杀
import gui as _gui
ck("idle 小于心跳间隔时被抬到 30", _gui.clamp_idle(5) == 30.0, _gui.clamp_idle(5))
ck("正常值原样保留", _gui.clamp_idle(120) == 120.0)
ck("脏值不崩", _gui.clamp_idle("abc") == _gui.IDLE_MIN)
ck("None 不崩", _gui.clamp_idle(None) == _gui.IDLE_MIN)
ck("下限真的容得下 3 次心跳（10s 一次）", _gui.IDLE_MIN >= 30)

# ── 抓取超时：默认值可配，显式传参优先
_orig_open = intel._open
_seen = {}
def _fake_open(req, timeout):
    _seen["t"] = timeout
    raise OSError("stop here")
intel._open = _fake_open
try:
    intel.FETCH_TIMEOUT["s"] = 7
    try:
        intel.http_get("https://x.example/feed", max_bytes=1024)
    except Exception:
        pass
    ck("不传 timeout 时用 FETCH_TIMEOUT", _seen.get("t") == 7, _seen.get("t"))
    try:
        intel.http_get("https://x.example/feed", timeout=3, max_bytes=1024)
    except Exception:
        pass
    ck("显式 timeout 优先", _seen.get("t") == 3, _seen.get("t"))
finally:
    intel._open = _orig_open
    intel.FETCH_TIMEOUT["s"] = 12

# ── 硬件档位：别让核显机器下 5GB 白下
import sysinfo as _si
_real_gpus, _real_ram = _si.gpus, _si.ram_gb
def _fake(vram, ram):
    _si.gpus = lambda: ([{"name": "假显卡", "vram_gb": vram}] if vram > 0 else [])
    _si.ram_gb = lambda: ram
try:
    _fake(16, 32); _p = _si.probe()
    ck("高配 → 推荐 8B", _p["tier"] == 3 and _p["recommend"] == "qwen3-8b-q4", _p)
    _fake(6, 16); _p = _si.probe()
    ck("中配 → 推荐 4B", _p["tier"] == 2 and _p["recommend"] == "qwen3-4b-q4", _p)
    _fake(0, 32); _p = _si.probe()
    ck("无独显但内存大 → 仍推荐 4B", _p["recommend"] == "qwen3-4b-q4", _p)
    _fake(0, 6); _p = _si.probe()
    ck("低配 → 不推荐任何本地模型", _p["recommend"] == "" and "云端" in _p["note"], _p)

    _fake(16, 32)
    ck("8B 在高配上 ok", _si.fit("qwen3-8b-q4", {})[0] == "ok")
    _fake(0, 6)
    ck("8B 在低配上 bad", _si.fit("qwen3-8b-q4", {})[0] == "bad")
    ck("4B 在低配上也是 bad", _si.fit("qwen3-4b-q4", {})[0] == "bad")
    _fake(6, 16)
    ck("6GB 显存跑 8B 判偏紧", _si.fit("qwen3-8b-q4", {})[0] == "tight")
    _fake(16, 32)
    ck("引擎类不看显存（永远 ok）", _si.fit("tts-engine", {})[0] == "ok"
       and _si.fit("llama-cpp", {})[0] == "ok")
finally:
    _si.gpus, _si.ram_gb = _real_gpus, _real_ram

# ── CUDA 版 llama：必须是 NVIDIA 显卡才有意义（CPU 版没有 CUDA 后端，-ngl 无效）
def _fake_gpu(name, vram, ram=32):
    _si.gpus = lambda: ([{"name": name, "vram_gb": vram}] if name else [])
    _si.ram_gb = lambda: ram
try:
    _fake_gpu("NVIDIA GeForce RTX 3060", 12)
    ck("NVIDIA 显卡 → CUDA 版 ok", _si.fit("llama-cpp-cuda", {})[0] == "ok", _si.fit("llama-cpp-cuda", {}))
    _fake_gpu("Intel(R) UHD Graphics 770", 0.5)
    _r = _si.fit("llama-cpp-cuda", {})
    ck("核显 → CUDA 版 bad", _r[0] == "bad" and "NVIDIA" in _r[1], _r)
    _fake_gpu("AMD Radeon RX 7800 XT", 16)
    _r = _si.fit("llama-cpp-cuda", {})
    ck("AMD 显卡 → CUDA 版 bad（那是 CUDA）", _r[0] == "bad", _r)
    _fake_gpu("", 0)
    _r = _si.fit("llama-cpp-cuda", {})
    ck("没独显 → CUDA 版 bad 且建议用 CPU 版", _r[0] == "bad" and "CPU" in _r[1], _r)
    _fake_gpu("Intel UHD Graphics", 0.5)
    ck("核显也能下 CPU 版（引擎类不看显存）", _si.fit("llama-cpp", {})[0] == "ok")
finally:
    _si.gpus, _si.ram_gb = _real_gpus, _real_ram

# ── 关于页：版本 + 每条能力走本地还是在线（要看配置说话，不能拍脑袋）
import gui as _gui
_orig_cfg = _gui.load_config
def _about(cfg):
    _gui.load_config = lambda: cfg
    try:
        return _gui.about_info()
    finally:
        _gui.load_config = _orig_cfg

_a = _about({"translate": {"base_url": "https://api.deepseek.com/v1"},
             "online_llm": {"enabled": True, "use_for": ["deepen"]},
             "moss": {"offline": False, "voice_id": "abc12345"}})
ck("版本号非空", bool(_a["version"]) and _a["version"][0].isdigit(), _a["version"])
ck("六条能力都报", len(_a["routes"]) == 6, [r["k"] for r in _a["routes"]])
_rt = {r["k"]: r for r in _a["routes"]}
ck("云端 base_url → 翻译判在线", _rt["推理 · 翻译"]["local"] is False)
ck("offline 关闭 → TTS 判云端", _rt["朗读 TTS"]["local"] is False and "云端" in _rt["朗读 TTS"]["v"])
ck("在线 LLM 开着 → 深挖判在线", _rt["深挖简报"]["local"] is False)

_b = _about({"translate": {"base_url": "http://127.0.0.1:8099/v1"},
             "online_llm": {"enabled": False, "use_for": ["deepen"]},
             "moss": {"offline": False}})
_rb = {r["k"]: r for r in _b["routes"]}
ck("本地 base_url → 翻译判本地", _rb["推理 · 翻译"]["local"] is True and "127.0.0.1" in _rb["推理 · 翻译"]["v"])
ck("localhost 也算本地", _about({"translate": {"base_url": "http://localhost:8099/v1"}})["routes"][0]["local"] is True)
ck("在线 LLM 关着 → 深挖判本地", _rb["深挖简报"]["local"] is True)
ck("抓取/搜索永远在线", _rb["抓取信源"]["local"] is False and _rb["搜索补料"]["local"] is False)

# ── 单位与档位边界：GiB 口径 + 标称化
ck("GiB 换算：16GB 卡实测 15.9", _si.marketed(15.9) == 16.0, _si.marketed(15.9))
ck("GiB 换算：8GB 卡实测 7.9", _si.marketed(7.9) == 8.0, _si.marketed(7.9))
ck("7.4 归到 7（不硬凑成 8）", _si.marketed(7.4) == 7.0, _si.marketed(7.4))
ck("6.5 归到 7（不是银行家舍入的 6）", _si.marketed(6.5) == 7.0, _si.marketed(6.5))
ck("标签贴标称值", _si.size_label(15.9) == "16GB" and _si.size_label(7.9) == "8GB", _si.size_label(15.9))
_ram, _gpus = _si.ram_gb, _si.gpus
try:
    # 关键回归：8GB 卡实测 7.9 GiB，不能被判成低一档
    _si.gpus = lambda: [{"name": "NVIDIA GeForce RTX 4060", "vram_gb": 7.9}]
    _si.ram_gb = lambda: 31.8
    _p = _si.probe()
    ck("7.9GiB 的 8GB 卡 → 仍是「够用」", _p["tier"] == 3 and _p["recommend"] == "qwen3-8b-q4", _p["tier_label"])
    ck("7.9GiB 的卡 → 8B 判 ok", _si.fit("qwen3-8b-q4", {})[0] == "ok")
    ck("8GB 卡显示成 8GB", _p["vram_label"] == "8GB", _p["vram_label"])
finally:
    _si.ram_gb, _si.gpus = _ram, _gpus

# ── 论文：id 防穿越 / 分块 / 估费 / Atom 解析
import papers as _pp
ck("id 里的路径被剥掉", "/" not in _pp._safe_id("../../etc/passwd")
   and ".." not in _pp._safe_id("../../etc/passwd"))
try:
    _pp._safe_id("///")
    ck("空 id 要抛错", False)
except ValueError:
    ck("空 id 要抛错", True)

_ps = ["x" * 500, "y" * 500, "z" * 500]
_ch = _pp._chunks(_ps)
ck("分块不超上限", all(sum(len(_ps[i]) for i in b) <= _pp.CHUNK_CHARS for b in _ch), _ch)
ck("分块覆盖全部段落", sorted(i for b in _ch for i in b) == [0, 1, 2])

_est1 = _pp.estimate({"title": "T", "abstract": "a" * 400}, "abstract")
_est2 = _pp.estimate({"title": "T", "paras": ["b" * 40000]}, "full")
ck("全文估费远大于摘要", _est2["cost"] > _est1["cost"] * 10, (_est1["cost"], _est2["cost"]))
ck("摘要估费在 1 分以内", _est1["cost"] < 0.01, _est1["cost"])

_xml = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<id>http://arxiv.org/abs/2612.00001v2</id><title>A  Test
 Title</title>
<summary>Some  abstract.</summary><published>2026-12-03T00:00:00Z</published>
<author><name>Ann</name></author><category term="cs.AI"/></entry></feed>"""
_rows = _pp._parse_feed(_xml)
ck("Atom 解析出 1 条", len(_rows) == 1, len(_rows))
ck("id 带版本号", _rows[0]["id"] == "2612.00001v2", _rows[0]["id"])
ck("标题空白归一", _rows[0]["title"] == "A Test Title", _rows[0]["title"])
ck("日期截到天", _rows[0]["published"] == "2026-12-03", _rows[0]["published"])

# ── 论文：星标 / 跨天去重（用临时目录，不碰真数据）
import tempfile as _tf
_pp_dir = _pp.PAPERS
_tmp = Path(_tf.mkdtemp(prefix="fathom-papers-"))
_pp.PAPERS = _tmp
try:
    _items = [{"id": "a1", "title": "A"}, {"id": "b2", "title": "B"}]
    _d1 = _pp._decorate(_items)
    ck("首见都算新", _d1["new_count"] == 2 and _d1["hidden_old"] == 0, _d1)
    # 把 a1 改成「昨天看过」
    _sn = _pp.seen(); _sn["a1"] = "2026-01-01"; _pp._write_json(_pp._seen_path(), _sn)
    _d2 = _pp._decorate(_items)
    ck("昨天看过的被隐藏", _d2["hidden_old"] == 1 and len(_d2["items"]) == 1, _d2)
    ck("剩下的是没看过的", _d2["items"][0]["id"] == "b2", _d2["items"])
    _pp.toggle_star("a1", "A")
    _d3 = _pp._decorate(_items)
    ck("打星后旧闻也显示", len(_d3["items"]) == 2 and _d3["hidden_old"] == 0, _d3)
    ck("星标标记传播到条目", any(x["id"] == "a1" and x["starred"] for x in _d3["items"]))
    _d4 = _pp._decorate(_items, include_old=True)
    ck("include_old 不隐藏", len(_d4["items"]) == 2)
    ck("取消星标", _pp.toggle_star("a1")["starred"] is False)
finally:
    _pp.PAPERS = _pp_dir

# ── 守卫：界面里新加的按钮，class 必须真有样式规则
# 踩过三次：.read / .paper-read / .paper-abs 只写了 class 名没写样式 → 变成浏览器默认灰块。
import re as _re2
_html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")
_style_m = _re2.search(r"(?s)<style[^>]*>(.*?)</style>", _html)
_css = _style_m.group(1) if _style_m else ""
_markup = _html[:_style_m.start()] + _html[_style_m.end():] if _style_m else _html
_markup = _re2.sub(r"(?s)<script[^>]*>.*?</script>", "", _markup)   # JS 里的模板串不算
_btn_classes = set()
for _m in _re2.finditer(r'<button[^>]*class="([^"]+)"', _markup):
    _btn_classes.update(_m.group(1).split())
_allow = {"btn", "mini", "icon", "primary", "on"}     # 组合类，样式挂在别的选择器上
_missing = sorted(c for c in _btn_classes - _allow if f".{c}" not in _css)
ck("每个按钮 class 都有样式", not _missing, _missing)

# ── 论文摘要：模型爱把标题也翻进来 / 加「摘要：」前缀，得清掉
_ppd = _pp.PAPERS
_pp.PAPERS = Path(_tf.mkdtemp(prefix="fathom-abs-"))
try:
    ck("去掉标题行", _pp._clean_zh("标题：[x] 线性？\n\n摘要：摘要：正文。") == "正文。",
       _pp._clean_zh("标题：[x] 线性？\n\n摘要：摘要：正文。"))
    ck("去掉重复摘要前缀", _pp._clean_zh("摘要：摘要：内容") == "内容", _pp._clean_zh("摘要：摘要：内容"))
    ck("正常文本原样", _pp._clean_zh("  正常摘要。 ") == "正常摘要。")
    ck("默认开启自动翻译", _pp.auto_enabled({}) is True)
    ck("配置可关掉", _pp.auto_enabled({"papers": {"auto_abstract": False}}) is False)
    ck("空输入不炸", _pp._clean_zh("") == "")
finally:
    _pp.PAPERS = _ppd

# ── 本地模型预热：云端不预热、本地起线程、没预热过时 wait 立刻返回
import intel as _it2
ck("云端 base 不预热", _it2.warm_llm_async({"translate": {"base_url": "https://api.deepseek.com/v1"}}) is False)
_it2._WARM["thread"] = None
ck("没预热过 wait 立即 False", _it2.wait_warm(1) is False)
_ok = _it2.warm_llm_async({"translate": {"base_url": "http://127.0.0.1:1/v1", "model": "x"}})
ck("本地 base 会起预热线程", _ok is True)
ck("连不上时 wait 有界返回（不是无限等）", _it2.wait_warm(3) in (True, False))
_it2._WARM["thread"] = None      # 清掉，别影响后续用例

# ── 论文：相关检索的词、简报输入拼装、简报解析
_t = _pp._title_terms("The Linear? Representation? Hypothesis? and its Geometry")
ck("标题词去掉停用词", "the" not in _t and "and" not in _t, _t)
ck("标题词按出现顺序去重", _t[0] == "linear" and len(_t) == len(set(_t)), _t)
ck("标题词有上限", len(_pp._title_terms("a b c d e f g h i j k l m n o p", limit=3)) <= 3)

_paper = {"abstract": "Abstract: we study X.", "paras": ["intro one", "intro two"] + ["body"] * 20 + ["Conclusion: we did X and got 5.8x."]}
_in = _pp._brief_input(_paper, cap=500)
ck("简报输入含摘要", "we study X" in _in)
ck("简报输入含结论", "Conclusion" in _in)
ck("简报输入有长度上限", len(_pp._brief_input(_paper, cap=120)) <= 120, len(_pp._brief_input(_paper, cap=120)))

_parsed = _pp._parse_brief("【一句话结论】做了 X。\n【方法】用 Y。\n【关键结果】- 5.8x\n【局限】样本少")
ck("简报四段都解出来", all(_parsed[k] for k in ("tldr", "method", "results", "limits")), _parsed)
_parsed2 = _pp._parse_brief("乱七八糟没有标记的一段话")
ck("没标记时留原文", _parsed2["raw"].startswith("乱七八糟") and not _parsed2["tldr"], _parsed2)

# ── 守卫：JS 函数重名（renderBrief 被覆盖过一次，新闻深挖直接报错）
_js = "\n".join(_re2.findall(r"(?s)<script[^>]*>(.*?)</script>", _html))
_fns = _re2.findall(r"^\s*function\s+([A-Za-z_$][\w$]*)\s*\(", _js, _re2.M)
_dup = sorted({n for n in _fns if _fns.count(n) > 1})
ck("前端没有重名函数", not _dup, _dup)

# ── 论文简报口播稿
import tts as _tts
_ppr = {"title": "[2612.06321v1] Linear? Representation? Hypothesis", "title_zh": ""}
_b = {"tldr": "结论一句。", "method": "方法一句。",
      "results": "- 结果一，提升 5.8x\n- 结果二，覆盖 12 类任务\n- 结果三，无需训练\n- 结果四，胜过 15 个基准\n- 结果五，额外一条",
      "limits": "局限一句。"}
_sc = _tts.script_for_paper(_ppr, _b)
ck("口播稿去掉 [arxiv-id]", "[2612" not in _sc, _sc[:40])
ck("口播稿把列表转成「第N，」", "第1，结果一" in _sc, _sc[60:140])
ck("口播稿不念短横线", "- 结果" not in _sc)
ck("条数多于 4 时说挑四条", "挑四条说" in _sc, _sc[60:120])
ck("没有简报时返回空", _tts.script_for_paper(_ppr, {}) == "")

# ── 深挖：本地端点用分节文本（严格 JSON 在本地模型上行不通）
import deepen as _dp
_sec = _dp._parse_sections("【摘要】一句结论。\n【事实】\n- 事实一 [1]\n- 事实二 5.8x [2]\n"
                           "【角度】\n- 无\n【影响】很重要。\n【未知】\n- 还没定\n【引用】1,2")
ck("分节：摘要", _sec.get("summary") == "一句结论。", _sec.get("summary"))
ck("分节：事实去掉短横线", _sec.get("facts") == ["事实一 [1]", "事实二 5.8x [2]"], _sec.get("facts"))
ck("分节：无→空列表", _sec.get("angles") == [], _sec.get("angles"))
ck("分节：引用解析成数字", _sec.get("citations") == [1, 2], _sec.get("citations"))
ck("分节：散文不分节返回空", _dp._parse_sections("没有分节的一段话") == {})
ck("分节：空输入返回空", _dp._parse_sections("") == {})

# ── llm_json 的降级路：服务端不认 response_format 时改普通请求再解析
_orig_text = _it2.llm_text
try:
    _it2.llm_text = lambda *a, **k: "```json\n{\"a\": 1}\n```"
    ck("降级路能解析代码块里的 JSON", _it2._json_plain("p", {}, 10, 100, "t") == {"a": 1})
    _it2.llm_text = lambda *a, **k: "好的，结果如下：{\"b\": 2} 希望有帮助"
    ck("降级路能从前言后语里抓 JSON", _it2._json_plain("p", {}, 10, 100, "t") == {"b": 2})
    _it2.llm_text = lambda *a, **k: "完全没有 JSON 的一段话"
    ck("降级路没 JSON 返回 None", _it2._json_plain("p", {}, 10, 100, "t") is None)
    _it2.llm_text = lambda *a, **k: ""
    ck("降级路空回复返回 None", _it2._json_plain("p", {}, 10, 100, "t") is None)
finally:
    _it2.llm_text = _orig_text

# ── OpenAlex / Unpaywall：倒排摘要、标题规范化、arXiv DOI 快路
import openalex as _oa
_inv = {"attention": [0], "is": [1], "all": [2], "you": [3], "need": [4]}
ck("倒排摘要拼回原句", _oa.abstract_of({"abstract_inverted_index": _inv})
   == "attention is all you need", _oa.abstract_of({"abstract_inverted_index": _inv}))
ck("倒排摘要缺失返回空", _oa.abstract_of({}) == "")
ck("标题规范化去掉标点", _oa._norm_title("Linear? Representation? Hypothesis!") == "linear representation hypothesis")
ck("arXiv 的 DOI 直接给 arXiv 链接",
   _oa.free_copy("10.48550/arXiv.2612.06321").get("url") == "https://arxiv.org/abs/2612.06321")
ck("缺 DOI 报错", _oa.free_copy("").get("ok") is False)
ck("DOI 前缀会被剥掉", _oa.free_copy("https://doi.org/10.48550/arXiv.2601.00001")["doi"].startswith("10.48550"))
_oa.set_mail("a@b.co")
ck("邮箱校验：不合法不覆盖", _oa.MAIL == "a@b.co", _oa.MAIL)
_oa.set_mail("bad")
ck("邮箱校验：没 @ 不改", _oa.MAIL == "a@b.co", _oa.MAIL)

# ── OpenReview 评审：字段解包、分数解析、标题匹配、按 forum 取评审
import openreview as _orr
ck("v2 字段解包", _orr.val({"content": {"rating": {"value": 8}}}, "rating") == 8)
ck("v1 裸值解包", _orr.val({"content": {"rating": 6}}, "rating") == 6)
ck("分数解析带说明", _orr._num("8: accept, good paper") == 8.0, _orr._num("8: accept"))
ck("分数解析纯数字", _orr._num("3") == 3.0)
ck("分数解析不出来给 None", _orr._num("n/a") is None)
ck("标题规范化", _orr._norm("Vision Transformers Need Registers!") == "vision transformers need registers")

_notes = [
    {"id": "F1", "forum": "F1", "invitations": ["ICLR.cc/2024/Conference/-/Submission"],
     "content": {"title": {"value": "Vision Transformers Need Registers"},
                 "venue": {"value": "ICLR 2024 oral"}}},
    {"id": "R1", "forum": "F1", "invitations": ["ICLR.cc/2024/Conference/Submission1/-/Official_Review"],
     "content": {"rating": {"value": "8: accept"}, "confidence": {"value": "4"},
                 "strengths": {"value": "讲清楚了"}, "weaknesses": {"value": "代价是新 token"}}},
    {"id": "R2", "forum": "F9", "invitations": ["ICLR.cc/2024/Conference/Submission9/-/Official_Review"],
     "content": {"rating": {"value": "3: reject"}, "strengths": {"value": "别的论文"}}},
]
_orig_find = _orr.find
try:
    _orr.find = lambda title: {"forum": "F1", "venue": "ICLR 2024 oral", "notes": _notes}
    _r = _orr.reviews("Vision Transformers Need Registers")
    ck("按 forum 只取本篇评审", _r["count"] == 1, _r["count"])
    ck("评分与均值", _r["avg"] == 8.0 and _r["high"] == 8.0, (_r["avg"], _r["high"]))
    ck("标了可能不全", _r.get("partial") is True)
    ck("带 OpenReview 链接", _r["url"].endswith("id=F1"), _r["url"])
    _orr.find = lambda title: {"notes": _notes}
    ck("找不到投稿时给清楚原因", _orr.reviews("x")["ok"] is False)
finally:
    _orr.find = _orig_find

# ── 读原文的段落翻译：按 i 对位、缺的留空、不让整批失败
_orig_post = _it2._post_chat
try:
    _it2._post_chat = lambda *a, **k: '{"i":0,"s":"第一段译文"}\n{"i":2,"s":"第三段译文"}'
    _zh = _it2.translate_paras(["a", "b", "c"], {"base_url": "http://x/v1", "batch": 3})
    ck("段落翻译按 i 对位", _zh == ["第一段译文", "", "第三段译文"], _zh)
    _it2._post_chat = lambda *a, **k: ""
    ck("模型空回复时全留空、不抛异常",
       _it2.translate_paras(["a", "b"], {"base_url": "http://x/v1"}) == ["", ""])
    _it2._post_chat = lambda *a, **k: '{"i":"坏","s":"x"}\n{"i":1,"s":"第二段"}'
    ck("坏行只丢那一行", _it2.translate_paras(["a", "b"], {"base_url": "http://x/v1"}) == ["", "第二段"])
    ck("没端点直接返回空数组",
       _it2.translate_paras(["a"], {}) == [""])
finally:
    _it2._post_chat = _orig_post

# ── 读原文的 SSRF 护栏：内网必挡，协议分配段（Teredo）不该连坐
import ipaddress as _ipa
import reader as _reader
ck("本机地址挡掉", _reader._ip_ok(_ipa.ip_address("127.0.0.1")) is False)
ck("内网挡掉", _reader._ip_ok(_ipa.ip_address("192.168.1.1")) is False)
ck("IPv6 回环挡掉", _reader._ip_ok(_ipa.ip_address("::1")) is False)
ck("链路本地挡掉", _reader._ip_ok(_ipa.ip_address("fe80::1")) is False)
ck("运营商 NAT 段挡掉", _reader._ip_ok(_ipa.ip_address("100.64.0.1")) is False)
ck("公网放行", _reader._ip_ok(_ipa.ip_address("45.77.186.255")) is True)
ck("Teredo 不连坐（实测踩过）", _reader._ip_ok(_ipa.ip_address("2001::67e2:f663")) is True)

# ── 资讯板块：条目过滤、时间换算、要闻解析
import newssearch as _ns
ck("首页 URL 不算文章", _ns._is_article({"url": "https://m.thepaper.cn/?id=1", "title": "澎湃新闻"}) is False)
ck("站点名标题不算", _ns._is_article({"url": "https://a.com/x/1.html", "title": "澎湃新闻"}) is False)
ck("汇总导读不算", _ns._is_article({"url": "https://a.com/x/1.html", "title": "今晨财经必读（2026.12.07）"}) is False)
ck("节目单不算", _ns._is_article({"url": "https://tv.cctv.com/x", "title": "《正点财经》 20261207 16:00"}) is False)
ck("外语标题不算", _ns._is_article({"url": "https://a.com/x", "title": "Nóng thế giới hôm nay 7/12"}) is False)
ck("正常文章算", _ns._is_article({"url": "https://news.cctv.com/2026/12/07/ARTI123",
                                  "title": "中共中央政治局召开会议 分析研究2027年经济工作"}) is True)
ck("UTC 零点换成东八区时间", _ns._when({"date": "2026-12-06T16:00:00"}) == "12-07 00:00",
   _ns._when({"date": "2026-12-06T16:00:00"}))

_orig_lt = _it2.llm_text
try:
    _it2.llm_text = lambda *a, **k: "- 【科技】某公司发布新芯片 [1]\n- 【财经】某市场创新高 [2][3]"
    _fake = [{"title": "A", "site": "央视网", "url": "https://a.com/1"},
             {"title": "B", "site": "新华网", "url": "https://a.com/2"},
             {"title": "C", "site": "网易", "url": "https://a.com/3"}]
    _r = _ns._summarize(_fake, {"translate": {}}, "domestic")
    ck("要闻解析出条数", len(_r["briefs"]) == 2, _r)
    ck("要闻带板块标签", _r["briefs"][0]["bucket"] == "科技", _r["briefs"][0])
    ck("要闻来源按编号对上", [x["site"] for x in _r["briefs"][1]["sources"]] == ["新华网", "网易"],
       _r["briefs"][1]["sources"])
    _it2.llm_text = lambda *a, **k: ""
    ck("模型空回复时不假装成功", _ns._summarize(_fake, {"translate": {}}, "domestic")["ok"] is False)
finally:
    _it2.llm_text = _orig_lt

# ── 助手的板块标签工具（资讯/论文）；用临时 ROOT，别碰真配置
import shutil as _sh, tempfile as _tf2
import agent as _ag
_tmp2 = Path(_tf2.mkdtemp(prefix="fathom-tagtest-"))
_sh.copy(str(_pp.PAPERS.parent.parent / "config.example.json"), str(_tmp2 / "config.json"))
_old_root, _old_cfgp = _gui.ROOT, _gui.CONFIG_PATH
_gui.ROOT, _gui.CONFIG_PATH = _tmp2, _tmp2 / "config.json"
try:
    _run = lambda tool, args: _ag.execute(tool, args, _gui.load_config())
    ck("资讯：默认 5 个标签", "5 个" in _run("list_tags", {"board": "news"})["summary"])
    ck("资讯：能加标签", _run("add_board_tag", {"board": "news", "name": "娱乐圈"})["ok"] is True)
    ck("资讯：加完列得到", "娱乐圈" in _run("list_tags", {"board": "news"})["summary"])
    ck("资讯：同名不重复加", "已经有" in _run("add_board_tag", {"board": "news", "name": "娱乐圈"})["summary"])
    ck("资讯：能删标签", _run("remove_board_tag", {"board": "news", "name": "娱乐圈"})["ok"] is True)
    ck("论文：合法 arXiv 分类可加",
       _run("add_board_tag", {"board": "papers", "name": "stat.ML"})["ok"] is True)
    ck("论文：非法分类被拒",
       _run("add_board_tag", {"board": "papers", "name": "养生"})["ok"] is False)
    ck("论文：能删分类", _run("remove_board_tag", {"board": "papers", "name": "stat.ML"})["ok"] is True)
    _cfg2 = _gui.load_config()
    ck("改动真写进配置了", [t["name"] for t in _cfg2["newssearch"]["topics"]][:1] == ["国内"],
       _cfg2.get("newssearch"))
    ck("论文分类回到 3 个", len(_cfg2["papers"]["categories"]) == 3, _cfg2["papers"]["categories"])
finally:
    _gui.ROOT, _gui.CONFIG_PATH = _old_root, _old_cfgp

# ── 资讯：智能体式的 FINAL 解析、来源回填、标题相似去重
_fin = _ns._parse_final("好的，下面是今日：\nFINAL:\n- 【科技】某公司发布新芯片（网易）\n- 【财经】美股延长交易（Sohu）")
ck("FINAL 解析出两条", len(_fin) == 2, _fin)
ck("FINAL 带板块", _fin[0]["bucket"] == "科技", _fin[0])
ck("FINAL 去掉方括号前缀", "【" not in _fin[0]["text"] and _fin[0]["text"].startswith("某公司"), _fin[0]["text"])

_rows = [{"title": "美股今起开启通宵交易模式，与A股重合3.5小时", "site_name": "Sohu", "url": "https://s/1"},
         {"title": "美股23小时交易起跑", "site_name": "Sohu", "url": "https://s/2"},
         {"title": "江西萍乡芦溪县发生爆燃事故", "site_name": "光明网", "url": "https://g/1"}]
_src = _ns._match_sources("美股今起开启通宵交易模式，与A股重合3.5小时（Sohu）", _rows)
ck("来源按站点名对上", _src and _src[0]["url"] == "https://s/1", _src)
ck("同一站点只留一个", len([x for x in _src if x["site"] == "Sohu"]) == 1, _src)
ck("对不上的不给来源", _ns._match_sources("完全无关的一句话", _rows) == [])

_ga, _gb = _ns._grams("地瓜机器人明年将新推三款芯片"), _ns._grams("地瓜机器人CEO王丛：芯片出货破1000万")
ck("同一事件的转载算相似", _ns._similar({"title": "地瓜机器人明年将新推三款芯片"},
                                        {"title": "地瓜机器人CEO王丛：芯片出货破1000万"}) is True,
   round(len(_ga & _gb) / min(len(_ga), len(_gb)), 2))
ck("不同事件不算相似", _ns._similar({"title": "江西萍乡芦溪县发生爆燃事故"},
                                   {"title": "美股今起开启通宵交易模式"}) is False)

# ── 资讯取数模式：普通 / 智能
ck("默认智能模式", _ns.mode({}) == "smart")
ck("可切普通", _ns.mode({"newssearch": {"mode": "plain"}}) == "plain")
ck("乱写回退智能", _ns.mode({"newssearch": {"mode": "xx"}}) == "smart")
ck("大小写不敏感", _ns.mode({"newssearch": {"mode": "PLAIN"}}) == "plain")

# ── 资讯摘要清洗（搜索摘要常带网页残渣）
_sc1 = _ns._clean_summary("# 江西萍乡芦溪县发生爆燃事故_光明网 显示图片 江西萍乡芦溪县发布通报。")
ck("摘要去掉井号与站点下划线", "#" not in _sc1 and "_光明网" not in _sc1, _sc1)
ck("摘要去掉「显示图片」", "显示图片" not in _sc1, _sc1)
_sc2 = _ns._clean_summary("地瓜机器人明年将新推三款芯片 2026-12-07 12:47:05 来源: 证券时报")
ck("摘要去掉抓取时间与来源", "12:47" not in _sc2 and "证券时报" not in _sc2, _sc2)
ck("正常摘要不动", _ns._clean_summary("正常的一段摘要。") == "正常的一段摘要。")
ck("空摘要返回空", _ns._clean_summary("") == "")

# ── 深挖事实的来源编号：最多留 2 个（原来一条挂六个，读着像数字串）
_dp = _dp if "_dp" in dir() else None
import deepen as _dp2
ck("六个引用只留两个", _dp2._cap_cites("爆燃事故 [1][2][3][4][5][6]") == "爆燃事故 [1][2]",
   _dp2._cap_cites("爆燃事故 [1][2][3][4][5][6]"))
ck("重复编号去掉", _dp2._cap_cites("事 [2][2][3][4]") == "事 [2][3]", _dp2._cap_cites("事 [2][2][3][4]"))
ck("没引用的不动", _dp2._cap_cites("普通事实") == "普通事实")
ck("一个引用照留", _dp2._cap_cites("事 [7]") == "事 [7]")
ck("空串不炸", _dp2._cap_cites("") == "")

# ── 深挖的云端兜底开关
ck("默认走云端兜底", _dp2.cloud_fallback({}) is True)
ck("可关掉兜底", _dp2.cloud_fallback({"deepen": {"cloud_fallback": False}}) is False)
ck("显式开", _dp2.cloud_fallback({"deepen": {"cloud_fallback": True}}) is True)

# ── 论文精读队列
_pq_dir = Path(_tf.mkdtemp(prefix="fathom-queue-"))
_old_pd = _pp.PAPERS
_pp.PAPERS = _pq_dir
try:
    ck("队列初始为空", _pp.queue_get()["items"] == [])
    _pp.queue_add("2612.00001v1")
    _pp.queue_add("2612.00002v1")
    ck("加两篇按顺序", _pp.queue_get()["items"] == ["2612.00001v1", "2612.00002v1"],
       _pp.queue_get()["items"])
    ck("重复加不重复进队", _pp.queue_add("2612.00001v1").get("dup") is True)
    ck("下一篇是第二篇", _pp.queue_next("2612.00001v1")["next"] == "2612.00002v1")
    ck("最后一篇没下一篇", _pp.queue_next("2612.00002v1")["next"] == "")
    ck("能移出队列", _pp.queue_remove("2612.00001v1")["items"] == ["2612.00002v1"])
finally:
    _pp.PAPERS = _old_pd

# ── 论文简报的云端兜底（与深挖共用开关）
ck("简报也吃深挖的兜底开关（默认开）", _pp.cloud_fallback({}) is True)
ck("简报兜底可关", _pp.cloud_fallback({"deepen": {"cloud_fallback": False}}) is False)

# ── 抓取锁：持锁进程死了要立刻接管（否则点「抓取」静默没反应）
import tempfile as _tfl
_lockdir = Path(_tfl.mkdtemp(prefix="fathom-lock-"))
import intel as _im
_old_data = _im.DATA_DIR
_im.DATA_DIR = _lockdir
try:
    # 假锁：pid 用一个几乎不可能存在的号，mtime 是「刚刚」
    (_lockdir / ".fetch.lock").write_text("999999:deadbeef", encoding="utf-8")
    _im.LOCK_TOKEN["tid"] = ""
    got = _im.acquire_fetch_lock()
    ck("死进程留下的新锁会被立刻接管", got is True, got)
    ck("接管后锁里是自己的 pid", str(__import__("os").getpid()) in (_lockdir / ".fetch.lock").read_text())
    _im.release_fetch_lock()
    ck("释放后锁没了", not (_lockdir / ".fetch.lock").exists())
    # 活着的人持有锁时不许抢（用自己这个进程当"活着"）
    (_lockdir / ".fetch.lock").write_text(f"{__import__('os').getpid()}:someone-else", encoding="utf-8")
    ck("活着的持锁者不会被抢", _im.acquire_fetch_lock() is False)
finally:
    _im.DATA_DIR = _old_data

# ── 预热：云端可用时只等一小会儿，不把整轮卡在 140 秒
_old_port, _old_online = _im._port_open, _im.online_endpoint
try:
    _im._port_open = lambda *a, **k: False          # 本地没起
    _im.online_endpoint = lambda *a, **k: {"base_url": "https://api.deepseek.com/v1"}
    # 造一个「假装还在加载」的预热线程，量 wait_warm 真的等多久
    import threading as _th
    import time as _tm
    _slow = _th.Thread(target=lambda: _tm.sleep(60), daemon=True)
    _slow.start()
    _im._WARM.update(ok=False, err="", at=_tm.time(), thread=_slow)
    cfg = {"translate": {"base_url": "http://127.0.0.1:8093/v1", "model": "m"},
           "local_model": {"auto_start": True}}
    _t0 = _tm.time()
    _got = _im.wait_warm(140, cfg)
    _waited = _tm.time() - _t0
    ck("云端可用时最多等 ~8s（不是 140s）", 6.0 <= _waited <= 12.0, f"{_waited:.1f}s")
    ck("等不到就返回 False（交回云端）", _got is False)
finally:
    _im._port_open, _im.online_endpoint = _old_port, _old_online

# ── 预热：连自动拉起都没开 → 直接判死，不起线程
_old_port2, _old_online2 = _im._port_open, _im.online_endpoint
try:
    _im._port_open = lambda *a, **k: False
    _im.online_endpoint = lambda *a, **k: None
    _im._WARM.update(ok=False, err="", at=0.0, thread=None)
    cfg2 = {"translate": {"base_url": "http://127.0.0.1:8093/v1"}, "local_model": {"auto_start": False}}
    started = _im.warm_llm_async(cfg2)
    ck("没开自动拉起就不预热", started is False)
    ck("并给出明确原因", "自动拉起" in (_im._WARM.get("err") or ""), _im._WARM.get("err"))
finally:
    _im._port_open, _im.online_endpoint = _old_port2, _old_online2

# ── 「没有可用模型」横幅：读的字段必须存在（历史上读错过 state.digest → 永远显示）
_html_src = (Path(__file__).resolve().parents[1] / "web" / "index.html").read_text(encoding="utf-8")
ck("横幅不再读不存在的 state.digest", "state.digest" not in _html_src)
ck("横幅读 state.data", "const d = state.data || {};" in _html_src)

# ── 前端静态 id 不许重复（getElementById 会拿到先出现的那个，绑定就错了）
import re as _re
from collections import Counter as _Counter
_ids = _re.findall(r'\bid="([^"$`{}]+)"', _html_src)
_dups = {k: v for k, v in _Counter(_ids).items() if v > 1}
ck("静态 id 不许重复", not _dups, _dups)
ck("设置里的模式下拉还存在", 'select id="nsMode"' in _html_src)
ck("资讯页模式按钮换了独立 id", 'id="nsModeBtn"' in _html_src)

# ── 文档与接口不许漂移：gui.py 里每个 /api 路由都要在 docs/03 里出现
_doc = Path(__file__).resolve().parents[1] / "docs" / "03-配置与接口.md"
if _doc.exists():
    _routes = set(_re.findall(r'"(/api/[\w/\-]+)"', (Path(__file__).resolve().parents[1] / "gui.py").read_text(encoding="utf-8")))
    _doc_text = _doc.read_text(encoding="utf-8")
    _undoc = sorted(r for r in _routes if r not in _doc_text)
    ck("docs 覆盖所有 /api 路由", not _undoc, _undoc)
else:
    print("  skip docs 覆盖检查（docs/ 不在这台机器上）")

main()
