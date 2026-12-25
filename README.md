<div align="center">

<img src="studio/web/icon.svg" width="120" alt="ccllrun Studio icon">

# ccllrun

**Claude Code on local models. No cloud inference.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.1.2-d97757)](https://github.com/robertobissanti/ccllrun/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/robertobissanti/ccllrun/total?label=downloads&color=success)](https://github.com/robertobissanti/ccllrun/releases)
[![Platform](https://img.shields.io/badge/platform-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows%20(WSL2)-black)](#requirements)
[![100% Local](https://img.shields.io/badge/AI-100%25%20local-success)](#)
[![Engine](https://img.shields.io/badge/engine-llama.cpp-blue)](https://github.com/ggml-org/llama.cpp)
[![MLX](https://img.shields.io/badge/backend-MLX-5E5CE6)](https://github.com/ml-explore/mlx)
[![Agent](https://img.shields.io/badge/agent-Claude%20Code-d97757)](https://docs.anthropic.com/claude-code)
[![Models](https://img.shields.io/badge/models-GGUF%20%C2%B7%20Qwen-purple)](#models)

🇮🇹 [Leggilo in italiano](README_it.md)

</div>

`ccllrun` is a practical tool for using [Claude Code](https://docs.anthropic.com/claude-code) with local models day to day: fast enough, predictable enough, and with the right controls exposed. It is not a new inference engine. It coordinates existing local runtimes — **llama.cpp** for GGUF models and **MLX** for MLX model directories — through a proxy that translates Claude Code's Anthropic API calls into an OpenAI-compatible local API.

The goal is simple: remove the bottlenecks that make local Claude Code sessions feel slow or fragile, without reducing answer quality. That means taking care of the whole path, not just starting a model: model routing, context size, parallel slots, prefill batch and micro-batch, KV cache format, prompt-cache stability, auto-compaction, tool calls, PDF/image handling, process cleanup and the configuration UI.

It can be used from the terminal, like Claude Code itself, or through **ccllrun Studio**, a native macOS app serving the same role as Claude Desktop alongside the Claude CLI: a graphical interface for chat, stack status, logs, permissions and configuration.

<p align="center">
  <img src="docs/screenshots/studio-permission.png" width="850" alt="ccllrun Studio: Qwen4 fixes a script and asks permission to run it"><br>
  <sub>ccllrun Studio with Qwen4 35B running locally: it fixed a bug and asks before running the script. The interface is in Italian; Settings are available in six languages.</sub>
</p>

```
Claude Code ──ANTHROPIC_BASE_URL──▶ proxy.py (:8765) ──┬──▶ llama-server LARGE LLM (:8001, e.g. Qwen3.6-35B-A3B)
                                                       └──▶ llama-server SMALL LLM (:8002, small/fast model)
ccllrun Studio (:8770) ─── native dashboard: headless chat, status, config, logs
```

Inference stays on your machine: prompts, files and replies go to the local models, and by default every server listens on `127.0.0.1` only. Network access is needed for what you ask for — Studio's *Ricerca* page (web search through DuckDuckGo), its *Modelli* page (Hugging Face), remote MCP servers, and the web tools or commands Claude Code runs — and for the first-run setup.

Current Studio version: **0.1.2 (0.1.2)**. Author/contact: **Roberto Bissanti** — [roberto.bissanti@gmail.com](mailto:roberto.bissanti@gmail.com). License: **MIT**.

## Download

From the [latest release](https://github.com/robertobissanti/ccllrun/releases/latest):

| System | File | How to start |
|---|---|---|
| **macOS** 12+, Apple Silicon | `ccllrun-Studio-…-macos-arm64.zip` | unzip, move `ccllrun Studio.app` to Applications, then see [first opening](#downloaded-app-first-opening) |
| **Linux** | `ccllrun-…-linux-windows-wsl2.tar.gz` | extract, then `./ccllrun` for the CLI or `python3 studio/server.py` for Studio at `http://127.0.0.1:8770` |
| **Windows** 10/11 | same file as Linux | inside [WSL2](https://learn.microsoft.com/windows/wsl/install): there is no native Windows version |

Models, `llama-server`, and Claude Code are not included; see [Requirements](#requirements). On first run, the Python components are installed into `~/.ccllrun/venv` (network access required).

## Quick start from source

First install the [requirements](#requirements) (llama.cpp, Claude Code, Python) and download a large and a small [model](#models). Then:

```bash
git clone https://github.com/robertobissanti/ccllrun.git
cd ccllrun && chmod +x ccllrun
sudo ln -sf "$PWD/ccllrun" /usr/local/bin/ccllrun
mkdir -p ~/.ccllrun && cp config.example.json ~/.ccllrun/config.json   # then set big_gguf and small_gguf
ccllrun                                          # starts everything, opens Claude Code
```

If you don't use a small model, set `"no_small": true`. The first run sets up the rest automatically: `~/.ccllrun/`, the Python venv with the proxy dependencies, and `proxy.py` from the repo.

## Features

- **CLI** (`ccllrun`): starts large LLM + small LLM + proxy and opens Claude Code already pointed at the local model; on exit the proxy stops and the model servers can stay warm for the next launch.
- **Studio** (`ccllrun Studio.app`): a native macOS companion app for the same stack: chat, start/stop/restart, health checks, logs, interactive permissions, model search and download, and graphical configuration.
- **Two LLMs**: a large LLM for the main work and a small LLM for Claude Code's quick requests (`ANTHROPIC_DEFAULT_HAIKU_MODEL`, plus the deprecated `ANTHROPIC_SMALL_FAST_MODEL`); the `sonnet`/`opus` aliases map to the large LLM. Internally the config keys still use `big` and `small`.
- **Two backends**: `llama.cpp` for GGUF files and `mlx-lm` for MLX directories, selected with the same config and UI.
- **Embedding/RAG slot**: an optional third llama.cpp server exposes `/v1/embeddings` through the proxy for semantic search over documents, standards, datasheets or code.
- **PDF**: the proxy converts `document` blocks into extracted text or rasterized pages (`text`/`image`/`hybrid`).
- **Vision**: with the `mmproj-*.gguf` projector next to the GGUF, screenshots and images just work.
- **Right-sized context**: Claude Code's auto-compact window is aligned with the model's actual context (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`, plus `CLAUDE_CODE_MAX_CONTEXT_TOKENS` = `ctx_big` on llama.cpp, since Claude Code otherwise assumes 1M for an unknown model ID), so the conversation is compacted before it overflows.
- **Prompt-cache aware proxy**: prompt rendering is kept stable so llama-server can reuse the already processed prefix between turns.

## Requirements

| Component | Notes | Install |
|---|---|---|
| macOS Apple Silicon **or Linux** | tested on macOS (M1 Ultra); Linux works with the llama.cpp backend (CUDA/Vulkan/CPU build); Windows via WSL2. Studio's native window is macOS-only, but it runs as a web app anywhere with `python3 studio/server.py` | — |
| **llama.cpp** (`llama-server`) | recent build (Metal on macOS); needs `--reasoning-budget`, `--cache-reuse`, `-fa`; Qwen4 needs ≥ 1.1.0 (`qwen4exp` arch), 1.1.1 recommended | `brew install llama.cpp` (macOS/Linux) or build from source |
| **Claude Code** (`claude`) | ≥ 2.x | `npm install -g @anthropic-ai/claude-code` |
| **Python** | ≥ 3.10 with `venv` | `brew install python@3.13` |
| **MLX LM** (`mlx_lm.server`) | only for the MLX backend, macOS on Apple Silicon | `pip install mlx-lm`, or set its path in `mlx_bin` |
| Xcode CLT (`clang++`) | only to build Studio | `xcode-select --install` |

The proxy's Python modules (`aiohttp`, `pymupdf`) are installed **automatically** on first run into `~/.ccllrun/venv`. External dependencies (llama.cpp, Claude Code) are not vendored: they are large projects with their own installers and release cycles — Studio's *setup doctor* checks for them and suggests the install command for each.

Studio vendors **MathJax 3** locally (`studio/web/vendor/mathjax/tex-svg.js`) to render LaTeX equations in chat replies. It is bundled into the `.app` by `make`, served from `/vendor/...`, and does not require network access at runtime.

Add the following to `~/.claude/settings.json` (the script warns if it is missing):

```json
{ "env": { "CLAUDE_CODE_ATTRIBUTION_HEADER": "0" } }
```

### Memory

For the 35B-A3B Q4_K_XL: ~20 GB of weights + KV cache (depends on `ctx_big` and `kv_type`) + ~2 GB for the mmproj + the small model. **≥ 48 GB** of unified memory is recommended with the default config; if you have less, reduce `ctx_big` or pick a smaller model.

## Models

ccllrun does not require one fixed model. It is built around roles: a **large LLM** for the main coding/reasoning work, a **small LLM** for Claude Code's faster auxiliary calls, and optionally an **embedding model** for semantic search/RAG. The current experimental setup uses the following models.

### GGUF / llama.cpp

| Role | Model | Config key | Link |
|---|---|---|---|
| **Large LLM** | Qwen3.6-35B-A3B, Q4_K_XL, with `mmproj-F32.gguf` for vision | `big_gguf`, `mmproj` | [unsloth/Qwen3.6-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF) |
| Large LLM alternative | **Qwen4-35B-A3B**, Q4_K_M, with `mmproj-Qwen4-35B-A3B-BF16.gguf` — see [Qwen4 notes](#qwen4-notes) | `big_gguf`, `mmproj` | [lmstudio-community/Qwen4-35B-A3B-GGUF](https://huggingface.co/lmstudio-community/Qwen4-35B-A3B-GGUF) |
| Large LLM alternative | Qwen3.6-27B with MTP, useful for speculative decoding experiments | `big_gguf` | [unsloth/Qwen3.6-27B-MTP-GGUF](https://huggingface.co/unsloth/Qwen3.6-27B-MTP-GGUF) |
| **Small LLM** | history-9b, Q4_K_M | `small_gguf` | [ghost-actual/Qwen3.6-9B-Heretic-History-Q4_K_M-GGUF](https://huggingface.co/ghost-actual/Qwen3.6-9B-Heretic-History-Q4_K_M-GGUF) |

Download the `.gguf` files and set the paths in `~/.ccllrun/config.json`. Any chat-instruct GGUF can be used, but the defaults are tuned around a large Qwen model plus a smaller fast model. If the filename contains `MTP` (or `spec_mtp` is on and the GGUF has an MTP layer), ccllrun enables speculative decoding automatically.

Before starting a GGUF, ccllrun reads its header with [`ggufinfo.py`](ggufinfo.py) (shared by the launcher and Studio): it rejects embedding models in the big/small slots, uses the model's recommended sampling parameters (`general.sampling.*`) when present, and applies known compatibility fixes.

#### Qwen4 notes

Qwen4 (`general.architecture = qwen4exp`) needs llama.cpp ≥ 1.1.0 (1.1.1 recommended); ccllrun handles the rough edges automatically:

- **Pre-tokenizer**: the GGUF declares `tokenizer.ggml.pre = "qwen4"`. llama.cpp 1.1.1 supports it natively; 1.1.0 rejects it (`unknown pre-tokenizer type: 'qwen4'`). ccllrun always tries the native tokenizer first; only if loading fails with that error (which happens in under a second, before weights load) does it retry once with `--override-kv tokenizer.ggml.pre=str:qwen35` (same BPE regex and vocabulary; verified to produce identical token IDs). Setting `--override-kv tokenizer.ggml.pre=…` in `extra_big_flags` disables this retry.
- **Sampling**: the GGUF recommends `temp 1.0, top_p 0.95, top_k 20`; ccllrun uses those instead of its generic `--temp 0.6`. `extra_big_flags` still wins (e.g. `--temp 0.3`).
- **Reasoning**: the template supports `reasoning_effort` = `off`/`low`/`high`/`xhigh`. Set it with the `reasoning_effort` key (`off` maps to `--reasoning off`; ccllrun never sends `reasoning_effort=off` alone, which makes the template fail with *Conflicting thinking settings*).
- **Effort**: llama.cpp maps Claude Code's effort (`effortLevel`, `/effort`) to the template's `reasoning_effort`, so ccllrun sets `CLAUDE_CODE_EFFORT_LEVEL` from `reasoning_effort` (`""` → `high`, `off` → `auto`) instead of inheriting a global `effortLevel`; if you already export that variable, your value wins. At `low`, Qwen4 barely reasons. The proxy maps levels the template lacks to the nearest one listed in the upstream `/props` (`medium` → `high`, `max` → `xhigh`) and drops the effort parameter if the upstream server rejects it.
- **Effort per chat (Studio)**: the menu under the prompt lists the levels declared by the loaded template; the selection applies to that chat only. The template writes the effort at the very top of the prompt, so changing it mid-chat triggers a one-time reprocessing of the entire history — pick it at the start.
- **MTP**: the model has one MTP layer; `spec_mtp: true` enables `--spec-type draft-mtp`. Measured gain on M1 Ultra is small (~57.8 vs 56.5 tok/s), so it is off by default.

Minimal config:

```json
{
  "big_gguf": "~/.lmstudio/models/lmstudio-community/Qwen4-35B-A3B-GGUF/Qwen4-35B-A3B-Q4_K_M.gguf",
  "mmproj": "~/.lmstudio/models/lmstudio-community/Qwen4-35B-A3B-GGUF/mmproj-Qwen4-35B-A3B-BF16.gguf",
  "extra_big_flags": "--jinja",
  "reasoning_effort": ""
}
```

### MLX

MLX support is implemented through `mlx_lm.server`, not by loading MLX files directly in the proxy. In practice:

- set `"backend": "mlx-lm"`;
- set `big_mlx` and `small_mlx` to **model directories**, not to individual `.safetensors` files;
- keep GGUF paths available if you switch back to `"backend": "llama.cpp"`;
- remember that llama.cpp-only knobs such as `batch`, `ubatch`, `cache_reuse`, `kv_type` and `ngl` do not map to MLX server flags.

The proxy keeps the same Claude Code-facing API for both backends. It also handles MLX-specific tool-call behavior: when an MLX model emits tool calls as text, the proxy recovers them and returns them in the Anthropic-compatible shape Claude Code expects.

Models used in the MLX experiments:

| Role | Model directory / repo | Config key |
|---|---|---|
| **Large LLM** | `lmstudio-community/gemma-4-26B-A4B-it-QAT-MLX-4bit` | `big_mlx` |
| **Small LLM** | `lmstudio-community/gemma-4-E2B-it-MLX-4bit` | `small_mlx` |

### Embeddings and RAG

ccllrun can start a dedicated embedding server in addition to the large/small LLM servers. This is separate from chat generation: embeddings turn text chunks into vectors for semantic search, document retrieval and RAG workflows.

| Role | Model | Config key | Link |
|---|---|---|---|
| **Embedding** | Qwen3-Embedding-8B, Q4_K_M | `embed_gguf` | [Qwen/Qwen3-Embedding-8B-GGUF](https://huggingface.co/Qwen/Qwen3-Embedding-8B-GGUF) |

How the pipeline works, step by step:

1. **Configure** `embed_gguf` in `~/.ccllrun/config.json` (llama.cpp backend only; `mlx_lm.server` has no embedding mode).
2. **Startup**: alongside the large and small LLM servers, ccllrun launches a third `llama-server` with `--embedding --pooling mean` on `embed_port` (default 8003). `--embedding` switches the server from text generation to vector output; `--pooling mean` averages the per-token vectors into a single vector per input text.
3. **Routing**: the proxy forwards `POST /v1/embeddings` to that server as an OpenAI-native passthrough (no Anthropic translation involved), and returns `503` if no embedding server is configured. Chat traffic and embeddings never mix.
4. **Consumption**: any OpenAI-compatible client can now turn text into vectors — `base_url=http://127.0.0.1:8765/v1`, `model="embed"` (the `model_embed` alias). A typical RAG loop: split your documents into chunks → call `/v1/embeddings` on each chunk and store the vectors → at query time embed the question, find the closest chunks by cosine similarity → paste those chunks into the LLM prompt as context. This is the path used for semantic search over technical material such as standards, datasheets, project documents and code.

Embedding models are explicitly guarded: if an embedding GGUF is accidentally configured as the large or small LLM, ccllrun refuses to start it there (and the Studio setup doctor flags it in red). Embedding models have no stop token, so in a chat slot they would appear to generate forever without ever producing a reply.

## CLI reference

```bash
ccllrun [ccllrun options] [claude arguments...]
```

Anything ccllrun doesn't recognize is passed through to `claude`.

### Subcommands

| Command | What it does |
|---|---|
| `ccllrun` | starts big + small + proxy (if not already up) and opens Claude Code |
| `ccllrun servers` | starts the stack only, without Claude Code (used by Studio) |
| `ccllrun stop` | stops llama-servers and proxy (pidfiles + port fallback) |
| `ccllrun tune [big\|small]` | measures prefill speed for several `ubatch` values and recommends the best one ([details](#tuning-ubatch)) |
| `ccllrun logs [big\|small\|proxy]` | follows the given log (`tail -f`, default: `big`) |
| `ccllrun --help-ccllrun` | help |
| `ccllrun doctor` / `mcp` / `config` / `update` / `install` / `setup-token` / `--version` / `--help` | passed straight to `claude` without starting the servers |

### Options

| Flag | Description |
|---|---|
| `--config <file>` | use an alternative config JSON |
| `--backend <name>` | `llama.cpp` \| `mlx-lm` (default `llama.cpp`) |
| `--big-gguf <path>` | big model |
| `--small-gguf <path>` | small model (`""` to disable) |
| `--big-mlx <dir>` / `--small-mlx <dir>` | model directories for the MLX backend |
| `--no-small` | don't start the small model |
| `--ctx <n>` | big model context (default 98304) |
| `--batch-small <n>` | small model batch (default: same as the big model) |
| `--ubatch <n>` / `--ubatch-small <n>` | prefill micro-batch (`-ub`, default: = batch); lower it to cut peak prefill memory. Must be ≤ batch |
| `--cache-reuse <n>` / `--cache-reuse-small <n>` | min gap to reuse KV cache around a removed/edited block (default 256) |
| `--kv <type>` | KV cache quantization: `f16` \| `q8_0` \| `q4_0` |
| `--mmproj <path\|off>` | vision projector (default: autodetect next to the big GGUF) |
| `--mmproj-small <path>` | vision projector for the small LLM (default: none) |
| `--parallel <n>` | big-model parallel slots (**divides the context per slot**) |
| `--parallel-small <n>` | small-model parallel slots (default: same as the big model) |
| `--pdf-mode <m>` | `text` \| `image` \| `hybrid` |
| `--port <n>` | proxy port (default 8765) |
| `--tool-search` / `--no-tool-search` | enable/disable tool search (overrides global `settings.json`) |
| `--subagent-small` / `--no-subagent-small` | with tool search on, run subagents on the small model (default: on) |
| `--reasoning-effort <v>` / `--reasoning-effort-small <v>` | `off` \| `low` \| `high` \| `xhigh` (default: template default) |
| `--mtp` / `--no-mtp` | enable/disable MTP speculative decoding on the big model |

### Watching the logs from another terminal

While Claude Code is running, open other terminal windows to watch what the servers are doing:

```bash
ccllrun logs big       # main model: loading progress, tokens/s, memory errors
ccllrun logs small     # fast model
ccllrun logs proxy     # Anthropic→OpenAI requests, PDF conversions, 4xx/5xx
```

This is equivalent to `tail -f ~/.ccllrun/llama-big.log`, etc. (Studio's **Log** page shows the same logs with auto-refresh). `logs big` is especially useful on first start — model loading can take 1–2 minutes and progress appears there — and whenever something stops responding: Metal out-of-memory and `failed to parse grammar` errors only show up there.

## ccllrun Studio (macOS app)

Studio is the graphical companion to the CLI, in the same spirit as Claude Desktop alongside Claude Code in the terminal. It does not replace the CLI: it gives the same local stack a native macOS interface for daily use.

| Chat: the finished turn, with commands and results | Status: models, proxy and tuning |
|---|---|
| ![Chat: the finished turn, with commands and results](docs/screenshots/studio-chat.png) | ![Status: models, proxy and tuning](docs/screenshots/studio-status.png) |

<p align="center">
  <img src="docs/screenshots/studio-settings-en.png" width="600" alt="Settings, in six languages"><br>
  <sub>Settings, in six languages</sub>
</p>

| Context and memory | Claude Code |
|---|---|
| ![Context and memory](docs/screenshots/settings-context-en.png) | ![Claude Code](docs/screenshots/settings-claude-code-en.png) |
| **Inference** | **PDF and vision** |
| ![Inference](docs/screenshots/settings-inference-en.png) | ![PDF and vision](docs/screenshots/settings-vision-en.png) |

```bash
cd studio
make run        # builds and opens "ccllrun Studio.app"
make serve      # server only on :8770 (development / LAN with STUDIO_HOST=0.0.0.0)
```

These commands need the full repository, not the release archive. `make serve` uses the venv in `~/.ccllrun`; if it does not exist yet, run `python3 studio/server.py` once from the repository root to create it.

On launch, Studio starts the stack automatically (big + small + proxy), just like the CLI; disable this with `"studio_autostart": false`.

### What you can do in Studio

- **Chat** = headless Claude Code in the project folder you pick (the first folder is the cwd, and any additional folders are passed via `--add-dir`). The conversation continues with `--resume`. From a remote/LAN browser, the folder picker browses the **server Mac's** filesystem, not the client device's: use a synced folder (for example kDrive) or mount client folders on the server via SMB so they appear under `/Volumes`.
- **Permissions**: per-chat selector (*file edits* / *allow everything* / *plan only*). In normal mode, when Claude wants to run a command not covered by saved rules, an **approval card** appears with the exact command: *Allow* (once), *Always allow* (saves the rule, e.g. `Bash(gcc:*)`, into the project's `.claude/settings.local.json`), *Deny*. In LAN sessions, approval cards are tied to the chat turn that created them, so another browser cannot see or approve that turn's pending permission request. If nobody responds within 10 minutes, the **turn ends** (background commands included) instead of letting the model try something else: type "continue" to resume. Saved rules do not cover commands that visibly write outside the project folder (e.g. `echo x > /tmp/f`): Studio shows the card every time.
- **Tool results**: every command or tool line in the chat expands to show the exact command and its output (long outputs keep head and tail); failed Bash commands expand automatically.
- **Live status** above the prompt, like the CLI: elapsed time, generated tokens and current phase, e.g. `(6s · ↓ 386 token · ragiona con impegno alto)`. It works with *Live text* off too: that toggle only controls whether text streams as it arrives.
- **Markdown** in replies (toggle in Settings → Studio); copying always returns the original markdown.
- **LaTeX math** in replies through vendored MathJax (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`), rendered offline as SVG.
- **Slash commands** with autocomplete: `/context`, `/memory`, `/compact`, `/cost`, `/init`, plus the project's custom commands.
- **Status**: Start/Stop toggle + Restart, server health cards, setup doctor with remedies. A server that is alive but slow to respond shows as *occupato* (busy), not as stopped. The page refreshes every 4 s (every second while starting or stopping) and pauses while the window is hidden.
- **Prefill tuning** (Status page): runs `ccllrun tune` with progress, a results table and a separate *Save* button ([details](#tuning-ubatch)).
- **MCP servers** (*Server MCP*): graphical or raw-JSON editor for `~/.ccllrun/mcp_servers.json` (Studio-only extra servers). The global servers from `~/.claude.json` — which every Claude Code session loads, Studio chats included — are shown below in a **read-only** card: they are managed with `claude mcp` from the terminal, and `~/.claude.json` stays the single source of truth. A Studio server with the same name as a global one shows a warning, since it overrides the global definition in Studio chats. Local command MCPs and remote URL MCPs are injected into the next Studio chat without restarting the stack. With LAN access enabled, all remote users share the same server-side MCP configuration and permissions.
- **Settings** (*Impostazioni*): graphical (or raw JSON) editor for `~/.ccllrun/config.json`, with Basic/Advanced sections, localized labels/tooltips (`it`, `en`, `es`, `fr`, `de`, `pt`) and explicit units for token/slot values. The UI uses "large LLM" and "small LLM" labels even though the underlying config keys remain `big` and `small`. After changing server parameters: Restart.
- **Live logs** for big/small/proxy.
- **Info** page with version 0.1.2, author email, copyright and MIT license.
- **Models** (*Modelli*): search GGUF and MLX models on Hugging Face, download files with progress and set them as large or small LLM.
- **Research** (*Ricerca*): search the web, open the sources and attach excerpts to the chat.
- **Skills**: the local skills and commands available to the chat.
- **Side panel**: file preview and a terminal, next to the chat. The terminal opens only on the computer that runs Studio.
- **No accidental stops**: reloading the UI or clicking *Ferma*, *Riavvia*, or *Riavvia Studio* asks for confirmation while a reply is in progress.

### LAN access

The Status page has a **LAN access** toggle (config key `studio_lan_enabled`). By default, every ccllrun service binds to `127.0.0.1`, so it is reachable only from the Mac it runs on. When you flip the toggle, a **↻ Restart Studio** button appears: it restarts only the Studio server (the models keep running) so it can re-bind to `0.0.0.0`, exposing the following to your local network:

- **The dashboard**: any device on your network (another Mac, an iPad, a phone) can open `http://<mac-ip>:8770` and get the full Studio UI — chat, status, config, logs and file preview. The built-in terminal is the exception: it works only on the Mac that runs Studio.
- **The inference API**: Studio forwards `/v1` to the local proxy (`proxy.py`, which itself stays bound to `127.0.0.1`). Claude Code on another machine can therefore use your models, with the same small-LLM routing, PDF conversion and prompt cache as on the Mac; OpenAI-compatible clients can use `http://<mac-ip>:8770/v1` as their base URL. The model servers are never exposed directly.

On the other machine, use the `model_big`, `model_small` and `ctx_big` values from your configuration:

```bash
ANTHROPIC_BASE_URL=http://<mac-ip>:8770 \
ANTHROPIC_AUTH_TOKEN=sk-local \
ANTHROPIC_MODEL=qwen-big \
ANTHROPIC_DEFAULT_HAIKU_MODEL=small-fast \
CLAUDE_CODE_MAX_CONTEXT_TOKENS=98304 \
CLAUDE_CODE_ATTRIBUTION_HEADER=0 \
claude
```

`98304` is the default `ctx_big`. If `parallel` is greater than 1, divide it by the number of slots; with MLX, use the model's own context.

Files and commands stay on the machine where Claude Code runs; only the inference happens on the Mac. With one parallel slot, requests from several clients wait their turn and compete for the same prompt cache.

**Warning: there is no authentication.** Anyone on the network can chat with your models, read your files and logs, change your configuration and **have Claude Code run commands on your Mac** as your user, from Studio's chat. Blocking the terminal does not prevent that. Enable LAN access only on trusted networks; leave it off (the default, "localhost only") anywhere else.

The Status page is intentionally operational: if the stack is only partially alive, or if stale processes are still bound to the expected ports, Studio asks ccllrun to clean up and restart the whole stack instead of trusting an inconsistent state. This is important for local inference, where a single stuck server can make the UI look alive while Claude Code cannot actually work.

### Remote folders and LAN session limits

Studio cannot make Claude Code operate directly on folders that exist only on the browser client's disk. The `claude` process runs on the Mac hosting Studio and needs real paths on that filesystem. For cross-device work the practical options are:

- keep projects in a synced tree that exists on both machines, such as kDrive, then select the server-side path in Studio;
- share an ad-hoc client folder via SMB and mount it on the server Mac, then select it from `/Volumes`;
- create server-side workspaces per user once Studio grows real authentication and authorization.

The current LAN mode is still single-user/trusted-network infrastructure. It has important guardrails — localhost by default, explicit LAN toggle, token-scoped permission cards — but it is **not** a secure multi-user system yet. A future multi-user version needs login/session management, per-user workspace roots, and server-side enforcement in browsing, chat, file and MCP endpoints.

### Building and Gatekeeper (code signing)

Built from source with `make`, the app opens normally, with no warnings.

#### Downloaded app: first opening

The prebuilt app in [releases](https://github.com/robertobissanti/ccllrun/releases) is ad-hoc signed rather than signed with an Apple Developer ID, so macOS blocks it on first launch. Open it once, then go to **System Settings → Privacy & Security** and choose **Open Anyway**. Or, from the terminal:

```bash
xattr -dr com.apple.quarantine "/Applications/ccllrun Studio.app"
```

If you prefer not to do this, build it from source: it takes seconds. For maintainers, `make dist` creates the release files from the latest commit.

> Rebuilding after every `git pull` is good practice anyway: `make` also refreshes the app's embedded copies of `server.py`, `ccllrun` and the web UI.

## Configuration

Precedence (weakest to strongest): **built-in defaults → `~/.ccllrun/config.json` → `ccllrun_*` env vars → CLI flags**. Every key is optional, paths support `~`. See `config.example.json`.

### All config keys

| Key | Env | CLI | Default | Description |
|---|---|---|---|---|
| `big_gguf` | `ccllrun_GGUF_BIG` | `--big-gguf` | Qwen3.6-35B-A3B Q4_K_XL | large LLM file |
| `small_gguf` | `ccllrun_GGUF_SMALL` | `--small-gguf` | history-9b Q4_K_M | small LLM file (to disable it use `no_small`: an empty value here keeps the default) |
| `backend` | `ccllrun_BACKEND` | `--backend` | `llama.cpp` | runtime backend (`llama.cpp` for GGUF, `mlx-lm` for MLX directories) |
| `big_mlx` | `ccllrun_MLX_BIG` | `--big-mlx` | `""` | large LLM MLX directory |
| `small_mlx` | `ccllrun_MLX_SMALL` | `--small-mlx` | `""` | small LLM MLX directory |
| `no_small` | — | `--no-small` | `false` | don't start the small LLM |
| `model_big` | `ccllrun_MODEL_BIG` | — | `qwen-big` | API alias of the large LLM |
| `model_small` | `ccllrun_MODEL_SMALL` | — | `small-fast` | API alias of the small LLM |
| `ctx_big` | `ccllrun_CTX_BIG` | `--ctx` | 98304 | large LLM context, in tokens (**divided by `parallel`**) |
| `ctx_small` | — | — | 32768 | small LLM context, in tokens (**divided by `parallel_small`**) |
| `batch` | — | — | 2048 | big-model batch size (`-b`) |
| `batch_small` | — | `--batch-small` | `""` (= `batch`) | small-model batch size; lower it to ease KV-cache pressure on the small model |
| `ubatch` | — | `--ubatch` | `""` (= `batch`) | big-model prefill micro-batch (`-ub`); lower it to cut peak prefill memory |
| `ubatch_small` | — | `--ubatch-small` | `""` (= `batch_small`) | small-model `-ub`; **must be ≤ `batch_small`** (does not inherit `ubatch`) |
| `cache_reuse` | — | `--cache-reuse` | 256 | min gap to reuse KV cache around a removed/edited block; raise it only if you see cache misses on compacted conversations |
| `cache_reuse_small` | — | `--cache-reuse-small` | `""` (= `cache_reuse`) | same, for the small model |
| `kv_type` | `ccllrun_KV_TYPE` | `--kv` | `q8_0` | KV cache quantization (`f16`/`q8_0`/`q4_0`) — `q8_0` halves memory |
| `ngl` | — | — | 99 | layers offloaded to GPU (99 = all) |
| `parallel` | — | `--parallel` | 1 | big-model parallel slots (>1 splits the context per slot) |
| `parallel_small` | — | `--parallel-small` | `""` (= `parallel`) | small-model parallel slots; keep it at 1 so each request gets the full `ctx_small` |
| `reasoning_budget` | — | — | 4096 | max reasoning tokens |
| `reasoning_effort` | — | `--reasoning-effort` | `""` (template default) | `off` / `low` / `high` / `xhigh`; `off` → `--reasoning off`, others → `--reasoning-effort` (llama.cpp only) |
| `reasoning_effort_small` | — | `--reasoning-effort-small` | `""` (= `reasoning_effort`) | same, for the small model |
| `spec_mtp` | — | `--mtp` / `--no-mtp` | `false` | MTP speculative decoding when the GGUF has an MTP layer (always on for filenames containing `MTP`) |
| `presence_penalty` | — | — | 1.5 | anti-repetition (lower it if code quality degrades) |
| `mmproj` | `ccllrun_MMPROJ` | `--mmproj` | `""` (autodetect) | vision projector; `"off"` to disable |
| `mmproj_small` | `ccllrun_MMPROJ_SMALL` | `--mmproj-small` | `""` | vision projector for the small LLM; empty = no vision on the small LLM |
| `pdf_mode` | `ccllrun_PDF_MODE` | `--pdf-mode` | `hybrid` | `text` / `image` / `hybrid` |
| `proxy_port` | `ccllrun_PROXY_PORT` | `--port` | 8765 | proxy port |
| `big_port` | `ccllrun_BIG_PORT` | — | 8001 | big llama-server port |
| `small_port` | `ccllrun_SMALL_PORT` | — | 8002 | small llama-server port |
| `embed_gguf` | — | — | `""` | optional embedding GGUF; if set, starts a third server exposing `/v1/embeddings` through the proxy (semantic search / RAG). A non-embedding GGUF here only triggers a warning (whereas an embedding GGUF is rejected for big/small) |
| `embed_port` | — | — | 8003 | embedding llama-server port |
| `model_embed` | — | — | `embed` | API alias of the embedding model |
| `embed_batch` | — | — | 8192 | batch and context of the embedding server, in tokens; it must cover the longest chunk |
| `kb_dir` | — | — | `""` | knowledge-base folder passed to Claude Code with `--add-dir` in sessions started from the CLI, if it exists; in Studio add the folder to the chat |
| `llama_bin` | `ccllrun_LLAMA_BIN` | — | `llama-server` | llama-server binary |
| `mlx_bin` | `ccllrun_MLX_BIN` | — | `mlx_lm.server` | MLX server binary |
| `extra_big_flags` | — | — | `""` | extra flags for the big server, e.g. `"--mlock --kv-unified"` |
| `extra_small_flags` | — | — | `""` | extra flags for the small server, e.g. `"--jinja"` (required for subagent tool calling on llama.cpp). A `--chat-template-file` written for another model family (e.g. Qwen on Gemma 4, which returns empty answers) is dropped with a warning; same for `extra_big_flags` |
| `cc_auto_compact_window` | — | — | 115000 | Claude Code auto-compact threshold (minimum 100000). With llama.cpp, Claude Code also caps it at the actual context (`ctx_big`), which takes precedence under the defaults; with a larger `ctx_big`, keep it somewhat below `ctx_big` |
| `cc_max_output_tokens` | — | — | 32000 | Claude Code max output |
| `cc_tool_search` | — | — | `false` | enable Claude Code tool search (faster prefill with many MCP servers; startup option) |
| `cc_subagent_small` | — | — | `true` | with tool search on, subagents run on the small model (`CLAUDE_CODE_SUBAGENT_MODEL`) |
| `cc_max_file_gb` | — | — | 20 | max size (GiB) of any single file written by Claude Code and its commands; a runaway process is stopped before it fills the disk (`0` = no cap; raise it to download larger models from Claude) |
| `studio_markdown` | — | — | `true` | markdown rendering in Studio's chat |
| `studio_autostart` | — | — | `true` | Studio starts the stack on launch |
| `studio_lan_enabled` | — | — | `false` | expose Studio on the LAN on the next launch; use only on trusted networks |

The reasoning behind these knobs — big/small split, the context/memory/cache distinction, prompt-cache stability and `cc_auto_compact_window` — is explained in **Design notes** below.

> **About `cc_tool_search`.** Claude Code's tool search (`ENABLE_TOOL_SEARCH`) sends only a few tools per request and loads the rest on demand, which makes prefill much faster when you have many MCP servers connected. It activates automatically only on a first-party Anthropic endpoint, so behind a proxy you must opt in. The proxy forwards the `tool_reference` blocks the feature relies on, so it works end-to-end. It behaves as a **startup option**: in Studio's chat the value is frozen at the first turn of a conversation (changing it mid-conversation would break in-flight tool calls), and ccllrun sets `ENABLE_TOOL_SEARCH` accordingly, overriding whatever is in your global `settings.json`. Off by default — turn it on if you have many MCP servers and want faster prefill.

> **Tool search companions.** When tool search is on, ccllrun adds two things. First, it appends a one-line note to the big model's system prompt listing the **names** of the configured MCP servers (read from `~/.claude.json`, plus Studio's own `mcp_servers.json` in the app) — names only, never the tool schemas, which stay deferred. Local models don't reliably read the deferred-tool reminders, so without this note they tend to claim MCP servers don't exist or grep config files; with it, the model knows what exists from turn one and loads only the relevant server's tools with a targeted `ToolSearch` query (`+<server name>`), keeping prefill light (~11k tokens for the Claude Code baseline instead of that plus every MCP schema). The note lives in the system prompt, which is re-sent every turn, so it survives auto-compaction. Second, with `cc_subagent_small` (default `true`) it sets `CLAUDE_CODE_SUBAGENT_MODEL` to the small model, so subagents (Explore, general-purpose, …) run their prefill on the small server; it is skipped when the small model is disabled (`no_small`), and older Claude Code versions (< 2.1.196) may ignore the variable. Both are no-ops when tool search is off, where all tool schemas are sent upfront anyway. Two practical notes. First, loading a server's tools mid-conversation changes the serialized prefix, causing a one-off prompt-cache miss on that turn — prefer a single targeted load over exploratory searches. Second, for subagents to call tools on the small model, the small llama-server needs tool calling enabled via `extra_small_flags: "--jinja"` (llama.cpp only applies the model's chat template, and thus tool calling, with `--jinja`).

### Design notes — what each group of options is *for*

The config table above is a flat list; this section explains the reasoning behind each family of options, so you can tune them with intent instead of trial and error.

**Two LLMs, two budgets.** Claude Code talks to two endpoints: the *large LLM* does the real reasoning and coding, while a *small LLM* handles its frequent throwaway calls (conversation titles, cheap sub-tasks). The code and config still call them `big` and `small`, but the user-facing UI now uses "large LLM" and "small LLM" to make the roles explicit. They have very different load profiles, so they get **independent limits**: `ctx`, `batch`, `ubatch`, `parallel` and `cache_reuse` all exist in a big and a `*_small` variant. The `*_small` keys fall back to the big value when empty, so nothing breaks if you ignore them. *Why it matters:* before this split the small LLM silently inherited the large LLM's settings — including a `parallel` slot count that divided its smaller `ctx_small` into pieces too small for real prompts, which surfaced as `Context size has been exceeded` in `llama-small.log`. Setting `parallel_small: 1` gives every small-LLM request the full context. The benefit is a small LLM that stops crashing under load, without sacrificing throughput on the large one.

**Context vs. memory vs. cache — three independent knobs.** These look similar but solve different problems, and conflating them is the usual cause of mis-tuning:
- `ctx_*` is *how much conversation fits*. With `parallel > 1` llama-server splits it across slots, so the effective per-request context is `ctx / parallel`.
- `ubatch` (prefill micro-batch) is *peak memory during prefill*. Lowering it trades a bit of prefill speed for a lower memory spike — the right lever when long prompts trigger `failed to find a memory slot`. It must stay `≤ batch`, which is why `ubatch_small` falls back to `batch_small` rather than inheriting the big `ubatch`.
- `cache_reuse` is *prefix reuse*. It's the minimum gap llama-server tolerates to reuse the KV cache around a block that changed mid-conversation (e.g. after an auto-compact). It improves latency on edited histories and has almost no effect when the prefix is already identical.

**Prompt-cache stability (the invisible win).** Claude Code is stateless: it resends the whole transcript every turn, and llama-server only skips re-computing the *byte-identical* prefix. The proxy now renders the conversation history canonically — tool calls are serialized with sorted keys and **without their opaque Anthropic `id`** (which changes between requests and used to break the match). *Why it matters:* with an unstable prefix, every turn re-prefilled the entire prompt; with the fix, a measured second turn dropped from **~7957 to 17 re-processed tokens (~0.2%)**. This is pure latency saved on every multi-turn session, and it's what makes `cache_reuse` worth tuning at all. See `test/PROMPTCACHE.md`.

**Right-sized context (`cc_auto_compact_window`).** Claude Code assumes a 1M window for a model ID it doesn't recognize (200k before v2.1.323); with llama.cpp, ccllrun also declares the actual window (`CLAUDE_CODE_MAX_CONTEXT_TOKENS` = `ctx_big`, unless you already export that variable; Studio needs `ctx_big` in the config file). Without that, a local model would exceed its context limit and the request would fail. This key makes Claude Code compact earlier: its minimum value is 100000 and it is capped at the declared window, so it only makes a difference when `ctx_big` is larger than that. On MLX the window is not declared: set `CLAUDE_CODE_MAX_CONTEXT_TOKENS` yourself if the model's context is smaller than this threshold.

**Two backends, one interface.** ccllrun runs either GGUF files via `llama.cpp` or MLX directories via `mlx_lm.server`, selected by `backend`. GGUF and MLX models are configured separately (`*_gguf` vs `*_mlx`) and only the active backend's settings are validated. The `batch`/`ubatch`/`cache_reuse` knobs are **llama.cpp-only** — `mlx_lm.server` has no such flags (its batch is dynamic and context comes from the model), so `ctx_big` and `ctx_small` have no effect on MLX: instead, configure limits on Claude Code's side with `cc_auto_compact_window` and `CLAUDE_CODE_MAX_CONTEXT_TOKENS`. The proxy also bridges MLX's quirks: it streams thinking and text as they are generated, recovers tool calls that the MLX server emits as plain text (even split across chunks) and forwards every tool call whole at the end of the turn, so tool use works the same on both backends.

**Documents and vision.** `pdf_mode` controls how `document` blocks reach a text-only local model: `text` extracts text, `image` rasterizes pages, `hybrid` extracts text and only rasterizes when there's too little of it (`CCRUN_PDF_TEXT_MIN`). Images and screenshots work when an `mmproj-*.gguf` projector sits next to the GGUF, including images the model opens with a tool (such as Read on a PNG). Without it, images in tool results are replaced by a short note and a pasted image returns an error. Unsupported image formats (such as WebP with llama.cpp) are omitted automatically.

**Generation quality.** `kv_type` quantizes the KV cache (`q8_0` halves its memory for a negligible quality loss — the default that lets a larger context fit); `reasoning_budget` caps thinking tokens; `presence_penalty` fights repetition but degrades code if pushed too high, so it's exposed for per-model tuning.

**Embeddings and the embedding guard.** Embedding models turn text into vectors instead of generating text — they have no stop token, so if one is set as `big_gguf`/`small_gguf` it never stops generating and spins forever. ccllrun now **detects** an embedding GGUF (via the `<arch>.pooling_type` metadata key) and refuses to start the big/small slot with one, with a clear error instead of a silent loop; the Studio setup doctor flags it too. Embedding models are still useful — semantic search and RAG over standards, datasheets and code — so they get their own opt-in slot: set `embed_gguf` and ccllrun starts a third server, exposed as `/v1/embeddings` through the proxy (a request to that path returns `503` when no embedding model is configured). The benefit: embedding models that previously caused an infinite loop when misconfigured now power a usable retrieval endpoint, on their own port, without touching chat.

### Proxy environment variables

| Variable | Default | Description |
|---|---|---|
| `CCRUN_PDF_MAX_PAGES` | 10 | max pages when rasterizing PDFs |
| `CCRUN_PDF_DPI` | 150 | rasterization DPI |
| `CCRUN_PDF_TEXT_MIN` | 40 | min chars to keep extracted text in `hybrid` mode |
| `CCRUN_KEEP_THINKING` | 1 | replay the model's past reasoning to llama.cpp (Qwen4's template expects it; the tokens are already in the KV cache, so the prefix keeps matching); `0` strips it. Ignored in MLX/OpenAI mode |
| `CCRUN_OPENAI_IMAGES` | `auto` | MLX/OpenAI mode: images (including in tool results, e.g. a screenshot opened with Read, and rasterized PDF pages) are sent as `image_url`; if the server rejects them, as `mlx_lm.server` does, the proxy retries with a text placeholder and caches that fallback for 5 minutes. `0` always uses the placeholder |
| `CCRUN_OPENAI_TOOLS` | `text` | MLX/OpenAI mode, how past tool calls and results are shown to the model: `text` works with every chat template (parallel calls are numbered, so each result can be matched to its call); `native` uses `tool_calls` + `role=tool`, better if the model's template supports tools, and falls back to `text` if the server rejects it |
| `CCRUN_REPEAT_LIMIT` | 3 | consecutive identical tool call/result pairs after which repeats are collapsed (the model sees only the first 2 plus a note to change approach); `< 2` disables |
| `CCRUN_REPEAT_BREAK` | 6 | identical repeats at the end of the history after which the proxy ends the turn itself instead of calling the model; `0` disables |
| `CCRUN_CRASH_HINT` | 1 on macOS | when a command is terminated by a signal (exit code 133, 134, 138 or 139, `Trace/BPT trap: 5`, `Segmentation fault: 11`…), the first such result gets a one-time note with the command that prints the stack from the macOS crash report; a plain pipeline (`./x \| head`) hides the exit code, so the crash is not detected; `0` disables |

### Studio environment variables

| Variable | Default | Description |
|---|---|---|
| `STUDIO_PORT` | 8770 | dashboard port |
| `STUDIO_HOST` | 127.0.0.1 | bind host (`0.0.0.0` for LAN access) |
| `CCLLRUN_BIN` | autodetect | path to the `ccllrun` script |
| `CLAUDE_BIN` | autodetect | path to the `claude` binary |

### Tuning ubatch

```bash
ccllrun stop            # the measurement needs the GPU for itself
ccllrun tune            # large LLM; `ccllrun tune small` for the small one
```

llama.cpp only. It runs `llama-bench` on the configured model with the same settings as the server (flash attention, GPU layers, KV type, relevant extra flags), three alternating rounds over 256, 512, 1024 and 2048 (`--values 512,1024` to customize), typically taking 2–5 minutes. Among the values that tie with the fastest within the measured noise (at least 1%), the **smallest** wins, because the prefill buffer grows in proportion to `ubatch`. If the measurements are too unstable, it makes no recommendation.

Nothing is written until you confirm (`--save` skips the confirmation prompt). Only `ubatch` (or `ubatch_small`) changes, plus the batch when it would be smaller than the micro-batch; in that case an inherited `batch_small` is pinned to its old value, so the small LLM does not change. The previous file stays in `config.json.bak.tune`. If the CLI or the environment overrides a parameter the measurement uses (model, batch, ubatch, KV type, GPU layers, extra flags), the run is measured but not saved; the same applies if any of these change in the config file during the benchmark.

`llama-bench` loads a single model with a short context; with all your models loaded, memory is much tighter. If the Mac swaps or the log says `failed to find a memory slot`, fall back to a smaller value. Example (M1 Ultra, Qwen4-35B-A3B Q4_K_M): 256 → 727 t/s, 512 → 868, 1024 → 945, 2048 → 937, so 1024 wins with half the buffer of 2048.

After changing server parameters: `ccllrun stop` and restart (or Studio → Status → Restart) — otherwise the health check reuses the running servers with the old parameters.

## Files and logs

```
~/.ccllrun/                 ← created automatically on first run
├── proxy.py                # installed/updated from the repo
├── config.json             # configuration (optional)
├── mcp_servers.json        # Studio-managed MCP servers (optional)
├── venv/                   # created on first run
├── llama-big.log/.pid
├── llama-small.log/.pid
└── proxy.log
```

## Troubleshooting

- **`image input is not supported … mmproj`** → the projector is missing: download `mmproj-*.gguf` into the big GGUF's folder. Then `ccllrun stop` and restart.
- **`exceeds the available context size` / `Context size has been exceeded` / `failed to find a memory slot` in `ccllrun logs big`** → `parallel > 1` splits `ctx_big` across slots: set it back to 1 or raise `ctx_big`.
- **same errors in `ccllrun logs small`** → the small model splits `ctx_small` across `parallel_small` slots (it inherits `parallel` when unset). Set `parallel_small: 1` so each request gets the full `ctx_small`. If the error is about the memory slot, also lower `batch_small`/`ubatch_small` (`ubatch_small` ≤ `batch_small`).
- **`qwen-big non pronto` / not ready** → check `ccllrun logs big` (usually out of memory: lower `ctx_big` or use `kv_type: q8_0`; or a wrong GGUF path).
- **`kIOGPUCommandBufferCallbackErrorOutOfMemory` errors** → context too large for memory: lower `ctx_big`, or use `kv_type: q8_0`.
- **PDFs arrive as `[PDF rimosso]`** → `~/.ccllrun/venv/bin/pip install pymupdf`.
- **Repetitive output or degraded code** → lower `presence_penalty` (1.0 or 0).
- **`unknown pre-tokenizer type: 'qwen4'`** → llama.cpp is older than 1.1.1: upgrade (`brew upgrade llama.cpp`), or outside ccllrun add `--override-kv tokenizer.ggml.pre=str:qwen35`.
- **`Conflicting thinking settings` (HTTP 500)** → something passed `reasoning_effort=off` without `enable_thinking=false`; use `reasoning_effort: "off"` in the config instead (maps to `--reasoning off`).
- **Studio UI looks stale** → sidebar → *Ricarica UI* (reload; it asks first if a reply is in progress).

## Roadmap

- [ ] **Memory estimate in the *Modelli* page**: show whether a model fits on the machine (weights + KV cache at the chosen context) before downloading it.
- [ ] On-the-fly model switching without restarting the stack.
- [ ] Native Studio window on Linux (the CLI and Studio as a web app already work there).

## Author

**Roberto Bissanti** ([roberto.bissanti@gmail.com](mailto:roberto.bissanti@gmail.com)) is an aerospace engineer working in renewable energy, with expertise in integrated multi-source stand-alone systems. ccllrun grew out of the practical need to use Claude Code on his own hardware (Mac Studio M1 Ultra), with technical documents, project data and code that never leave the machine.

## Credits and license

- **MIT** license — see [LICENSE](LICENSE).
- Studio's native wrapper (C++ launcher + WKWebView, `studio/native/webview.h`) and the dashboard approach derive from **[DStudio](https://github.com/sk8erboi17/DStudio)** by **Giuseppe Perrotta** (BSD-3-Clause, see `studio/native/LICENSE.DStudio`). Thank you!
- Studio vendors **MathJax 3** for offline SVG rendering of LaTeX math in chat replies.
- Engine: [llama.cpp](https://github.com/ggml-org/llama.cpp) · Agent: [Claude Code](https://docs.anthropic.com/claude-code) · Models: [Qwen](https://huggingface.co/Qwen) quantized by [unsloth](https://huggingface.co/unsloth).
