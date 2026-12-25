#!/usr/bin/env python3
"""
ccrun proxy - sits between Claude Code and a local backend (llama-server,
mlx_lm.server, LM Studio).
Proxy tra Claude Code e il backend locale (llama-server, mlx_lm.server, LM Studio).

Two modes (CCRUN_UPSTREAM_API) / Due modalita':
  anthropic : forward /v1/messages (sanitized) to an Anthropic-native upstream.
  openai    : translate Anthropic <-> OpenAI /v1/chat/completions (MLX),
              chunk by chunk when the client asks for a stream.

Sanitizing applied to POST /v1/messages / Sanitizzazione richiesta:
  1. anchor JSON-Schema `pattern` as ^...$ (llama.cpp grammar needs it);
  2. thinking blocks: kept in anthropic mode (llama.cpp renders them; Qwen4's
     template expects past reasoning, preserve_thinking=true), dropped in
     openai mode; redacted_thinking always dropped (CCRUN_KEEP_THINKING=0 drops all);
  3. `document` PDF -> text / image / hybrid (CCRUN_PDF_MODE);
  4. flatten array tool_result content to a string (keep tool_reference; keep
     images too in openai mode, and in anthropic mode if /props declares vision);
  5. unknown block types -> text placeholder;
  6. fold role=system messages inside `messages` into user <system-reminder>;
     in anthropic mode tool_results then travel in a message of their own, before
     the rest (llama.cpp would swap them and Gemma 4 would lose the result);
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
  CCRUN_OPENAI_IMAGES   openai mode: auto = send images as image_url parts, and as
                        a text placeholder if the upstream rejects them;
                        0 = always the placeholder (default auto)
  CCRUN_OPENAI_TOOLS    openai mode, past tool calls and results: text = plain
                        text, works with every template; native = tool_calls +
                        role=tool, text if the upstream rejects it (default text)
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
import uuid
from typing import Any, Iterator

from aiohttp import ClientConnectionError, ClientError, ClientSession, ClientTimeout, web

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

# openai mode only (see the docstring) / solo modalita' openai
OPENAI_IMAGES = os.environ.get("CCRUN_OPENAI_IMAGES", "auto").lower() not in ("0", "off", "no")
OPENAI_TOOLS_NATIVE = os.environ.get("CCRUN_OPENAI_TOOLS", "text").lower() == "native"

# Blocks passed through untouched. tool_use must stay (else tool_result are
# orphaned -> "Tool result message must immediately follow assistant tool use");
# tool_reference comes from Claude Code's tool search (inside tool_result).
# Blocchi lasciati passare; tool_use/tool_reference sono indispensabili.
ALLOWED_BLOCKS = {"text", "image", "tool_use", "tool_result", "tool_reference"}

HOP_BY_HOP = {"host", "content-length", "accept-encoding", "connection"}
RESP_SKIP = {"content-length", "transfer-encoding", "content-encoding", "connection"}
CONNECT_TIMEOUT = 30  # seconds; no total/read timeout (long prefill / streaming)
LOADING_WAIT = 120   # seconds to wait for a model that is still loading / attesa del caricamento
IDLE_POLL = 1.0      # silent upstream: how often to check that the client is still there
PING_EVERY = 10.0    # silent upstream: seconds between `ping` events to the client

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


def is_image(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "image"


def sanitize_tool_result(block: dict, images: bool = False) -> list[dict]:
    """Flatten array content to a string; keep tool_reference arrays intact.
    With `images` PDFs are converted, and a result that contains images
    stays a list of text and image blocks."""
    content = block.get("content")
    if not isinstance(content, list):
        return [block]
    out = dict(block)
    if any(isinstance(s, dict) and s.get("type") == "tool_reference" for s in content):
        # tool search: flattening to a string would break the handshake
        out["content"] = [s for s in content
                          if isinstance(s, dict) and s.get("type") in ("text", "tool_reference")]
        return [out]
    if images:
        content = [b for sub in content for b in (
            sanitize_block(sub) if isinstance(sub, dict) and sub.get("type") == "document" else [sub])]
    parts: list = []
    for sub in content:
        if isinstance(sub, str):
            parts.append(sub)
        elif isinstance(sub, dict) and sub.get("type") == "text":
            parts.append(sub.get("text", ""))
        elif images and is_image(sub):
            parts.append(sub)
        elif isinstance(sub, dict):
            parts.append(f"[blocco '{sub.get('type')}' nel tool_result rimosso]")
    if any(is_image(p) for p in parts):
        out["content"] = [p if is_image(p) else text_block(p) for p in parts]
    else:
        out["content"] = "\n".join(parts)
    return [out]


def sanitize_block(block: dict, images: bool = False) -> list[dict]:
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
        return sanitize_tool_result(block, images)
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
_SIG_CODE = r"(?:132|133|134|138|139)(?!\d)"
# What a crash prints: a labelled exit code that ends there (so prose such as "exit code
# 139 means..." does not count), the shell's or make's message, Python's subprocess.
# Cio' che un crash stampa davvero: codice con etichetta e nient'altro dopo (una frase che
# parla di "exit code 139" non conta), messaggio della shell o di make, subprocess.
CRASH_RE = re.compile(
    r"\b(?:rc|exit|(?:exit[ _]?)?(?:code|status))[ \t]{0,4}[=:]?[ \t]{0,4}" + _SIG_CODE + r"(?=[ \t\r]*$|[)\]\"',;])"
    r"|(?:trace/bpt trap|segmentation fault|abort trap|bus error): \d"
    r"|\bzsh:(?:\d+:)? (?:trace trap|segmentation fault|abort|bus error)\b"
    r"|<Signals\.SIG(?:ILL|TRAP|ABRT|BUS|SEGV)|\breturncode\W{1,3}-(?:4|5|6|10|11)\b", re.I | re.M)
_LINE_END = re.compile(r"[ \t\r]*(?:\n|\Z)")
_STATUS_VAR = re.compile(r"\$(?:\?|\{?pipestatus\[\d\]\}?)", re.I)
# The command is spelled out because Qwen4 opened the report but guessed the JSON keys wrong
# and gave up. / Il comando e' scritto per intero: Qwen4 apriva il report ma sbagliava le chiavi.
CRASH_NOTE = ("A program crashed (133 = SIGTRAP, 134 = SIGABRT, 138 = SIGBUS, 139 = SIGSEGV). macOS wrote "
              "a crash report: before guessing, print its stack (put the program name in place of NAME, and "
              "check that the time is that of this crash):\n"
              "tail -n +2 \"$(ls -t ~/Library/Logs/DiagnosticReports/NAME-*.ips | head -1)\" | python3 -c "
              "\"import json,sys; d=json.load(sys.stdin); print(d['captureTime'], d['exception']); [print(f.get('symbol'))"
              " for f in d['threads'][d['faultingThread']]['frames'][:12]]\"\n"
              "__chk_fail_overflow means a wrong size passed to memmove/memcpy/strcpy. If the crash changes "
              "with compiler flags, suspect an uninitialized variable: cc -Wconditional-uninitialized (not "
              "included in -Wall -Wextra).")


def shows_crash(command: str, output: str) -> bool:
    """True if `output` shows a crash, also through a code the command itself prints
    after any label (`echo "$f -> $?"`): the label comes from the command, so a 133 that
    is a line number or a result does not count. A plain pipeline (`./x | head`) hides
    the code and cannot be seen.
    Vero se l'output mostra un crash, anche col codice stampato dopo un'etichetta libera."""
    if CRASH_RE.search(output):
        return True
    labels = set()
    for m in _STATUS_VAR.finditer(command):
        # the echo/printf that prints it, up to there (bounded: commands can be 30 KB)
        said = re.split(r"[;|&\n]", command[max(0, m.start() - 80):m.start()])[-1]
        said = re.search(r"\b(?:echo|printf|print)\s+(?:-\w+\s+)*(.*)", said)
        if said:
            labels.add(re.split(r"[\"'`]|\$\{?\w+\}?", said[1])[-1].strip())
    # one pass on the output, whatever the number of labels (it can be 1 MB)
    alone, ends = "" in labels, tuple(labels - {""})
    for m in re.finditer(_SIG_CODE, output) if labels else ():
        window = output[max(0, m.start() - 200):m.start()]
        before = window.rpartition("\n")[2].rstrip(" \t")
        starts_line = "\n" in window or m.start() <= 200
        if ends and before.endswith(ends) or \
                alone and starts_line and not before and _LINE_END.match(output, m.end()):
            return True
    return False


def hint_crash(body: dict) -> int:
    """Append CRASH_NOTE to the first Bash tool_result that shows a crash."""
    if not CRASH_HINT:
        return 0
    bash: dict = {}                      # id -> command
    for msg in body.get("messages") or []:
        content = msg.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                bash[block.get("id")] = str((block.get("input") or {}).get("command") or "")
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in bash \
                    and shows_crash(bash[block["tool_use_id"]], content_text(block.get("content", ""))):
                note = text_block(f"<system-reminder>\n{CRASH_NOTE}\n</system-reminder>")
                res = block.get("content")
                block["content"] = res + [note] if isinstance(res, list) else f"{res or ''}\n\n{note['text']}"
                return 1
    return 0


def transform_body(body: dict, images: bool = False) -> dict:
    """Apply all sanitizing steps in place and log a one-line summary.
    `images` keeps the images of the tool_results."""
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
            new_content.extend(sanitize_block(block, images))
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
IMAGE_OMITTED = "[image omitted: the local server accepts only text]"
IMAGE_UNREADABLE = "[image omitted: the local server cannot read it]"


def call_label(block: dict, calls: dict) -> tuple[int, str]:
    """(position, name) of a tool_use/tool_result among the parallel calls of its turn;
    (0, "") if the turn has a single call or the result matches none."""
    return calls.get(block.get("id") or block.get("tool_use_id"), (0, ""))


def result_header(block: dict, calls: dict) -> str:
    """'[tool_result]'; with parallel calls also the number and name of its call."""
    n, name = call_label(block, calls)
    return ("[tool_result" + (f" call={n} name={name}" if n else "")
            + (" error" if block.get("is_error") else "") + "]")


def block_text(block: Any, calls: dict | None = None) -> str:
    """Render one content block as text for the model. MUST be deterministic and
    stable turn-over-turn (prompt cache): no `toolu_` ids, canonical JSON. `calls` maps
    the ids of parallel calls to (position, name), so results can be matched.
    Resa deterministica: niente id opachi, JSON canonico (sort_keys); le chiamate
    parallele sono numerate per posizione, cosi' ogni risultato trova la sua."""
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return str(block)
    btype = block.get("type")
    if btype == "text":
        return block.get("text", "")
    if btype == "tool_result":
        return result_header(block, calls or {}) + "\n" + content_text(block.get("content", ""))
    if btype == "tool_use":
        # only name+input; the Anthropic id changes between requests and would
        # break llama.cpp --cache-reuse if it landed in the prefix
        canon = {"name": block.get("name"), "input": block.get("input") or {}}
        n, _name = call_label(block, calls or {})
        if n:       # an extra JSON key: extract_text_tool_uses still reads the call
            canon["call"] = n
        return "[tool_use]\n" + json.dumps(canon, ensure_ascii=False, sort_keys=True)
    if btype == "image":
        return IMAGE_OMITTED
    return f"[{btype or 'block'} omitted]"


