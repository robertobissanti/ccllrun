#!/usr/bin/env python3
"""ccllrun Studio — web dashboard for the ccllrun stack.

Inspired by Giuseppe Perrotta's DStudio (https://github.com/sk8erboi17/DStudio, BSD-3).

Local server responsibilities:
  - serve the single-page UI (web/index.html)
  - expose /api/status (setup doctor + server health)
  - start/stop the stack through the `ccllrun` script (`servers` / `stop`)
  - read/write ~/.ccllrun/config.json
  - expose ~/.ccllrun/*.log
  - reverse-proxy /v1 to the big llama-server for UI chat and optional LAN
    access, while keeping the engine itself bound to 127.0.0.1

Env:
  STUDIO_PORT  dashboard port (default 8770)
  STUDIO_HOST  bind host (default 127.0.0.1; use 0.0.0.0 for LAN)
  CCLLRUN_BIN  ccllrun script path (default: ../ccllrun relative to this file)
"""

import asyncio
import contextlib
import fcntl
import glob
import html
from html.parser import HTMLParser
import json
import os
import pty
import re
import shutil
import signal
import socket
import struct
import sys
import termios
from urllib.parse import parse_qs, quote_plus, urlparse
from pathlib import Path

from aiohttp import web, ClientSession, ClientTimeout

HERE = Path(__file__).resolve().parent
CC_DIR = Path.home() / ".ccllrun"
CONFIG_FILE = CC_DIR / "config.json"
MCP_FILE = CC_DIR / "mcp_servers.json"

# Finder-launched apps inherit only /usr/bin:/bin. Extend the process PATH before
# resolving any binary; subprocesses inherit it.
os.environ["PATH"] = ":".join(
    ["/opt/homebrew/bin", "/usr/local/bin",
     str(Path.home() / "bin"), str(Path.home() / ".local/bin"),
     os.environ.get("PATH", "")])


def _find_bin(env_var, name, extra):
    cands = [os.environ.get(env_var), shutil.which(name)] + extra
    for c in cands:
        if c and Path(c).is_file():
            return c
    return name


# In the .app bundle the script lives in Resources/ next to server.py; in the
# repository it lives one directory above studio/.
CCLLRUN_BIN = _find_bin("CCLLRUN_BIN", "ccllrun",
                        [str(HERE / "ccllrun"), str(HERE.parent / "ccllrun"), str(Path.home() / "bin/ccllrun")])
CLAUDE_BIN = _find_bin("CLAUDE_BIN", "claude",
                       [str(Path.home() / ".local/bin/claude"), "/opt/homebrew/bin/claude",
                        str(Path.home() / ".claude/local/claude")])
STUDIO_PORT = int(os.environ.get("STUDIO_PORT", "8770"))
STUDIO_PARENT_PID = int(os.environ.get("STUDIO_PARENT_PID", "0") or 0)

DEFAULTS = {
    "big_port": 8001, "small_port": 8002, "proxy_port": 8765,
    "embed_port": 8003, "embed_gguf": "", "model_embed": "embed",
    "embed_batch": 8192, "kb_dir": "",
    "backend": "llama.cpp",
    "model_big": "qwen-big", "model_small": "small-fast",
    "big_gguf": str(Path.home() / ".lmstudio/models/unsloth/Qwen3.6-35B-A3B-GGUF/Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"),
    "small_gguf": str(Path.home() / ".lmstudio/models/ghost-actual/Qwen3.6-9B-Heretic-History-Q4_K_M-GGUF/history-9b-Q4_K_M.gguf"),
    "big_mlx": "",
    "small_mlx": "",
    "mlx_bin": "mlx_lm.server",
    "batch": 2048, "parallel": 1, "cache_reuse": 256,
    "studio_markdown": True,
    "studio_autostart": True,
    "studio_lan_enabled": False,
    "cc_tool_search": False,
    "cc_subagent_small": True,
}

# Nomi dei server MCP per la nota nel system prompt del big (con tool search
# attiva): SOLO i nomi, mai i tool o gli schemi, che devono restare deferred.
# Unione dei server di Studio + i globali di ~/.claude.json (claude -p carica
# entrambi). NB: nota duplicata nello script ccllrun (MCP_NAMES) -- se tocchi
# una, allinea l'altra.
def mcp_server_names():
    names = set(load_mcp_servers().keys())
    try:
        cfg = json.loads((Path.home() / ".claude.json").read_text())
        names |= set((cfg.get("mcpServers") or {}).keys())
    except Exception:
        pass
    return ", ".join(sorted(names))

LOGS = {"big": "llama-big.log", "small": "llama-small.log", "proxy": "proxy.log"}
DOWNLOADS = {}
DOWNLOAD_SEQ = 0


def aug_env():
    """Return the subprocess environment; PATH is already extended globally."""
    return os.environ.copy()


def load_config():
    cfg = dict(DEFAULTS)
    try:
        user = json.loads(CONFIG_FILE.read_text())
        for k, v in user.items():
            cfg[k] = os.path.expanduser(v) if isinstance(v, str) else v
    except FileNotFoundError:
        pass
    except Exception as exc:
        cfg["_config_error"] = str(exc)
    return cfg


def load_mcp_servers():
    """{"mcpServers": {...}} definiti dall'utente in Studio; file a parte
    rispetto a config.json, nessun default da mergiare."""
    try:
        data = json.loads(MCP_FILE.read_text())
        if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
            return data["mcpServers"]
    except Exception:
        pass
    return {}


def validate_mcp_servers(data):
    """Errori bloccanti per il JSON {"mcpServers": {...}} salvato dalla UI."""
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
        return ["atteso un oggetto con chiave \"mcpServers\""]
    errors = []
    for name, srv in data["mcpServers"].items():
        if not isinstance(srv, dict):
            errors.append(f"{name}: la definizione deve essere un oggetto")
            continue
        command, url = srv.get("command"), srv.get("url")
        if not command and not url:
            errors.append(f"{name}: serve \"command\" (locale) oppure \"url\" (remoto)")
        args = srv.get("args")
        if args is not None and (not isinstance(args, list) or not all(isinstance(a, str) for a in args)):
            errors.append(f"{name}: \"args\" deve essere una lista di stringhe")
        env = srv.get("env")
        if env is not None and (not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values())):
            errors.append(f"{name}: \"env\" deve essere un oggetto di stringhe")
    return errors


def studio_bind_host():
    env_host = os.environ.get("STUDIO_HOST")
    if env_host:
        return env_host
    return "0.0.0.0" if load_config().get("studio_lan_enabled") else "127.0.0.1"


STUDIO_HOST = studio_bind_host()


def lan_address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return ""


async def http_json(url, timeout=2):
    try:
        async with ClientSession(timeout=ClientTimeout(total=timeout)) as s:
            async with s.get(url) as r:
                if r.status != 200:
                    return None
                return await r.json(content_type=None)
    except Exception:
        return None


def pid_alive(pidfile):
    try:
        pid = int((CC_DIR / pidfile).read_text().strip())
        os.kill(pid, 0)
        return pid
    except Exception:
        return None


