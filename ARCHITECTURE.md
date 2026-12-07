# 架构说明

一份自包含的架构说明：Fathom 是怎么跑起来的、数据往哪走、边界在哪。
面向想改代码或判断「这东西适不适合我」的人。

---

## 1. 设计原则

| 原则 | 具体表现 |
|---|---|
| **纯标准库** | 后端零第三方依赖（`urllib` / `sqlite3` / `http.server` / `html.parser` / `wave`），所以能打成单文件 exe，也能扔到任何 Python 3.10+ 上跑 |
| **本地优先** | 判读、翻译、深挖、朗读都走本地 OpenAI 兼容端点（llama-server / llama.cpp / 任何兼容实现）；只有抓信源与联网搜索必须出网 |
| **无账号、无遥测** | 没有服务端、没有登录，数据全在程序目录里，换机器拷目录即可 |
| **失败要说话** | 模型不可用就明说「已跳过（没有可用模型）」，不静默降级、不编造分数 |
| **单体但分模块** | 一个进程，按职责切文件，依赖方向单一（见「模块与依赖方向」一节） |

---

## 2. 进程与请求模型

```
Fathom.exe（PyInstaller onefile）
   │
   ├─ 单实例互斥体（防止开两个窗口）
   ├─ ThreadingHTTPServer  ← 只监听 127.0.0.1，端口默认 5360
   │     ├─ 静态：web/index.html（单文件前端，无构建步骤）
   │     └─ /api/*：状态、抓取、设置、深挖、论文、资讯、助手、账本
   │
   ├─ Edge --app 窗口（无地址栏，看起来像原生窗口）
   └─ 空闲看门狗：页面每 20s 心跳一次，关窗口后无人心跳即退出
```

以后台线程跑长任务（抓取、深挖、论文简报、全文翻译），前端轮询 `/api/status` 拿进度。
同一时刻只允许一轮抓取（文件锁 `data/.fetch.lock`）。

---

## 3. 模块与依赖方向

```
                 ┌──────────── gui.py（HTTP 层 / 调度 / 配置读写）
                 │                 │
   ┌─────────────┼─────────┬───────┴──────┬─────────────┐
   ▼             ▼         ▼              ▼             ▼
intel.py      papers.py  newssearch.py deepen.py     agent.py
抓取/聚类/判读  论文      资讯取数      深挖简报      对话助手
翻译/渲染      │           │              │
   │           ├─ openalex.py（相关论文/被引）
   │           ├─ openreview.py（同行评审）
   │           └─ reader.py（正文抽取，SSRF 守卫）
   │
   ├─ tts.py / localtts.py（离线语音）
   ├─ ledger.py（按次记账）
   └─ intel.db（SQLite）
```

依赖只往下、不互相回环：`intel` 不认识 GUI，`papers`/`newssearch` 不认识 `agent`。
所有模块共用 `intel.llm_endpoint()` / `llm_text` / `llm_json` 这三样「怎么跟模型说话」的底座。

---

## 4. 一轮抓取的数据流

```
sources.json（20 个信源，每条带 category）
   │  并发 6 线程
   ├─ RSS / Atom（顺手抽配图）
   ├─ Hacker News（Algolia API）
   ├─ arXiv（Atom）
   ├─ GitHub Trending（页面解析，失败回落 API）
   └─ DeepSeek 搜索（按大类标签，可选）
        │
        ├─ 48 小时时间窗（没有日期的搜索结果直接丢）
        ├─ 跨天去重（过去 7 天的 URL / 标题）
        ├─ 同源标题归一化去重
        ├─ 聚类：URL 相同，或标题相似度 ≥ 0.62
        ├─ 打分：信源等级 + 时间衰减 + HN 热度 + 跨源数 + 关键词命中
        ├─ 每源配额（默认 8）+ 总上限（默认 80）
        ├─ 判读：fresh / credible / news 三维（每 6 组一批，温度 0.1）
        ├─ 过滤：news=0、fresh 低于阈值、credible 低于阈值
        ├─ 翻译：英文标题与摘要，原文与译文并存
        └─ 渲染 out/YYYY-MM-DD.{html,md,xml} + 写 intel.db
```

**判读缺失时**（没有可用模型）：跳过判读与翻译，条目照常显示，只是不带「时效/可信」标签——
不阻塞，不假装有分数。

---

## 5. 模型接入

所有模型调用都经过同一个入口：

```python
intel.llm_endpoint(cfg, "translate")   # → {base_url, model, api_key, no_think, timeout}
intel.llm_text(prompt, ep)             # 纯文本
intel.llm_json(prompt, ep)             # 要 JSON（不支持的端点自动去掉 response_format）
```

- **本地**：任何 OpenAI 兼容端点（llama-server / llama.cpp / vLLM / LM Studio）。
  本地模型不怕思考，但抽取类任务要关掉（`no_think`）。
