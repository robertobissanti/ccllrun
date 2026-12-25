#!/usr/bin/env python3
"""ccllrun Studio — web dashboard for the ccllrun stack.

Inspired by Giuseppe Perrotta's DStudio (https://github.com/sk8erboi17/DStudio, BSD-3).

Local server responsibilities:
  - serve the single-page UI (web/index.html)
  - expose /api/status (setup doctor + server health)
  - start/stop the stack through the `ccllrun` script (`servers` / `stop`)
  - read/write ~/.ccllrun/config.json
  - expose ~/.ccllrun/*.log
  - reverse-proxy /v1 to proxy.py for optional LAN
    access, while keeping the engine itself bound to 127.0.0.1

Env:
  STUDIO_PORT  dashboard port (default 8770)
  STUDIO_HOST  bind host (default 127.0.0.1; use 0.0.0.0 for LAN)
  CCLLRUN_BIN  ccllrun script path (default: ../ccllrun relative to this file)

Layout / Struttura:
  1. config & DEFAULTS        2. setup doctor + /api/status
  3. stack control            4. chat (claude -p) + permessi
  5. terminal + files         6. web research
  7. models / HF downloads    8. config & MCP routes
  9. routes + main

Platform / Piattaforma: macOS is the primary target (native WKWebView shell);
on Linux the server runs as a plain web app (STUDIO_PORT=8770 python server.py).
macOS-only features are guarded by IS_MAC.
macOS e' il target primario; su Linux gira come web app. Le funzioni solo-macOS
sono protette da IS_MAC.
"""

import asyncio
import contextlib
import glob
import html
import ipaddress
from html.parser import HTMLParser
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from urllib.parse import parse_qs, quote_plus, urlparse
from pathlib import Path


def bootstrap_venv():
    """First run without the CLI (downloaded app, `make serve`): create the same
    ~/.ccllrun/venv as the launcher and restart in it (same pid).
    Primo avvio senza la CLI: crea lo stesso venv del launcher e riparte da li'."""
    venv = Path.home() / ".ccllrun/venv"
    py = venv / "bin/python"
    if os.environ.get("STUDIO_BOOTSTRAPPED"):
        sys.exit("[studio] aiohttp non si carica nemmeno dopo l'installazione: cancella "
                 f"{venv} e riprova")
    if not py.exists():
        base = sys.executable if sys.version_info >= (3, 10) else next(
            filter(None, (shutil.which(f"python3.{n}") for n in range(20, 9, -1))), None)
        if not base:
            sys.exit("[studio] serve Python 3.10 o successivo (macOS: brew install python)")
        print("[studio] primo avvio: creo il venv...", flush=True)
        if subprocess.run([base, "-m", "venv", str(venv)]).returncode:
            shutil.rmtree(venv, ignore_errors=True)
            sys.exit("[studio] creazione venv fallita (su Debian/Ubuntu: apt install python3-venv)")
    if subprocess.run([str(py), "-m", "pip", "install", "-q", "aiohttp", "pymupdf"]).returncode:
        sys.exit("[studio] installazione di aiohttp e pymupdf fallita: controlla la rete")
    os.environ["STUDIO_BOOTSTRAPPED"] = "1"
    os.execv(str(py), [str(py), *sys.argv])


try:
    from aiohttp import web, ClientError, ClientSession, ClientTimeout
except ImportError:
    if __name__ != "__main__":
        raise
    bootstrap_venv()
os.environ.pop("STUDIO_BOOTSTRAPPED", None)

# POSIX-only modules: missing on Windows -> terminal/lock degrade gracefully.
# Moduli solo POSIX: assenti su Windows -> terminale/lock degradano senza errori.
try:
    import fcntl, pty, struct, termios
    HAS_PTY = True
except ImportError:           # pragma: no cover
    fcntl = pty = struct = termios = None
    HAS_PTY = False

IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

HERE = Path(__file__).resolve().parent
CC_DIR = Path.home() / ".ccllrun"
CONFIG_FILE = CC_DIR / "config.json"
MCP_FILE = CC_DIR / "mcp_servers.json"

# Shared GGUF reader: bundle Resources/ (=HERE), repo root, ~/.ccllrun.
# Lettore GGUF condiviso: bundle (=HERE), root del repo, ~/.ccllrun.
for _d in (HERE, HERE.parent, CC_DIR):
    if (_d / "ggufinfo.py").is_file():
        sys.path.insert(0, str(_d))
        break
try:
    import ggufinfo
except ImportError:           # degrade: no GGUF facts / niente fatti sul GGUF
    ggufinfo = None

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
# Max bytes per stdout line of a child process. asyncio's default (64 KiB) is too
# small for stream-json: a Read of a 30 KB file is one event line of 100+ KB.
# Massimo per riga dello stdout dei processi figli: i 64 KiB di default di asyncio
# non bastano allo stream-json (una Read di un file da 30 KB e' una riga da 100+ KB).
STREAM_LINE_LIMIT = 64 * 1024 * 1024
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
    "cc_max_file_gb": 20,
    # Reasoning effort per modello ("" = default del modello) / spec decoding MTP.
    "reasoning_effort": "", "reasoning_effort_small": "",
    "spec_mtp": False,
}

REASONING_EFFORTS = ("", "off", "low", "high", "xhigh")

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

# ============================================================================
# 1. CONFIG & HELPERS / configurazione e utilita'
# ============================================================================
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


PROBE_TIMEOUT = 2
BUSY = "busy"         # connessione accettata ma nessuna risposta entro PROBE_TIMEOUT


async def probe(url):
    """(esito, json): esito = codice HTTP, BUSY se non risponde in tempo, None se e' giu'.
    Un timeout NON e' "giu'": un processo morto rifiuta la connessione subito, uno
    occupato (prefill, PDF nel proxy, Mac in swap) la accetta e tarda."""
    try:
        async with ClientSession(timeout=ClientTimeout(total=PROBE_TIMEOUT)) as s:
            async with s.get(url) as r:
                return r.status, (await r.json(content_type=None) if r.status == 200 else None)
    except asyncio.TimeoutError:
        return BUSY, None
    except Exception:
        return None, None


def pid_alive(pidfile):
    try:
        pid = int((CC_DIR / pidfile).read_text().strip())
        os.kill(pid, 0)
        return pid
    except Exception:
        return None


# ============================================================================
# 2. SETUP DOCTOR + STATUS / diagnosi setup e stato server
# ============================================================================
# ---------------------------------------------------------------- /api/status
LAST_SEEN = {}   # porta -> (pid, dati) dell'ultima risposta buona


