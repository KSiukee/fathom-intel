# Fathom · Personal Briefing

[![release](https://img.shields.io/github/v/release/KSiukee/fathom-intel?label=release&color=blue)](https://github.com/KSiukee/fathom-intel/releases)
[![downloads](https://img.shields.io/github/downloads/KSiukee/fathom-intel/total?label=downloads&color=blue)](https://github.com/KSiukee/fathom-intel/releases)
[![license](https://img.shields.io/github/license/KSiukee/fathom-intel?label=license&color=blue)](LICENSE)
[![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-blue)](#quick-start)

> A local-first personal briefing tool for AI / tech news. Chinese-first UI; this is a short English overview.

Fathom (formerly 见微, "seeing the subtle") pulls RSS, Hacker News, arXiv, GitHub Trending and DeepSeek search,
deduplicates and clusters stories, scores freshness/credibility with a local or cloud LLM, translates
English items into Chinese (keeping the original), and renders a warm-paper daily digest with a desktop GUI.

![Screenshot](assets/screenshot.png)

| Paper deep read: summary → method → results → limits → reviews → related | News: the model plans its own searches; same story across outlets is merged |
|---|---|
| ![Paper](assets/screenshot-papers.png) | ![News](assets/screenshot-news.png) |


## How it works

See [ARCHITECTURE.md](ARCHITECTURE.md) for the process model, module dependencies, the fetch pipeline, model wiring (local / cloud / fallback chain), the three boards' data strategies, on-disk layout, security boundaries and extension points.

## Quick start

1. **Download** `Fathom-vX.Y.Z-win64.zip` from [Releases](../../releases) and unpack it anywhere.
   Portable — no installer, no registry writes.
2. **Configure** (either way):
   - **Cloud**: copy `config.example.json` to `config.json` and set `deepseek.api_key`
     (or export `DEEPSEEK_API_KEY`).
   - **Fully local**: in Settings → Model, point to your `llama-server` binary and a `.gguf`;
     translation / judging / deep dive / speech then run on your own GPU.
3. **Run `Fathom.exe`.** It fetches sources on first launch and produces a brief within a minute.

| Settings → Model: cloud key and local model side by side |
|---|
| ![Settings](assets/screenshot-settings.png) |

## Features

- **Sources**: RSS/Atom (with thumbnails), Hacker News, arXiv, GitHub Trending, DeepSeek native search.
- **Dedupe & ranking**: canonical URL, normalized titles, cross-source clustering, per-source quota.
- **Judging**: freshness / credibility / is-news before translation; stale and non-news items are dropped.
- **Translation**: English → Chinese, original kept; local 9B by default, cloud fallback.
- **GUI**: daily archive, source health, cards, favorites, sorting, Markdown/JSON export.
- **Deep dive**: search for more context and write a cited brief.
- **Ask this article**: multi-turn Q&A with automatic source lookup.
- **Tags**: categories + tags, used for scoring, search queries and per-category fetching.
- **Assistant**: a general chat that can add tags for a domain and trigger a fetch.
- **Local or cloud**: local llama.cpp model first, DeepSeek (`deepseek-flash`) fallback; pure-cloud mode supported.

## Install

1. Python 3.10+ (no third-party packages).
2. Copy `config.example.json` to `config.json`:
   - cloud only: set `deepseek.api_key` (or fill it in the GUI);
   - local model: set `local_model.exe` and `local_model.model` (llama.cpp `llama-server` + a GGUF).
3. Double-click `启动情报台.vbs` (Windows). It opens the GUI in an Edge app window; otherwise a browser tab.
4. Open **Settings**, run “Test search” / “Test online LLM”.

The local model is optional. Without it, everything falls back to DeepSeek.

## Security

- The HTTP server listens on `127.0.0.1:5360` only and has **no authentication**; do not expose it.
- The API key stays in local `config.json`; the repo contains no key.

## License

MIT. See [LICENSE](LICENSE).