def content_text(content: Any, calls: dict | None = None) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block_text(block, calls) for block in content).strip()
    return "" if content is None else str(content)


def image_part(block: dict) -> dict:
    """Anthropic image block -> OpenAI image_url part (placeholder text if unknown)."""
    src = block.get("source") or {}
    if src.get("type") == "base64" and src.get("data"):
        url = f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}"
    elif src.get("type") == "url" and src.get("url"):
        url = src["url"]
    else:
        return text_block(IMAGE_OMITTED)
    return {"type": "image_url", "image_url": {"url": url}}


def has_images(content: Any) -> bool:
    """True if a message content has images, also inside its tool_results."""
    return isinstance(content, list) and any(
        is_image(b) or (isinstance(b, dict) and b.get("type") == "tool_result"
                        and has_images(b.get("content"))) for b in content)


def render_content(content: Any, calls: dict | None = None, images: bool = False) -> str | list[dict]:
    """OpenAI `content`: a string (the only form mlx_lm accepts), or text and image_url
    parts, in the original order, when there are images to send."""
    if not images or not has_images(content):
        return content_text(content, calls)
    flat: list = []
    for block in content:
        if has_images([block]) and not is_image(block):         # tool_result with images
            flat += [result_header(block, calls or {}), *block["content"]]
        else:
            flat.append(block)
    parts: list[dict] = []
    for block in flat:
        part = image_part(block) if is_image(block) else text_block(block_text(block, calls))
        if part["type"] == "text" and parts and parts[-1]["type"] == "text":
            parts[-1]["text"] += "\n" + part["text"]
        elif part["type"] != "text" or part["text"]:
            parts.append(part)
    return parts