# ---------------------------------------------------------------- /api/status
async def api_status(request):
    cfg = load_config()
    backend = cfg.get("backend", "llama.cpp")
    big_gguf = cfg.get("big_gguf", "")
    small_gguf = cfg.get("small_gguf", "")
    big_mlx = cfg.get("big_mlx", "")
    small_mlx = cfg.get("small_mlx", "")
    mmproj = cfg.get("mmproj") or ""
    if not mmproj and big_gguf:
        found = sorted(glob.glob(str(Path(big_gguf).parent / "mmproj-*.gguf")))
        mmproj = found[0] if found else ""

    # setup doctor — ogni check: ok / warn / fail + hint per sistemarlo
    def check(ok, label, detail, hint="", warn=False, action=None):
        return {"ok": bool(ok), "warn": bool(warn and not ok), "label": label,
                "detail": detail, "hint": "" if ok else hint, "action": action or {}}

    settings_ok = False
    try:
        settings_ok = "CLAUDE_CODE_ATTRIBUTION_HEADER" in (Path.home() / ".claude/settings.json").read_text()
    except Exception:
        pass

    # un GGUF di embedding in big/small manderebbe la chat in loop: rilevalo
    big_emb = gguf_is_embedding(big_gguf) if backend == "llama.cpp" else ""
    small_emb = gguf_is_embedding(small_gguf) if backend == "llama.cpp" else ""
    embed_gguf = cfg.get("embed_gguf") or ""

    doctor = [
        check(backend == "llama.cpp" or backend == "mlx-lm", "backend", backend,
              "usa llama.cpp oppure mlx-lm", action={"kind": "config", "label": "Apri Impostazioni"}),
        check(backend != "llama.cpp" or shutil.which("llama-server"), "llama-server", shutil.which("llama-server") or "non trovato nel PATH",
              "brew install llama.cpp", action={"kind": "copy", "label": "Copia install", "value": "brew install llama.cpp"}),
        check(backend != "mlx-lm" or shutil.which(str(cfg.get("mlx_bin") or "mlx_lm.server")), "mlx-lm server", shutil.which(str(cfg.get("mlx_bin") or "mlx_lm.server")) or "non trovato nel PATH",
              "pip install mlx-lm", warn=backend != "mlx-lm", action={"kind": "copy", "label": "Copia install", "value": "pip install mlx-lm"}),
        check(shutil.which("claude"), "Claude Code", shutil.which("claude") or "non trovato nel PATH",
              "npm install -g @anthropic-ai/claude-code", action={"kind": "copy", "label": "Copia install", "value": "npm install -g @anthropic-ai/claude-code"}),
        check((CC_DIR / "proxy.py").exists(), "proxy.py", str(CC_DIR / "proxy.py"),
              "copia proxy.py in ~/.ccllrun/", action={"kind": "start", "label": "Avvia stack"}),
        check((CC_DIR / "venv/bin/python").exists(), "venv Python", str(CC_DIR / "venv"),
              "creato automaticamente al primo `ccllrun`", warn=True, action={"kind": "start", "label": "Avvia stack"}),
        check(Path(CCLLRUN_BIN).is_file(), "script ccllrun", CCLLRUN_BIN,
              "imposta CCLLRUN_BIN o reinstalla lo script"),
        check(backend != "llama.cpp" or (big_gguf and Path(big_gguf).is_file() and str(big_gguf).lower().endswith(".gguf") and not big_emb), "GGUF big", (big_emb and f"{big_gguf} — {big_emb}") or big_gguf or "non configurato",
              big_emb and "scegli un modello generativo per big_gguf" or "imposta big_gguf in config.json", action={"kind": "config", "label": "Apri Impostazioni"}),
        check(backend != "llama.cpp" or (small_gguf and Path(small_gguf).is_file() and str(small_gguf).lower().endswith(".gguf") and not small_emb), "GGUF small", (small_emb and f"{small_gguf} — {small_emb}") or small_gguf or "non configurato",
              small_emb and "scegli un modello generativo per small_gguf (l'embedding va in embed_gguf)" or "opzionale: small_gguf in config.json (o no_small: true)", warn=not small_emb, action={"kind": "config", "label": "Apri Impostazioni"}),
        check(backend != "mlx-lm" or looks_like_mlx_dir(big_mlx), "MLX big", big_mlx or "non configurato",
              mlx_dir_error(big_mlx) or "imposta big_mlx alla cartella del modello MLX", action={"kind": "config", "label": "Apri Impostazioni"}),
        check(backend != "mlx-lm" or not small_mlx or looks_like_mlx_dir(small_mlx), "MLX small", small_mlx or "non configurato",
              mlx_dir_error(small_mlx) or "opzionale: small_mlx alla cartella del modello MLX", warn=True, action={"kind": "config", "label": "Apri Impostazioni"}),
        check(mmproj and Path(mmproj).is_file(), "mmproj (visione)", mmproj or "non trovato",
              "opzionale: scarica mmproj-*.gguf accanto al GGUF big", warn=True, action={"kind": "config", "label": "Apri Impostazioni"}),
        check(CONFIG_FILE.exists() and "_config_error" not in cfg, "config.json",
              cfg.get("_config_error") or str(CONFIG_FILE),
              "crea ~/.ccllrun/config.json (vedi config.example.json)", warn=not CONFIG_FILE.exists(), action={"kind": "config", "label": "Apri Impostazioni"}),
        check(settings_ok, "settings Claude Code", "CLAUDE_CODE_ATTRIBUTION_HEADER",
              'aggiungi {"env":{"CLAUDE_CODE_ATTRIBUTION_HEADER":"0"}} in ~/.claude/settings.json', warn=True,
              action={"kind": "copy", "label": "Copia JSON", "value": '{"env":{"CLAUDE_CODE_ATTRIBUTION_HEADER":"0"}}'}),
    ]

    big_port, small_port, proxy_port = (int(cfg.get(k, DEFAULTS[k])) for k in ("big_port", "small_port", "proxy_port"))
    small_props = None
    if backend == "mlx-lm":
        big_health, big_props = await asyncio.gather(
            http_json(f"http://127.0.0.1:{big_port}/v1/models"),
            asyncio.sleep(0, result=None),
        )
        small_health = await http_json(f"http://127.0.0.1:{small_port}/v1/models")
    else:
        big_health, big_props = await asyncio.gather(
            http_json(f"http://127.0.0.1:{big_port}/health"),
            http_json(f"http://127.0.0.1:{big_port}/props"),
        )
        small_health, small_props = await asyncio.gather(
            http_json(f"http://127.0.0.1:{small_port}/health"),
            http_json(f"http://127.0.0.1:{small_port}/props"),
        )
    proxy_up = await http_json(f"http://127.0.0.1:{proxy_port}/v1/models") is not None

    embed_port = int(cfg.get("embed_port", DEFAULTS["embed_port"]))
    embed_health = None
    if backend == "llama.cpp" and embed_gguf:
        embed_health = await http_json(f"http://127.0.0.1:{embed_port}/health")

    servers = {
        "big": {"up": big_health is not None, "port": big_port, "alias": cfg.get("model_big"),
                "pid": pid_alive("llama-big.pid"),
                "ctx": (big_props or {}).get("default_generation_settings", {}).get("n_ctx"),
                "model_path": (big_props or {}).get("model_path") or (big_mlx if backend == "mlx-lm" else big_gguf)},
        "small": {"up": small_health is not None, "port": small_port, "alias": cfg.get("model_small"),
                  "pid": pid_alive("llama-small.pid"),
                  "ctx": (small_props or {}).get("default_generation_settings", {}).get("n_ctx"),
                  "batch": (sb := cfg.get("batch_small") or cfg.get("batch", DEFAULTS.get("batch"))),
                  "ubatch": cfg.get("ubatch_small") or sb,
                  "parallel": cfg.get("parallel_small") or cfg.get("parallel", DEFAULTS.get("parallel")),
                  "cache_reuse": cfg.get("cache_reuse_small") or cfg.get("cache_reuse", DEFAULTS.get("cache_reuse")),
                  "model_path": (small_props or {}).get("model_path") or (small_mlx if backend == "mlx-lm" else small_gguf)},
        "proxy": {"up": proxy_up, "port": proxy_port, "pid": pid_alive("proxy.pid")},
    }
    if backend == "llama.cpp" and embed_gguf:
        servers["embed"] = {"up": embed_health is not None, "port": embed_port,
                            "alias": cfg.get("model_embed", DEFAULTS["model_embed"]),
                            "pid": pid_alive("llama-embed.pid"), "model_path": embed_gguf}
    return web.json_response({"doctor": doctor, "servers": servers, "config": cfg,
                              "studio": {"host": STUDIO_HOST, "port": STUDIO_PORT,
                                         "lan_enabled": STUDIO_HOST == "0.0.0.0",
                                         "lan_address": lan_address(),
                                         "action": action_snapshot()}})


# ----------------------------------------------------- start/stop dello stack
def require_csrf(request):
    if request.headers.get("X-Requested-With") != "ccllrun-studio":
        raise web.HTTPForbidden(text="missing X-Requested-With header")


START_LOCK = asyncio.Lock()
SERVER_ACTION = {"kind": None, "running": False, "output": "", "ok": None}
ACTION_LOCK_FILE = CC_DIR / "studio-action.lock"


async def kill_proc_group(proc, grace=5):
    """Termina il processo e tutto il suo process group (SIGTERM, poi SIGKILL).

    Grazie a start_new_session=True il bash e i llama-server lanciati con nohup
    condividono lo stesso pgid, quindi killpg li raggiunge tutti.
    """
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        await proc.wait()


async def run_ccllrun(*args, timeout=None, idle_timeout=None, on_line=None):
    """Esegue `ccllrun <args>` e ritorna (returncode, stdout).

    - timeout: tetto sulla durata totale (per azioni brevi tipo `stop`).
    - idle_timeout: tetto sull'INATTIVITA' — il comando puo' durare quanto vuole
      finche' produce output (heartbeat di wait_health nel launcher); N secondi
      di silenzio = processo bloccato. Adatto a `servers`, dove il caricamento
      di un modello grande non ha una durata prevedibile.
    - on_line: callback chiamata a ogni riga di stdout (progresso live in UI).
    Su timeout ritorna code 124. Se il task viene cancellato (endpoint
    /api/cancel), il process group viene comunque terminato prima di rilanciare.
    """
    proc = await asyncio.create_subprocess_exec(
        "bash", CCLLRUN_BIN, *args, env=aug_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True)
    lines = []
    try:
        if idle_timeout is not None:
            # Lettura in streaming: il timeout riparte a ogni riga.
            while True:
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=idle_timeout)
                except asyncio.TimeoutError:
                    await kill_proc_group(proc)
                    lines.append(f"[ccllrun Studio] nessuna attivita' per {idle_timeout}s, comando interrotto".encode())
                    return 124, b"\n".join(lines)
                if not raw:
                    break
                lines.append(raw.rstrip(b"\n"))
                if on_line:
                    on_line(raw.decode(errors="replace").rstrip("\n"))
            await proc.wait()
            return proc.returncode, b"\n".join(lines)
        if timeout is None:
            out, _ = await proc.communicate()
            return proc.returncode, out
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            await kill_proc_group(proc)
            return 124, b"\n[ccllrun Studio] timeout comando"
        return proc.returncode, out
    except asyncio.CancelledError:
        # Annullamento esplicito: senza questo kill il bash resterebbe orfano.
        await kill_proc_group(proc, grace=3)
        raise