async def server_state(role, port, path):
    """Stato vivo di un server: {up, busy, pid, data}. Sempre una lettura fresca; i dati
    dell'ultima risposta buona (ctx, effort) tornano solo se il server e' occupato ed e'
    ancora lo stesso processo, cioe' stessa porta e stesso pid."""
    pid = pid_alive("proxy.pid" if role == "proxy" else f"llama-{role}.pid")
    base = f"http://127.0.0.1:{port}"
    code, data = await probe(base + path)
    if path == "/props" and code not in (200, 503, BUSY, None):
        # es. --api-key negli extra flags: /props e' protetto, /health no
        code, data = await probe(base + "/health")
    seen = LAST_SEEN.get(port)
    if code == 200:
        data = data if isinstance(data, dict) else {}
        LAST_SEEN[port] = (pid, data)
    elif code == BUSY:
        known = seen is not None and seen[0] == pid
        data = seen[1] if known and pid else {}
        if not known and pid is None:      # mai visto su: porta occupata da altro
            code = None
    else:
        LAST_SEEN.pop(port, None)
        data = {}
    return {"up": code in (200, BUSY), "busy": code == BUSY, "pid": pid, "data": data}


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
    # fatti informativi dal GGUF (arch, override Qwen4, MTP): mai errori
    big_facts = gguf_facts(big_gguf) if backend == "llama.cpp" else []
    small_facts = gguf_facts(small_gguf) if backend == "llama.cpp" else []

    llama_bin, claude_bin = shutil.which("llama-server"), shutil.which("claude")
    mlx_bin = shutil.which(str(cfg.get("mlx_bin") or "mlx_lm.server"))
    # legge l'indice e controlla ogni shard: una volta sola, e solo se serve
    big_mlx_err = mlx_dir_error(big_mlx) if backend == "mlx-lm" else ""
    small_mlx_err = mlx_dir_error(small_mlx) if backend == "mlx-lm" and small_mlx else ""

    def with_facts(detail, facts):
        return detail + "".join(f" · {f}" for f in facts) if facts else detail

    doctor = [
        check(backend == "llama.cpp" or backend == "mlx-lm", "backend", backend,
              "usa llama.cpp oppure mlx-lm", action={"kind": "config", "label": "Apri Impostazioni"}),
        check(backend != "llama.cpp" or llama_bin, "llama-server", llama_bin or "non trovato nel PATH",
              "brew install llama.cpp", action={"kind": "copy", "label": "Copia install", "value": "brew install llama.cpp"}),
        check(backend != "mlx-lm" or mlx_bin, "mlx-lm server", mlx_bin or "non trovato nel PATH",
              "pip install mlx-lm", warn=backend != "mlx-lm", action={"kind": "copy", "label": "Copia install", "value": "pip install mlx-lm"}),
        check(claude_bin, "Claude Code", claude_bin or "non trovato nel PATH",
              "npm install -g @anthropic-ai/claude-code", action={"kind": "copy", "label": "Copia install", "value": "npm install -g @anthropic-ai/claude-code"}),
        check((CC_DIR / "proxy.py").exists(), "proxy.py", str(CC_DIR / "proxy.py"),
              "copia proxy.py in ~/.ccllrun/", action={"kind": "start", "label": "Avvia stack"}),
        check((CC_DIR / "venv/bin/python").exists(), "venv Python", str(CC_DIR / "venv"),
              "creato automaticamente al primo `ccllrun`", warn=True, action={"kind": "start", "label": "Avvia stack"}),
        check(Path(CCLLRUN_BIN).is_file(), "script ccllrun", CCLLRUN_BIN,
              "imposta CCLLRUN_BIN o reinstalla lo script"),
        check(backend != "llama.cpp" or (big_gguf and Path(big_gguf).is_file() and str(big_gguf).lower().endswith(".gguf") and not big_emb), "GGUF big", with_facts((big_emb and f"{big_gguf} — {big_emb}") or big_gguf or "non configurato", big_facts),
              big_emb and "scegli un modello generativo per big_gguf" or "imposta big_gguf in config.json", action={"kind": "config", "label": "Apri Impostazioni"}),
        check(backend != "llama.cpp" or (small_gguf and Path(small_gguf).is_file() and str(small_gguf).lower().endswith(".gguf") and not small_emb), "GGUF small", with_facts((small_emb and f"{small_gguf} — {small_emb}") or small_gguf or "non configurato", small_facts),
              small_emb and "scegli un modello generativo per small_gguf (l'embedding va in embed_gguf)" or "opzionale: small_gguf in config.json (o no_small: true)", warn=not small_emb, action={"kind": "config", "label": "Apri Impostazioni"}),
        check(not big_mlx_err, "MLX big", big_mlx or "non configurato",
              big_mlx_err or "imposta big_mlx alla cartella del modello MLX", action={"kind": "config", "label": "Apri Impostazioni"}),
        check(not small_mlx_err, "MLX small", small_mlx or "non configurato",
              small_mlx_err or "opzionale: small_mlx alla cartella del modello MLX", warn=True, action={"kind": "config", "label": "Apri Impostazioni"}),
        check(mmproj and Path(mmproj).is_file(), "mmproj (visione)", mmproj or "non trovato",
              "opzionale: scarica mmproj-*.gguf accanto al GGUF big", warn=True, action={"kind": "config", "label": "Apri Impostazioni"}),
    ] + ([
        check(Path(mmproj_small).is_file(), "mmproj small (visione)", mmproj_small,
              "file non trovato: correggi mmproj_small o svuotalo", warn=True, action={"kind": "config", "label": "Apri Impostazioni"}),
    ] if (mmproj_small := str(cfg.get("mmproj_small") or "")) not in ("", "off") and backend == "llama.cpp" else []) + [
        check(False, f"template {role}", why,
              f"il launcher lo ignora e usa quello del GGUF: togli --chat-template-file da extra_{role}_flags",
              warn=True, action={"kind": "config", "label": "Apri Impostazioni"})
        for role, gguf in (("big", big_gguf), ("small", small_gguf))
        if backend == "llama.cpp" and (why := template_problem(gguf, cfg.get(f"extra_{role}_flags")))
    ] + [
        check(CONFIG_FILE.exists() and "_config_error" not in cfg, "config.json",
              cfg.get("_config_error") or str(CONFIG_FILE),
              "crea ~/.ccllrun/config.json (vedi config.example.json)", warn=not CONFIG_FILE.exists(), action={"kind": "config", "label": "Apri Impostazioni"}),
        check(settings_ok, "settings Claude Code", "CLAUDE_CODE_ATTRIBUTION_HEADER",
              'aggiungi {"env":{"CLAUDE_CODE_ATTRIBUTION_HEADER":"0"}} in ~/.claude/settings.json', warn=True,
              action={"kind": "copy", "label": "Copia JSON", "value": '{"env":{"CLAUDE_CODE_ATTRIBUTION_HEADER":"0"}}'}),
    ]

    big_port, small_port, proxy_port = (int(cfg.get(k, DEFAULTS[k])) for k in ("big_port", "small_port", "proxy_port"))
    embed_port = int(cfg.get("embed_port", DEFAULTS["embed_port"]))
    # Una richiesta per server, tutte insieme. /props basta anche come controllo di salute
    # (503 durante il caricamento, come /health); il proxy risponde da se' su /health,
    # senza passare dal modello grande.
    model_path = "/v1/models" if backend == "mlx-lm" else "/props"
    probes = [server_state("big", big_port, model_path), server_state("small", small_port, model_path),
              server_state("proxy", proxy_port, "/health")]
    if backend == "llama.cpp" and embed_gguf:
        probes.append(server_state("embed", embed_port, "/health"))
    big, small, proxy, *embed = await asyncio.gather(*probes)
    big_props, small_props = big["data"], small["data"]

    servers = {
        "big": {"up": big["up"], "busy": big["busy"], "port": big_port, "alias": cfg.get("model_big"),
                "pid": big["pid"],
                "ctx": big_props.get("default_generation_settings", {}).get("n_ctx"),
                "reasoning_effort": cfg.get("reasoning_effort") or "",
                "effort_levels": effort_levels(cfg, big_props), "spec_mtp": bool(cfg.get("spec_mtp")),
                "facts": big_facts,
                "model_path": big_props.get("model_path") or (big_mlx if backend == "mlx-lm" else big_gguf)},
        "small": {"up": small["up"], "busy": small["busy"], "port": small_port, "alias": cfg.get("model_small"),
                  "pid": small["pid"],
                  "ctx": small_props.get("default_generation_settings", {}).get("n_ctx"),
                  "batch": (sb := cfg.get("batch_small") or cfg.get("batch", DEFAULTS.get("batch"))),
                  "ubatch": cfg.get("ubatch_small") or sb,
                  "parallel": cfg.get("parallel_small") or cfg.get("parallel", DEFAULTS.get("parallel")),
                  "cache_reuse": (cfg.get("cache_reuse", DEFAULTS["cache_reuse"])      # 0 e' un valore valido
                                  if cfg.get("cache_reuse_small") in (None, "") else cfg["cache_reuse_small"]),
                  "reasoning_effort": cfg.get("reasoning_effort_small") or cfg.get("reasoning_effort") or "",
                  "facts": small_facts,
                  "model_path": small_props.get("model_path") or (small_mlx if backend == "mlx-lm" else small_gguf)},
        "proxy": {"up": proxy["up"], "busy": proxy["busy"], "port": proxy_port, "pid": proxy["pid"]},
    }
    if embed:
        servers["embed"] = {"up": embed[0]["up"], "busy": embed[0]["busy"], "port": embed_port,
                            "alias": cfg.get("model_embed", DEFAULTS["model_embed"]),
                            "pid": embed[0]["pid"], "model_path": embed_gguf}
    return web.json_response({"doctor": doctor, "servers": servers, "config": cfg,
                              "studio": {"host": STUDIO_HOST, "port": STUDIO_PORT,
                                         "lan_enabled": STUDIO_HOST == "0.0.0.0",
                                         "lan_address": lan_address(),
                                         "platform": sys.platform,
                                         "native": IS_MAC,
                                         "action": action_snapshot(),
                                         "tune": {k: TUNE[k] for k in ("role", "result", "saved")}}})