def split_turns(messages: list) -> list[tuple[list, list]]:
    """[(assistant messages, messages up to the next assistant one), ...]"""
    turns: list[tuple[list, list]] = [([], [])]
    for msg in messages:
        if msg.get("role") == "assistant":
            if turns[-1][1]:
                turns.append(([], []))
            turns[-1][0].append(msg)
        else:
            turns[-1][1].append(msg)
    return turns


def blocks_of(msg: dict, btype: str) -> list[dict]:
    content = msg.get("content")
    return [b for b in content if isinstance(b, dict) and b.get("type") == btype] \
        if isinstance(content, list) else []


def native_turn(asst: list, rest: list, uses: list[dict], first: int, images: bool) -> list[dict]:
    """One turn with tool calls as OpenAI `tool_calls` + role=tool messages, results in
    call order right after the assistant, then the rest of the user content. Ids come
    from the position (`first` = calls before this turn): 9 alphanumeric characters,
    the only form Mistral's templates accept. Images cannot go in a role=tool message:
    they open the user message that follows.
    Turno in forma nativa: risultati nell'ordine delle chiamate, id dalla posizione."""
    ids = [f"call{(first + i) % 100000:05d}" for i in range(len(uses))]
    text = "\n".join(filter(None, (content_text(
        [b for b in m["content"] if b not in uses] if isinstance(m.get("content"), list)
        else m.get("content")) for m in asst)))
    out = [{"role": "assistant", "content": text, "tool_calls": [
        {"id": cid, "type": "function", "function": {
            "name": use.get("name") or "",
            "arguments": json.dumps(use.get("input") or {}, ensure_ascii=False, sort_keys=True)}}
        for cid, use in zip(ids, uses)]}]
    if not rest:
        return out
    found: dict = {}
    for msg in rest:
        for res in blocks_of(msg, "tool_result"):
            found.setdefault(res.get("tool_use_id"), res)
    pictures: list = []
    for i, (cid, use) in enumerate(zip(ids, uses), start=1):
        res = found.get(use.get("id"))
        if res is None:
            content = "[no result]"
        else:
            content = res.get("content")
            if images and has_images(content):
                pictures += [text_block(f"[images from tool call {i}: {use.get('name')}]"),
                             *filter(is_image, content)]
                content = [text_block("[image in the next message]") if is_image(b) else b for b in content]
            content = ("[tool error]\n" if res.get("is_error") else "") + content_text(content)
        out.append({"role": "tool", "tool_call_id": cid, "content": content})
    matched = [found[u.get("id")] for u in uses if u.get("id") in found]
    for msg in rest:                # results that match no call stay as text
        content = msg.get("content")
        if isinstance(content, list):
            content = pictures + [b for b in content if not any(b is m for m in matched)]
        elif pictures:
            content = pictures + [text_block(content or "")]
        pictures = []
        if content:
            out.append({"role": "user", "content": render_content(content, None, images)})
    return out


def render_history(messages: list, images: bool, native: bool) -> list[dict]:
    """Anthropic messages -> OpenAI messages. Depends only on the history before each
    message -> stable prefix. / Dipende solo dallo storico: prefisso stabile."""
    out: list[dict] = []
    done = 0
    for asst, rest in split_turns(messages):
        uses = [b for msg in asst for b in blocks_of(msg, "tool_use")]
        if native and uses:
            out += native_turn(asst, rest, uses, done, images)
            done += len(uses)
            continue
        calls = {u.get("id"): (n, u.get("name")) for n, u in enumerate(uses, start=1)} \
            if len(uses) > 1 else {}
        for msg in asst + rest:
            role = "assistant" if msg.get("role") == "assistant" else "user"
            out.append({"role": role, "content": render_content(msg.get("content"), calls, images)})
    return out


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


def openai_tools(body: dict) -> dict:
    """`tools` and `tool_choice` of the OpenAI body. A tool imposed by the client becomes
    "required" with that tool alone: llama-server ignores OpenAI's object form.
    Un tool imposto diventa "required" con quel solo tool: la forma a oggetto e' ignorata."""
    tools = convert_tools(body.get("tools"))
    if not tools:
        return {}
    choice = body.get("tool_choice")
    kind = choice.get("type") if isinstance(choice, dict) else None
    if kind == "tool":
        tools = [t for t in tools if t["function"]["name"] == choice.get("name")] or tools
    out = {"tools": tools,
           "tool_choice": {"any": "required", "tool": "required", "none": "none"}.get(kind, "auto")}
    if single_tool(body):
        out["parallel_tool_calls"] = False
    return out


def single_tool(body: dict) -> bool:
    choice = body.get("tool_choice")
    return isinstance(choice, dict) and bool(choice.get("disable_parallel_tool_use"))


def anthropic_to_openai(body: dict, images: bool = True, native: bool = False) -> dict:
    """Anthropic /v1/messages body -> OpenAI /v1/chat/completions body."""
    return build_openai(transform_body(body, images=True), images, native)