def action_snapshot():
    return dict(SERVER_ACTION)


async def run_server_action(kind, steps):
    global STACK_STARTED_BY_STUDIO
    initial = {"start": "avvio in corso...", "stop": "arresto in corso...",
               "restart": "riavvio in corso..."}.get(kind, "azione in corso...")
    SERVER_ACTION.update({"kind": kind, "running": True, "output": initial, "ok": None})
    ok = True
    output = [initial]
    lock_fh = None
    try:
        CC_DIR.mkdir(exist_ok=True)
        lock_fh = open(ACTION_LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            ok = False
            output.append("[ccllrun Studio] un'altra azione sui server e' gia' in corso")
            return
        async with START_LOCK:
            for args, opts in steps:
                # Le righe di stdout arrivano in streaming: la UI (polling di
                # /api/status) mostra il progresso reale del caricamento.
                def on_line(line, _out=output):
                    if line.strip():
                        _out.append(line)
                        SERVER_ACTION.update({"output": "\n".join(_out)})
                code, out = await run_ccllrun(*args, on_line=on_line, **opts)
                if not opts.get("idle_timeout"):
                    text = out.decode(errors="replace").strip()
                    if text:
                        output.append(text)
                SERVER_ACTION.update({"output": "\n".join(output)})
                if code != 0:
                    ok = False
                    if code == 124 and args[0] == "servers":
                        # Avvio interrotto per inattivita': ferma tutto per non
                        # lasciare llama-server orfani e porte occupate.
                        await run_ccllrun("stop", timeout=20)
                        output.append("[ccllrun Studio] pulizia dopo il timeout: server fermati")
                        SERVER_ACTION.update({"output": "\n".join(output)})
                    break
        if ok:
            if kind in ("start", "restart"):
                STACK_STARTED_BY_STUDIO = True
            elif kind == "stop":
                STACK_STARTED_BY_STUDIO = False
    except asyncio.CancelledError:
        ok = False
        output.append("[ccllrun Studio] azione annullata")
        raise
    except Exception as exc:
        ok = False
        output.append(f"[ccllrun Studio] errore: {exc}")
    finally:
        if lock_fh:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass
        SERVER_ACTION.update({"kind": kind, "running": False,
                              "output": "\n".join(output), "ok": ok})


# Step standard: l'avvio usa idle_timeout (nessun tetto sulla durata totale,
# vedi run_ccllrun), lo stop un timeout secco perche' e' un'azione breve.
STEP_SERVERS = (("servers",), {"idle_timeout": 90})
STEP_STOP = (("stop",), {"timeout": 20})

CURRENT_ACTION_TASK = None  # task asyncio dell'azione in corso, per /api/cancel


def start_server_action(kind, steps):
    global CURRENT_ACTION_TASK
    if SERVER_ACTION.get("running"):
        return False
    CURRENT_ACTION_TASK = asyncio.create_task(run_server_action(kind, steps))
    return True


async def api_start(request):
    require_csrf(request)
    if not Path(CCLLRUN_BIN).is_file():
        return web.json_response({"ok": False, "error": f"script non trovato: {CCLLRUN_BIN}"}, status=500)
    started = start_server_action("start", [STEP_SERVERS])
    return web.json_response({"ok": True, "accepted": started,
                              "output": "avvio gia' in corso" if not started else "avvio avviato"})


async def api_stop(request):
    require_csrf(request)
    if not Path(CCLLRUN_BIN).is_file():
        return web.json_response({"ok": False, "error": f"script non trovato: {CCLLRUN_BIN}"}, status=500)
    started = start_server_action("stop", [STEP_STOP])
    return web.json_response({"ok": True, "accepted": started,
                              "output": "azione gia' in corso" if not started else "arresto avviato"})


async def api_restart(request):
    require_csrf(request)
    if not Path(CCLLRUN_BIN).is_file():
        return web.json_response({"ok": False, "error": f"script non trovato: {CCLLRUN_BIN}"}, status=500)
    started = start_server_action("restart", [STEP_STOP, STEP_SERVERS])
    return web.json_response({"ok": True, "accepted": started,
                              "output": "azione gia' in corso" if not started else "riavvio avviato"})


async def api_cancel(request):
    """Annulla l'avvio/riavvio in corso: cancella il task (run_ccllrun uccide
    il process group del bash) e poi esegue `ccllrun stop` per pulire pid file
    e porte. Uno stop in corso non si annulla."""
    require_csrf(request)
    task = CURRENT_ACTION_TASK
    if not SERVER_ACTION.get("running") or task is None or task.done():
        return web.json_response({"ok": True, "output": "nessuna azione da annullare"})
    if SERVER_ACTION.get("kind") == "stop":
        return web.json_response({"ok": False, "output": "un arresto non si puo' annullare"}, status=409)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    code, out = await run_ccllrun("stop", timeout=20)
    msg = SERVER_ACTION.get("output", "") + "\n[ccllrun Studio] avvio annullato, server fermati"
    SERVER_ACTION.update({"running": False, "ok": False, "output": msg.strip()})
    return web.json_response({"ok": code == 0, "output": "avvio annullato, server fermati"})


async def api_relaunch(request):
    """Riavvia il solo processo server con os.execv: il PID non cambia (il
    wrapper nativo non se ne accorge), i socket si chiudono all'exec (CLOEXEC)
    e la nuova istanza rilegge la config — e' cosi' che il toggle LAN cambia
    bind senza chiudere l'app. Lo stack llama resta attivo: l'autostart lo
    trova gia' coerente e non ricarica i modelli."""
    require_csrf(request)
    loop = asyncio.get_event_loop()
    # Piccolo ritardo per consegnare la risposta HTTP prima dell'exec.
    loop.call_later(0.4, os.execv, sys.executable,
                    [sys.executable, os.path.abspath(__file__)])
    return web.json_response({"ok": True, "output": "riavvio di Studio in corso..."})


async def api_launch(request):
    """Apre Claude Code (ccllrun) in Terminal.app nella cartella di lavoro scelta."""
    require_csrf(request)
    data = await request.json()
    cwd = os.path.expanduser((data.get("cwd") or "").strip())
    if not cwd or not Path(cwd).is_dir():
        return web.json_response({"ok": False, "error": f"cartella non valida: {cwd or '(vuota)'}"}, status=400)
    add_dirs = []
    for d in data.get("add_dirs") or []:
        d = os.path.expanduser(str(d).strip())
        if not d or not Path(d).is_dir():
            return web.json_response({"ok": False, "error": f"cartella non valida: {d}"}, status=400)
        add_dirs.append(d)
    # quoting shell con shlex (un path con $ o ` dentro doppie virgolette espanderebbe),
    # poi escaping come stringa AppleScript ("\ e " vanno protetti)
    import shlex
    extra = "".join(" --add-dir " + shlex.quote(d) for d in add_dirs)
    shell_cmd = f"cd {shlex.quote(cwd)} && {shlex.quote(CCLLRUN_BIN)}{extra}"
    as_cmd = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
    proc = await asyncio.create_subprocess_exec(
        "osascript",
        "-e", f'tell application "Terminal" to do script "{as_cmd}"',
        "-e", 'tell application "Terminal" to activate',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    return web.json_response({"ok": proc.returncode == 0,
                              "output": out.decode(errors="replace").strip()})


# ---------------------------------------- chat = Claude Code headless
# Ogni messaggio della chat esegue `claude -p --output-format stream-json`
# nella cartella della sessione, puntato allo stack locale via proxy: la chat
# È Claude Code (stessi tool, stessi permessi), non un surrogato.

CLAUDE_SEM = asyncio.Semaphore(3)   # max processi claude simultanei dall'API

# ENABLE_TOOL_SEARCH si comporta come opzione DI AVVIO: ogni turno e' un nuovo
# processo `claude -p`, ma cambiarla a meta' di una conversazione --resume
# mescolerebbe due stati (le richieste con tool_reference gia' in volo si
# romperebbero). Congeliamo quindi il valore alla prima richiesta della sessione.
SESSION_TOOL_SEARCH = {}            # session_id -> bool (valore al primo turno)

# ------------------------------------------- approvazioni interattive (permtool)
# In headless non c'e' il prompt di Claude Code: `--permission-prompt-tool`
# fa passare ogni richiesta di permesso da permtool.py (MCP) -> /api/perm/ask.
# La richiesta resta qui in attesa finche' la GUI risponde via /api/perm/reply.
PERM_PENDING = {}    # id -> {"event": asyncio.Event, "reply": dict|None, "info": dict}
PERM_SEQ = 0


async def api_perm_ask(request):
    # chiamata da permtool.py (localhost), non dalla GUI: niente CSRF
    global PERM_SEQ
    data = await request.json()
    PERM_SEQ += 1
    pid = str(PERM_SEQ)
    # il token lega la richiesta al turno di chat che l'ha generata: solo il
    # client che ha lanciato quel turno la vede e puo' rispondere (senza,
    # ogni client in LAN vedrebbe e potrebbe approvare le card di tutti)
    entry = {"event": asyncio.Event(), "reply": None,
             "token": data.get("token") or "",
             "info": {"id": pid, "tool_name": data.get("tool_name") or "",
                      "input": data.get("input") or {}, "cwd": data.get("cwd") or ""}}
    PERM_PENDING[pid] = entry
    try:
        await asyncio.wait_for(entry["event"].wait(), timeout=600)
    except asyncio.TimeoutError:
        entry["reply"] = {"behavior": "deny", "message": "nessuna risposta dalla GUI (timeout)"}
    finally:
        PERM_PENDING.pop(pid, None)
    reply = entry["reply"] or {"behavior": "deny", "message": "annullato"}
    if reply.get("behavior") == "allow":
        reply.setdefault("updatedInput", entry["info"]["input"])
    return web.json_response(reply)


async def api_perm_pending(request):
    # solo le richieste del turno del chiamante; le voci senza token (permtool
    # datato) restano visibili a tutti per non bloccare le approvazioni
    token = request.query.get("token", "")
    return web.json_response(
        {"pending": [e["info"] for e in PERM_PENDING.values()
                     if e["reply"] is None and (not e["token"] or e["token"] == token)]})


def add_allow_rule(cwd, rule):
    """Aggiunge una regola permissions.allow in .claude/settings.local.json del progetto."""
    p = Path(cwd) / ".claude" / "settings.local.json"
    try:
        cfg = json.loads(p.read_text())
    except Exception:
        cfg = {}
    allow = cfg.setdefault("permissions", {}).setdefault("allow", [])
    if rule not in allow:
        allow.append(rule)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2) + "\n")
    return rule


