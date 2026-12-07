#!/usr/bin/env python3
"""
Test di routing/errori end-to-end con STUB (nessun modello). Porte 8900-8999.
Avvia 2 stub (big/small) + proxy.py come subprocess; uccide solo i propri.
Esegui:  ~/.ccllrun/venv/bin/python test/test_proxy_routing.py
"""
import asyncio
import json
import os
import subprocess
import sys

from aiohttp import ClientSession, web

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIG, SMALL, EMBED, PROXY_A, PROXY_O = 8910, 8911, 8912, 8913, 8914
failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def make_stub(ident):
    """Stub: Anthropic /v1/messages + OpenAI /v1/chat/completions; model 'boom' -> 500."""
    async def messages(request):
        d = await request.json()
        if d.get("model") == "boom":
            return web.json_response({"error": {"code": 500, "message": "Jinja Exception"}}, status=500)
        if d.get("stream"):
            resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(f"event: ping\ndata: {{\"who\":\"{ident}\"}}\n\n".encode())
            await resp.write_eof()
            return resp
        return web.json_response({"who": ident, "type": "message", "model": d.get("model")})

    async def chat(request):
        d = await request.json()
        if d["messages"][-1]["content"] == "boom":
            return web.json_response({"error": {"code": 500, "message": "Jinja Exception: Conflicting"}}, status=500)
        return web.json_response({"id": "x", "choices": [{"finish_reason": "stop", "message": {
            "content": ident, "reasoning_content": "r"}}], "kwargs": d.get("chat_template_kwargs")})

    async def emb(request):
        return web.json_response({"who": ident, "data": []})

    app = web.Application()
    app.router.add_post("/v1/messages", messages)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/v1/embeddings", emb)
    return app


async def run_stub(app, port):
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


def start_proxy(port, api, extra=None):
    env = dict(os.environ, CCRUN_UPSTREAM=f"http://127.0.0.1:{BIG}",
               CCRUN_UPSTREAM_SMALL=f"http://127.0.0.1:{SMALL}", CCRUN_SMALL_NAME="small-fast",
               CCRUN_PROXY_PORT=str(port), CCRUN_UPSTREAM_API=api, **(extra or {}))
    return subprocess.Popen([sys.executable, os.path.join(ROOT, "proxy.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def wait_up(s, port):
    for _ in range(50):
        try:
            async with s.get(f"http://127.0.0.1:{port}/health") as r:
                if r.status == 200:
                    return
        except Exception:
            await asyncio.sleep(0.1)
    raise RuntimeError("proxy non partito")


async def main():
    runners = [await run_stub(make_stub("BIG"), BIG), await run_stub(make_stub("SMALL"), SMALL),
               await run_stub(make_stub("EMBED"), EMBED)]
    procs = [start_proxy(PROXY_A, "anthropic", {"CCRUN_UPSTREAM_EMBED": f"http://127.0.0.1:{EMBED}"}),
             start_proxy(PROXY_O, "openai")]
    try:
        async with ClientSession() as s:
            await wait_up(s, PROXY_A)
            await wait_up(s, PROXY_O)
            A = f"http://127.0.0.1:{PROXY_A}"
            O = f"http://127.0.0.1:{PROXY_O}"
            msg = lambda model, **kw: {"model": model, "max_tokens": 5,
                                       "messages": [{"role": "user", "content": "hi"}], **kw}

            # anthropic mode routing
            r = await (await s.post(A + "/v1/messages", json=msg("big"))).json()
            check("anthropic: big -> BIG", r["who"] == "BIG", str(r))
            r = await (await s.post(A + "/v1/messages", json=msg("small-fast-x"))).json()
            check("anthropic: small-fast -> SMALL", r["who"] == "SMALL", str(r))
            r = await s.post(A + "/v1/messages", json=msg("small-fast", stream=True))
            body = await r.text()
            check("anthropic: streaming small", "SMALL" in body and "text/event-stream" in r.headers["content-type"], body)
            r = await s.post(A + "/v1/messages", json=msg("boom"))
            j = await r.json()
            check("anthropic: upstream 500 -> errore Anthropic",
                  r.status == 500 and j["type"] == "error" and j["error"]["type"] == "api_error"
                  and "Jinja" in j["error"]["message"], str(j))
            # il routing NON vale su altri path
            r = await (await s.post(A + "/v1/embeddings", json={"model": "small-fast", "input": "x"})).json()
            check("embeddings -> EMBED", r["who"] == "EMBED", str(r))
            r = await s.post(O + "/v1/embeddings", json={"input": "x"})
            check("embeddings non configurati -> 503", r.status == 503)

            # openai mode
            r = await (await s.post(O + "/v1/messages", json=msg("big"))).json()
            check("openai: big -> BIG + thinking block",
                  r["content"][0]["type"] == "thinking" and r["content"][1]["text"] == "BIG", str(r))
            r = await (await s.post(O + "/v1/messages", json=msg("small-fast"))).json()
            check("openai: small -> SMALL", r["content"][1]["text"] == "SMALL", str(r))
            r = await s.post(O + "/v1/messages", json=msg("big", stream=True))
            body = await r.text()
            check("openai: SSE sintetico", "message_start" in body and "thinking_delta" in body
                  and "text_delta" in body and "message_stop" in body, body[:300])
            r = await s.post(O + "/v1/messages", json={"model": "big", "max_tokens": 5,
                             "messages": [{"role": "user", "content": "boom"}]})
            j = await r.json()
            check("openai: upstream 500 -> errore Anthropic",
                  r.status == 500 and j["error"]["type"] == "api_error" and "Jinja" in j["error"]["message"], str(j))
            r = await s.post(O + "/v1/messages", json={"model": "big", "max_tokens": 5, "stream": True,
                             "messages": [{"role": "user", "content": "boom"}]})
            check("openai: errore anche in streaming", r.status == 500 and (await r.json())["type"] == "error")
            r = await s.post(O + "/v1/messages/count_tokens", json=msg("big"))
            check("openai: count_tokens stimato", (await r.json())["input_tokens"] > 0)
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=5)
        for r in runners:
            await r.cleanup()


asyncio.run(main())
print()
if failures:
    print(f"FALLITI {len(failures)}: {failures}")
    sys.exit(1)
print("tutti i test passati")
