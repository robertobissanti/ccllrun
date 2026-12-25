#!/usr/bin/env python3
"""
ccrun proxy - sits between Claude Code and a local backend (llama-server,
mlx_lm.server, LM Studio).
Proxy tra Claude Code e il backend locale (llama-server, mlx_lm.server, LM Studio).

Two modes (CCRUN_UPSTREAM_API) / Due modalita':
  anthropic : forward /v1/messages (sanitized) to an Anthropic-native upstream.
  openai    : translate Anthropic <-> OpenAI /v1/chat/completions (MLX).

Sanitizing applied to POST /v1/messages / Sanitizzazione richiesta:
  1. anchor JSON-Schema `pattern` as ^...$ (llama.cpp grammar needs it);
  2. thinking blocks: kept in anthropic mode (llama.cpp renders them; Qwen4's
     template expects past reasoning, preserve_thinking=true), dropped in
     openai mode; redacted_thinking always dropped (CCRUN_KEEP_THINKING=0 drops all);
  3. `document` PDF -> text / image / hybrid (CCRUN_PDF_MODE);
  4. flatten array tool_result content to a string (keep tool_reference);
  5. unknown block types -> text placeholder;
  6. fold role=system messages inside `messages` into user <system-reminder>;
  7. repetition guard (local models can loop on an identical Bash call forever):
     a run of identical (tool call, result) pairs is collapsed to its first
     ones plus a note; at CCRUN_REPEAT_BREAK repeats the proxy ends the turn
     itself instead of calling the model again;
  8. `output_config.effort` fitted to the levels in the upstream's /props
     (Qwen4: medium -> high, max -> xhigh), dropped if the upstream rejects it.

Routing: ONLY POST /v1/messages, by `model` prefix SMALL_NAME -> UPSTREAM_SMALL.
/v1/embeddings -> UPSTREAM_EMBED (passthrough, 503 if unset). /health is local.

Env vars (all optional):
  CCRUN_UPSTREAM        upstream base URL            (default http://127.0.0.1:1234)
  CCRUN_UPSTREAM_SMALL  small-model upstream         (default: none)
  CCRUN_UPSTREAM_EMBED  embedding upstream           (default: none)
  CCRUN_UPSTREAM_API    anthropic | openai           (default anthropic)
  CCRUN_SMALL_NAME      model-name prefix for small  (default small-fast)
  CCRUN_PROXY_PORT      listen port                  (default 8765)
  CCRUN_PDF_MODE        text | image | hybrid        (default hybrid)
  CCRUN_PDF_MAX_PAGES   max pages when rasterizing   (default 10)
  CCRUN_PDF_DPI         DPI when rasterizing         (default 150)
  CCRUN_PDF_TEXT_MIN    min chars to keep text in hybrid (default 40)
  CCRUN_KEEP_THINKING   1 = replay thinking blocks to llama.cpp     (default 1)
  CCRUN_REPEAT_LIMIT    identical tool call+result in a row before the
                        repeats are collapsed (default 3; < 2 disables)
  CCRUN_REPEAT_BREAK    identical repeats at the end of the history after
                        which the proxy ends the turn (default 6; 0 disables)

Prompt-cache invariant / Invariante prompt-cache: the history rendering sent to
the model (`block_text`) must be byte-stable turn over turn: no opaque ids,
canonical JSON (sort_keys). See CLAUDE.md.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
from typing import Any, Iterator

from aiohttp import ClientConnectionError, ClientSession, ClientTimeout, web

# --------------------------------------------------------------------------- #
# 1. Config / env  -  Configurazione
# --------------------------------------------------------------------------- #
UPSTREAM = os.environ.get("CCRUN_UPSTREAM", "http://127.0.0.1:1234").rstrip("/")
UPSTREAM_SMALL = os.environ.get("CCRUN_UPSTREAM_SMALL", "").rstrip("/")
UPSTREAM_EMBED = os.environ.get("CCRUN_UPSTREAM_EMBED", "").rstrip("/")
UPSTREAM_API = os.environ.get("CCRUN_UPSTREAM_API", "anthropic").lower()
SMALL_NAME = os.environ.get("CCRUN_SMALL_NAME", "small-fast")
PORT = int(os.environ.get("CCRUN_PROXY_PORT", "8765"))
PDF_MODE = os.environ.get("CCRUN_PDF_MODE", "hybrid").lower()
PDF_MAX_PAGES = int(os.environ.get("CCRUN_PDF_MAX_PAGES", "10"))
PDF_DPI = int(os.environ.get("CCRUN_PDF_DPI", "150"))
PDF_TEXT_MIN = int(os.environ.get("CCRUN_PDF_TEXT_MIN", "40"))
# Replay the model's past reasoning (anthropic mode only). Without it the model
# sees dozens of turns with empty reasoning, imitates them and stops thinking
# (observed with Qwen4: loops on identical tool calls). The text of a thinking
# block never changes once written, so the prefix stays cache-stable.
# Rimanda al modello il suo ragionamento passato (solo modalita' anthropic): senza,
# vede decine di turni senza ragionamento, li imita e smette di ragionare.
KEEP_THINKING = (os.environ.get("CCRUN_KEEP_THINKING", "1") != "0"
                 and UPSTREAM_API == "anthropic")

# Blocks passed through untouched. tool_use must stay (else tool_result are
# orphaned -> "Tool result message must immediately follow assistant tool use");
# tool_reference comes from Claude Code's tool search (inside tool_result).
# Blocchi lasciati passare; tool_use/tool_reference sono indispensabili.
ALLOWED_BLOCKS = {"text", "image", "tool_use", "tool_result", "tool_reference"}

HOP_BY_HOP = {"host", "content-length", "accept-encoding", "connection"}
RESP_SKIP = {"content-length", "transfer-encoding", "content-encoding", "connection"}
CONNECT_TIMEOUT = 30  # seconds; no total/read timeout (long prefill / streaming)
LOADING_WAIT = 120   # seconds to wait for a model that is still loading / attesa del caricamento

logging.basicConfig(level=logging.INFO, format="[ccrun-proxy] %(message)s")
log = logging.getLogger("ccrun")

try:  # optional PDF support / supporto PDF opzionale
    import fitz  # PyMuPDF
    HAVE_FITZ = True
except Exception:  # pragma: no cover
    HAVE_FITZ = False
    log.warning("PyMuPDF non disponibile: i PDF verranno rimossi, non convertiti.")


# --------------------------------------------------------------------------- #
# 2. Request sanitizing  -  Sanitizzazione della richiesta
# --------------------------------------------------------------------------- #
def anchor_patterns(node: Any) -> None:
    """Recursively ensure every `pattern` string is anchored with ^...$."""
    if isinstance(node, dict):
        pat = node.get("pattern")
        if isinstance(pat, str):
            if not pat.startswith("^"):
                pat = "^" + pat
            if not pat.endswith("$"):
                pat = pat + "$"
            node["pattern"] = pat
        for value in node.values():
            anchor_patterns(value)
    elif isinstance(node, list):
        for item in node:
            anchor_patterns(item)


def text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def pdf_to_blocks(b64_data: str) -> list[dict]:
    """Base64 PDF -> text/image blocks according to PDF_MODE (graceful if no fitz)."""
    if not HAVE_FITZ:
        return [text_block("[PDF rimosso: PyMuPDF non installato]")]
    try:
        doc = fitz.open(stream=base64.b64decode(b64_data), filetype="pdf")
    except Exception as exc:
        return [text_block(f"[PDF non leggibile: {exc}]")]

    if PDF_MODE != "image":
        text = "\n\n".join(page.get_text() for page in doc)
        if PDF_MODE == "text" or len(text.strip()) >= PDF_TEXT_MIN:
            return [text_block("[Testo estratto dal PDF]\n" + text)]

    # image mode, or hybrid with too little text -> rasterize pages
    blocks = []
    for page in list(doc)[:PDF_MAX_PAGES]:
        png = base64.b64encode(page.get_pixmap(dpi=PDF_DPI).tobytes("png")).decode()
        blocks.append({"type": "image",
                       "source": {"type": "base64", "media_type": "image/png", "data": png}})
    return blocks or [text_block("[PDF vuoto]")]


def sanitize_tool_result(block: dict) -> list[dict]:
    """Flatten array content to a string; keep tool_reference arrays intact."""
    content = block.get("content")
    if not isinstance(content, list):
        return [block]
    out = dict(block)
    if any(isinstance(s, dict) and s.get("type") == "tool_reference" for s in content):
        # tool search: flattening to a string would break the handshake
        out["content"] = [s for s in content
                          if isinstance(s, dict) and s.get("type") in ("text", "tool_reference")]
        return [out]
    parts = []
    for sub in content:
        if isinstance(sub, str):
            parts.append(sub)
        elif isinstance(sub, dict) and sub.get("type") == "text":
            parts.append(sub.get("text", ""))
        elif isinstance(sub, dict):
            parts.append(f"[blocco '{sub.get('type')}' nel tool_result rimosso]")
    out["content"] = "\n".join(parts)
    return [out]


def sanitize_block(block: dict) -> list[dict]:
    """Return a list of blocks (a block may expand or disappear)."""
    btype = block.get("type")
    if btype == "document":
        src = block.get("source", {})
        if src.get("type") == "base64" and src.get("media_type") == "application/pdf":
            return pdf_to_blocks(src.get("data", ""))
        return [text_block("[documento non-PDF rimosso]")]
    if btype == "thinking" and KEEP_THINKING:
        return [block]
    if btype in ("thinking", "redacted_thinking"):
        return []
    if btype == "tool_result":
        return sanitize_tool_result(block)
    if btype in ALLOWED_BLOCKS:
        return [block]
    return [text_block(f"[blocco '{btype}' rimosso]")]


def _reminder(text: str) -> dict:
    return text_block(f"<system-reminder>\n{text}\n</system-reminder>")


def fold_system_messages(body: dict) -> int:
    """Fold role=system messages inside `messages` into user <system-reminder>
    text, in place (position preserved -> prefix cache stays stable). Qwen
    templates raise "System message must be at the beginning" otherwise.
    Trasforma i messaggi system intermedi in testo user, stessa posizione."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    out: list = []
    folded = 0
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "system":
            out.append(msg)
            continue
        folded += 1
        content = msg.get("content")
        if isinstance(content, str):
            content = [content]
        blocks = []
        for block in content or []:
            if isinstance(block, str):
                blocks.append(_reminder(block))
            elif isinstance(block, dict) and block.get("type") == "text":
                blocks.append(_reminder(block.get("text", "")))
            elif isinstance(block, dict):
                blocks.append(block)
        if not blocks:
            continue
        prev = out[-1] if out else None
        if isinstance(prev, dict) and prev.get("role") == "user":
            prev_content = prev.get("content")
            if isinstance(prev_content, str):
                prev_content = [text_block(prev_content)]
            prev["content"] = list(prev_content or []) + blocks
        else:
            out.append({"role": "user", "content": blocks})
    if folded:
        body["messages"] = out
    return folded