# ============================================================================
# 3. STACK CONTROL / avvio-arresto dello stack (ccllrun servers/stop)
# ============================================================================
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
        start_new_session=True, limit=STREAM_LINE_LIMIT)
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
               "restart": "riavvio in corso...", "tune": "taratura in corso..."}.get(kind, "azione in corso...")
    SERVER_ACTION.update({"kind": kind, "running": True, "output": initial, "ok": None})
    ok = True
    output = [initial]
    lock_fh = None
    try:
        CC_DIR.mkdir(exist_ok=True)
        lock_fh = open(ACTION_LOCK_FILE, "w")
        try:
            if fcntl:   # lock inter-processo solo POSIX / POSIX-only cross-process lock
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
                    if kind == "tune" and line.startswith("{"):
                        TUNE["result"] = json.loads(line)     # ultima riga: il risultato
                    elif line.strip():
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
                if fcntl:
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass
        if kind == "tune" and not ok:
            TUNE["result"] = None
        SERVER_ACTION.update({"kind": kind, "running": False,
                              "output": "\n".join(output), "ok": ok})


# Step standard: l'avvio usa idle_timeout (nessun tetto sulla durata totale,
# vedi run_ccllrun), lo stop un timeout secco perche' e' un'azione breve.
STEP_SERVERS = (("servers",), {"idle_timeout": 90})
STEP_STOP = (("stop",), {"timeout": 20})

CURRENT_ACTION_TASK = None  # task asyncio dell'azione in corso, per /api/cancel
CLEANING = False            # avvio annullato, `ccllrun stop` ancora in corso: niente nuove azioni
CANCELLED_TASK = None       # ultimo task annullato: un secondo cancel() ne fermerebbe la pulizia


def start_server_action(kind, steps):
    global CURRENT_ACTION_TASK
    if SERVER_ACTION.get("running") or CLEANING:
        return False
    # Prenotata subito, non quando il task parte: due richieste insieme non passano entrambe.
    SERVER_ACTION.update({"kind": kind, "running": True, "output": "", "ok": None})
    task = CURRENT_ACTION_TASK = asyncio.create_task(run_server_action(kind, steps))

    def release(done):      # annullato prima di partire: il suo finally non e' mai girato
        if CURRENT_ACTION_TASK is done and SERVER_ACTION["running"]:
            SERVER_ACTION.update({"running": False, "ok": False})
    task.add_done_callback(release)
    return True


async def cancel_action(task):
    """Annulla l'azione e ne attende la pulizia (SIGTERM, poi SIGKILL). Chi arriva secondo
    attende soltanto: un altro cancel() interromperebbe la pulizia e lascerebbe orfani."""
    global CANCELLED_TASK
    if CANCELLED_TASK is not task:
        CANCELLED_TASK = task
        task.cancel()
    await asyncio.wait([task])


async def _stack_action(request, kind, steps, started_msg, busy_msg):
    """Common body of start/stop/restart. / Corpo comune di start/stop/restart."""
    require_csrf(request)
    if not Path(CCLLRUN_BIN).is_file():
        return web.json_response({"ok": False, "error": f"script non trovato: {CCLLRUN_BIN}"}, status=500)
    if SERVER_ACTION["running"] and SERVER_ACTION["kind"] == "tune":
        busy_msg = "taratura in corso: annullala prima"
    started = start_server_action(kind, steps)
    return web.json_response({"ok": True, "accepted": started,
                              "output": started_msg if started else busy_msg})


async def api_start(request):
    return await _stack_action(request, "start", [STEP_SERVERS], "avvio avviato", "avvio gia' in corso")


async def api_stop(request):
    return await _stack_action(request, "stop", [STEP_STOP], "arresto avviato", "azione gia' in corso")


async def api_restart(request):
    return await _stack_action(request, "restart", [STEP_STOP, STEP_SERVERS], "riavvio avviato", "azione gia' in corso")