async def api_perm_reply(request):
    require_csrf(request)
    data = await request.json()
    entry = PERM_PENDING.get(str(data.get("id")))
    if not entry or entry["reply"] is not None:
        return web.json_response({"ok": False, "error": "richiesta scaduta"}, status=404)
    # gli id sono sequenziali (indovinabili): senza verifica del token un altro
    # client in LAN potrebbe approvare richieste non sue
    if entry["token"] and data.get("token") != entry["token"]:
        return web.json_response({"ok": False, "error": "token non valido"}, status=403)
    saved = ""
    if data.get("behavior") == "allow":
        entry["reply"] = {"behavior": "allow"}
        if data.get("always"):
            info = entry["info"]
            rule = info["tool_name"]
            if rule == "Bash":     # regola sul prefisso: Bash(gcc:*)
                first = str(info["input"].get("command", "")).strip().split(" ")[0]
                rule = f"Bash({first}:*)" if first else "Bash"
            try:
                saved = add_allow_rule(info["cwd"], rule)
            except Exception as exc:
                saved = f"(regola non salvata: {exc})"
    else:
        entry["reply"] = {"behavior": "deny",
                          "message": "L'utente ha negato il permesso da ccllrun Studio."}
    entry["event"].set()
    return web.json_response({"ok": True, "saved_rule": saved})


async def api_claude(request):
    require_csrf(request)
    data = await request.json()
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return web.json_response({"ok": False, "error": "prompt vuoto"}, status=400)
    cwd = os.path.expanduser((data.get("cwd") or "").strip() or str(Path.home()))
    if not Path(cwd).is_dir():
        return web.json_response({"ok": False, "error": f"cartella non valida: {cwd}"}, status=400)
    add_dirs = []
    for d in data.get("add_dirs") or []:
        d = os.path.expanduser(str(d).strip())
        if d and Path(d).is_dir():
            add_dirs.append(d)

    cfg = load_config()
    if await http_json(f"http://127.0.0.1:{cfg['proxy_port']}/v1/models") is None:
        return web.json_response({"ok": False,
            "error": "proxy fermo: avvia i server da Sistema → Stato"}, status=409)

    # tool search: opzione d'avvio congelata per sessione. Il client invia il
    # valore bloccato al primo turno (vive nel suo localStorage); in mancanza,
    # ripieghiamo sul lock lato server per session_id, poi sulla config corrente.
    if "tool_search" in data:
        tool_search = bool(data["tool_search"])
    else:
        sid = data.get("session_id")
        if sid and sid in SESSION_TOOL_SEARCH:
            tool_search = SESSION_TOOL_SEARCH[sid]
        else:
            tool_search = bool(cfg.get("cc_tool_search"))
            if sid:
                SESSION_TOOL_SEARCH[sid] = tool_search

    env = aug_env()
    env.update({
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{cfg['proxy_port']}",
        "ANTHROPIC_AUTH_TOKEN": env.get("ANTHROPIC_AUTH_TOKEN", "sk-local"),
        "ANTHROPIC_MODEL": str(cfg.get("model_big", "qwen-big")),
        "ANTHROPIC_SMALL_FAST_MODEL": str(cfg.get("model_small", "small-fast")),
        "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
        # Soglia di auto-compact: CC hardcoda la finestra a 200k per i modelli
        # non-Anthropic, quindi CLAUDE_CODE_MAX_CONTEXT_TOKENS viene ignorata.
        # L'unica leva efficace e' CLAUDE_CODE_AUTO_COMPACT_WINDOW = min(200k, val).
        # La teniamo sotto a ctx_big per compattare PRIMA dell'OOM Metal.
        # Output basso per lasciare spazio al contesto. Coerente con lo script ccllrun.
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(cfg.get("cc_auto_compact_window", 115000)),
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(cfg.get("cc_max_output_tokens", 32000)),
        # tool search (vedi cc_tool_search/SESSION_TOOL_SEARCH): "1" attiva, ""
        # la disattiva anche se presente nel settings.json globale. Congelata
        # per sessione: un cambio a meta' conversazione non ha effetto.
        "ENABLE_TOOL_SEARCH": "1" if tool_search else "",
    })
    # con tool search attiva i subagent girano sul modello small: il proxy
    # instrada il nome small a UPSTREAM_SMALL, cosi' i sub-task pagano il
    # prefill li' e il big resta leggero. "" = eredita il modello big.
    subagent_model = (str(cfg.get("model_small", "small-fast"))
                      if tool_search and cfg.get("cc_subagent_small", True)
                         and not cfg.get("no_small") else "")
    env["CLAUDE_CODE_SUBAGENT_MODEL"] = subagent_model
    perm_mode = data.get("permission_mode") or "acceptEdits"
    cmd = [CLAUDE_BIN, "-p", "--output-format", "stream-json", "--verbose",
           "--permission-mode", perm_mode]
    # token in tempo reale: --include-partial-messages aggiunge eventi
    # stream_event con i delta (thinking_delta/text_delta). Opt-in dalla GUI
    # (switch "Token live"): aumenta il traffico, quindi solo se richiesto.
    if data.get("partial"):
        cmd += ["--include-partial-messages"]
    # Con tool search attiva, nel system prompt del big vanno i NOMI dei server
    # MCP (gli schemi dei tool restano deferred): il big fa ToolSearch mirati
    # un server alla volta senza frugare nei file di config. La nota vive nel
    # system prompt, rimandato a ogni turno: sopravvive all'auto-compact.
    # Allineata allo script ccllrun.
    if tool_search:
        cmd += ["--append-system-prompt",
                ("Nota ccllrun: i tool MCP sono deferred e non elencati qui. I server "
                 "MCP disponibili sono: " + (mcp_server_names() or "(nessuno)") + ". "
                 "Carica i tool del solo server rilevante con ToolSearch (query "
                 "'+<nome server>'). Non ricostruire l'elenco leggendo file di "
                 "configurazione.")]
    # server MCP dell'utente (configurati in Studio) vanno sempre passati,
    # indipendentemente dalla modalita' di permesso.
    mcp_servers = dict(load_mcp_servers())
    # approvazione interattiva: ogni permesso non coperto dalla modalita' passa
    # dalla card in chat (permtool MCP -> /api/perm/*); inutile in bypass.
    # Il token per-turno compartimenta le card tra i client (vedi api_perm_ask):
    # torna al chiamante nell'header X-Perm-Token della risposta streaming.
    perm_token = ""
    if perm_mode != "bypassPermissions" and (HERE / "permtool.py").is_file():
        perm_token = os.urandom(16).hex()
        mcp_servers["studioperm"] = {
            "command": sys.executable, "args": [str(HERE / "permtool.py")],
            "env": {"STUDIO_PORT": str(STUDIO_PORT), "STUDIO_PERM_TOKEN": perm_token}}
        cmd += ["--permission-prompt-tool", "mcp__studioperm__approve"]
    if mcp_servers:
        cmd += ["--mcp-config", json.dumps({"mcpServers": mcp_servers})]
    if data.get("session_id"):
        cmd += ["--resume", data["session_id"]]
    for d in add_dirs:
        cmd += ["--add-dir", d]

    async with CLAUDE_SEM:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError:
            return web.json_response({"ok": False, "error": f"claude non trovato ({CLAUDE_BIN})"}, status=500)
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.write_eof()
        # stderr va drenato IN PARALLELO a stdout: se claude riempie il pipe
        # (64 KB) mentre leggiamo solo stdout, il processo si blocca (deadlock)
        stderr_task = asyncio.ensure_future(proc.stderr.read())

        resp = web.StreamResponse()
        resp.headers["Content-Type"] = "application/x-ndjson"
        if perm_token:
            resp.headers["X-Perm-Token"] = perm_token
        await resp.prepare(request)
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                await resp.write(line)
            await proc.wait()
            if proc.returncode != 0:
                err = (await stderr_task).decode(errors="replace")[-1500:]
                await resp.write((json.dumps({"type": "studio_error",
                    "error": f"claude è uscito con codice {proc.returncode}: {err.strip()}"}) + "\n").encode())
            else:
                stderr_task.cancel()
        except (ConnectionResetError, asyncio.CancelledError):
            proc.kill()       # il client ha chiuso (stop / pagina ricaricata): non lasciare orfani
            stderr_task.cancel()
            raise
        await resp.write_eof()
        return resp