# Repetition guard / Guardia anti-ripetizione. From the REPEAT_LIMIT-th identical
# (tool call, result) pair in a row, the tool_result gets a note. The note depends
# only on the history before it, so the rendering is the same on every turn and
# the prompt cache is preserved.
# Dalla REPEAT_LIMIT-esima coppia identica (chiamata, risultato) consecutiva il
# tool_result riceve una nota. Dipende solo dallo storico: resa stabile, cache ok.
REPEAT_LIMIT = int(os.environ.get("CCRUN_REPEAT_LIMIT", "3"))
REPEAT_BREAK = int(os.environ.get("CCRUN_REPEAT_BREAK", "6"))
REPEAT_NOTE = ("You have now run this exact tool call {n} times in a row and got the "
               "same result every time. Running it again will not change the output. "
               "Do not repeat it: reason about the result, read the relevant code, "
               "or try a different approach.")
COLLAPSE_NOTE = ("The tool call above was then repeated {n} more times in a row with "
                 "exactly the same output; those repeats were removed from this context. "
                 "Running it again will not change anything. Do not repeat it: reason "
                 "about the output, read the relevant code, or try a different approach.")
_HIDDEN = ("thinking", "redacted_thinking")


def _visible(msg: Any) -> list:
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") not in _HIDDEN]