def build_openai(body: dict, images: bool, native: bool) -> dict:
    """OpenAI body from an already transformed one, which is not modified: it can be
    built again in another form if the upstream rejects this one. `images`: send them
    as image_url parts; `native`: tool calls as tool_calls/role=tool instead of text."""
    messages = []
    system = body.get("system")
    system_text = system if isinstance(system, str) else content_text(system) if system else ""
    if system_text.strip():
        messages.append({"role": "system", "content": system_text})
    messages += render_history(body.get("messages") or [], images, native)

    out: dict = {
        "model": "default_model" if UPSTREAM_API == "openai" else (body.get("model") or "local"),
        "messages": messages or [{"role": "user", "content": ""}],
        "stream": bool(body.get("stream")),
    }
    if out["stream"]:
        out["stream_options"] = {"include_usage": True}
    out.update(openai_tools(body))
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


def add_tool_deltas(calls: list[dict], deltas: Any) -> None:
    """Merge streamed `tool_calls` deltas into `calls` (one dict per call, in order).
    Calls are told apart by `index`; servers that omit it, or repeat 0 for every call,
    are told apart by a new id with a name.
    Unisce i delta delle tool call; senza `index` affidabile valgono id e nome nuovi."""
    for delta in deltas or []:
        fn = delta.get("function") or {}
        raw_id, name, index = str(delta.get("id") or ""), fn.get("name"), delta.get("index")
        # last match: with a repeated index the open call is the latest one
        call = next((c for c in reversed(calls) if index is None or c["index"] == index), None)
        if call is None or (raw_id and name and call["id"] and raw_id != call["id"]):
            call = {"index": index, "id": "", "function": {"name": "", "arguments": ""}}
            calls.append(call)
        call["id"] = call["id"] or raw_id
        call["function"]["name"] = call["function"]["name"] or str(name or "")
        args = fn.get("arguments")
        if isinstance(args, dict):
            args = json.dumps(args, ensure_ascii=False)
        call["function"]["arguments"] += str(args or "")


def complete_call(call: dict) -> bool:
    """False if the arguments are cut JSON (answer stopped by max_tokens)."""
    args = (call.get("function") or {}).get("arguments")
    try:
        return isinstance(args, dict) or isinstance(json.loads(args or ""), dict)
    except (TypeError, ValueError):
        return False


def tool_use_blocks(calls: list[dict], embedded: list[dict], single: bool = False,
                    finish: Any = None) -> list[dict]:
    """Anthropic tool_use blocks from OpenAI tool_calls + calls recovered from text.
    `single`: the client set disable_parallel_tool_use, which mlx_lm ignores: only the
    first call is kept. Ids are unique in the message, or results could not be matched.
    With `finish` "length" a call cut halfway is dropped / scartata se troncata a meta'."""
    if single and len(calls) + len(embedded) > 1:      # before the check below: never the second one
        log.info("disable_parallel_tool_use: tolte %d tool call oltre la prima", len(calls) + len(embedded) - 1)
        calls, embedded = calls[:1], [] if calls else embedded[:1]
    if finish == "length" and not all(map(complete_call, calls)):
        log.warning("max_tokens raggiunto dentro una tool call: chiamata incompleta scartata")
        calls = [call for call in calls if complete_call(call)]
    blocks = []
    for idx, call in enumerate(calls):
        fn = call.get("function") or {}
        blocks.append({"type": "tool_use", "id": anthropic_tool_id(call.get("id"), idx),
                       "name": fn.get("name") or f"tool_{idx}",
                       "input": parse_tool_arguments(fn.get("arguments"))})
    for idx, call in enumerate(embedded, start=len(calls)):
        blocks.append({"type": "tool_use", "id": anthropic_tool_id(None, idx),
                       "name": call["name"], "input": parse_tool_arguments(call.get("input"))})
    if embedded:
        log.info("recovered %d tool call(s) from MLX text output", len(embedded))
    seen: set[str] = set()
    for block in blocks:
        while block["id"] in seen:
            block["id"] += "_"
        seen.add(block["id"])
    return blocks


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


def anthropic_message_response(openai_data: dict, model: str, single: bool = False) -> dict:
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

    content += tool_use_blocks(message.get("tool_calls") or [], embedded, single, choice.get("finish_reason"))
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


def sse_json(line: str) -> dict | None:
    """The JSON object of an OpenAI SSE `data:` line; None for anything else."""
    if not line.startswith("data:"):
        return None
    try:
        chunk = json.loads(line[5:])
    except ValueError:      # includes [DONE]
        return None
    return chunk if isinstance(chunk, dict) else None


def aggregate_openai_stream(raw: str) -> dict:
    """Fold an OpenAI SSE stream ('data: {...}' lines) into one chat.completion
    dict, in case an upstream streams although we asked stream=false."""
    msg: dict = {"content": "", "reasoning_content": ""}
    calls: list[dict] = []
    out: dict = {}
    finish = None
    for line in raw.splitlines():
        chunk = sse_json(line)
        if chunk is None:
            continue
        if chunk.get("error"):
            raise UpstreamError(upstream_error_message(json.dumps(chunk)))
        out.setdefault("id", chunk.get("id"))
        if chunk.get("usage"):
            out["usage"] = chunk["usage"]
        choice = openai_first_choice(chunk)
        finish = choice.get("finish_reason") or finish
        delta = choice.get("delta") or {}
        msg["content"] += delta.get("content") or ""
        msg["reasoning_content"] += openai_reasoning(delta)
        add_tool_deltas(calls, delta.get("tool_calls"))
    if calls:
        msg["tool_calls"] = calls
    out["choices"] = [{"message": msg, "finish_reason": finish}]
    return out


def sse(event: str, data: dict) -> bytes:
    # "replace": a lone surrogate (emoji split by the upstream) must not kill the stream
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8", "replace")


PING = sse("ping", {"type": "ping"})


