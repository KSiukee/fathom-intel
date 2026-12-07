# Fathom · 个人情报简报

[![release](https://img.shields.io/github/v/release/KSiukee/fathom-intel?label=release&color=blue)](https://github.com/KSiukee/fathom-intel/releases)
[![downloads](https://img.shields.io/github/downloads/KSiukee/fathom-intel/total?label=downloads&color=blue)](https://github.com/KSiukee/fathom-intel/releases)
[![license](https://img.shields.io/github/license/KSiukee/fathom-intel?label=license&color=blue)](LICENSE)
[![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-blue)](#快速开始)

> 软件名 **Fathom**（曾用名「见微」）；目录仍是 `情报台`。当前版本 **0.46.4**，更新见 [CHANGELOG.md](CHANGELOG.md)。
>
> [English](README.en.md) · [贡献指南](CONTRIBUTING.md)

![界面](assets/screenshot.png)

个人 AI/科技情报简报：抓 RSS / HN / arXiv / GitHub Trending / DeepSeek 搜索，
去重聚类、按信源分级打分、本地小模型判时效与可信度、中英对照翻译，生成每日简报和图形界面。

| 论文精读：结论 → 方法 → 结果 → 局限 → 评审 → 相关，一条线走完 | 资讯：模型自己规划搜索，同一件事多家报道合并 |
|---|---|
| ![论文精读](assets/screenshot-papers.png) | ![资讯](assets/screenshot-news.png) |

## 快速开始

1. **下载**：到 [Releases](../../releases) 取 `Fathom-vX.Y.Z-win64.zip`，解压到任意目录。
   绿色版，不写注册表、不装依赖。
2. **配置**（二选一）：
   - **云端**（最省事）：把 `config.example.json` 复制成 `config.json`，
     填上 `deepseek.api_key`（或设环境变量 `DEEPSEEK_API_KEY`）。
   - **全本地**（不花钱）：在「设置 → 模型」里填 llama-server 的 exe 与 `.gguf` 路径，点「检测」。
     翻译 / 判读 / 深挖 / 朗读会全部走本机。
3. **双击 `Fathom.exe`**。首次会自动抓一遍信源，几十秒后出简报。

| 设置 → 模型：云端 key 与本地模型两档并存 |
|---|
| ![设置](assets/screenshot-settings.png) |

所有数据都在本机：`config.json`（配置）、`data/`（缓存、论文、资讯）、`intel.db`（简报与账本）。
换机器直接把整个目录拷过去即可，不需要账号。

> 抓取信源和联网搜索要走网络；除此之外的推理默认都在本机。
> 深挖与论文简报在本地模型不可用时可自动回退云端（设置里可关）。

## 它是怎么跑起来的

见 [ARCHITECTURE.md](ARCHITECTURE.md)：进程模型、模块依赖、一轮抓取的数据流、
模型接入（本地 / 云端 / 回退链）、三个板块各自的取数策略、数据落盘位置、安全边界与扩展点。

一句话版：**一个进程 + 一套模型接口 + 三种取数策略（订阅 / 搜索 / 学术），
数据全落在本地一个 SQLite 和几个 JSON 目录里。**

## 文档

开发文档（交接总览 / 架构 / 使用手册 / 配置接口 / 决策与坑 / 路线图）**保留在本地工作区**，
不入库——里面混着未公开的设计讨论。仓库里的技术说明以代码注释和 [CHANGELOG.md](CHANGELOG.md) 为准。

## 安装（首次）

1. 安装 Python 3.10+（**不需要任何第三方包**）。
2. 把 `config.example.json` 复制为 `config.json`，按需改：
   - 用云端：填 `deepseek.api_key`（也可以启动后在界面里填）；
   - 用本地模型：填 `local_model.exe` 和 `local_model.model`（llama.cpp 的 `llama-server` + GGUF）。
3. 双击 `启动情报台.vbs`。会用 Edge 应用窗口打开；没有 Edge 就用默认浏览器。
4. 右上角「设置」里点「测试搜索 / 测试在线 LLM」确认连通。

本地模型可选；不配本地模型就纯云端跑（设置里关掉“自动拉起本地模型”）。

## 安全

- 本地服务只监听 `127.0.0.1:5360`，**没有鉴权**，不要暴露到公网。
- API key 只存在本机 `config.json`，仓库与界面都不含明文（界面只显示掩码）。
- 抓取与翻译默认本地优先；只有本地不可用才回退云端。

## 怎么用（不碰命令）

双击 **情报台.lnk** 或 **启动情报台.vbs**。会起一个本地服务并打开应用窗口（Edge 的 app 模式，
看起来像桌面软件）。窗口右上角 **抓取**：跑一轮抓取（会按需自动拉起本地翻译模型），跑完自动刷新。
左边的日期列表就是归档；右上角 ◐ 切深浅色。

> 重复双击不会起第二个服务：检测到端口已占用时只打开窗口。

## 界面

- 左栏：日期归档（每天多少组）、信源健康（哪条源抓了几条 / 失败）
- 中栏：情报卡（中文标题 + 英文原文、来源/等级/时间、新鲜/可信评分、摘要、原文链接）
  - 点卡片展开完整摘要
  - 每张卡右下角 **深挖**：让模型去搜这条资讯的更多资料，写一份带引用的中文简报（抽屉里看）
- 右栏：今日条数 / 翻译完成度 / 信源数 / 关键词
- 顶部：上次抓取时间；「抓取」按钮后台跑，不卡界面；「只看要闻」默认开（隐藏旧闻/非新闻/低可信）

## 判别（时效 + 可信）

每轮抓完先让本地模型给每条打分（**先判后译**，省翻译量）：

- `fresh` 1–5：这条讲的事是不是最近发生的（旧闻 / 过时版本 / 常青文档会低分）
- `credible` 1–5：官方/论文/一手 高，传闻/营销 低
- `news` 0/1：教程/观点/文档 不算新闻

低于阈值（默认 fresh≥3、credible≥2、news=1）的直接丢掉；结果缓存 7 天，模型不可用时原样放行（不拦流程）。

## 深挖

点卡片右下角 **深挖**：

1. 用这条的标题调 DeepSeek 原生搜索（`/v1/tools/search`，纯 HTTP，不烧 token）补 6 条资料；
2. 本地 Qwen3.5-9B（Q6_K） 基于资料写 JSON 简报：一句话结论 / 关键事实（带 [编号]）/ 不同说法 / 为什么重要 / 还不确定 / 来源；
3. 结果缓存在 `data/deepen/<cid>.json`，再次点开直接读缓存。

## 打包 exe（可选）

```powershell
python -m pip install pyinstaller
powershell -File build_exe.ps1
```

产物：`dist\Fathom.exe`（单文件，约 11MB，不需要装 Python）。
首次运行：把 `config.example.json` 复制为 `config.json` 放在 exe 同目录，填 key 或本地模型路径。
数据/配置都落在 exe 旁边（`data/`、`out/`、`config.json`），不写系统目录。

## 命令行（可选）

```powershell
python intel.py                 # 抓最近 48 小时（config.json 的 hours）
python intel.py --hours 24      # 只看 24 小时
python intel.py --no-translate  # 不翻译
python intel.py --no-judge      # 不判别
python gui.py                   # 只起界面
```

产物：`out/YYYY-MM-DD.html`、`out/YYYY-MM-DD.md`，数据在 `data/intel.db`。

## 翻译模型（本地）

默认用 Ollama 里的 **Qwen3.5-9B（Q6_K）**（GGUF blob），由 `llama-server` 加载，端口 8081。
`config.json` 的 `local_model` 指向 exe 和模型文件；GUI 的「抓取」会检测服务，没起就自动拉起
（不弹黑框），起不来就跳过翻译并在简报里注明，不会静默失败。

换模型：改 `local_model.model` 指向别的 GGUF，或把 `translate.base_url` 指向任意 OpenAI 兼容服务。

## 信源

`sources.json` 里每条：`name / kind(rss|hn|arxiv|github|search) / url / tier(1一手 2媒体 3社区) / lang`。
`search` 类型用 DeepSeek 原生搜索 `POST {base}/v1/tools/search`（纯 HTTP，不跑模型），
key 依次取：环境变量 `DEEPSEEK_API_KEY` → `config.json` 的 `search.api_key` → 本机设置文件
`~/.fathom/settings.json`（可用 `FATHOM_SETTINGS` 指向别处）。

**没日期的搜索结果会被丢掉**——搜索接口对老文章不给日期，留着会把旧闻当新闻。

## 定时（可选）

任务计划程序里建一个每天 8:00 的任务，动作：
`pythonw.exe <项目目录>\intel.py`
（只生成简报文件，不弹界面；界面下次打开会读到新数据。）

## License

MIT，见 [LICENSE](LICENSE)。贡献前请读 [CONTRIBUTING.md](CONTRIBUTING.md)。