async def api_cancel(request):
    """Annulla l'avvio/riavvio in corso: cancella il task (run_ccllrun uccide
    il process group del bash) e poi esegue `ccllrun stop` per pulire pid file
    e porte. Uno stop in corso non si annulla."""
    global CLEANING
    require_csrf(request)
    task = CURRENT_ACTION_TASK
    if not SERVER_ACTION.get("running") or task is None or task.done():
        return web.json_response({"ok": True, "output": "nessuna azione da annullare"})
    if SERVER_ACTION.get("kind") == "stop":
        return web.json_response({"ok": False, "output": "un arresto non si puo' annullare"}, status=409)
    kind = SERVER_ACTION["kind"]             # prima dell'attesa: dopo puo' essere partita un'altra azione
    if kind == "tune":      # nessun server avviato: niente da fermare
        await cancel_action(task)
        return web.json_response({"ok": True, "output": "taratura annullata"})
    if CANCELLED_TASK is task:      # ferma i server chi ha annullato per primo
        await cancel_action(task)
        return web.json_response({"ok": True, "output": "annullamento gia' in corso"})
    CLEANING = True         # un avvio accettato adesso verrebbe fermato dallo stop qui sotto
    try:
        await cancel_action(task)
        code, out = await run_ccllrun("stop", timeout=20)
        msg = SERVER_ACTION.get("output", "") + "\n[ccllrun Studio] avvio annullato, server fermati"
        SERVER_ACTION.update({"running": False, "ok": False, "output": msg.strip()})
    finally:
        CLEANING = False
    return web.json_response({"ok": code == 0, "output": "avvio annullato, server fermati"})


# Taratura di ubatch (`ccllrun tune`): misura e salvataggio sono due richieste distinte.
# TUNE = ultima taratura: ruolo, risultato e chiavi della config con cui e' stata fatta.
TUNE = {"role": None, "result": None, "saved": False, "keys": {}}


def tune_keys(role):
    cfg = load_config()
    return {k: cfg.get(k) for k in ("backend", "llama_bin", "kv_type", "ngl", "batch", "batch_small", "ubatch",
                                    "ubatch_small", "big_gguf", "small_gguf", f"extra_{role}_flags")}


async def api_tune(request):
    require_csrf(request)
    role = request.query.get("role")
    if role not in ("big", "small"):
        return web.json_response({"ok": False, "error": "ruolo non valido"}, status=400)
    if SERVER_ACTION["running"]:
        return web.json_response({"ok": False, "error": "un'altra azione e' in corso"}, status=409)
    TUNE.update({"role": role, "result": None, "saved": False, "keys": tune_keys(role)})
    return await _stack_action(request, "tune", [(("tune", role, "--json"), {"idle_timeout": 90})],
                               "taratura avviata", "azione gia' in corso")


async def api_tune_save(request):
    """Salva l'ultimo risultato: il valore viene dal server, mai dalla richiesta."""
    require_csrf(request)
    result, role = TUNE["result"], TUNE["role"]
    if SERVER_ACTION["running"] or not (result and result["updates"]) or TUNE["saved"]:
        return web.json_response({"ok": False, "error": "nessun risultato da salvare"}, status=409)
    if tune_keys(role) != TUNE["keys"]:
        return web.json_response({"ok": False, "error": "la configurazione e' cambiata dopo la misura: "
                                                        "ripeti la taratura"}, status=409)
    TUNE["saved"] = True          # subito: un secondo clic non deve riscrivere la copia di sicurezza
    code, out = await run_ccllrun("tune", role, "--apply", str(result["choice"]), timeout=20)
    if code and TUNE["result"] is result:     # intanto puo' essere partita un'altra taratura
        TUNE["saved"] = False
    text = out.decode(errors="replace").strip()
    return web.json_response({"ok": code == 0, "output" if code == 0 else "error": text},
                             status=200 if code == 0 else 500)


RELAUNCH_TASK = None   # riferimento al task: senza, il GC potrebbe raccoglierlo


async def api_relaunch(request):
    """Riavvia il solo processo server con os.execv: il PID non cambia (il
    wrapper nativo non se ne accorge), i socket si chiudono all'exec (CLOEXEC)
    e la nuova istanza rilegge la config — e' cosi' che il toggle LAN cambia
    bind senza chiudere l'app. Lo stack llama resta attivo: l'autostart lo
    trova gia' coerente e non ricarica i modelli."""
    global RELAUNCH_TASK
    require_csrf(request)

    async def relaunch():
        await asyncio.sleep(0.4)      # consegna la risposta HTTP prima dell'exec
        while CLEANING or SERVER_ACTION["running"] and SERVER_ACTION["kind"] == "tune":
            if CLEANING:        # lo stop in corso fermerebbe i server della nuova istanza
                await asyncio.sleep(0.1)
            else:               # l'exec la lascerebbe orfana
                await cancel_action(CURRENT_ACTION_TASK)
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])
    RELAUNCH_TASK = asyncio.create_task(relaunch())
    return web.json_response({"ok": True, "output": "riavvio di Studio in corso..."})


def _clean_dirs(raw, strict=False):
    """Expand and validate a list of directories. strict=True raises ValueError.
    Espande e valida una lista di cartelle; strict=True solleva ValueError."""
    out = []
    for d in raw or []:
        d = os.path.expanduser(str(d).strip())
        if d and Path(d).is_dir():
            out.append(d)
        elif strict:
            raise ValueError(f"cartella non valida: {d or '(vuota)'}")
    return out


def _linux_terminal_cmd(shell_cmd):
    """First available terminal emulator on Linux, or None.
    Primo emulatore di terminale disponibile su Linux, o None."""
    for term, args in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]),
                       ("konsole", ["-e"]), ("xfce4-terminal", ["-x"]), ("xterm", ["-e"])):
        path = shutil.which(term)
        if path:
            return [path, *args, "bash", "-lc", shell_cmd + "; exec bash"]
    return None


async def api_launch(request):
    """Open Claude Code (ccllrun) in a terminal in the chosen folder.
    macOS: Terminal.app via osascript; Linux: first terminal emulator found.
    Apre Claude Code (ccllrun) in un terminale nella cartella scelta."""
    require_csrf(request)
    data = await request.json()
    cwd = os.path.expanduser((data.get("cwd") or "").strip())
    if not cwd or not Path(cwd).is_dir():
        return web.json_response({"ok": False, "error": f"cartella non valida: {cwd or '(vuota)'}"}, status=400)
    try:
        add_dirs = _clean_dirs(data.get("add_dirs"), strict=True)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    # quoting con shlex (un path con $ o ` dentro doppie virgolette espanderebbe)
    extra = "".join(" --add-dir " + shlex.quote(d) for d in add_dirs)
    shell_cmd = f"cd {shlex.quote(cwd)} && {shlex.quote(CCLLRUN_BIN)}{extra}"
    if IS_MAC:
        # escaping come stringa AppleScript: "\" e '"' vanno protetti
        as_cmd = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
        argv = ["osascript",
                "-e", f'tell application "Terminal" to do script "{as_cmd}"',
                "-e", 'tell application "Terminal" to activate']
    elif IS_LINUX:
        argv = _linux_terminal_cmd(shell_cmd)
        if not argv:
            return web.json_response({"ok": False, "error": "nessun terminale trovato: avvia a mano "
                                      f"`{shell_cmd}`"}, status=501)
    else:
        return web.json_response({"ok": False, "error": "apertura del terminale non disponibile su questa piattaforma"},
                                 status=501)
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=not IS_MAC)
    if IS_MAC:
        out, _ = await proc.communicate()
        return web.json_response({"ok": proc.returncode == 0, "output": out.decode(errors="replace").strip()})
    return web.json_response({"ok": True, "output": "terminale aperto"})  # emulator stays alive: don't wait


