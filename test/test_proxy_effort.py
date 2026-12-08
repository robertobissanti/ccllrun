#!/usr/bin/env python3
"""
Test dell'adattamento di output_config.effort in proxy.py.
1) puro: adapt_effort / effort_rejected;
2) end-to-end con STUB (nessun modello, porte 8920-8929): uno stub "qwen4" con
   livelli low/high/xhigh in /props, uno "off" che rifiuta qualsiasi effort
   (come llama-server --reasoning off), uno "gemma" senza livelli.
Tests of proxy.py's effort fitting (pure + end-to-end with stubs).
Esegui:  ~/.ccllrun/venv/bin/python test/test_proxy_effort.py
"""
import asyncio
import json
import os
import subprocess
import sys

from aiohttp import ClientSession, web

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import proxy  # noqa: E402

QWEN, OFF, GEMMA, PROXY_Q, PROXY_OFF, PROXY_G = 8920, 8921, 8922, 8923, 8924, 8925
failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def body(effort=None, extra=None):
    b = {"model": "llm-big", "max_tokens": 10, "messages": [{"role": "user", "content": "ciao"}]}
    if effort is not None:
        b["output_config"] = {"effort": effort, **(extra or {})}
    return b


QWEN_LEVELS = ["low", "high", "xhigh"]

# ---- 1. puro -------------------------------------------------------------- #
for req, want in (("low", "low"), ("high", "high"), ("xhigh", "xhigh"),
                  ("medium", "high"), ("max", "xhigh"), ("minimal", "low")):
    b = body(req)
    proxy.adapt_effort(b, QWEN_LEVELS)
    check(f"qwen4 {req} -> {want}", b["output_config"]["effort"] == want, str(b.get("output_config")))

b = body("medium")
check("senza livelli: invariato", proxy.adapt_effort(b, []) is None and b["output_config"]["effort"] == "medium")
b = body("medium")
check("livelli ignoti (None): invariato", proxy.adapt_effort(b, None) is None and b["output_config"]["effort"] == "medium")
b = body("turbo")
check("effort sconosciuto: invariato", proxy.adapt_effort(b, QWEN_LEVELS) is None and b["output_config"]["effort"] == "turbo")
b = body("high")
proxy.adapt_effort(b, QWEN_LEVELS, drop=True)
check("drop: output_config vuoto rimosso", "output_config" not in b)
b = body("high", {"format": {"type": "json"}})
proxy.adapt_effort(b, QWEN_LEVELS, drop=True)
check("drop: altre chiavi di output_config restano", b.get("output_config") == {"format": {"type": "json"}})
b = body()
check("niente effort: nessuna nota", proxy.adapt_effort(b, QWEN_LEVELS) is None and "output_config" not in b)
b = body("medium")
proxy.adapt_effort(b, ["high", "low"])   # ordine di /props non garantito
check("ordine dei livelli irrilevante", b["output_config"]["effort"] == "high")

check("rejected: 400 livello", proxy.effort_rejected(400, 'reasoning_effort "medium" is not supported'))
check("rejected: 500 conflitto", proxy.effort_rejected(500, "Jinja Exception: Conflicting thinking settings: enable_thinking=false"))
check("rejected: altro errore no", not proxy.effort_rejected(500, "System message must be at the beginning"))
check("rejected: 200 no", not proxy.effort_rejected(200, "reasoning_effort"))


# ---- 2. end-to-end con stub ---------------------------------------------- #
def make_stub(kind, seen):
    levels = {"qwen": QWEN_LEVELS, "off": QWEN_LEVELS, "gemma": []}[kind]

    async def props(request):
        seen.append(("props", None))
        return web.json_response({"chat_template_caps": {"reasoning_effort_levels": levels}})

    async def messages(request):
        d = await request.json()
        effort = (d.get("output_config") or {}).get("effort")
        seen.append(("messages", effort))
        if kind == "off" and effort is not None:
            return web.json_response({"error": {"code": 500, "type": "server_error", "message":
                "Jinja Exception: Conflicting thinking settings: enable_thinking=false with reasoning_effort=high."}},
                status=500)
        if kind == "qwen" and effort is not None and effort not in levels:
            return web.json_response({"error": {"code": 400, "type": "invalid_request_error",
                "message": f'reasoning_effort "{effort}" is not supported by the chat template'}}, status=400)
        return web.json_response({"id": "m", "type": "message", "role": "assistant", "model": kind,
                                  "content": [{"type": "text", "text": f"{kind}:{effort}"}],
                                  "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}})

    app = web.Application()
    app.router.add_get("/props", props)
    app.router.add_post("/v1/messages", messages)
    return app


async def wait_up(session, port):
    for _ in range(100):
        try:
            async with session.get(f"http://127.0.0.1:{port}/health") as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        await asyncio.sleep(0.1)
    return False


async def post(session, port, b):
    async with session.post(f"http://127.0.0.1:{port}/v1/messages", json=b) as r:
        return r.status, await r.json()


async def main():
    seen = {"qwen": [], "off": [], "gemma": []}
    runners = []
    for kind, port in (("qwen", QWEN), ("off", OFF), ("gemma", GEMMA)):
        runner = web.AppRunner(make_stub(kind, seen[kind]))
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        runners.append(runner)
    procs = []
    for up, port in ((QWEN, PROXY_Q), (OFF, PROXY_OFF), (GEMMA, PROXY_G)):
        env = dict(os.environ, CCRUN_UPSTREAM=f"http://127.0.0.1:{up}", CCRUN_PROXY_PORT=str(port),
                   CCRUN_UPSTREAM_API="anthropic")
        procs.append(subprocess.Popen([sys.executable, os.path.join(ROOT, "proxy.py")], env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    try:
        async with ClientSession() as s:
            for port in (PROXY_Q, PROXY_OFF, PROXY_G):
                check(f"proxy :{port} su", await wait_up(s, port))

            st, r = await post(s, PROXY_Q, body("medium"))
            check("e2e qwen4 medium -> high (200)", st == 200 and r["content"][0]["text"] == "qwen:high", f"{st} {r}")
            st, r = await post(s, PROXY_Q, body("max"))
            check("e2e qwen4 max -> xhigh", st == 200 and r["content"][0]["text"] == "qwen:xhigh", f"{st} {r}")
            st, r = await post(s, PROXY_Q, body())
            check("e2e senza effort invariato", st == 200 and r["content"][0]["text"] == "qwen:None")
            n_props = sum(1 for k, _ in seen["qwen"] if k == "props")
            check("/props in cache (1 sola lettura)", n_props == 1, f"letture={n_props}")

            st, r = await post(s, PROXY_OFF, body("high"))
            check("e2e reasoning off: riprova senza effort (200)", st == 200 and r["content"][0]["text"] == "off:None", f"{st} {r}")
            st, r = await post(s, PROXY_OFF, body("high"))
            efforts = [e for k, e in seen["off"] if k == "messages"]
            check("e2e reasoning off: drop ricordato", st == 200 and efforts == ["high", None, None], str(efforts))

            st, r = await post(s, PROXY_G, body("medium"))
            check("e2e gemma senza livelli: inoltrato com'e'", st == 200 and r["content"][0]["text"] == "gemma:medium", f"{st} {r}")
    finally:
        for p in procs:
            p.terminate()
        for runner in runners:
            await runner.cleanup()


asyncio.run(main())
print("tutti i test passati" if not failures else f"FALLITI: {failures}")
sys.exit(1 if failures else 0)