def sse_message_start(msg_id: str, model: str, usage: dict | None = None) -> bytes:
    return sse("message_start", {"type": "message_start", "message": {
        "id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": usage or {"input_tokens": 0, "output_tokens": 0}}})


def sse_message_end(stop_reason: str, usage: dict, stop_sequence: Any = None) -> bytes:
    return sse("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": stop_sequence},
        "usage": usage}) + sse("message_stop", {"type": "message_stop"})


def sse_block_start(idx: int, block: dict) -> bytes:
    return sse("content_block_start", {"type": "content_block_start", "index": idx,
                                       "content_block": block})


def sse_block_delta(idx: int, delta: dict) -> bytes:
    return sse("content_block_delta", {"type": "content_block_delta", "index": idx,
                                       "delta": delta})


def sse_block_stop(idx: int) -> bytes:
    return sse("content_block_stop", {"type": "content_block_stop", "index": idx})


def block_sse_events(idx: int, block: dict) -> Iterator[bytes]:
    """start / delta(s) / stop events of one complete content block."""
    start = dict(block)
    btype = start.get("type")
    deltas: list[dict] = []
    if btype == "text":
        text = start.get("text") or ""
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
    yield sse_block_start(idx, start)
    for delta in deltas:
        yield sse_block_delta(idx, delta)
    yield sse_block_stop(idx)


def message_sse_events(message: dict) -> Iterator[bytes]:
    """Synthesize the Anthropic SSE event sequence for a complete message."""
    yield sse_message_start(message.get("id") or "msg_local", message.get("model") or "local",
                            message.get("usage"))
    for idx, block in enumerate(message.get("content") or []):
        yield from block_sse_events(idx, block)
    yield sse_message_end(message.get("stop_reason") or "end_turn",
                          {"output_tokens": (message.get("usage") or {}).get("output_tokens", 0)},
                          message.get("stop_sequence"))


# --- live stream: OpenAI chunks -> Anthropic events ----------------------- #
TOOL_MARK = "[tool_use]"


def held_from(text: str) -> int:
    """Where the tail that must wait for the next chunk begins: a possible start of
    TOOL_MARK and the blanks before it. / Inizio della coda che aspetta il chunk dopo."""
    part = next((n for n in range(len(TOOL_MARK) - 1, 0, -1) if text.endswith(TOOL_MARK[:n])), 0)
    return len(text[:len(text) - part].rstrip())