# ------------------------------------------- terminale embeddato (PTY via WS)
# La tab "Terminale" del pannello apre una shell interattiva nella cartella
# della chat. Un PTY (os.forkpty) collega una shell zsh al WebSocket: i tasti
# dal browser vanno sul master fd, l'output del fd torna al browser (xterm.js).
# Solo localhost (la dashboard e' 127.0.0.1 di default); resta protetto da CSRF
# sull'header di upgrade come gli altri endpoint mutanti.
def _set_winsize(fd, rows, cols):
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


async def api_term(request):
    # l'handshake WS non porta header custom da fetch(): autorizziamo via query
    # token uguale all'header CSRF (origine comunque localhost-only)
    if request.query.get("csrf") != "ccllrun-studio":
        raise web.HTTPForbidden(text="missing csrf token")
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)

    cwd = os.path.expanduser((request.query.get("cwd") or "").strip() or str(Path.home()))
    if not Path(cwd).is_dir():
        cwd = str(Path.home())
    try:
        cols = max(8, min(500, int(request.query.get("cols", "80"))))
        rows = max(4, min(200, int(request.query.get("rows", "24"))))
    except ValueError:
        cols, rows = 80, 24

    pid, master_fd = pty.fork()
    if pid == 0:                       # processo figlio: diventa la shell
        os.environ["TERM"] = "xterm-256color"
        try:
            os.chdir(cwd)
        except OSError:
            pass
        shell = os.environ.get("SHELL", "/bin/zsh")
        os.execvp(shell, [shell, "-i"])
        os._exit(127)                  # execvp non torna; per sicurezza

    # processo padre: ponte master_fd <-> websocket
    _set_winsize(master_fd, rows, cols)
    os.set_blocking(master_fd, False)
    loop = asyncio.get_event_loop()
    closed = asyncio.Event()
    out_q = asyncio.Queue()

    def on_readable():
        try:
            data = os.read(master_fd, 65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            closed.set(); return
        if not data:
            closed.set(); return
        out_q.put_nowait(data)

    loop.add_reader(master_fd, on_readable)

    async def pump_output():
        while True:
            data = await out_q.get()
            # Mantieni l'ordine dei blocchi PTY: le app full-screen (vim, less,
            # top) usano sequenze cursoriali e soffrono invii concorrenti.
            await ws.send_bytes(data)

    async def pump_input():
        async for msg in ws:
            if msg.type == web.WSMsgType.BINARY:
                os.write(master_fd, msg.data)
            elif msg.type == web.WSMsgType.TEXT:
                # i messaggi di controllo sono JSON {"resize":[cols,rows]};
                # qualsiasi altro testo e' input grezzo da scrivere sul PTY
                try:
                    ctl = json.loads(msg.data)
                except (ValueError, TypeError):
                    ctl = None
                if isinstance(ctl, dict) and "resize" in ctl:
                    c, r = ctl["resize"]
                    _set_winsize(master_fd, int(r), int(c))
                else:
                    os.write(master_fd, msg.data.encode())
            elif msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.ERROR):
                break
        closed.set()

    input_task = asyncio.ensure_future(pump_input())
    output_task = asyncio.ensure_future(pump_output())
    try:
        await closed.wait()
    finally:
        loop.remove_reader(master_fd)
        input_task.cancel()
        output_task.cancel()
        try:
            os.kill(pid, signal.SIGHUP)
        except OSError:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        await loop.run_in_executor(None, lambda: os.waitpid(pid, os.WNOHANG))
        if not ws.closed:
            await ws.close()
    return ws


# ------------------------------------------- comandi slash / skill disponibili
def _frontmatter_field(path, field, limit=2048):
    try:
        head = open(path, errors="replace").read(limit)
    except OSError:
        return ""
    inside = False
    lines = head.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "---":
            if inside:
                break
            inside = True
            continue
        if inside and line.lstrip().startswith(field + ":"):
            val = line.split(":", 1)[1].strip().strip("'\"")
            if val in ("|", ">", "|-", ">-"):     # YAML multilinea: prendi la prima riga indentata
                for nxt in lines[i + 1:]:
                    if nxt.strip():
                        return nxt.strip()
                return ""
            return val
    return ""


def _read_excerpt(path, limit=900):
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return ""
    text = text.strip()
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            text = parts[2].strip()
    return text[:limit]


def _collect_commands(cwd):
    items, seen = [], set()

    def add(name, desc, src):
        if name and name not in seen:
            seen.add(name)
            items.append({"name": name, "desc": (desc or "")[:140], "src": src})

    roots = [(Path.home() / ".claude", "user")]
    if cwd and Path(cwd).is_dir():
        roots.append((Path(cwd) / ".claude", "progetto"))
    for root, src in roots:
        for f in sorted((root / "commands").glob("*.md")) if (root / "commands").is_dir() else []:
            add("/" + f.stem, _frontmatter_field(f, "description"), src)
        skills = root / "skills"
        if skills.is_dir():
            for d in sorted(skills.iterdir()):
                sk = d / "SKILL.md"
                if sk.is_file():
                    add("/" + (_frontmatter_field(sk, "name") or d.name),
                        _frontmatter_field(sk, "description"), src)
    # skill dei plugin (~/.claude/plugins/**/skills/*/SKILL.md)
    plugins = Path.home() / ".claude/plugins"
    if plugins.is_dir():
        for sk in sorted(plugins.glob("*/skills/*/SKILL.md")) + sorted(plugins.glob("*/*/skills/*/SKILL.md")):
            add("/" + (_frontmatter_field(sk, "name") or sk.parent.name),
                _frontmatter_field(sk, "description"), "plugin")
    items.sort(key=lambda c: c["name"])
    return items


def _collect_skills(cwd):
    items, seen = [], set()

    def add(name, desc, src, path, kind):
        key = (src, name, str(path))
        if not name or key in seen:
            return
        seen.add(key)
        items.append({"name": name, "desc": (desc or "")[:220], "src": src,
                      "path": str(path), "kind": kind, "excerpt": _read_excerpt(path)})

    roots = [(Path.home() / ".claude", "Claude user")]
    if cwd and Path(cwd).is_dir():
        roots.append((Path(cwd) / ".claude", "Claude progetto"))
    roots.append((Path.home() / ".codex", "Codex user"))

    for root, src in roots:
        cmd_dir = root / "commands"
        if cmd_dir.is_dir():
            for f in sorted(cmd_dir.glob("*.md")):
                add("/" + f.stem, _frontmatter_field(f, "description"), src, f, "command")
        skills = root / "skills"
        if skills.is_dir():
            for sk in sorted(skills.glob("*/SKILL.md")) + sorted(skills.glob("*/*/SKILL.md")):
                add(_frontmatter_field(sk, "name") or sk.parent.name,
                    _frontmatter_field(sk, "description"), src, sk, "skill")

    plugins = Path.home() / ".claude/plugins"
    if plugins.is_dir():
        for sk in sorted(plugins.glob("*/skills/*/SKILL.md")) + sorted(plugins.glob("*/*/skills/*/SKILL.md")):
            add(_frontmatter_field(sk, "name") or sk.parent.name,
                _frontmatter_field(sk, "description"), "Claude plugin", sk, "skill")

    items.sort(key=lambda c: (c["kind"], c["src"], c["name"].lower()))
    return items


async def api_commands(request):
    cwd = os.path.expanduser(request.query.get("cwd", ""))
    loop = asyncio.get_event_loop()
    items = await loop.run_in_executor(None, _collect_commands, cwd)
    return web.json_response({"ok": True, "commands": items})


async def api_skills(request):
    cwd = os.path.expanduser(request.query.get("cwd", ""))
    loop = asyncio.get_event_loop()
    items = await loop.run_in_executor(None, _collect_skills, cwd)
    return web.json_response({"ok": True, "skills": items})


