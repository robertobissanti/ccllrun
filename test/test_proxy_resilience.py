#!/usr/bin/env python3
"""Connessioni cadute, modello in caricamento e suggerimento sui crash.

    ~/.ccllrun/venv/bin/python test/test_proxy_resilience.py
"""
import asyncio
import copy
import json
import os
import socket
import sys
import time

from aiohttp import ClientSession, web

os.environ["CCRUN_CRASH_HINT"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proxy  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


# ---- 1. crash hint (puro) -------------------------------------------------- #
def convo(*outs, tool="Bash", cmd=""):
    msgs = [{"role": "user", "content": "vai"}]
    for i, o in enumerate(outs):
        msgs += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": tool, "input": {"i": i, "command": cmd}}]},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": o}]}]
    return {"messages": msgs}


b = convo("ok", "rc=133", "rc=133")
check("un solo suggerimento, sul primo crash", proxy.hint_crash(b) == 1
      and "DiagnosticReports" in b["messages"][4]["content"][0]["content"]
      and b["messages"][6]["content"][0]["content"] == "rc=133")
c = convo("ok", "rc=133", "rc=133", "altro")
proxy.hint_crash(c)
check("prefisso identico al turno dopo (cache)", c["messages"][:7] == b["messages"])
for txt in ("code=133", "exit_code: 139", "zsh: trace trap  ./calc", "Segmentation fault: 11", "exit code 139"):
    check(f"riconosce {txt!r}", proxy.hint_crash(convo(txt)) == 1)
for txt in ("rc=0", "exit 1", "riga 133", "rc=1330", "code=1", "barcode=133"):
    check(f"ignora {txt!r}", proxy.hint_crash(convo(txt)) == 0)
# uscite vere di Claude Code 2.1.331 con programmi che terminano per un segnale
for txt in ("Exit code 133", "Exit code 139\nriga", "test 1: FAIL (exit 139)", "zsh:1: abort      ./x",
            "./t.sh: line 2: 34015 Trace/BPT trap: 5       ./c133", "make: *** [run] Abort trap: 6",
            "returncode -5", "CalledProcessError: Command '['./c']' died with <Signals.SIGSEGV: 11>."):
    check(f"riconosce {txt!r}", proxy.hint_crash(convo(txt)) == 1)
    check(f"anche a blocchi {txt!r}", proxy.hint_crash(convo([{"type": "text", "text": txt}])) == 1)
# testo che parla di crash: non deve consumare l'unico suggerimento
for txt in ("Se termina con exit code 139 e' un segmentation fault; 134 = abort.", "returncode 0",
            "Fix segmentation fault in parser (#12)", "error code 138 lines skipped", "rc=139 means the process segfaulted", "c133 -> 133", "133"):
    check(f"ignora {txt!r}", proxy.hint_crash(convo(txt)) == 0)
for cmd, txt, want in (('./c; echo $?', "134", 1), ('./c; echo "---$?---"', "---133---", 1),
                       ('for f in a b; do ./$f; echo "$f -> $?"; done', "a -> 0\nb -> 139", 1),
                       ('./c | cat; echo "${pipestatus[1]}"', "133", 1), ('./c || echo "codice $?"', "codice 133", 1), ('./c; echo "esito:     $?"', "esito:     133", 1),
                       ('./c; echo "rc=$? su $f"', "rc=139 su a.txt", 1), ('./t; test $? -eq 0', "test 139 passato", 0),
                       ('./calc 130+3; echo "esce $?"', "133\nesce 0", 0), ('./c; echo $?', "valore=" + " " * 201 + "139\n0", 0), ('cc x.c; echo "[$?]"', "x.c:139:5: warning\n[0]", 0)):
    check(f"{cmd!r} -> {want}", proxy.hint_crash(convo(txt, cmd=cmd)) == want)
t0 = time.monotonic()
for cmd, txt in (("a" * 30000, "ok"), ("echo aa bb $? " * 2000, "ok\n" * 8000), ("ls", "exit code status rc " * 50000), ("echo $?", " " * 30000 + "x"),
                 ("ls", "rc" + " " * 30000 + "x"), ("ls", ("rc 139" + " " * 200 + "x") * 200), ("echo $?;" * 5000, "ok\n" * 10000),
                 ("".join(f"echo label{i} $?;" for i in range(3000)), "riga 133 di testo\n" * 50000), ("echo status=$?", "139 " * 250000)):
    proxy.shows_crash(cmd, txt)