class UpstreamError(Exception):
    """The upstream failed; status 502 if it had already answered 200.
    Errore dell'upstream; 502 se aveva gia' risposto 200."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class StreamTranslator:
    """Incremental twin of `anthropic_message_response` + `message_sse_events`.
    `feed()` takes one OpenAI chunk, `finish()` closes the message; both return the
    Anthropic SSE bytes to send. Thinking and text go out as they arrive. Tool calls
    go out at the end, whole: their arguments get the same parsing as the non-stream
    path, they stay after the text, and a stream cut halfway never runs half a call.
    Gemello incrementale della traduzione intera: ragionamento e testo escono subito,
    le tool call alla fine e complete (uno stream troncato non ne esegue mai mezza)."""

    def __init__(self, model: str, single: bool = False):
        self.model = model
        self.single = single     # disable_parallel_tool_use
        self.idx = -1            # index of the last block opened / ultimo blocco aperto
        self.open = ""           # type of the open block, "" if none
        self.answered = False    # a text or tool_use block exists
        self.started = False
        self.held = ""           # text not sent yet (see _text)
        self.marked = False      # `held` contains TOOL_MARK: wait for the end
        self.recover = True      # False once a TOOL_MARK turned out to be plain text
        self.calls: list[dict] = []
        self.finish_reason: Any = None
        self.usage: dict = {}
        self.chars = 0           # output size, for the estimate if usage is missing

    def start(self) -> bytes:
        if self.started:
            return b""
        self.started = True
        # unique id: Claude Code merges messages that share one
        return sse_message_start(f"msg_{uuid.uuid4().hex}", self.model)

    def feed(self, chunk: dict) -> bytes:
        if chunk.get("error"):
            raise UpstreamError(upstream_error_message(json.dumps(chunk)))
        out = self.start()
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        choice = openai_first_choice(chunk)
        self.finish_reason = choice.get("finish_reason") or self.finish_reason
        delta = choice.get("delta") or {}
        reasoning, text = openai_reasoning(delta), delta.get("content")
        if reasoning:
            self.chars += len(reasoning)
            if not self.marked:
                out += self._flush()
            out += self._delta("thinking", reasoning)
        if isinstance(text, str) and text:
            self.chars += len(text)
            out += self._text(text)
        add_tool_deltas(self.calls, delta.get("tool_calls"))
        return out

    def finish(self, prompt_chars: int = 0) -> bytes:
        """Close the message. `prompt_chars` is used only if the upstream sent no usage."""
        out, embedded = self.start(), []
        if self.marked:
            self.held, embedded = extract_text_tool_uses(self.held)
            if embedded and self.held and self.open == "text":
                self.held = "\n" + self.held     # text after the call: not glued to the text before
        out += self._flush() + self._close()
        blocks = tool_use_blocks(self.calls, embedded, self.single, self.finish_reason)
        if self.finish_reason == "tool_calls" and not blocks:
            log.warning("l'upstream ha scartato una tool call malformata")
        for block in blocks or ([] if self.answered else [text_block("")]):
            self.idx += 1
            out += b"".join(block_sse_events(self.idx, block))
        chars = self.chars + sum(len(c["function"]["arguments"]) for c in self.calls)
        return out + sse_message_end(stop_reason_for(self.finish_reason, bool(blocks)), {
            "input_tokens": int(self.usage.get("prompt_tokens") or prompt_chars // 4),
            "output_tokens": int(self.usage.get("completion_tokens") or chars // 4)})

    def _text(self, text: str) -> bytes:
        """Send text, holding back only what could belong to a tool call written as
        text ('[tool_use]\\n{json}'): a marker possibly split across chunks and the
        blanks before it. Trattiene solo cio' che puo' essere una tool call testuale."""
        self.held += text
        if not self.recover:
            return self._flush()
        if not self.marked:
            at = self.held.find(TOOL_MARK)
            if at < 0:
                at = held_from(self.held)
                ready, self.held = self.held[:at], self.held[at:]
                return self._delta("text", ready)
            self.marked = True
            ready = self.held[:at].rstrip()
            self.held = self.held[len(ready):]
            out = self._delta("text", ready)
        else:
            out = b""
        # not followed by a JSON object: it was plain text (same rule as
        # extract_text_tool_uses: the first bad marker ends the recovery)
        after = self.held.partition(TOOL_MARK)[2].lstrip()[:1]
        if after and after != "{":
            self.marked = self.recover = False
            out += self._flush()
        return out

    def _flush(self) -> bytes:
        """Send the held text; blanks alone do not open a block."""
        text, self.held = self.held, ""
        return self._delta("text", text) if text.strip() or self.open == "text" else b""

    def _delta(self, btype: str, text: str) -> bytes:
        """Send a delta of a text/thinking block, switching block if needed."""
        if not text:
            return b""
        out = b""
        if self.open != btype:
            out = self._close()
            self.idx += 1
            self.open = btype
            self.answered = self.answered or btype == "text"
            block = text_block("") if btype == "text" else {"type": btype, btype: "", "signature": ""}
            out += sse_block_start(self.idx, block)
        return out + sse_block_delta(self.idx, {"type": f"{btype}_delta", btype: text})

    def _close(self) -> bytes:
        if not self.open:
            return b""
        out = b""
        if self.open == "thinking":
            out = sse_block_delta(self.idx, {"type": "signature_delta", "signature": ""})
        self.open = ""
        return out + sse_block_stop(self.idx)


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


IMAGE_CHARS = 6000      # an image counts as ~1500 tokens, whatever its base64 size


def base64_chars(node: Any) -> int:
    """Characters to leave out of an estimate: base64 data beyond IMAGE_CHARS each."""
    if isinstance(node, list):
        return sum(base64_chars(item) for item in node)
    if not isinstance(node, dict):
        return 0
    if node.get("type") == "base64" and isinstance(node.get("data"), str):
        return max(0, len(node["data"]) - IMAGE_CHARS)
    return sum(base64_chars(value) for value in node.values())


def prompt_chars(body: dict) -> int:
    return len(json.dumps(body, ensure_ascii=False)) - base64_chars(body)


def estimate_tokens(body: dict) -> int:
    """Rough count (~4 chars/token) for /v1/messages/count_tokens in openai mode."""
    return max(1, prompt_chars(body) // 4)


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


async def open_sse(request: web.Request) -> web.StreamResponse:
    resp = web.StreamResponse(status=200, headers={
        "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache"})
    await resp.prepare(request)
    return resp


async def send_message(request: web.Request, message: dict, stream: bool) -> web.StreamResponse:
    """Answer with a complete Anthropic message, as JSON or as an SSE stream."""
    if not stream:
        return web.json_response(message)
    resp = await open_sse(request)
    for event in message_sse_events(message):
        await resp.write(event)
    await resp.write_eof()
    return resp


# Images and native tool calls depend on the upstream and on its chat template. The
# proxy sends them, and if the request is rejected it sends it again in the plain form.
# The outcome depends only on (upstream, history), so the prefix the model sees never
# switches form halfway through a chat. "No images at all" is remembered, to spare the
# failed attempt: when the entry expires a new attempt ends the same way, unless the
# server changed model (and then its cache is empty anyway). If only some images are
# unreadable (e.g. an unsupported format) those alone are left out, for good.
# Immagini e tool nativi dipendono dal backend: se rifiuta la richiesta, la si rimanda
# in forma semplice. L'esito dipende solo da backend e storico: il prefisso non cambia
# forma a meta' chat. Si ricordano "questo backend non accetta immagini" e le singole
# immagini illeggibili, che restano fuori senza togliere le altre.
NO_IMAGES_TTL = 300.0
_NO_IMAGES: dict[str, float] = {}       # target -> time of the refusal
_BAD_IMAGES: set[tuple[str, int]] = set()   # (target, hash) of unreadable images
IMAGE_ERR = re.compile(r"image|vision|multi-?modal|mmproj|mtmd|content type", re.I)
NO_IMAGE_ERR = re.compile(r"only '?text'? content type|mmproj|not a multi-?modal|"
                          r"(?:image|vision|multi-?modal)\b.{0,40}\bnot supported|"
                          r"(?:not|n't) support (?:image|vision|multi-?modal)", re.I)
TOOL_ERR = re.compile(r"templat|jinja|\brole|tool|alternat", re.I)
CONTEXT_ERR = re.compile(r"context|too (?:long|large|many tokens)|exceed", re.I)


def image_lists(messages: list) -> Iterator[list]:
    """The block lists that can hold images: message contents and tool_results."""
    for msg in messages:
        for content in [msg.get("content")] + [b.get("content") for b in blocks_of(msg, "tool_result")]:
            if isinstance(content, list):
                yield content


def image_key(target: str, block: dict) -> tuple[str, int]:
    return target, hash(json.dumps(block.get("source"), sort_keys=True))


def image_keys(target: str, messages: list) -> set[tuple[str, int]]:
    return {image_key(target, b) for blocks in image_lists(messages) for b in blocks if is_image(b)}


def drop_bad_images(target: str, messages: list) -> None:
    for blocks in image_lists(messages) if _BAD_IMAGES else ():
        blocks[:] = [text_block(IMAGE_UNREADABLE) if is_image(b) and image_key(target, b) in _BAD_IMAGES
                     else b for b in blocks]


def common_format(block: dict) -> bool:
    """False for base64 data that is not PNG, JPEG or GIF (llama.cpp cannot read WebP)."""
    src = block.get("source") or {}
    return src.get("type") != "base64" or str(src.get("data")).startswith(("iVBOR", "/9j/", "R0lGOD"))


def drop_unreadable_images(target: str, messages: list, tried: set) -> bool:
    """After a refusal, leave out for good the likely culprits: the images in an uncommon
    format, else those that came after the last answer and were not seen before it.
    False if there are none, or if leaving them out (`tried`, filled here) was not
    enough: then they are not to blame and are cleared."""
    if tried:
        _BAD_IMAGES.difference_update(tried)
        return False
    cut = len(messages) - len(split_turns(messages)[-1][1])
    tried.update({image_key(target, b) for blocks in image_lists(messages) for b in blocks
                  if is_image(b) and not common_format(b)}
                 or image_keys(target, messages[cut:]) - image_keys(target, messages[:cut]))
    _BAD_IMAGES.update(tried)
    drop_bad_images(target, messages)
    return bool(tried)


def form_rejected(status: int, message: str, pattern: re.Pattern) -> bool:
    """True if sending the request in a plainer form can fix this error: not for
    authentication, overload or context size; a 5xx must also name the cause."""
    if status in (401, 403, 408, 429, 503) or CONTEXT_ERR.search(message):
        return False
    return status < 500 or bool(pattern.search(message))


async def handle_messages_openai(request: web.Request, data: dict, target: str):
    """POST /v1/messages in openai mode: translate, call, translate back."""
    try:
        data = transform_body(data, images=True)
        messages = data.get("messages") or []
        if OPENAI_IMAGES:
            drop_bad_images(target, messages)
        images = (OPENAI_IMAGES and any(has_images(m.get("content")) for m in messages)
                  and time.monotonic() - _NO_IMAGES.get(target, -NO_IMAGES_TTL) >= NO_IMAGES_TTL)
        native = OPENAI_TOOLS_NATIVE and any(blocks_of(m, "tool_use") for m in messages)
        payload = build_openai(data, images, native)
    except Exception as exc:
        log.warning("traduzione fallita: %s", exc)
        return error_response(400, f"ccrun proxy: richiesta non traducibile: {exc}")
    tried: set = set()
    while True:
        try:
            return await call_openai(request, data, target, payload)
        except UpstreamError as exc:
            msg = str(exc)
            log.warning("upstream %d: %s", exc.status, msg[:200])
            if images and form_rejected(exc.status, msg, IMAGE_ERR) \
                    and (not native or IMAGE_ERR.search(msg)):
                if NO_IMAGE_ERR.search(msg):
                    _NO_IMAGES[target] = time.monotonic()
                    images = False
                elif not (IMAGE_ERR.search(msg) and drop_unreadable_images(target, messages, tried)):
                    images = False
                log.info("immagini rifiutate da %s: riprovo senza", target)
            elif native and form_rejected(exc.status, msg, TOOL_ERR):
                native = False
                log.info("tool call native rifiutate da %s: riprovo come testo", target)
            else:
                return error_response(exc.status, msg)
        payload = build_openai(data, images, native)


async def call_openai(request: web.Request, data: dict, target: str, payload: dict):
    """One attempt. Raises UpstreamError if the upstream fails before anything was sent
    to the client. / Un tentativo; UpstreamError se fallisce prima di rispondere."""
    model = str(data.get("model") or "local")
    wants_stream, single = payload["stream"], single_tool(data)
    body = json.dumps(payload).encode()
    session: ClientSession = request.app["session"]
    headers = forward_headers(request)
    headers["content-type"] = "application/json"
    url = target + "/v1/chat/completions"
    # Retries only when streaming: there the upstream answers before generating, while
    # a non-stream connection can drop after a whole generation, not to be repeated.
    # Nuovi tentativi solo in streaming: li' l'upstream risponde prima di generare.
    call = (post_ready(session, target, url, body, headers) if wants_stream
            else session.post(url, data=body, headers=headers))
    async with await call as up:
        if up.status >= 400:
            raise UpstreamError(upstream_error_message(await up.read()), up.status)
        if not up.headers.get("content-type", "").startswith("text/event-stream"):
            data_out = await up.json(content_type=None)
        elif wants_stream:
            return await stream_translated(request, up, StreamTranslator(model, single), prompt_chars(data))
        else:
            data_out = aggregate_openai_stream((await up.read()).decode(errors="replace"))
    return await send_message(request, anthropic_message_response(data_out, model, single), wants_stream)


async def stream_translated(request: web.Request, up, tr: StreamTranslator, chars: int):
    """Translate an OpenAI SSE response while it arrives. The client's response opens
    with the first chunk (or prefill keepalive): a failure before that is an UpstreamError
    for the caller, after it an SSE `error` event. Leaving this function closes the upstream
    connection, which is what stops the generation if the client is gone.
    Traduce lo stream mentre arriva; se il client sparisce chiude l'upstream, che cosi'
    smette di generare."""
    resp: web.StreamResponse | None = None
    buf = b""
    done = False
    last_write = time.monotonic()
    try:
        while not done:
            out, error = b"", None
            try:
                data = await asyncio.wait_for(up.content.readany(), IDLE_POLL)
            except asyncio.TimeoutError:             # before OSError, its parent class
                data = None
            except (ClientError, OSError) as exc:
                if tr.finish_reason is None:
                    raise UpstreamError(f"stream dell'upstream interrotto: {exc}") from exc
                data = b""                           # the answer was already complete
            if data is None:
                if request.transport is None or request.transport.is_closing():
                    raise ConnectionResetError
                if resp is not None and time.monotonic() - last_write >= PING_EVERY:
                    out = PING
            else:
                # lines are split as bytes: a UTF-8 character cut between two reads is safe
                *lines, buf = (buf + data).split(b"\n") if data else (buf, b"")
                try:
                    for raw in lines:
                        line = raw.decode(errors="replace").strip()
                        if line.startswith(":"):                 # prefill keepalive
                            out += tr.start() + PING
                        elif line.startswith("data:") and line[5:].strip() == "[DONE]":
                            done = True
                            break
                        else:
                            chunk = sse_json(line)
                            out += tr.feed(chunk) if chunk is not None else b""
                    # some servers never send finish_reason: [DONE] is enough for text,
                    # not to run a tool call that may be cut
                    if tr.finish_reason is None and ((done and tr.calls) or (not data and not done)):
                        raise UpstreamError("l'upstream ha chiuso lo stream prima della fine")
                    if done or not data:
                        done = True
                        out += tr.finish(chars)
                except Exception as exc:     # raised below, after sending what came before it
                    error = exc
            if out:
                resp = resp or await open_sse(request)
                await resp.write(out)
                last_write = time.monotonic()
            if error is not None:
                raise error
        await resp.write_eof()
        return resp
    except ConnectionResetError:           # only the writes to the client raise it here
        log.info("client disconnesso: generazione interrotta")
        return resp or web.Response(status=499)
    except Exception as exc:
        log.warning("streaming fallito: %s", exc)
        if resp is None:
            raise UpstreamError(f"ccrun proxy: {exc}") from exc
        try:
            await resp.write(sse("error", anthropic_error(502, f"ccrun proxy: {exc}")))
            await resp.write_eof()
        except ConnectionResetError:
            pass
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


# In anthropic mode the images of the tool_results (a screenshot opened with Read) are
# kept if the upstream can see them: otherwise the model often made up their content.
# If /props does not answer (model loading) they are sent anyway and a refusal is
# handled, so a passing failure cannot change the prefix halfway through a chat.
# In modalita' anthropic le immagini dei tool_result passano se il modello le vede:
# senza, spesso ne inventava il contenuto. Se /props non risponde si prova lo stesso.
_VISION: dict[str, bool] = {}           # target -> last known answer


def has_tool_images(body: dict) -> bool:
    """True if a tool_result holds images, or documents that may become images."""
    return any(isinstance(sub, dict) and sub.get("type") in ("image", "document")
               for msg in body.get("messages") or [] for block in blocks_of(msg, "tool_result")
               if isinstance(block.get("content"), list) for sub in block["content"])


async def upstream_vision(session: ClientSession, target: str) -> bool:
    """True if /props declares `modalities.vision`. Not cached: it is asked only when
    there are images, costs ~1 ms, and the server may have changed model."""
    try:
        async with session.get(target + "/props", timeout=ClientTimeout(total=3)) as r:
            if r.status in (200, 404, 501):         # anything else may be a passing failure
                props = await r.json(content_type=None) if r.status == 200 else None
                modalities = props.get("modalities") if isinstance(props, dict) else None
                _VISION[target] = isinstance(modalities, dict) and modalities.get("vision") is True
    except Exception as exc:
        log.info("/props di %s non letto: %s", target, exc)
    return _VISION.get(target, True)


def tool_results_first(messages: list) -> list:
    """Split a user message mixing tool_results with other blocks: results first, the
    rest in a message of its own. llama.cpp would render the other blocks BEFORE the
    results; Gemma 4's template only looks right after the call, so it silently drops
    the result and the model makes it up. Builds new messages, input untouched.
    Separa i tool_result dal resto (es. la nota <system-reminder>): llama.cpp metterebbe
    il resto PRIMA dei risultati e il template di Gemma 4 li perderebbe senza errori."""
    out: list = []
    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) and msg.get("role") == "user" else None
        if isinstance(content, list):
            results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
            rest = [b for b in content if not (isinstance(b, dict) and b.get("type") == "tool_result")]
            if results and rest:
                out += [{**msg, "content": results}, {**msg, "content": rest}]
                continue
        out.append(msg)
    return out


def native_payload(data: dict) -> bytes:
    """Body for llama-server's /v1/messages. `data` keeps its shape for the retries."""
    messages = data.get("messages")
    if isinstance(messages, list):
        data = {**data, "messages": tool_results_first(messages)}
    return json.dumps(data).encode()