# ----------------------------------------------------------- web research
class SearchHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results = []
        self._in_a = False
        self._href = ""
        self._title = []
        self._in_snip = False
        self._snip = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        cls = attrs.get("class", "")
        if tag == "a" and ("result__a" in cls or "result-link" in cls):
            self._in_a = True
            self._href = attrs.get("href", "")
            self._title = []
        if tag in ("a", "div") and ("result__snippet" in cls or "result-snippet" in cls):
            self._in_snip = True
            self._snip = []

    def handle_endtag(self, tag):
        if tag == "a" and self._in_a:
            title = html.unescape("".join(self._title).strip())
            url = clean_result_url(self._href)
            if title and url:
                self.results.append({"title": title, "url": url, "snippet": ""})
            self._in_a = False
        if tag in ("a", "div") and self._in_snip:
            snip = html.unescape("".join(self._snip).strip())
            if snip and self.results and not self.results[-1].get("snippet"):
                self.results[-1]["snippet"] = snip
            self._in_snip = False

    def handle_data(self, data):
        if self._in_a:
            self._title.append(data)
        if self._in_snip:
            self._snip.append(data)


class TextHTMLParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "canvas"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in ("p", "br", "li", "h1", "h2", "h3", "article", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in ("p", "li", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        text = " ".join(data.split())
        if not text:
            return
        if self._in_title:
            self.title += text + " "
        else:
            self.parts.append(text + " ")

    def text(self):
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines() if line.strip())


def clean_result_url(url):
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        return (qs.get("uddg") or [""])[0]
    if parsed.scheme in ("http", "https"):
        return url
    return ""


async def api_research_search(request):
    q = (request.query.get("q") or "").strip()
    if not q:
        return web.json_response({"ok": False, "error": "query vuota"}, status=400)
    limit = max(1, min(12, int(request.query.get("limit", "8"))))
    url = "https://duckduckgo.com/html/?q=" + quote_plus(q)
    headers = {"User-Agent": "ccllrun-Studio/0.1 (+local research)"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=15)) as s:
            async with s.get(url, headers=headers) as r:
                text = await r.text(errors="replace")
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"ricerca non riuscita: {exc}"}, status=502)
    p = SearchHTMLParser()
    p.feed(text)
    seen, out = set(), []
    for item in p.results:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        out.append(item)
        if len(out) >= limit:
            break
    return web.json_response({"ok": True, "query": q, "results": out})


async def api_research_fetch(request):
    url = (request.query.get("url") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return web.json_response({"ok": False, "error": "URL non valido"}, status=400)
    headers = {"User-Agent": "ccllrun-Studio/0.1 (+local research)"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=20)) as s:
            async with s.get(url, headers=headers, max_redirects=5) as r:
                raw = await r.text(errors="replace")
                final_url = str(r.url)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"lettura non riuscita: {exc}"}, status=502)
    p = TextHTMLParser()
    p.feed(raw[:2_000_000])
    text = p.text()
    return web.json_response({"ok": True, "url": final_url, "title": p.title.strip()[:240],
                              "text": text[:12000], "chars": len(text)})


# -------------------------------------------------------- Hugging Face models
def safe_repo_id(repo):
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo or ""):
        raise ValueError("repo non valido")
    return repo


def model_dest(repo, filename):
    return Path.home() / ".lmstudio" / "models" / repo / filename


def parse_formats(raw):
    vals = {x.strip().lower() for x in (raw or "gguf").split(",") if x.strip()}
    vals = vals & {"gguf", "mlx"}
    return vals or {"gguf"}


def file_format(path):
    low = path.lower()
    if low.endswith(".gguf"):
        return "gguf"
    if low.endswith((".safetensors", ".npz", ".json", ".txt", ".model")):
        return "mlx"
    return ""


def mlx_dir_error(path):
    p = Path(path)
    if not p.is_dir():
        return "cartella non trovata"
    if not (p / "config.json").is_file():
        return "config.json non trovato"
    parts = sorted(x.name for x in p.glob("*.part"))
    if parts:
        return "download incompleto: " + ", ".join(parts[:3])
    index = p / "model.safetensors.index.json"
    if index.is_file():
        try:
            data = json.loads(index.read_text())
            expected = sorted(set((data.get("weight_map") or {}).values()))
        except Exception as exc:
            return f"model.safetensors.index.json non leggibile: {exc}"
        missing = [name for name in expected if not (p / name).is_file()]
        if missing:
            return "file safetensors mancanti: " + ", ".join(missing[:3])
    elif not any(p.glob("*.safetensors")):
        return "nessun file .safetensors trovato"
    return ""


def looks_like_mlx_dir(path):
    return not mlx_dir_error(path)


def gguf_is_embedding(path):
    """Restituisce un motivo se il GGUF è un modello di embedding (non serve la
    chat: nessun stop token -> loop). Stringa vuota se generativo o non leggibile.
    Segnale: chiave GGUF '<arch>.pooling_type' presente solo sugli embedding."""
    try:
        p = Path(path).expanduser()
        if not p.is_file():
            return ""
        with open(p, "rb") as f:
            if f.read(4) != b"GGUF":
                return ""
            struct.unpack("<I", f.read(4))   # version
            f.read(8)                        # tensor count
            n_kv, = struct.unpack("<Q", f.read(8))
            def rd_str():
                n, = struct.unpack("<Q", f.read(8)); return f.read(n).decode("utf-8", "replace")
            def skip_str():
                n, = struct.unpack("<Q", f.read(8)); f.seek(n, 1)
            def skip_val(t):
                sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
                if t in sizes:
                    f.seek(sizes[t], 1); return
                if t == 8:
                    skip_str(); return
                if t == 9:
                    et, = struct.unpack("<I", f.read(4)); ln, = struct.unpack("<Q", f.read(8))
                    for _ in range(ln):
                        skip_val(et)
                    return
                raise ValueError(t)
            def rd_val(t):
                if t == 0:  return struct.unpack("<B", f.read(1))[0]
                if t == 1:  return struct.unpack("<b", f.read(1))[0]
                if t == 2:  return struct.unpack("<H", f.read(2))[0]
                if t == 3:  return struct.unpack("<h", f.read(2))[0]
                if t == 4:  return struct.unpack("<I", f.read(4))[0]
                if t == 5:  return struct.unpack("<i", f.read(4))[0]
                if t == 6:  return struct.unpack("<f", f.read(4))[0]
                if t == 7:  return struct.unpack("<?", f.read(1))[0]
                if t == 8:  return rd_str()
                if t == 9:
                    et, = struct.unpack("<I", f.read(4)); ln, = struct.unpack("<Q", f.read(8))
                    return [rd_val(et) for _ in range(ln)]
                if t == 10: return struct.unpack("<Q", f.read(8))[0]
                if t == 11: return struct.unpack("<q", f.read(8))[0]
                if t == 12: return struct.unpack("<d", f.read(8))[0]
                raise ValueError(t)
            name = ""
            for _ in range(n_kv):
                key = rd_str(); t, = struct.unpack("<I", f.read(4))
                if key.endswith(".pooling_type"):
                    skip_val(t)
                    return "è un modello di embedding, non può servire la chat (usalo in embed_gguf)"
                if key == "general.name":
                    name = str(rd_val(t))
                else:
                    skip_val(t)
            if "embedding" in name.lower():
                return "il nome indica un modello di embedding (usalo in embed_gguf)"
    except Exception:
        pass
    return ""


def validate_model_config(cfg):
    errors = []
    backend = str(cfg.get("backend") or "llama.cpp")
    embed_batch = cfg.get("embed_batch")
    if embed_batch not in (None, ""):
        try:
            if int(embed_batch) <= 0:
                errors.append("embed_batch deve essere maggiore di 0")
        except (TypeError, ValueError):
            errors.append("embed_batch deve essere un numero intero")
    if backend not in {"llama.cpp", "mlx-lm"}:
        errors.append("backend deve essere llama.cpp oppure mlx-lm")
        return errors
    if backend == "llama.cpp":
        for key in ("big_gguf", "small_gguf"):
            value = str(cfg.get(key) or "").strip()
            if value and not value.lower().endswith(".gguf"):
                errors.append(f"{key} deve puntare a un file .gguf")
            elif value:
                emb = gguf_is_embedding(value)
                if emb:
                    errors.append(f"{key} {emb}")
    if backend == "mlx-lm":
        for key in ("big_mlx", "small_mlx"):
            value = str(cfg.get(key) or "").strip()
            if value and value.lower().endswith((".gguf", ".safetensors")):
                errors.append(f"{key} deve puntare alla cartella del modello MLX, non a un singolo file")
    return errors