# ============================================================================
# 4. CHAT = claude -p + PERMESSI / chat headless e approvazioni
# ============================================================================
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
# Attesa massima di una risposta. Alla scadenza il TURNO finisce: con un semplice
# "deny" il modello provava un comando diverso, e con l'utente assente andava avanti
# per ore (18 richieste da 10 minuti). permtool.py ha un timeout piu' lungo.
PERM_TIMEOUT = float(os.environ.get("STUDIO_PERM_TIMEOUT", "600"))
PERM_TURNS = {}      # token -> turno in corso: proc, closed (motivo), closing (Event), tree


def perm_interrupt(reason):
    """Deny + interrupt: Claude Code chiude il turno senza richiamare il modello."""
    return {"behavior": "deny", "interrupt": True, "message": f"Turno interrotto: {reason}."}


def close_perm_turn(token, reason):
    """Chiude il turno: scioglie le altre card in attesa e fotografa i processi,
    cosi' api_claude puo' fermare anche i comandi rimasti in background."""
    turn = PERM_TURNS.get(token)
    if turn and not turn["closed"]:
        turn["closed"] = reason
        turn["tree"] = process_tree(turn["proc"].pid)
        turn["closing"].set()
    for e in PERM_PENDING.values():
        if token and e["token"] == token and e["reply"] is None:
            e["reply"] = perm_interrupt(reason)
            e["event"].set()


