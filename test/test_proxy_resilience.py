#!/usr/bin/env python3
"""Connessioni cadute, modello in caricamento e suggerimento sui crash.

    ~/.ccllrun/venv/bin/python test/test_proxy_resilience.py
"""
import asyncio
import copy
import json
import os
import sys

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
def convo(*outs, tool="Bash"):
    msgs = [{"role": "user", "content": "vai"}]
    for i, o in enumerate(outs):
        msgs += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": tool, "input": {"i": i}}]},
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
print("\ntutti i test passati" if not failures else f"\nFALLITI: {failures}")
sys.exit(bool(failures))
