# 贡献指南

见微是一个个人自用的小工具，欢迎 issue 和 PR，但请先记住几条底线。

## 先讨论，再动手

- 新功能 / 行为变更：先开 issue 说清楚「解决什么问题」，确认方向后再写代码。
- 修 bug：可以直接提 PR，但请附复现步骤（源、标题、预期/实际）。
- 不接受：引入前端框架/构建链、引入重量级依赖、把数据上传到第三方服务。

## 环境

- Python 3.10+，**只用标准库**，不要加 pip 依赖。
- 前端是单文件 `web/index.html`，无构建步骤。
- Windows 是主要平台；其他平台能跑 `intel.py`，但 `.vbs`/Edge app 窗口是 Windows 专用。

## 提交前自检

```powershell
python -m py_compile intel.py gui.py deepen.py tts.py ledger.py agent.py version.py
python intel.py --selftest                    # 聚类/打分/渲染/解析/行对账
python tests/test_batch.py                    # 判/译批处理回归（离线）
python tests/test_tts.py                      # 语音播报：稿件/缓存/截断/防穿越（离线）
python tests/test_ledger.py                   # 账本：价格换算/窗口/坏行/写失败（离线）
python tests/test_backfill.py                 # 补抓：日边界/区间URL/标记文件（离线）
python tests/test_archive.py                  # 归档：隐藏/恢复/删除后收藏仍完整（离线）
python tests/test_agent.py                    # 助手工具层：路由/校验/探测/花费换算（离线）
python intel.py --no-judge --no-translate     # 能不依赖模型跑通抓取/渲染
```

- `tests/` 里的用例**不联网、不碰真库**（模型与端点全打桩、`data/` 指临时目录），改完判/译相关逻辑必须跑。
- 不要提交 `config.json`、`data/`、`out/`、`docs/`、`.codex/`、`AGENTS.md`。
- 不要提交 API key、本机绝对路径、个人截图。
- 改动涉及界面时，附一张截图。

## 代码风格

- 中文注释/文案；变量与函数名英文。
- 小函数优先，单文件不要无限膨胀；抓取/判别/翻译/渲染仍分在 `intel.py` 内的小节里。
- 错误要显式：源失败写进 health，模型失败走云端回退，不要静默空结果。

## 协议

提交即表示同意以 [MIT](LICENSE) 协议授权你的贡献。