def _pair_key(asst: Any, user: Any) -> tuple | None:
    """Key of a clean (assistant: one tool_use) + (user: its one tool_result) pair,
    ignoring thinking blocks and toolu_ ids; None if the two messages are anything else.
    Chiave di una coppia pulita tool_use/tool_result (id e thinking ignorati)."""
    if not (isinstance(asst, dict) and asst.get("role") == "assistant"
            and isinstance(user, dict) and user.get("role") == "user"):
        return None
    a, u = _visible(asst), _visible(user)
    if len(a) != 1 or len(u) != 1 or a[0].get("type") != "tool_use" \
            or u[0].get("type") != "tool_result" or u[0].get("tool_use_id") != a[0].get("id"):
        return None
    call = json.dumps({"name": a[0].get("name"), "input": a[0].get("input", {})},
                      ensure_ascii=False, sort_keys=True)
    return (call, _result_key(u[0].get("content")), bool(u[0].get("is_error")))


def repeat_runs(messages: list) -> list[tuple[int, int, tuple]]:
    """Runs of consecutive identical pairs: [(start_index, pairs, key), ...]."""
    runs: list[tuple[int, int, tuple]] = []
    i = 0
    while i + 1 < len(messages):
        key = _pair_key(messages[i], messages[i + 1])
        if key is None:
            i += 1
            continue
        start, n = i, 1
        while i + 3 < len(messages) and _pair_key(messages[i + 2], messages[i + 3]) == key:
            i += 2
            n += 1
        runs.append((start, n, key))
        i += 2
    return runs


def trailing_repeats(messages: Any) -> tuple[int, str]:
    """(pairs, tool name) of the identical run that ends the history, else (0, "")."""
    if not isinstance(messages, list):
        return 0, ""
    for start, n, key in reversed(repeat_runs(messages)):
        if start + 2 * n == len(messages):
            return n, json.loads(key[0]).get("name") or "?"
        break
    return 0, ""


def collapse_repeated_tool_calls(body: dict) -> int:
    """Keep the first REPEAT_LIMIT-1 pairs of each identical run (>= REPEAT_LIMIT)
    and drop the rest, noting it on the last kept result. Depends only on the
    history -> same rendering on every turn. Returns how many pairs were dropped.
    Tiene le prime REPEAT_LIMIT-1 coppie di ogni serie identica e toglie le altre."""
    messages = body.get("messages")
    if REPEAT_LIMIT < 2 or not isinstance(messages, list):
        return 0
    keep = REPEAT_LIMIT - 1
    drop: set[int] = set()
    for start, n, _key in repeat_runs(messages):
        if n < REPEAT_LIMIT:
            continue
        result = _visible(messages[start + 2 * keep - 1])[0]
        note = text_block("<system-reminder>\n" + COLLAPSE_NOTE.format(n=n - keep)
                          + "\n</system-reminder>")
        res = result.get("content")
        if isinstance(res, list):
            result["content"] = res + [note]
        else:
            result["content"] = f"{res or ''}\n\n{note['text']}"
        drop.update(range(start + 2 * keep, start + 2 * n))
    if drop:
        body["messages"] = [m for i, m in enumerate(messages) if i not in drop]
    return len(drop) // 2


def repeat_break_message(data: Any) -> dict | None:
    """Anthropic message that ends the turn when the history ends with
    >= REPEAT_BREAK identical pairs; None otherwise.
    Messaggio che chiude il turno quando lo storico finisce con una serie identica."""
    if REPEAT_BREAK <= 0 or not isinstance(data, dict):
        return None
    n, name = trailing_repeats(data.get("messages"))
    if n < REPEAT_BREAK:
        return None
    log.warning("loop: %d chiamate %s identiche di fila, turno interrotto", n, name)
    text = (f"⚠️ [ccllrun] Il modello ha ripetuto {n} volte di fila la stessa chiamata "
            f"`{name}` ottenendo sempre lo stesso risultato: turno interrotto dal proxy "
            "per evitare un loop. Scrivi come proseguire (es. «continua con un approccio "
            "diverso»).")
    return {"id": f"msg_loop_{int(time.time())}", "type": "message", "role": "assistant",
            "model": str(data.get("model") or "local"),
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}


def _result_key(content: Any) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def mark_repeated_tool_calls(body: dict) -> int:
    """Append REPEAT_NOTE to tool_results that close a run of >= REPEAT_LIMIT
    identical (name, input, result) pairs. Returns how many were marked."""
    if REPEAT_LIMIT < 2:
        return 0
    calls: dict = {}
    prev, run, marked = None, 0, 0
    for msg in body.get("messages") or []:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls[block.get("id")] = json.dumps(
                    {"name": block.get("name"), "input": block.get("input", {})},
                    ensure_ascii=False, sort_keys=True)
            elif block.get("type") == "tool_result":
                call = calls.get(block.get("tool_use_id"))
                key = None if call is None else (call, _result_key(block.get("content")),
                                                 bool(block.get("is_error")))
                run = run + 1 if key is not None and key == prev else 1
                prev = key
                if key is None or run < REPEAT_LIMIT:
                    continue
                note = REPEAT_NOTE.format(n=run)
                res = block.get("content")
                if isinstance(res, list):
                    block["content"] = res + [text_block(f"<system-reminder>\n{note}\n</system-reminder>")]
                else:
                    block["content"] = f"{res or ''}\n\n<system-reminder>\n{note}\n</system-reminder>"
                marked += 1
    return marked