async def api_models_search(request):
    q = (request.query.get("q") or "").strip()
    formats = parse_formats(request.query.get("formats"))
    limit = max(1, min(30, int(request.query.get("limit", "12"))))
    queries = []
    if "gguf" in formats:
        queries.append((q + " GGUF").strip())
    if "mlx" in formats:
        queries.append((q + " MLX").strip())
    out, seen = [], set()
    try:
        async with ClientSession(timeout=ClientTimeout(total=20)) as s:
            for query in queries:
                url = f"https://huggingface.co/api/models?search={quote_plus(query)}&limit={limit}&sort=downloads&direction=-1"
                async with s.get(url, headers={"User-Agent": "ccllrun-Studio/0.1"}) as r:
                    data = await r.json(content_type=None)
                for m in data if isinstance(data, list) else []:
                    mid = m.get("id") or m.get("modelId")
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    tags = m.get("tags", [])
                    low = " ".join([mid, *tags]).lower()
                    fmt = "mlx" if "mlx" in low else "gguf" if "gguf" in low else ""
                    if fmt and fmt not in formats:
                        continue
                    out.append({"id": mid, "format": fmt or ",".join(sorted(formats)),
                                "downloads": m.get("downloads", 0), "likes": m.get("likes", 0),
                                "tags": tags[:12],
                                "updatedAt": m.get("lastModified") or m.get("createdAt") or ""})
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"ricerca modelli non riuscita: {exc}"}, status=502)
    out.sort(key=lambda x: x.get("downloads", 0), reverse=True)
    return web.json_response({"ok": True, "models": [x for x in out if x["id"]]})


async def api_models_files(request):
    repo = safe_repo_id(request.query.get("repo") or "")
    formats = parse_formats(request.query.get("formats"))
    url = f"https://huggingface.co/api/models/{repo}/tree/main?recursive=1"
    try:
        async with ClientSession(timeout=ClientTimeout(total=25)) as s:
            async with s.get(url, headers={"User-Agent": "ccllrun-Studio/0.1"}) as r:
                if r.status != 200:
                    return web.json_response({"ok": False, "error": f"Hugging Face HTTP {r.status}"}, status=502)
                data = await r.json(content_type=None)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"lista file non riuscita: {exc}"}, status=502)
    files = []
    for f in data if isinstance(data, list) else []:
        path = f.get("path") or ""
        fmt = file_format(path)
        if fmt in formats:
            files.append({"path": path, "size": f.get("size") or 0,
                          "format": fmt,
                          "downloaded": model_dest(repo, path).is_file(),
                          "local": str(model_dest(repo, path))})
    files.sort(key=lambda x: (("mmproj" not in x["path"].lower()), x["path"].lower()))
    return web.json_response({"ok": True, "repo": repo, "files": files})


async def api_models_info(request):
    repo = safe_repo_id(request.query.get("repo") or "")
    try:
        async with ClientSession(timeout=ClientTimeout(total=20)) as s:
            async with s.get(f"https://huggingface.co/api/models/{repo}", headers={"User-Agent": "ccllrun-Studio/0.1"}) as r:
                if r.status != 200:
                    return web.json_response({"ok": False, "error": f"Hugging Face HTTP {r.status}"}, status=502)
                meta = await r.json(content_type=None)
            readme = ""
            async with s.get(f"https://huggingface.co/{repo}/raw/main/README.md", headers={"User-Agent": "ccllrun-Studio/0.1"}) as r:
                if r.status == 200:
                    readme = await r.text(errors="replace")
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"info modello non riuscite: {exc}"}, status=502)
    siblings = []
    author = repo.split("/", 1)[0]
    try:
        async with ClientSession(timeout=ClientTimeout(total=15)) as s:
            async with s.get(f"https://huggingface.co/api/models?author={quote_plus(author)}&limit=8&sort=downloads&direction=-1",
                             headers={"User-Agent": "ccllrun-Studio/0.1"}) as r:
                data = await r.json(content_type=None)
                for m in data if isinstance(data, list) else []:
                    mid = m.get("id") or m.get("modelId")
                    if mid and mid != repo:
                        siblings.append({"id": mid, "downloads": m.get("downloads", 0), "likes": m.get("likes", 0)})
    except Exception:
        pass
    return web.json_response({"ok": True, "repo": repo, "meta": {
        "downloads": meta.get("downloads", 0), "likes": meta.get("likes", 0),
        "tags": meta.get("tags", []), "lastModified": meta.get("lastModified") or meta.get("createdAt") or "",
        "cardData": meta.get("cardData") or {},
        "pipeline_tag": meta.get("pipeline_tag") or "",
    }, "readme": readme[:12000], "siblings": siblings})


async def download_model_job(job_id, repo, file_path):
    job = DOWNLOADS[job_id]
    dest = model_dest(repo, file_path)
    url = f"https://huggingface.co/{repo}/resolve/main/{quote_plus(file_path, safe='/')}?download=true"
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=20)) as s:
            async with s.get(url, headers={"User-Agent": "ccllrun-Studio/0.1"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"Hugging Face HTTP {r.status}")
                total = int(r.headers.get("Content-Length") or 0)
                job.update({"status": "running", "total": total, "downloaded": 0, "path": str(dest)})
                with open(tmp, "wb") as f:
                    async for chunk in r.content.iter_chunked(1024 * 512):
                        if job.get("cancel"):
                            raise RuntimeError("download annullato")
                        f.write(chunk)
                        job["downloaded"] += len(chunk)
        tmp.replace(dest)
        job.update({"status": "done", "path": str(dest), "error": ""})
    except Exception as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        job.update({"status": "error", "error": str(exc)})


async def api_models_download(request):
    require_csrf(request)
    global DOWNLOAD_SEQ
    data = await request.json()
    repo = safe_repo_id(data.get("repo") or "")
    file_path = data.get("path") or ""
    if file_format(file_path) not in {"gguf", "mlx"}:
        return web.json_response({"ok": False, "error": "scegli un file modello supportato"}, status=400)
    DOWNLOAD_SEQ += 1
    job_id = str(DOWNLOAD_SEQ)
    DOWNLOADS[job_id] = {"id": job_id, "repo": repo, "file": file_path, "status": "queued",
                         "downloaded": 0, "total": 0, "path": str(model_dest(repo, file_path)), "error": ""}
    asyncio.create_task(download_model_job(job_id, repo, file_path))
    return web.json_response({"ok": True, "job": DOWNLOADS[job_id]})


async def api_models_downloads(request):
    return web.json_response({"ok": True, "downloads": list(DOWNLOADS.values())[-20:]})


async def api_models_apply(request):
    require_csrf(request)
    data = await request.json()
    role = data.get("role")
    fmt = (data.get("format") or "gguf").lower()
    path = os.path.expanduser(data.get("path") or "")
    if role not in ("big", "small"):
        return web.json_response({"ok": False, "error": "ruolo non valido"}, status=400)
    if fmt not in ("gguf", "mlx"):
        return web.json_response({"ok": False, "error": "formato non valido"}, status=400)
    if fmt == "gguf":
        if not Path(path).is_file():
            return web.json_response({"ok": False, "error": "file non trovato"}, status=400)
        if not path.lower().endswith(".gguf"):
            return web.json_response({
                "ok": False,
                "error": "ccllrun usa llama.cpp per i campi GGUF: scegli un file .gguf, non un file MLX/safetensors"
            }, status=400)
    else:
        candidate = Path(path)
        if candidate.is_file():
            candidate = candidate.parent
        issue = mlx_dir_error(candidate)
        if issue:
            return web.json_response({
                "ok": False,
                "error": "cartella modello MLX non valida: " + issue
            }, status=400)
        path = str(candidate)
    cfg = {}
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
    except Exception:
        pass
    cfg[f"{role}_{fmt}"] = path
    if fmt == "mlx":
        cfg["backend"] = "mlx-lm"
    CC_DIR.mkdir(exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2) + "\n")
    return web.json_response({"ok": True, "config": cfg})


# -------------------------------------------------------------- config & log
async def api_config_get(request):
    try:
        return web.json_response({"ok": True, "text": CONFIG_FILE.read_text()})
    except FileNotFoundError:
        example = HERE.parent / "config.example.json"
        text = example.read_text() if example.exists() else "{\n}\n"
        return web.json_response({"ok": True, "text": text, "missing": True})


async def api_config_put(request):
    require_csrf(request)
    text = await request.text()
    try:
        cfg = json.loads(text)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"JSON non valido: {exc}"}, status=400)
    errors = validate_model_config(cfg if isinstance(cfg, dict) else {})
    if errors:
        return web.json_response({"ok": False, "error": "; ".join(errors)}, status=400)
    CC_DIR.mkdir(exist_ok=True)
    CONFIG_FILE.write_text(text)
    return web.json_response({"ok": True})


def global_mcp_servers():
    """Server MCP globali di ~/.claude.json, riassunti per la UI (sola lettura:
    Studio non scrive mai quel file; si modificano con `claude mcp`)."""
    out = {}
    try:
        cfg = json.loads((Path.home() / ".claude.json").read_text())
        for name, srv in (cfg.get("mcpServers") or {}).items():
            if not isinstance(srv, dict):
                continue
            detail = srv.get("url") or " ".join(
                [str(srv.get("command", ""))] + [str(a) for a in (srv.get("args") or [])]).strip()
            out[name] = {"kind": "remote" if srv.get("url") else "local", "detail": detail}
    except Exception:
        pass
    return out