check("comandi e risultati enormi: tempo trascurabile", time.monotonic() - t0 < 1, f"{time.monotonic() - t0:.2f} s")
check("solo Bash", proxy.hint_crash(convo("rc=133", tool="Read")) == 0)


# ---- 2. connessioni -------------------------------------------------------- #
class Up:
    """Upstream grezzo: esegue un'azione per ogni POST (drop, loading, ok)."""
    def __init__(self, plan):
        self.plan, self.posts = list(plan), 0

    async def conn(self, r, w):
        try:
            while True:
                head = (await r.readuntil(b"\r\n\r\n")).decode().lower()
                n = next((int(h.split(":")[1]) for h in head.split("\r\n") if h.startswith("content-length")), 0)
                await r.readexactly(n)
                act = "ok"
                if head.startswith("post"):
                    self.posts += 1
                    act = self.plan.pop(0) if self.plan else "ok"
                if act == "drop":
                    break
                code, out = (503, {"error": {"message": "Loading model"}}) if act == "loading" else \
                            (500, {"error": {"message": "rotto"}}) if act == "err" else (200, {"ok": True})
                out = json.dumps(out).encode()
                w.write(f"HTTP/1.1 {code} X\r\ncontent-type: application/json\r\ncontent-length: {len(out)}\r\n\r\n".encode() + out)
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        w.close()


async def net():
    async def ask(plan, port):
        up = Up(plan)
        srv = await asyncio.start_server(up.conn, "127.0.0.1", port)
        async with ClientSession() as s:
            r = await s.post(f"http://127.0.0.1:{pport}/v1/messages",
                             json={"model": f"m{port}", "messages": [{"role": "user", "content": "x" * 200000}]})
            code = r.status
        srv.close()
        return code, up.posts

    runner = web.AppRunner(proxy.make_app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    pport = site._server.sockets[0].getsockname()[1]
    proxy.pick_upstream = lambda model: f"http://127.0.0.1:{model[1:]}"
    got = await asyncio.gather(ask(["drop"], 8931), ask(["loading", "loading"], 8932),
                               ask(["drop"] * 9, 8933), ask(["err"], 8934))
    check("connessione caduta: riprova e risponde", got[0] == (200, 2), str(got[0]))
    check("modello in caricamento: attende", got[1] == (200, 3), str(got[1]))
    check("cade sempre: 502 dopo 4 tentativi", got[2] == (502, 4), str(got[2]))
    check("errore vero: nessun nuovo tentativo", got[3] == (500, 1), str(got[3]))
    await runner.cleanup()

asyncio.run(net())


# ---- 3. Stop durante il prefill -------------------------------------------- #
async def stop(api):
    """Il client chiude prima che l'upstream risponda: la richiesta a monte cade subito."""
    got, gone = asyncio.Event(), asyncio.Event()

    async def silent(r, w):                 # come llama-server in prefill: nessun header
        if b"POST" in await r.readuntil(b"\r\n\r\n"):
            got.set()
        while await r.read(65536):
            pass
        gone.set()
        w.close()
    up = await asyncio.start_server(silent, "127.0.0.1", 0)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = await asyncio.create_subprocess_exec(
        sys.executable, proxy.__file__, stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, "CCRUN_PROXY_PORT": str(port), "CCRUN_UPSTREAM_API": api,
             "CCRUN_UPSTREAM": f"http://127.0.0.1:{up.sockets[0].getsockname()[1]}"})
    try:
        for _ in range(100):
            try:
                _, w = await asyncio.open_connection("127.0.0.1", port)
                break
            except OSError:
                await asyncio.sleep(0.1)
        body = b'{"model":"m","stream":true,"messages":[{"role":"user","content":"x"}]}'
        w.write(b"POST /v1/messages HTTP/1.1\r\nhost: x\r\ncontent-length: %d\r\n\r\n" % len(body) + body)
        await asyncio.wait_for(got.wait(), 5)
        await asyncio.sleep(0.2)
        early = gone.is_set()
        w.close()
        try:
            await asyncio.wait_for(gone.wait(), 3)
        except asyncio.TimeoutError:
            pass
        check(f"Stop durante il prefill: l'upstream viene liberato ({api})", gone.is_set() and not early)
    finally:
        p.kill()
        await p.wait()
        up.close()

for api in ("anthropic", "openai"):
    asyncio.run(stop(api))
print("\ntutti i test passati" if not failures else f"\nFALLITI: {failures}")
sys.exit(bool(failures))