# Crash hint / Suggerimento sui crash. On macOS libc overflow checks kill the process
# with a silent SIGTRAP (rc=133): no message, and the bug often vanishes with -O0 or
# ASan. Seen with Qwen4: 40 minutes of guesses, never opening the crash report that
# names the function. The first crashing Bash result gets a pointer to it. Depends
# only on the history -> stable rendering, prompt cache preserved.
# Su macOS i controlli di overflow della libc terminano il processo con un SIGTRAP
# muto. Il primo risultato Bash con un crash riceve l'indicazione del crash report.
CRASH_HINT = os.environ.get("CCRUN_CRASH_HINT", "1" if sys.platform == "darwin" else "0") == "1"
CRASH_RE = re.compile(r"\b(?:rc|exit|(?:exit[ _]?)?code|status)\s*[=:]?\s*(?:132|133|134|138|139)\b"
                      r"|trace trap|Trace/BPT trap|segmentation fault|Abort trap: |Bus error: ", re.I)
CRASH_NOTE = ("A program crashed (133 = SIGTRAP, 134 = SIGABRT, 138 = SIGBUS, 139 = SIGSEGV). macOS wrote "
              "a crash report with the stack trace: before guessing, read the newest "
              "~/Library/Logs/DiagnosticReports/<program>-*.ips (JSON after the first line; look at the "
              "frames of the triggered thread). __chk_fail_overflow means a wrong size passed to "
              "memmove/memcpy/strcpy. If the crash changes with compiler flags, suspect an uninitialized "
              "variable: cc -Wconditional-uninitialized (not included in -Wall -Wextra).")


def hint_crash(body: dict) -> int:
    """Append CRASH_NOTE to the first Bash tool_result that shows a crash."""
    if not CRASH_HINT:
        return 0
    bash = set()
    for msg in body.get("messages") or []:
        content = msg.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                bash.add(block.get("id"))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in bash \
                    and CRASH_RE.search(_result_key(block.get("content"))):
                note = text_block(f"<system-reminder>\n{CRASH_NOTE}\n</system-reminder>")
                res = block.get("content")
                block["content"] = res + [note] if isinstance(res, list) else f"{res or ''}\n\n{note['text']}"
                return 1
    return 0


def transform_body(body: dict) -> dict:
    """Apply all sanitizing steps in place and log a one-line summary."""
    stats = {"patterns": 0, "pdf": 0, "thinking": 0, "other": 0}

    for tool in body.get("tools") or []:
        schema = tool.get("input_schema", {})
        before = json.dumps(schema)
        anchor_patterns(schema)
        if json.dumps(schema) != before:
            stats["patterns"] += 1

    for msg in body.get("messages") or []:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        new_content: list = []
        for block in content:
            if not isinstance(block, dict):
                new_content.append(block)
                continue
            t = block.get("type")
            if t == "document":
                stats["pdf"] += 1
            elif t == "redacted_thinking" or (t == "thinking" and not KEEP_THINKING):
                stats["thinking"] += 1
            elif t == "thinking":
                pass                     # rimandato al modello / replayed to the model
            elif t not in ALLOWED_BLOCKS:
                stats["other"] += 1
            new_content.extend(sanitize_block(block))
        msg["content"] = new_content or [text_block("")]

    folded = fold_system_messages(body)
    if folded:
        stats["system"] = folded
    collapsed = collapse_repeated_tool_calls(body)
    if collapsed:
        stats["collapsed"] = collapsed
    repeated = mark_repeated_tool_calls(body)
    if repeated:
        stats["repeated"] = repeated
    if hint_crash(body):
        stats["crash_hint"] = 1
    if any(stats.values()):
        log.info("transform: %s", {k: v for k, v in stats.items() if v})
    return body


# --------------------------------------------------------------------------- #
# 3. Anthropic -> OpenAI translation  -  Traduzione richiesta
# --------------------------------------------------------------------------- #
def block_text(block: Any) -> str:
    """Render one content block as text for the model. MUST be deterministic and
    stable turn-over-turn (prompt cache): no `toolu_` ids, canonical JSON.
    Resa deterministica: niente id opachi, JSON canonico (sort_keys)."""
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return str(block)
    btype = block.get("type")
    if btype == "text":
        return block.get("text", "")
    if btype == "tool_result":
        return "[tool_result]\n" + content_text(block.get("content", ""))
    if btype == "tool_use":
        # only name+input; the Anthropic id changes between requests and would
        # break llama.cpp --cache-reuse if it landed in the prefix
        canon = {"name": block.get("name"), "input": block.get("input") or {}}
        return "[tool_use]\n" + json.dumps(canon, ensure_ascii=False, sort_keys=True)
    if btype == "image":
        return "[image input omitted: upstream OpenAI-compatible MLX server is text-only]"
    return f"[{btype or 'block'} omitted]"


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block_text(block) for block in content).strip()
    return "" if content is None else str(content)


def thinking_kwargs(body: dict) -> dict:
    """Map Anthropic `thinking` to llama.cpp/MLX chat_template_kwargs.
    Only {"type":"disabled"} is mapped. NEVER emit reasoning_effort "off": the
    Qwen4 template raises "Conflicting thinking settings" (-> upstream 500).
    Solo `disabled` -> enable_thinking=false; altrimenti nessun parametro."""
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "disabled":
        return {"chat_template_kwargs": {"enable_thinking": False}}
    return {}


def convert_tools(tools: list | None) -> list[dict]:
    out = []
    for tool in tools or []:
        name = tool.get("name")
        if not name:
            continue
        out.append({"type": "function", "function": {
            "name": name,
            "description": tool.get("description") or "",
            "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
        }})
    return out