async def handle_messages_native(request: web.Request, data: dict | None,
                                 raw_body: bytes, target: str):
    """POST /v1/messages in anthropic mode: sanitize and forward (streaming kept)."""
    body = raw_body
    session: ClientSession = request.app["session"]
    images, tried = False, set()
    if data is not None:
        try:
            images = has_tool_images(data) and await upstream_vision(session, target)
            data = transform_body(data, images)
            if images:
                drop_bad_images(target, data["messages"])
            if isinstance(data.get("output_config"), dict) and "effort" in data["output_config"]:
                levels, drop = await upstream_effort(session, target)
                note = adapt_effort(data, levels, drop)
                if note:
                    log.info("%s (%s)", note, target)
            body = native_payload(data)
        except Exception as exc:
            log.warning("transform saltato (%s), inoltro grezzo", exc)
            data, images = None, False
    while True:                 # each retry removes something, so it ends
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
            if (data is not None and effort_rejected(up.status, message)
                    and adapt_effort(data, None, drop=True)):
                levels = (_EFFORT_CACHE.get(target) or (0.0, None, False))[1]
                _EFFORT_CACHE[target] = (time.monotonic(), levels, True)
                log.info("effort rifiutato da %s: riprovo senza", target)
            elif images and IMAGE_ERR.search(message) and form_rejected(up.status, message, IMAGE_ERR):
                if NO_IMAGE_ERR.search(message) or not drop_unreadable_images(target, data["messages"], tried):
                    images = False
                    fitted = {k: data[k] for k in ("output_config",) if k in data}
                    data = transform_body(json.loads(raw_body))
                    data.pop("output_config", None)
                    data.update(fitted)             # the effort is already adapted
                log.info("immagini rifiutate da %s: riprovo senza", target)
            else:
                return web.json_response(err, status=up.status)
            body = native_payload(data)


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
                return await send_message(request, loop_msg, bool(data.get("stream")))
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
    # handler_cancellation: with Stop during the prefill nothing has been written yet, so
    # only this drops the upstream request; llama-server would read the whole prompt first.
    # Stop durante il prefill: senza, llama-server legge comunque tutto il prompt.
    web.run_app(make_app(), host="127.0.0.1", port=PORT, print=None, handler_cancellation=True)


if __name__ == "__main__":
    main()