def process_tree(pid=None, known=()):
    """{(pid, data di avvio)} di `pid`, dei processi `known` ancora vivi e di tutti i
    discendenti. Il Bash tool di Claude Code gira in un process group suo: ne'
    proc.kill() ne' killpg() lo raggiungono. La data di avvio smaschera i pid riusati."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart="], capture_output=True,
                             text=True, timeout=5, env={**os.environ, "LC_ALL": "C"}).stdout
    except Exception:
        return set()
    start, kids = {}, {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3:
            start[int(parts[0])] = parts[2].strip()
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    todo = [p for p, st in known if start.get(p) == st]
    if pid in start:
        todo.append(pid)
    found = set()
    while todo:
        p = todo.pop()
        if p in start and (p, start[p]) not in found:
            found.add((p, start[p]))
            todo += kids.get(p, [])
    return found


def kill_tree(proc, known=()):
    """Uccide claude e tutti i discendenti, piu' quelli gia' fotografati in `known`
    (dopo l'uscita di claude non risultano piu' suoi figli)."""
    root = proc.pid if proc.returncode is None else None
    # Prima si congela tutto, rileggendo finche' non compaiono figli nuovi: un processo
    # fermo non puo' ne' lanciarne altri ne' uscire (e liberare il pid) prima del KILL.
    targets = set()
    for _ in range(10):
        new = process_tree(root, set(known) | targets) - targets
        if not new:
            break
        targets |= new
        for pid, _start in new:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGSTOP)
    if root:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    for pid, _start in targets:
        if pid != proc.pid:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


async def api_perm_ask(request):
    # chiamata da permtool.py (localhost), non dalla GUI: niente CSRF
    global PERM_SEQ
    data = await request.json()
    turn = PERM_TURNS.get(data.get("token") or "")
    if turn and turn["closed"]:       # turno gia' chiuso: niente altre card
        return web.json_response(perm_interrupt(turn["closed"]))
    if data.get("cwd") and already_allowed(data["cwd"], data.get("tool_name") or "", data.get("input") or {}):
        return web.json_response({"behavior": "allow", "updatedInput": data.get("input") or {}})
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
        await asyncio.wait_for(entry["event"].wait(), timeout=PERM_TIMEOUT)
    except asyncio.TimeoutError:
        if entry["reply"] is None:    # la risposta puo' arrivare insieme alla scadenza
            reason = (f"nessuna risposta alla richiesta di permesso ({entry['info']['tool_name']}) "
                      f"entro {PERM_TIMEOUT / 60:g} minuti")
            entry["reply"] = perm_interrupt(reason)
            close_perm_turn(entry["token"], reason)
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


_SHELL_SEPS = {"&&", "||", ";", "|", "&", "|&", ";;", "(", ")", "\n"}
# Keywords are not commands: the command follows them (do ./calc, if test ...).
# Le parole chiave non sono comandi: il comando e' quello che segue.
_SHELL_KEYWORDS = {"do", "done", "then", "else", "elif", "fi", "if", "while", "until",
                   "!", "{", "}", "time", "esac", "in"}
# Their header (for x in a b; ...) is not a command / La loro intestazione non e' un comando.
_SHELL_HEADERS = {"for", "select", "case", "function"}
_HEREDOC_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def strip_heredocs(command):
    """Drop heredoc bodies: their lines are data, not commands.
    Rimuove il corpo degli heredoc: sono dati, non comandi."""
    out, delims = [], []
    for line in command.split("\n"):
        if delims:
            tabs, word = delims[0]
            if (line.lstrip("\t") if tabs else line) == word:
                delims.pop(0)
            continue
        out.append(line)
        delims += [(m.group(1) == "-", m.group(3)) for m in _HEREDOC_RE.finditer(line)]
    return "\n".join(out)


def bash_command_names(command):
    """Command name of every sub-command, including loops, pipes and $(...):
    'cd x && for e in a; do out=$(printf x | ./calc); done | sort' ->
    ['cd', 'printf', './calc', 'sort'].
    Claude Code checks each sub-command of a compound command against the rules,
    so a rule on the first word alone (Bash(cd:*)) never covers the rest.
    Nome di ogni sotto-comando (anche in cicli, pipe e $(...)). Claude Code valuta
    ogni pezzo di un comando composto: una regola sul primo comando non basta."""
    text = strip_heredocs(command).replace("\n", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        toks = text.split()
    names, expect, header = [], True, False
    for t in toks:
        if t in _SHELL_SEPS:
            expect = True
            if t != "(" and t != "|":
                header = False
        elif header:
            continue                    # for x in a b c -> skip until ';'
        elif expect:
            if t in _SHELL_KEYWORDS:
                continue
            if t in _SHELL_HEADERS:
                header = True
                continue
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
                continue                # VAR=value cmd -> cmd ; out=$(cmd) -> cmd
            if t not in names:
                names.append(t)
            expect = False
    return names


def perm_rules_for(tool_name, tool_input):
    """Rules saved by 'Consenti sempre' / Regole salvate da 'Consenti sempre'."""
    if tool_name == "Bash":
        names = bash_command_names(str((tool_input or {}).get("command", "")))
        return [f"Bash({n}:*)" for n in names] or ["Bash"]
    return [tool_name]


def project_allow_rules(cwd):
    try:
        cfg = json.loads((Path(cwd) / ".claude" / "settings.local.json").read_text())
        return list((cfg.get("permissions") or {}).get("allow") or [])
    except Exception:
        return []


# Commands whose path arguments are written (or deleted) / comandi che scrivono gli argomenti.
_WRITERS = {"tee", "cp", "mv", "rm", "rmdir", "mkdir", "touch", "ln", "install", "rsync",
            "dd", "truncate", "chmod", "chown", "unzip", "tar"}
_SAFE_SINKS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}


def writes_outside(command, cwd):
    """True se il comando scrive (o potrebbe scrivere) fuori dalla cartella del progetto:
    redirezioni, comandi in _WRITERS, `-o file`, `of=file`. Segue i `cd`. Nel dubbio
    (variabili, ~, glob, sintassi non analizzabile) risponde True: meglio una card in
    piu'. Non puo' sapere cosa scrive un programma dal suo interno."""
    text = strip_heredocs(command).replace("\n", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split, lex.commenters = True, ""
        toks = list(lex)
    except ValueError:
        return True
    root = os.path.realpath(cwd)
    base = root                         # None = cartella corrente sconosciuta

    def outside(path):
        if path in _SAFE_SINKS:
            return False
        if not path or re.search(r"[$~*?`\[{]", path) or (base is None and not path.startswith("/")):
            return True
        full = os.path.realpath(os.path.join(base or "/", path))
        return full != root and not full.startswith(root.rstrip("/") + "/")

    name, prev, i = "", "", 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if t.startswith("#") and "\n" in command:
            return True                 # commento: puo' nascondere le righe dopo
        if t and set(t) <= set("();<>|&"):
            if ">" in t:
                target = toks[i] if i < len(toks) else ""
                i += 1
                if not (t.endswith(">&") and re.fullmatch(r"\d+|-", target)) and outside(target):
                    return True
            elif "<" in t:
                i += 1                  # input: solo lettura
            else:
                if name == "cd" and prev == "cd":
                    base = None         # cd senza argomenti: home
                name = prev = ""
            continue
        if not name:
            if t in _SHELL_KEYWORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
                continue
            name = os.path.basename(t)
            if name in ("pushd", "popd"):
                base = None
        elif name == "cd":
            base = None if outside(t) else os.path.realpath(os.path.join(base or "/", t))
        elif prev in ("-o", "--output") or t.startswith(("of=", "--output=")):
            if outside(t.split("=", 1)[-1]):
                return True
        elif re.match(r"-o.", t) and outside(t[2:]) and "/" in t:
            return True
        elif name in _WRITERS and not t.startswith("-") and outside(t):
            return True
        prev = t
    return False


def already_allowed(cwd, tool_name, tool_input):
    """True if the project's saved rules already cover this request. Claude Code may
    not reload settings.local.json in the middle of a turn, so Studio answers itself
    instead of asking again. / True se le regole salvate coprono gia' la richiesta:
    Claude Code puo' non rileggere settings.local.json a meta' turno."""
    allow = set(project_allow_rules(cwd))
    if tool_name in allow:
        return True
    if tool_name != "Bash" or not allow:
        return False
    command = str((tool_input or {}).get("command", ""))
    if "`" in command or "<(" in command or ">(" in command:
        return False                # backtick / process substitution: chiedi sempre
    if writes_outside(command, cwd):
        return False                # una regola sul nome del comando non copre dove scrive
    names = bash_command_names(command)
    return bool(names) and all(f"Bash({n}:*)" in allow for n in names)


def add_allow_rules(cwd, rules):
    """Aggiunge regole permissions.allow in .claude/settings.local.json del progetto."""
    p = Path(cwd) / ".claude" / "settings.local.json"
    try:
        cfg = json.loads(p.read_text())
    except Exception:
        cfg = {}
    allow = cfg.setdefault("permissions", {}).setdefault("allow", [])
    new = [r for r in rules if r not in allow]
    if new:
        allow.extend(new)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2) + "\n")
    return ", ".join(rules)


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
            try:     # una regola per sotto-comando: Bash(cd:*), Bash(./calc:*), ...
                saved = add_allow_rules(info["cwd"], perm_rules_for(info["tool_name"], info["input"]))
            except Exception as exc:
                saved = f"(regola non salvata: {exc})"
    else:
        entry["reply"] = {"behavior": "deny",
                          "message": "L'utente ha negato il permesso da ccllrun Studio."}
    entry["event"].set()
    return web.json_response({"ok": True, "saved_rule": saved})


EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")


def effort_levels(cfg, props) -> list:
    """Livelli di effort selezionabili in chat: quelli dichiarati dal template in /props.
    Vuoto con --reasoning off (llama.cpp rifiuta qualsiasi livello) o se non dichiarati."""
    if cfg.get("reasoning_effort") == "off":
        return []
    raw = ((props or {}).get("chat_template_caps") or {}).get("reasoning_effort_levels")
    return [lv for lv in EFFORT_LEVELS if isinstance(raw, list) and lv in raw]


def cc_effort_level(cfg) -> str:
    """CLAUDE_CODE_EFFORT_LEVEL da reasoning_effort (come il launcher ccllrun):
    "" -> high (default del template), off -> auto (nessun effort: con
    --reasoning off qualsiasi livello da' 500), altrimenti lo stesso livello."""
    eff = str(cfg.get("reasoning_effort") or "")
    return {"": "high", "off": "auto"}.get(eff, eff)


async def api_claude(request):
    require_csrf(request)
    data = await request.json()
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return web.json_response({"ok": False, "error": "prompt vuoto"}, status=400)
    cwd = os.path.expanduser((data.get("cwd") or "").strip() or str(Path.home()))
    if not Path(cwd).is_dir():
        return web.json_response({"ok": False, "error": f"cartella non valida: {cwd}"}, status=400)
    add_dirs = _clean_dirs(data.get("add_dirs"))

    cfg = load_config()
    # qui serve la catena intera (proxy -> modello grande); occupato non vuol dire fermo
    code, _ = await probe(f"http://127.0.0.1:{cfg['proxy_port']}/v1/models")
    if code != 200 and not (code == BUSY and pid_alive("proxy.pid")):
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
        # alias: haiku (task di sfondo, Explore) -> small; sonnet/opus -> big.
        # ANTHROPIC_SMALL_FAST_MODEL e' deprecata ma resta per le versioni vecchie.
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": str(cfg.get("model_small", "small-fast")),
        "ANTHROPIC_DEFAULT_SONNET_MODEL": str(cfg.get("model_big", "qwen-big")),
        "ANTHROPIC_DEFAULT_OPUS_MODEL": str(cfg.get("model_big", "qwen-big")),
        "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
        # effort: llama.cpp lo traduce nel reasoning_effort del template, quindi
        # segue reasoning_effort e non l'effortLevel globale ("low" lascia Qwen4
        # quasi senza ragionamento). Stessa regola del launcher (cc_effort_level).
        "CLAUDE_CODE_EFFORT_LEVEL": env.get("CLAUDE_CODE_EFFORT_LEVEL") or cc_effort_level(cfg),
        # Soglia di auto-compact (minimo 100k), sotto a ctx_big per compattare
        # PRIMA dell'OOM Metal. Output basso per lasciare spazio al contesto.
        # Coerente con lo script ccllrun.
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
    # finestra vera (solo llama.cpp): per un id sconosciuto CC assumerebbe 1M
    # (se ctx_big e' vuoto nel config resta il default del launcher: non lo dichiariamo)
    if (cfg.get("backend", "llama.cpp") == "llama.cpp" and cfg.get("ctx_big")
            and not env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS")):
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(cfg["ctx_big"])
    # effort scelto in chat: vince su config e ambiente (il proxy lo adatta comunque
    # ai livelli dell'upstream). Con --reasoning off resta spento.
    if data.get("effort") in EFFORT_LEVELS and cfg.get("reasoning_effort") != "off":
        env["CLAUDE_CODE_EFFORT_LEVEL"] = data["effort"]
    perm_mode = data.get("permission_mode") or "acceptEdits"
    cmd = [CLAUDE_BIN, "-p", "--output-format", "stream-json", "--verbose",
           "--permission-mode", perm_mode]
    # token in tempo reale: --include-partial-messages aggiunge eventi
    # stream_event con i delta (thinking_delta/text_delta). La GUI li chiede
    # sempre: servono al contatore dei token ("Token live" decide solo se mostrare il testo).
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

    # Tetto alla dimensione di ogni file scritto da claude e dai suoi comandi: un
    # programma in loop con l'output rediretto ha riempito il disco (150 GB in 10 min).
    # Superato il tetto il kernel ferma il processo (SIGXFSZ). Stessa regola nel launcher.
    cmd = file_limit_prefix(cfg) + cmd

    async with CLAUDE_SEM:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LINE_LIMIT)   # un evento stream-json = una riga, anche enorme
        except FileNotFoundError:
            return web.json_response({"ok": False, "error": f"claude non trovato ({CLAUDE_BIN})"}, status=500)
        turn = {"proc": proc, "closed": "", "closing": asyncio.Event(), "tree": set()}
        if perm_token:
            PERM_TURNS[perm_token] = turn
        # stderr va drenato IN PARALLELO a stdout: se claude riempie il pipe
        # (64 KB) mentre leggiamo solo stdout, il processo si blocca (deadlock)
        stderr_task = asyncio.ensure_future(proc.stderr.read())
        guard_task = asyncio.ensure_future(turn_guard(request, turn, perm_token))
        try:
            proc.stdin.write(prompt.encode())
            with contextlib.suppress(ConnectionError):   # claude gia' uscito: lo dice il codice d'uscita
                await proc.stdin.drain()
            proc.stdin.close()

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
                error = ""
                if turn["closed"]:      # l'interrupt fa uscire claude con codice 1: spiega il motivo vero
                    error = f"turno interrotto: {turn['closed']}. Scrivi «continua» per riprendere."
                elif proc.returncode != 0:
                    err = (await stderr_task).decode(errors="replace")[-1500:]
                    error = f"claude è uscito con codice {proc.returncode}: {err.strip()}"
            except (ConnectionResetError, asyncio.CancelledError):
                raise
            except Exception as exc:
                # any other failure (e.g. a line over the limit): tell the UI why,
                # instead of a bare "Load failed". / messaggio chiaro alla UI
                error = f"lettura dello stream di claude fallita: {exc}"
            if error:
                await resp.write((json.dumps({"type": "studio_error", "error": error}) + "\n").encode())
            await resp.write_eof()
            return resp
        finally:
            # comunque finisca il turno: niente claude orfani ne' comandi in background
            guard_task.cancel()
            stderr_task.cancel()
            if proc.returncode is None or turn["tree"]:
                kill_tree(proc, turn["tree"])
            close_perm_turn(perm_token, "il turno e' finito")
            PERM_TURNS.pop(perm_token, None)


def file_limit_prefix(cfg):
    """Prefisso di comando che applica cc_max_file_gb (0 = nessun tetto)."""
    try:
        gb = int(cfg.get("cc_max_file_gb") if cfg.get("cc_max_file_gb") not in (None, "") else DEFAULTS["cc_max_file_gb"])
    except (TypeError, ValueError):
        gb = DEFAULTS["cc_max_file_gb"]
    if gb <= 0 or not Path("/bin/bash").is_file():
        return []
    # bash conta in blocchi da 1024 byte; un limite ereditato piu' basso resta valido
    return ["/bin/bash", "-c", 'ulimit -f "$0" 2>/dev/null; exec "$@"', str(gb * 1024 * 1024)]


async def turn_guard(request, turn, token):
    """Ferma il turno quando il client se ne va (Stop, pagina chiusa) o il permesso
    scade. Serve un controllo attivo: con una card in attesa claude non scrive nulla,
    quindi il ciclo di api_claude non si accorgerebbe della disconnessione."""
    while True:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(turn["closing"].wait(), timeout=1)
            await asyncio.sleep(5)              # claude chiude da se' con l'interrupt
            break
        if request.transport is None or request.transport.is_closing():
            close_perm_turn(token, "il client si e' disconnesso")
            break
    kill_tree(turn["proc"], turn["tree"])       # stdout si chiude e api_claude esce


# ============================================================================
# 5. TERMINAL, SKILLS & FILES / terminale, comandi, file
# ============================================================================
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


def is_own_mac(request):
    """True only for a page opened on this machine at a loopback address.

    WebSockets ignore CORS and the csrf value is public, so any web site open in the browser
    could ask for a shell: Host and Origin must be ours too (this also stops DNS rebinding).
    Solo questa macchina: un sito qualsiasi aperto nel browser non deve avere una shell."""
    try:
        if not ipaddress.ip_address(request.remote or "").is_loopback:
            return False
        host = urlparse(f"//{request.host}").hostname
    except ValueError:
        return False
    origin = request.headers.get("Origin")
    return host in ("127.0.0.1", "localhost", "::1") and origin in (None, f"http://{request.host}")


async def api_term(request):
    if not is_own_mac(request):
        raise web.HTTPForbidden(text="il terminale e' disponibile solo sul computer che esegue Studio")
    # l'handshake WS non porta header custom da fetch(): token in query, come l'header CSRF
    if request.query.get("csrf") != "ccllrun-studio":
        raise web.HTTPForbidden(text="missing csrf token")
    if not HAS_PTY:
        raise web.HTTPNotImplemented(text="terminale non disponibile su questa piattaforma (serve un sistema POSIX)")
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
        shell = os.environ.get("SHELL") or ("/bin/zsh" if IS_MAC else "/bin/bash")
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


# ============================================================================
# 6. WEB RESEARCH / ricerca web
# ============================================================================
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
    headers = {"User-Agent": "ccllrun-Studio/0.1.2 (+local research)"}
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
    headers = {"User-Agent": "ccllrun-Studio/0.1.2 (+local research)"}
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


# ============================================================================
# 7. MODELS / modelli locali e download da Hugging Face
# ============================================================================
# -------------------------------------------------------- Hugging Face models
HF_HEADERS = {"User-Agent": "ccllrun-Studio/0.1.2"}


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


_PROFILE_CACHE = {}   # (path, mtime_ns, size) -> profile


def gguf_profile(path):
    """GGUF facts via ggufinfo.profile(), cached by (path, mtime, size): the doctor
    polls /api/status often and must not re-parse a multi-GB header every time.
    Fatti sul GGUF via ggufinfo, in cache per (path, mtime, size): /api/status e'
    in polling e non deve rileggere l'header ogni volta."""
    if not ggufinfo or not path:
        return {}
    try:
        p = Path(path).expanduser()
        st = p.stat()
    except OSError:
        return {}
    if not p.is_file():
        return {}
    key = (str(p), st.st_mtime_ns, st.st_size)
    prof = _PROFILE_CACHE.get(key)
    if prof is None:
        prof = ggufinfo.profile(str(p))
        if len(_PROFILE_CACHE) > 32:
            _PROFILE_CACHE.clear()
        _PROFILE_CACHE[key] = prof
    return prof


def gguf_is_embedding(path):
    """Reason string if the GGUF is an embedding model (no stop token -> chat loops),
    else "". Motivo se il GGUF e' un modello di embedding (nessuno stop token ->
    loop in chat), altrimenti stringa vuota."""
    if not gguf_profile(path).get("embedding"):
        return ""
    return "è un modello di embedding, non può servire la chat (usalo in embed_gguf)"


def template_problem(path, flags):
    """Why the --chat-template-file in the extra flags does not fit the GGUF, or "".
    The launcher drops it with the same rule (ggufinfo.template_mismatch).
    Perche' il template negli extra flags non va bene per il GGUF, altrimenti ""."""
    template = ggufinfo.flag_template(flags) if ggufinfo else ""
    if not template:
        return ""
    why = ggufinfo.template_mismatch(gguf_profile(path).get("turn_markers"), template)
    return f"{template}: è di un altro tipo di modello ({why})" if why else ""


def gguf_facts(path):
    """Info lines (not errors) for the doctor: arch, Qwen4 pre-tokenizer override, MTP.
    Righe informative (non errori) per il doctor: arch, override pre-tokenizer, MTP."""
    prof = gguf_profile(path)
    if not prof.get("ok"):
        return []
    facts = []
    if prof.get("arch"):
        facts.append(f"arch {prof['arch']}")
    if prof.get("pretok_override"):
        pre = prof.get("pre_tokenizer")
        facts.append(f"{pre.capitalize()}: pre-tokenizer '{pre}' nativo da llama.cpp 1.1.1; "
                     f"con build precedenti il launcher riprova con l'override {prof['pretok_override']}")
    if prof.get("mtp_layers", 0) > 0:
        facts.append(f"MTP disponibile ({prof['mtp_layers']} layer): abilita spec_mtp")
    return facts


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
    for key in ("reasoning_effort", "reasoning_effort_small"):
        val = cfg.get(key)
        if val not in (None, "") and str(val) not in REASONING_EFFORTS:
            errors.append(f"{key} deve essere vuoto oppure uno tra: off, low, high, xhigh")
    if backend not in {"llama.cpp", "mlx-lm"}:
        errors.append("backend deve essere llama.cpp oppure mlx-lm")
        return errors
    if backend == "mlx-lm" and not IS_MAC:
        errors.append("il backend mlx-lm richiede macOS su Apple Silicon: su questa piattaforma usa llama.cpp")
    if backend == "llama.cpp":
        for key in ("big_gguf", "small_gguf"):
            value = str(cfg.get(key) or "").strip()
            if value and not value.lower().endswith(".gguf"):
                errors.append(f"{key} deve puntare a un file .gguf")
            elif value:
                emb = gguf_is_embedding(os.path.expanduser(value))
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
                async with s.get(url, headers=HF_HEADERS) as r:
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
            async with s.get(url, headers=HF_HEADERS) as r:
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
            async with s.get(f"https://huggingface.co/api/models/{repo}", headers=HF_HEADERS) as r:
                if r.status != 200:
                    return web.json_response({"ok": False, "error": f"Hugging Face HTTP {r.status}"}, status=502)
                meta = await r.json(content_type=None)
            readme = ""
            async with s.get(f"https://huggingface.co/{repo}/raw/main/README.md", headers=HF_HEADERS) as r:
                if r.status == 200:
                    readme = await r.text(errors="replace")
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"info modello non riuscite: {exc}"}, status=502)
    siblings = []
    author = repo.split("/", 1)[0]
    try:
        async with ClientSession(timeout=ClientTimeout(total=15)) as s:
            async with s.get(f"https://huggingface.co/api/models?author={quote_plus(author)}&limit=8&sort=downloads&direction=-1",
                             headers=HF_HEADERS) as r:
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
            async with s.get(url, headers=HF_HEADERS) as r:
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
    if fmt == "mlx" and not IS_MAC:
        return web.json_response({"ok": False, "error": "MLX disponibile solo su macOS (Apple Silicon): usa un GGUF"}, status=400)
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