def anthropic_to_openai(body: dict) -> dict:
    """Anthropic /v1/messages body -> OpenAI /v1/chat/completions body.
    History is rendered as plain text (see block_text) for MLX compatibility."""
    body = transform_body(body)
    messages = []
    system = body.get("system")
    system_text = system if isinstance(system, str) else content_text(system) if system else ""
    if system_text.strip():
        messages.append({"role": "system", "content": system_text})

    for msg in body.get("messages") or []:
        role = msg.get("role") or "user"
        if role not in {"system", "user", "assistant"}:
            role = "user"
        messages.append({"role": role, "content": content_text(msg.get("content"))})

    out: dict = {
        "model": "default_model" if UPSTREAM_API == "openai" else (body.get("model") or "local"),
        "messages": messages or [{"role": "user", "content": ""}],
        # mlx_lm.server may drop incomplete tool text while streaming: ask for a
        # full response and synthesize the Anthropic SSE ourselves.
        "stream": False if UPSTREAM_API == "openai" else bool(body.get("stream")),
    }
    tools = convert_tools(body.get("tools"))
    if tools:
        out["tools"] = tools
        out["tool_choice"] = "auto"
    for src, dst in (("max_tokens", "max_tokens"), ("temperature", "temperature"),
                     ("top_p", "top_p"), ("top_k", "top_k"),
                     ("stop_sequences", "stop"), ("stop", "stop")):
        if src in body:
            out[dst] = body[src]
    out.update(thinking_kwargs(body))
    return out


# --------------------------------------------------------------------------- #
# 4. OpenAI -> Anthropic response + SSE  -  Traduzione risposta
# --------------------------------------------------------------------------- #
def parse_tool_arguments(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except Exception:
        return {"_raw": raw}


def anthropic_tool_id(raw_id: Any, index: int = 0) -> str:
    """llama.cpp ids are random strings: prefix them with toolu_ (kept if present)."""
    raw = str(raw_id or "")
    if raw.startswith("toolu_"):
        return raw
    return f"toolu_{raw or f'local_{int(time.time() * 1000)}_{index}'}"


def extract_text_tool_uses(text: Any) -> tuple[Any, list[dict]]:
    """Recover tool blocks emitted as plain text by mlx_lm ('[tool_use]\\n{json}').
    Accepts both the full Anthropic format and the reduced canonical {name,input}
    form we render in the prefix. Returns (remaining_text, tool_uses)."""
    if not isinstance(text, str) or "[tool_use]" not in text:
        return text, []

    prefix, _, remainder = text.partition("[tool_use]")
    decoder = json.JSONDecoder()
    tool_uses: list[dict] = []
    trailing = remainder
    while True:
        candidate = trailing.lstrip()
        try:
            block, consumed = decoder.raw_decode(candidate)
        except (TypeError, ValueError):
            return text, []
        if not isinstance(block, dict) or not block.get("name"):
            return text, []
        if block.get("type") not in (None, "tool_use"):
            return text, []
        tool_uses.append({"type": "tool_use", "name": block.get("name"),
                          "input": block.get("input") or {}})
        trailing = candidate[consumed:]
        before_next, next_marker, after_next = trailing.partition("[tool_use]")
        if not next_marker:
            trailing = before_next
            break
        if before_next.strip():
            return text, []
        trailing = after_next

    remaining = prefix.rstrip()
    if trailing.strip():
        remaining = (remaining + "\n" + trailing.strip()).strip()
    return remaining, tool_uses


def openai_first_choice(data: Any) -> dict:
    try:
        return data.get("choices", [{}])[0] or {}
    except Exception:
        return {}


def openai_reasoning(message: dict) -> str:
    """Qwen4/llama.cpp use `reasoning_content`; some servers use `reasoning`."""
    for key in ("reasoning_content", "reasoning"):
        val = message.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def stop_reason_for(finish: Any, has_tools: bool) -> str:
    if has_tools:
        return "tool_use"
    return "max_tokens" if finish == "length" else "end_turn"


def anthropic_message_response(openai_data: dict, model: str) -> dict:
    """OpenAI chat.completion -> Anthropic message (thinking, text, tool_use)."""
    choice = openai_first_choice(openai_data)
    message = choice.get("message") or {}
    content: list[dict] = []

    reasoning = openai_reasoning(message)
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning, "signature": ""})

    raw_text = message.get("content")
    if raw_text is not None and not isinstance(raw_text, str):
        raw_text = json.dumps(raw_text, ensure_ascii=False)
    text, embedded = extract_text_tool_uses(raw_text)
    if isinstance(text, str) and text:
        content.append(text_block(text))

    calls = message.get("tool_calls") or []
    for idx, call in enumerate(calls):
        fn = call.get("function") or {}
        content.append({"type": "tool_use", "id": anthropic_tool_id(call.get("id"), idx),
                        "name": fn.get("name") or f"tool_{idx}",
                        "input": parse_tool_arguments(fn.get("arguments"))})
    for idx, call in enumerate(embedded, start=len(calls)):
        content.append({"type": "tool_use", "id": anthropic_tool_id(None, idx),
                        "name": call["name"], "input": parse_tool_arguments(call.get("input"))})
    if embedded:
        log.info("recovered %d tool call(s) from MLX text output", len(embedded))
    if not any(c["type"] in ("text", "tool_use") for c in content):
        content.append(text_block(""))  # Claude Code needs a non-empty content list

    usage = openai_data.get("usage") or {}
    return {
        "id": str(openai_data.get("id") or "msg_local"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason_for(choice.get("finish_reason"),
                                       any(c["type"] == "tool_use" for c in content)),
        "stop_sequence": None,
        "usage": {"input_tokens": int(usage.get("prompt_tokens") or 0),
                  "output_tokens": int(usage.get("completion_tokens") or 0)},
    }


def aggregate_openai_stream(raw: str) -> dict:
    """Fold an OpenAI SSE stream ('data: {...}' lines) into one chat.completion
    dict, in case an upstream streams although we asked stream=false."""
    msg: dict = {"content": "", "reasoning_content": ""}
    calls: dict[int, dict] = {}
    out: dict = {}
    finish = None
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            chunk = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        out.setdefault("id", chunk.get("id"))
        if chunk.get("usage"):
            out["usage"] = chunk["usage"]
        choice = openai_first_choice(chunk)
        finish = choice.get("finish_reason") or finish
        delta = choice.get("delta") or {}
        msg["content"] += delta.get("content") or ""
        msg["reasoning_content"] += openai_reasoning(delta)
        for call in delta.get("tool_calls") or []:
            st = calls.setdefault(int(call.get("index") or 0),
                                  {"id": "", "function": {"name": "", "arguments": ""}})
            if call.get("id") and not st["id"]:
                st["id"] = str(call["id"])
            fn = call.get("function") or {}
            if fn.get("name") and not st["function"]["name"]:
                st["function"]["name"] = str(fn["name"])
            st["function"]["arguments"] += str(fn.get("arguments") or "")
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    out["choices"] = [{"message": msg, "finish_reason": finish}]
    return out


def sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def message_sse_events(message: dict) -> Iterator[bytes]:
    """Synthesize the Anthropic SSE event sequence for a complete message."""
    yield sse("message_start", {"type": "message_start", "message": {
        "id": message.get("id") or "msg_local", "type": "message", "role": "assistant",
        "model": message.get("model") or "local", "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": message.get("usage") or {"input_tokens": 0, "output_tokens": 0}}})
    for idx, block in enumerate(message.get("content") or []):
        start = dict(block)
        btype = start.get("type")
        deltas: list[dict] = []
        if btype == "text":
            text = start["text"] = start.get("text") or ""
            start["text"] = ""
            if text:
                deltas.append({"type": "text_delta", "text": text})
        elif btype == "thinking":
            thinking = start.get("thinking") or ""
            start["thinking"] = ""
            if thinking:
                deltas.append({"type": "thinking_delta", "thinking": thinking})
            deltas.append({"type": "signature_delta", "signature": start.get("signature") or ""})
        elif btype == "tool_use":
            tool_input = start.get("input") or {}
            start["input"] = {}
            deltas.append({"type": "input_json_delta",
                           "partial_json": json.dumps(tool_input, ensure_ascii=False)})
        yield sse("content_block_start", {"type": "content_block_start", "index": idx,
                                          "content_block": start})
        for delta in deltas:
            yield sse("content_block_delta", {"type": "content_block_delta", "index": idx,
                                              "delta": delta})
        yield sse("content_block_stop", {"type": "content_block_stop", "index": idx})
    yield sse("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": message.get("stop_reason") or "end_turn",
                  "stop_sequence": message.get("stop_sequence")},
        "usage": {"output_tokens": (message.get("usage") or {}).get("output_tokens", 0)}})
    yield sse("message_stop", {"type": "message_stop"})