async def api_mcp_get(request):
    glob = global_mcp_servers()
    try:
        return web.json_response({"ok": True, "text": MCP_FILE.read_text(), "global": glob})
    except FileNotFoundError:
        return web.json_response({"ok": True, "text": "{\n  \"mcpServers\": {}\n}\n",
                                  "missing": True, "global": glob})


async def api_mcp_put(request):
    require_csrf(request)
    text = await request.text()
    try:
        data = json.loads(text)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"JSON non valido: {exc}"}, status=400)
    errors = validate_mcp_servers(data)
    if errors:
        return web.json_response({"ok": False, "error": "; ".join(errors)}, status=400)
    CC_DIR.mkdir(exist_ok=True)
    MCP_FILE.write_text(text)
    return web.json_response({"ok": True})


async def api_browse(request):
    """Elenca le sottocartelle (e opzionalmente i .gguf) di un percorso del server.
    Serve al picker dei client remoti, dove il dialogo nativo non esiste:
    la cartella di progetto vive comunque sul Mac che esegue Studio."""
    raw = request.query.get("path", "") or "~"
    kind = request.query.get("kind", "dir")
    p = Path(os.path.expanduser(raw))
    if not p.is_dir():
        return web.json_response({"ok": False, "error": "cartella non trovata"}, status=404)
    p = p.resolve()
    dirs, files = [], []
    try:
        for e in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if e.name.startswith("."):
                continue          # niente nascoste in lista; il campo percorso accetta qualsiasi path
            try:
                if e.is_dir():
                    dirs.append(e.name)
                elif kind == "gguf" and e.suffix.lower() == ".gguf":
                    files.append(e.name)
            except OSError:
                continue
    except PermissionError:
        return web.json_response({"ok": False, "error": "permesso negato"}, status=403)
    return web.json_response({"ok": True, "path": str(p), "parent": str(p.parent),
                              "home": str(Path.home()), "dirs": dirs, "files": files})


async def api_file(request):
    """Restituisce il contenuto testuale di un file (per l'Anteprima del pannello).
    Solo lettura; tetto di dimensione per non saturare la WKWebView."""
    path = os.path.expanduser(request.query.get("path", ""))
    p = Path(path)
    if not path or not p.is_file():
        return web.json_response({"ok": False, "error": "file non trovato"}, status=404)
    try:
        if p.stat().st_size > 2 * 1024 * 1024:
            return web.json_response({"ok": False, "error": "file troppo grande per l'anteprima"}, status=413)
        text = p.read_text(errors="replace")
    except OSError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500)
    return web.json_response({"ok": True, "text": text, "ext": p.suffix.lower().lstrip(".")})


async def api_logs(request):
    name = request.query.get("name", "big")
    lines = min(int(request.query.get("lines", "200")), 2000)
    path = CC_DIR / LOGS.get(name, LOGS["big"])
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            tail = f.read().decode(errors="replace").splitlines()[-lines:]
    except FileNotFoundError:
        tail = ["(log non ancora creato)"]
    return web.json_response({"ok": True, "lines": tail})


# ------------------------------------------- reverse proxy /v1 -> big engine
async def v1_proxy(request):
    cfg = load_config()
    upstream = f"http://127.0.0.1:{cfg.get('big_port', 8001)}/{request.match_info['tail']}"
    body = await request.read()
    headers = {k: v for k, v in request.headers.items()
               if k.lower() in ("content-type", "accept", "authorization")}
    try:
        async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as s:
            async with s.request(request.method, upstream, data=body or None, headers=headers) as up:
                resp = web.StreamResponse(status=up.status)
                ct = up.headers.get("Content-Type", "application/json")
                resp.headers["Content-Type"] = ct
                await resp.prepare(request)
                async for chunk in up.content.iter_any():
                    await resp.write(chunk)
                await resp.write_eof()
                return resp
    except Exception as exc:
        return web.json_response({"error": {"message": f"engine non raggiungibile: {exc}"}}, status=502)


# --------------------------------------------------------------------- pagine
async def index(request):
    # no-cache: senza Cache-Control la WKWebView applica la cache euristica e
    # puo' servire una index.html stantia senza interrogare il server
    return web.FileResponse(HERE / "web" / "index.html",
                            headers={"Cache-Control": "no-cache"})


async def mark_svg(request):
    # marchio dodecaedro della UI: file esterno (web/mark.svg), montato dal JS
    return web.FileResponse(HERE / "web" / "mark.svg",
                            headers={"Cache-Control": "no-cache",
                                     "Content-Type": "image/svg+xml"})


# true se lo stack e' stato avviato da Studio (autostart): in tal caso lo
# fermiamo alla chiusura. Se invece era gia' attivo (avviato a mano dalla CLI),
# non lo tocchiamo: l'utente potrebbe volerlo tenere su dopo aver chiuso la GUI.
STACK_STARTED_BY_STUDIO = False


async def autostart_stack(app):
    """All'avvio di Studio avvia lo stack (big+small+proxy) come fa la CLI,
    se la config lo prevede e il proxy non e' gia' su. Non blocca la UI:
    gira in background, lo Stato si aggiorna da solo col polling."""
    global STACK_STARTED_BY_STUDIO
    cfg = load_config()
    if not cfg.get("studio_autostart", True) or not Path(CCLLRUN_BIN).is_file():
        return
    start_server_action("start", [STEP_SERVERS])


async def stop_stack_on_exit(app):
    """Alla chiusura di Studio ferma lo stack che Studio stesso ha avviato.
    web.run_app esegue on_cleanup anche sul SIGTERM mandato dal launcher nativo
    (vedi native/app.cc: stop_server -> SIGTERM a server.py)."""
    if not STACK_STARTED_BY_STUDIO or not Path(CCLLRUN_BIN).is_file():
        return
    try:
        code, out = await run_ccllrun("stop", timeout=15)
        print(f"[studio] stop allo shutdown: {out.decode(errors='replace').strip()}", flush=True)
    except Exception as exc:
        print(f"[studio] stop allo shutdown fallito: {exc}", flush=True)


async def parent_watchdog(app):
    """Se il wrapper nativo muore, non lasciare server.py orfano con lock/porta."""
    if not STUDIO_PARENT_PID:
        return
    async def watch():
        while True:
            await asyncio.sleep(2)
            try:
                os.kill(STUDIO_PARENT_PID, 0)
            except OSError:
                print("[studio] parent app non piu' attiva: shutdown server", flush=True)
                os.kill(os.getpid(), signal.SIGTERM)
                return
    app["parent_watchdog"] = asyncio.create_task(watch())


async def stop_parent_watchdog(app):
    task = app.get("parent_watchdog")
    if task:
        task.cancel()


def main():
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.on_startup.append(autostart_stack)
    app.on_startup.append(parent_watchdog)
    app.on_cleanup.append(stop_parent_watchdog)
    app.on_cleanup.append(stop_stack_on_exit)
    app.router.add_get("/", index)
    app.router.add_get("/mark.svg", mark_svg)
    app.router.add_static("/vendor", HERE / "web" / "vendor")
    app.router.add_static("/lang", HERE / "web" / "lang")
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/start", api_start)
    app.router.add_post("/api/stop", api_stop)
    app.router.add_post("/api/restart", api_restart)
    app.router.add_post("/api/cancel", api_cancel)
    app.router.add_post("/api/relaunch", api_relaunch)
    app.router.add_post("/api/launch", api_launch)
    app.router.add_post("/api/claude", api_claude)
    app.router.add_post("/api/perm/ask", api_perm_ask)
    app.router.add_get("/api/perm/pending", api_perm_pending)
    app.router.add_post("/api/perm/reply", api_perm_reply)
    app.router.add_get("/api/commands", api_commands)
    app.router.add_get("/api/skills", api_skills)
    app.router.add_get("/api/research/search", api_research_search)
    app.router.add_get("/api/research/fetch", api_research_fetch)
    app.router.add_get("/api/models/search", api_models_search)
    app.router.add_get("/api/models/files", api_models_files)
    app.router.add_get("/api/models/info", api_models_info)
    app.router.add_post("/api/models/download", api_models_download)
    app.router.add_get("/api/models/downloads", api_models_downloads)
    app.router.add_post("/api/models/apply", api_models_apply)
    app.router.add_get("/api/config", api_config_get)
    app.router.add_put("/api/config", api_config_put)
    app.router.add_get("/api/mcp", api_mcp_get)
    app.router.add_put("/api/mcp", api_mcp_put)
    app.router.add_get("/api/logs", api_logs)
    app.router.add_get("/api/file", api_file)
    app.router.add_get("/api/browse", api_browse)
    app.router.add_get("/api/term", api_term)
    app.router.add_route("*", "/v1/{tail:.*}", v1_proxy)
    print(f"[studio] http://{STUDIO_HOST}:{STUDIO_PORT}", flush=True)
    web.run_app(app, host=STUDIO_HOST, port=STUDIO_PORT, print=None)


if __name__ == "__main__":
    sys.exit(main())