# ============================================================================
# 8. CONFIG, MCP, LOGS, /v1 PROXY / config, MCP, log, proxy /v1
# ============================================================================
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


# --------------------------------------------------- reverse proxy /v1 -> proxy.py
V1_SKIP = {"host", "content-length", "transfer-encoding", "accept-encoding", "content-encoding",
           "connection"}


async def v1_forward(request):
    cfg = load_config()
    upstream = f"http://127.0.0.1:{cfg.get('proxy_port') or 8765}{request.path_qs}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in V1_SKIP}
    # Streamed, not read(): PDFs can exceed the app limit; proxy.py has its own (1 GB).
    # Inoltrato man mano: i PDF possono superare il limite dell'app.
    body = request.content if request.body_exists else None
    if body is not None and request.content_length is not None:
        headers["Content-Length"] = str(request.content_length)
    resp = None
    try:
        async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as s:
            async with s.request(request.method, upstream, data=body, headers=headers) as up:
                resp = web.StreamResponse(status=up.status, headers={
                    k: v for k, v in up.headers.items() if k.lower() not in V1_SKIP})
                await resp.prepare(request)
                async for chunk in up.content.iter_any():
                    await resp.write(chunk)
                await resp.write_eof()
                return resp
    except (ClientError, OSError) as exc:
        if resp is not None:        # risposta gia' iniziata: un secondo JSON la romperebbe
            raise
        return web.json_response({"type": "error", "error": {
            "type": "api_error", "message": f"proxy non raggiungibile: {exc}"}}, status=502)


async def v1_proxy(request):
    """/v1 for LAN clients (Claude Code or OpenAI-style), through proxy.py like the CLI.

    If the client leaves, the upstream request is dropped too, or the model would go on
    reading the prompt for nobody. / Se il client chiude, si ferma anche il modello."""
    work = asyncio.ensure_future(v1_forward(request))
    try:
        while not (await asyncio.wait({work}, timeout=1))[0]:
            if request.transport is None:
                raise asyncio.CancelledError
        return work.result()
    finally:
        work.cancel()


# ============================================================================
# 9. PAGES, LIFECYCLE & ROUTES / pagine, ciclo di vita, rotte
# ============================================================================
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
    app.router.add_post("/api/tune", api_tune)
    app.router.add_post("/api/tune/save", api_tune_save)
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