# --- upstream errors -> Anthropic error object ---------------------------- #
ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error",
               403: "permission_error", 404: "not_found_error",
               413: "request_too_large", 429: "rate_limit_error", 529: "overloaded_error"}


def upstream_error_message(raw: bytes | str) -> str:
    """Extract a human message from OpenAI/llama.cpp/Anthropic style error bodies."""
    text = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
    try:
        data = json.loads(text)
    except ValueError:
        return text.strip()[:500] or "upstream error"
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return str(err.get("message") or json.dumps(err, ensure_ascii=False))[:2000]
    if isinstance(err, str):
        return err[:2000]
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])[:2000]
    return text.strip()[:500] or "upstream error"


def anthropic_error(status: int, message: str) -> dict:
    return {"type": "error",
            "error": {"type": ERROR_TYPES.get(status, "api_error"), "message": message}}


def error_response(status: int, message: str) -> web.Response:
    return web.json_response(anthropic_error(status, message), status=status)


def normalize_error_body(status: int, raw: bytes) -> dict:
    """Keep an upstream body that is already an Anthropic error; else convert."""
    try:
        data = json.loads(raw)
        if (isinstance(data, dict) and data.get("type") == "error"
                and isinstance(data.get("error"), dict)):
            # Ensure a string message so callers can always log it.
            # Garantisce un message stringa, cosi' chi chiama puo' sempre loggarlo.
            msg = data["error"].get("message")
            if not isinstance(msg, str):
                data["error"]["message"] = str(msg if msg is not None
                                               else data["error"].get("type", "upstream error"))
            return data
    except ValueError:
        pass
    return anthropic_error(status, upstream_error_message(raw))


# --------------------------------------------------------------------------- #
# 5. Routing + handlers  -  Instradamento e handler
# --------------------------------------------------------------------------- #
def pick_upstream(model: Any) -> str:
    """Small routing: only used for POST /v1/messages (model prefix SMALL_NAME)."""
    if UPSTREAM_SMALL and str(model or "").startswith(SMALL_NAME):
        return UPSTREAM_SMALL
    return UPSTREAM