- **云端**：DeepSeek（`/v1/chat/completions`）。注意两件事：
  - 思考模式会吃掉 token 预算，抽取任务必须 `thinking:{type:disabled}`，
    否则 `content` 可能返回空字符串；
  - 部分本地实现对 `response_format` 直接 502，所以 `llm_json` 会降级成「提示词要 JSON + 容错解析」。
- **预热**：本地模型冷启动要几十秒，抓取一开始就并发发一个 1 token 请求，
  判读/翻译前再等它；端点端口没在听且没有云端可回退时**立即失败**，不空等。
- **回退链**：本地 → 同端点关思考重试 → 云端（深挖与论文简报可关掉这一步）。

---

## 6. 三个板块各自怎么取数

| 板块 | 取数方式 | 产出 |
|---|---|---|
| **今日** | 上面那条固定流水线（RSS 为主） | 卡片列表 + 每日 HTML/Markdown 简报 |
| **资讯** | 按标签搜网页，两种模式：<br>**智能**＝模型自己发 `SEARCH:` 规划查询，够了再写 `FINAL:` 简报；<br>**普通**＝固定查询 + 过滤 + 去重，完全不调模型 | 要闻（多家报道合并成一条）+ 来源列表 |
| **论文** | arXiv API 按分类拉，点开才取全文与插图 | 精读流程：结论 → 方法 → 关键结果 → 局限 → 评审 → 相关论文 |

资讯的智能模式是「工具循环」：模型输出 `SEARCH: 查询词`，程序执行搜索把结果喂回，
直到模型输出 `FINAL:`。搜索次数与轮数都有硬上限（默认 6 次 / 4 轮），花钱封顶。

---

## 7. 数据落盘

```
config.json          模型、阈值、在线 LLM、搜索、抓取参数（含 key，不入版本库）
sources.json         信源列表
topics.json          大类 → 关键词
profiles/<id>/       判读标准（按主题定制的提示词片段）
data/
  ├─ intel.db        SQLite：digest（每日条目）/ judge（判读缓存 7 天）/
  │                  star（收藏）/ archive（归档）/ tr_cache（翻译缓存）/
  │                  ledger（调用账本）
  ├─ last_run.json   上一轮抓取的统计与源健康
  ├─ papers/         论文列表、已读、星标、摘要翻译、简报、相关、评审
  ├─ newssearch/     资讯缓存（30 分钟）
  ├─ deepen/         深挖简报（按 cid 或 URL 缓存）
  ├─ read_zh/        网页正文翻译缓存（按段落内容 hash）
  └─ ask/ assistant.json   问答与助手历史
out/YYYY-MM-DD.*     每日简报（HTML / Markdown / RSS）
```

---

## 8. 安全与边界

| 事项 | 做法 |
|---|---|
| **SSRF** | 站内读原文前解析域名：只要命中真内网/回环/链路本地/CGNAT 就整条拒绝（Teredo 与 NAT64 例外放行） |
| **key** | 只存在 `config.json` 或本机设置文件，界面只显示掩码；`config.json` 在 `.gitignore` 里 |
| **前端** | 单文件、无外部依赖、无 CDN；所有外链一律 `target="_blank" rel="noopener"` |
| **读不了就承认** | 纯 JS 渲染的页面抽不出正文时明说「取不到正文」，并给「深挖这条」的退路 |

**已知限制**（不是 bug，是取舍）：

- 正文抽取是 `html.parser` + 启发式，比不过 Readability；JS 重的站基本抽不出 → 用深挖绕
- 聚类用的是标题相似度，不是语义向量，同一事件措辞差异大时可能漏合并
- 桌面端只做 Windows（窗口用 Edge `--app`）；手机端是另一条线，还没做

---

## 9. 扩展点

| 想做什么 | 改哪里 |
|---|---|
| 加一个信源 | 界面里加，或直接改 `sources.json`（`category` 决定它归哪个大类） |
| 加一类主题（如「财经」） | `topics.json` 加大类与关键词；判读标准可放 `profiles/<id>/` |
| 换模型 | 设置里改 `base_url` / `model`；只要兼容 OpenAI 的 `/chat/completions` 就能用 |
| 加一个板块 | 新模块 + `gui.py` 里挂 `/api/*` + 前端加一个 view，参照 `newssearch.py` |
| 改判读标准 | `profiles/<id>/` 里的 Markdown，不用动代码 |

---

## 10. 一句话总结

**一个进程、一套模型接口、三种取数策略（订阅 / 搜索 / 学术），全部落在一个本地 SQLite 加几个 JSON 目录里。**
没有服务端，所以没有账号、没有遥测、也没有「服务停了你就用不了」这回事。