def estimate_tokens(body: dict) -> int:
    """Rough count (~4 chars/token) for /v1/messages/count_tokens in openai mode."""
    return max(1, len(json.dumps(body, ensure_ascii=False)) // 4)


def forward_headers(request: web.Request) -> dict:
    return {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}


async def stream_passthrough(request: web.Request, upstream) -> web.StreamResponse:
    resp = web.StreamResponse(status=upstream.status, headers={
        k: v for k, v in upstream.headers.items() if k.lower() not in RESP_SKIP})
    await resp.prepare(request)
    async for chunk in upstream.content.iter_any():
        await resp.write(chunk)
    await resp.write_eof()
    return resp


async def handle_embeddings(request: web.Request, body: bytes) -> web.StreamResponse:
    """Passthrough to the dedicated embedding slot (OpenAI-native, no translation)."""
    if not UPSTREAM_EMBED:
        return web.json_response(
            {"error": "embeddings non configurati: imposta embed_gguf in ~/.ccllrun/config.json"},
            status=503)
    session: ClientSession = request.app["session"]
    try:
        async with session.request(request.method, UPSTREAM_EMBED + request.path_qs,
                                   data=body, headers=forward_headers(request)) as up:
            return web.Response(status=up.status, body=await up.read(), headers={
                k: v for k, v in up.headers.items() if k.lower() not in RESP_SKIP})
    except Exception as exc:
        log.error("upstream embeddings non raggiungibile: %s", exc)
        return web.json_response({"error": f"upstream embeddings non raggiungibile: {exc}"},
                                 status=502)


async def handle_messages_openai(request: web.Request, data: dict, target: str):
    """POST /v1/messages in openai mode: translate, call, translate back."""
    model = str(data.get("model") or "local")
    wants_stream = bool(data.get("stream"))
    try:
        body = json.dumps(anthropic_to_openai(data)).encode()
    except Exception as exc:
        log.warning("traduzione fallita: %s", exc)
        return error_response(400, f"ccrun proxy: richiesta non traducibile: {exc}")

    session: ClientSession = request.app["session"]
    headers = forward_headers(request)
    headers["content-type"] = "application/json"
    async with session.post(target + "/v1/chat/completions", data=body,
                            headers=headers) as up:
        if up.status >= 400:
            raw = await up.read()
            msg = upstream_error_message(raw)
            log.warning("upstream %d: %s", up.status, msg[:200])
            return error_response(up.status, msg)
        if up.headers.get("content-type", "").startswith("text/event-stream"):
            data_out = aggregate_openai_stream((await up.read()).decode(errors="replace"))
        else:
            data_out = await up.json(content_type=None)
    message = anthropic_message_response(data_out, model)
    if not wants_stream:
        return web.json_response(message)
    resp = web.StreamResponse(status=200, headers={
        "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache"})
    await resp.prepare(request)
    for event in message_sse_events(message):
        await resp.write(event)
    await resp.write_eof()
    return resp


# --------------------------------------------------------------------------- #
# Effort  -  livello di ragionamento
# --------------------------------------------------------------------------- #
# Claude Code sends `output_config.effort` (effortLevel / CLAUDE_CODE_EFFORT_LEVEL /
# /effort) and llama.cpp maps it to the template's reasoning_effort. A level the
# template does not list is a 400 (Qwen4: only low/high/xhigh, so "medium" and
# "max" break the session); with `--reasoning off` any level is a 500
# ("Conflicting thinking settings"). The proxy reads the levels from the upstream's
# /props and moves the request to the nearest one; if the upstream still rejects
# the effort it retries once without it and remembers that for EFFORT_TTL.
# Claude Code manda output_config.effort e llama.cpp lo traduce nel reasoning_effort
# del template: un livello non previsto da' 400, con --reasoning off da' 500. Il
# proxy legge i livelli da /props, sposta l'effort al piu' vicino e, se l'upstream
# lo rifiuta comunque, riprova senza e se lo ricorda per EFFORT_TTL secondi.
EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")
EFFORT_TTL = 60.0
# target -> (timestamp, levels | None, drop_effort)
_EFFORT_CACHE: dict[str, tuple[float, list[str] | None, bool]] = {}


def adapt_effort(body: dict, levels: list[str] | None, drop: bool = False) -> str | None:
    """Fit body.output_config.effort to the upstream in place; returns a log note.
    levels None/[] = unknown or template without levels: left untouched (llama.cpp
    ignores it). Pure: same input -> same output (no effect on the prompt cache,
    the effort is not part of the rendered history).
    Adatta l'effort all'upstream; None/[] = lasciato com'e' (llama.cpp lo ignora)."""
    oc = body.get("output_config")
    if not isinstance(oc, dict) or "effort" not in oc:
        return None
    effort = oc["effort"]
    if drop:
        del oc["effort"]
        if not oc:
            del body["output_config"]
        return f"effort {effort!r} tolto"
    if not levels or effort in levels:
        return None
    known = [lv for lv in EFFORT_ORDER if lv in levels]
    if effort not in EFFORT_ORDER or not known:
        return None
    rank = EFFORT_ORDER.index(effort)
    # nearest level at or above the request, else the highest available
    # il livello piu' vicino pari o superiore, altrimenti il piu' alto disponibile
    chosen = next((lv for lv in known if EFFORT_ORDER.index(lv) >= rank), known[-1])
    oc["effort"] = chosen
    return f"effort {effort!r} -> {chosen!r}"


def effort_rejected(status: int, message: str) -> bool:
    """True if an upstream error is about the reasoning effort.
    Vero se l'errore dell'upstream riguarda l'effort."""
    if status < 400:
        return False
    msg = message.lower()
    return "reasoning_effort" in msg or "reasoning effort" in msg or "conflicting thinking" in msg


async def upstream_effort(session: ClientSession, target: str) -> tuple[list[str] | None, bool]:
    """(levels, drop_effort) for an upstream, from /props, cached EFFORT_TTL seconds.
    (livelli, togli_effort) per un upstream, da /props, in cache EFFORT_TTL secondi."""
    hit = _EFFORT_CACHE.get(target)
    now = time.monotonic()
    if hit and now - hit[0] < EFFORT_TTL:
        return hit[1], hit[2]
    levels = None
    try:
        async with session.get(target + "/props", timeout=ClientTimeout(total=3)) as r:
            if r.status == 200:
                caps = (await r.json(content_type=None)).get("chat_template_caps") or {}
                raw = caps.get("reasoning_effort_levels")
                levels = [str(x) for x in raw] if isinstance(raw, list) else None
    except Exception:
        levels = None
    # a learned "drop" expires with the entry: a restarted upstream gets a new chance
    # il "togli" appreso scade con la voce: un upstream riavviato riprova l'effort
    _EFFORT_CACHE[target] = (now, levels, False)
    return levels, False


async def post_ready(session: ClientSession, target: str, url: str, body: bytes, headers: dict):
    """POST that survives the two transient failures of llama-server: a pooled
    keep-alive connection it has just closed (aiohttp does not retry a POST by itself:
    the turn was lost with a 502) and a model still loading (503). Only before the
    response starts, so nothing already streamed is repeated.
    POST che supera i due errori transitori di llama-server: connessione keep-alive
    appena chiusa (il turno andava perso con un 502) e modello in caricamento (503)."""
    deadline = time.monotonic() + LOADING_WAIT
    drops = 0
    while True:
        try:
            up = await session.post(url, data=body, headers=headers)
        except ClientConnectionError as exc:
            drops += 1
            if drops > 3:
                raise
            log.info("connessione a %s caduta (%s): riprovo", target, exc)
            await asyncio.sleep(0.3 * drops)
            continue
        if up.status == 503 and time.monotonic() < deadline and b"loading model" in (await up.read()).lower():
            up.release()
            await asyncio.sleep(1)
            continue
        return up


async def handle_messages_native(request: web.Request, data: dict | None,
                                 raw_body: bytes, target: str):
    """POST /v1/messages in anthropic mode: sanitize and forward (streaming kept)."""
    body = raw_body
    session: ClientSession = request.app["session"]
    if data is not None:
        try:
            data = transform_body(data)
            if isinstance(data.get("output_config"), dict) and "effort" in data["output_config"]:
                levels, drop = await upstream_effort(session, target)
                note = adapt_effort(data, levels, drop)
                if note:
                    log.info("%s (%s)", note, target)
            body = json.dumps(data).encode()
        except Exception as exc:
            log.warning("transform saltato (%s), inoltro grezzo", exc)
    for attempt in (0, 1):
        async with await post_ready(session, target, target + request.path_qs, body,
                                    forward_headers(request)) as up:
            if up.status < 400:
                return await stream_passthrough(request, up)
            raw = await up.read()
            err = normalize_error_body(up.status, raw)
            message = err["error"]["message"]
            log.warning("upstream %d: %s", up.status, message[:200])
            # effort rejected (e.g. --reasoning off): retry once without it, remember
            # effort rifiutato (es. --reasoning off): riprova una volta senza
            if (attempt == 0 and data is not None and effort_rejected(up.status, message)
                    and adapt_effort(data, None, drop=True)):
                levels = (_EFFORT_CACHE.get(target) or (0.0, None, False))[1]
                _EFFORT_CACHE[target] = (time.monotonic(), levels, True)
                log.info("effort rifiutato da %s: riprovo senza", target)
                body = json.dumps(data).encode()
                continue
            return web.json_response(err, status=up.status)
    raise AssertionError("unreachable")


async def handle(request: web.Request) -> web.StreamResponse:
    path, method = request.path, request.method
    if method in {"GET", "HEAD"} and path == "/health":
        return web.json_response({"status": "ok"})
    if method in {"GET", "HEAD"} and path == "/props":
        return web.json_response({"backend": UPSTREAM_API, "upstream": UPSTREAM})
    if method == "HEAD" and path == "/":
        return web.Response(status=200)

    body = await request.read()
    if path.endswith("/v1/embeddings"):
        return await handle_embeddings(request, body)

    try:
        if method == "POST" and path.endswith("/v1/messages"):
            try:
                data = json.loads(body)
                if not isinstance(data, dict):
                    data = None
            except ValueError:
                data = None
            target = pick_upstream(data.get("model") if data else None)
            loop_msg = repeat_break_message(data)
            if loop_msg is not None:          # loop: chiudi il turno senza chiamare il modello
                if not data.get("stream"):
                    return web.json_response(loop_msg)
                resp = web.StreamResponse(status=200, headers={
                    "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache"})
                await resp.prepare(request)
                for event in message_sse_events(loop_msg):
                    await resp.write(event)
                await resp.write_eof()
                return resp
            if UPSTREAM_API == "openai":
                if data is None:
                    return error_response(400, "ccrun proxy: JSON non valido")
                return await handle_messages_openai(request, data, target)
            return await handle_messages_native(request, data, body, target)

        if UPSTREAM_API == "openai" and method == "POST" and path.endswith("/count_tokens"):
            try:
                return web.json_response({"input_tokens": estimate_tokens(json.loads(body))})
            except ValueError:
                return error_response(400, "ccrun proxy: JSON non valido")

        # everything else: transparent passthrough / tutto il resto: passthrough
        session: ClientSession = request.app["session"]
        async with session.request(method, UPSTREAM + request.path_qs, data=body,
                                   headers=forward_headers(request)) as up:
            return await stream_passthrough(request, up)
    except Exception as exc:
        log.error("upstream non raggiungibile: %s", exc)
        return error_response(502, f"ccrun proxy: {exc}")


# --------------------------------------------------------------------------- #
# 6. Main
# --------------------------------------------------------------------------- #
async def session_ctx(app: web.Application):
    """One shared HTTP session; no total timeout (streaming/long prefill)."""
    app["session"] = ClientSession(timeout=ClientTimeout(total=None, sock_connect=CONNECT_TIMEOUT))
    yield
    await app["session"].close()


def make_app() -> web.Application:
    app = web.Application(client_max_size=1024 ** 3)  # 1 GB: base64 PDFs can be big
    app.cleanup_ctx.append(session_ctx)
    app.router.add_route("*", "/{tail:.*}", handle)
    return app


def main() -> None:
    log.info("api=%s  upstream=%s  small=%s(%s)  embed=%s  listen=127.0.0.1:%d  pdf_mode=%s%s",
             UPSTREAM_API, UPSTREAM, UPSTREAM_SMALL or "-", SMALL_NAME,
             UPSTREAM_EMBED or "-", PORT, PDF_MODE, "" if HAVE_FITZ else " (no PyMuPDF)")
    web.run_app(make_app(), host="127.0.0.1", port=PORT, print=None)


if __name__ == "__main__":
    main()
