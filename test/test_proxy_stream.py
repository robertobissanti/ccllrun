#!/usr/bin/env python3
"""Streaming in modalita' openai (MLX): traduzione incrementale SSE OpenAI -> Anthropic,
con un upstream finto che spezza i byte ovunque.

    ~/.ccllrun/venv/bin/python test/test_proxy_stream.py
"""
import asyncio
import json
import logging
import os
import random
import sys
import time

from aiohttp import ClientSession, web

os.environ["CCRUN_UPSTREAM_API"] = "openai"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proxy  # noqa: E402

logging.disable(logging.CRITICAL)

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def d(finish=None, **delta):
    return {"id": "c", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def tc(index=None, id=None, name=None, args=None):
    call = {"type": "function", "function": {k: v for k, v in (("name", name), ("arguments", args)) if v is not None}}
    call.update({k: v for k, v in (("index", index), ("id", id)) if v is not None})
    return call


USAGE = {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 9}}


def parse(raw):
    return [json.loads(line[6:]) for line in raw.decode().split("\n") if line.startswith("data: ")]


def message(events):
    """Ricostruisce il messaggio come fa un client, controllando ordine e indici."""
    blocks, opened, stop, usage = [], None, None, None
    assert events[0]["type"] == "message_start" and events[-1]["type"] == "message_stop", events
    assert sum(e["type"] == "message_start" for e in events) == 1
    for e in events[1:-1]:
        t = e["type"]
        if t == "content_block_start":
            assert opened is None and e["index"] == len(blocks), e
            opened = e["index"]
            blocks.append(dict(e["content_block"], _json=""))
        elif t == "content_block_delta":
            assert e["index"] == opened, e
            dl, b = e["delta"], blocks[-1]
            key = {"text_delta": "text", "thinking_delta": "thinking", "signature_delta": "signature",
                   "input_json_delta": "partial_json"}[dl["type"]]
            b["_json" if key == "partial_json" else key] += dl[key]
        elif t == "content_block_stop":
            assert e["index"] == opened, e
            opened = None
        elif t == "message_delta":
            assert opened is None
            stop, usage = e["delta"]["stop_reason"], e["usage"]
    out = []
    for b in blocks:
        out.append((b["name"], json.loads(b["_json"])) if b["type"] == "tool_use" else (b["type"], b[b["type"]]))
    return out, stop, usage


def run(*chunks):
    t = proxy.StreamTranslator("big")
    return message(parse(b"".join(t.feed(c) for c in chunks) + t.finish()))


# ---- 1. traduttore (puro) --------------------------------------------------- #
got = run(d(reasoning="pen"), d(reasoning_content="so"), d(content="\n\nciao "), d(content="mondo\n"), d("stop"), USAGE)
check("thinking, testo, usage", got == ([("thinking", "penso"), ("text", "\n\nciao mondo\n")], "end_turn",
                                        {"input_tokens": 50, "output_tokens": 9}), str(got))
got = run(d(content="a"), d("length"))
check("max_tokens e stima se manca usage", got[1] == "max_tokens")
got = run(d("stop"))
check("risposta vuota: un blocco di testo", got[0] == [("text", "")], str(got))
got = run(d(reasoning="x"), d(content="\n\n"), d("stop"))
check("solo ragionamento", got[0] == [("thinking", "x"), ("text", "")], str(got))
got = run(d(content="ok"), d(content="\n"), d(tool_calls=[tc(0, "a", "Read", '{"p":')]), d(tool_calls=[tc(1, "b", "Bash", '{"c"')]),
          d(tool_calls=[tc(0, args="1}"), tc(1, args=":2}")]), d("tool_calls"), USAGE)
check("tool call parallele e intrecciate per index",
      got[0] == [("text", "ok\n"), ("Read", {"p": 1}), ("Bash", {"c": 2})] and got[1] == "tool_use", str(got))
got = run(d(tool_calls=[tc(None, "a", "Read", "{}")]), d(tool_calls=[tc(None, "b", "Bash", "{}")]), d("tool_calls"))
check("tool call senza index", [g[0] for g in got[0]] == ["Read", "Bash"], str(got))
got = run(d(tool_calls=[tc(0, "a", "Read", '{"x"')]), d(tool_calls=[tc(0, args=":1}")]),
          d(tool_calls=[tc(0, "b", "Bash", '{"y"')]), d(tool_calls=[tc(0, "b", args=":2}")]), d("tool_calls"))
CUT = [tc(0, "a", "Read", '{"x":1}'), tc(1, "b", "Bash", '{"command":"rm')]
got = run(d(tool_calls=CUT), d("length"))
check("max_tokens dentro una tool call: esce solo quella intera", got[0] == [("Read", {"x": 1})], str(got))
cut_first = [tc(0, "b", "Bash", '{"command":"rm'), tc(1, "a", "Read", '{"x":1}')]
check("una sola tool call, troncata: la seconda non prende il suo posto",
      proxy.tool_use_blocks(cut_first, [], True, "length") == [])
got = run(d(tool_calls=CUT[1:]), d("length"))
whole = proxy.anthropic_message_response({"choices": [{"message": {"tool_calls": CUT[1:]}, "finish_reason": "length"}]}, "m")
check("solo una tool call troncata: max_tokens, stream e non", got[:2] == ([("text", "")], "max_tokens")
      and whole["stop_reason"] == "max_tokens" and [c["type"] for c in whole["content"]] == ["text"], str((got, whole)))
got = run(d(tool_calls=[tc(0, "a", "Read", '{"x"')]), d(tool_calls=[tc(0, args=":1}")]),
          d(tool_calls=[tc(0, "b", "Bash", '{"y"')]), d(tool_calls=[tc(0, "b", args=":2}")]), d("tool_calls"))
check("index sempre 0, id diversi", got[0] == [("Read", {"x": 1}), ("Bash", {"y": 2})], str(got))
got = run(d(content="x \ud83d"), d("stop"))
check("surrogato isolato: nessun errore", got[0] == [("text", "x ?")], str(got))
try:
    proxy.StreamTranslator("b").feed({"error": {"message": "rotto"}})
    check("errore nel chunk", False)
except proxy.UpstreamError as exc:
    check("errore nel chunk", str(exc) == "rotto")

# parita' col percorso non stream, con il testo spezzato in ogni punto
TEXTS = ["Ecco:\n\n[tool_use]\n{\"name\": \"Bash\", \"input\": {\"command\": \"ls [tool_use]\"}}",
         "[tool_use]\n{\"name\": \"A\", \"input\": {}}\n[tool_use]\n{\"name\": \"B\", \"input\": {\"k\": \"}\"}}\n",
         "Prima [tool_use] {\"name\": \"A\", \"input\": {\"x\": 1}} dopo",
         "Il marcatore [tool_use] si usa cosi':\n[tool_use]\n{\"name\": \"A\"}",
         "rotto [tool_use]\n{\"name\": \"A\", \"inp", "rotto [tool_use]\n{\"nome\": 1}", "resta [tool_use]", "resta [tool_",
         "array a[too] [t [tool] fine\n", "righe\n\n\nvuote [ ] [\n[tool_use"]
random.seed(1)
bad = []
for text in TEXTS:
    whole = proxy.anthropic_message_response({"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}, "m")
    want = [("text", c["text"]) if c["type"] == "text" else (c["name"], c["input"]) for c in whole["content"]]
    splits = [[text[:i], text[i:]] for i in range(len(text) + 1)] + [list(text)]
    for parts in splits:
        got = run(*[d(content=p) for p in parts], d("stop"))
        if got[0] != want or got[1] != whole["stop_reason"]:
            bad.append((parts, got[0], want))
check("tool come testo: come il percorso non stream", not bad, str(bad[:2]))

t = proxy.StreamTranslator("b")
early = t.feed(d(content="Ciao [")) + t.feed(d(content="link] e [tool_use"))
check("il testo normale non aspetta", b"Ciao" in early and b"[link] e" in early, early.decode())
check("il marcatore parziale non esce", b"[tool" not in early)
mid = t.feed(d(content="] e' un marcatore"))
check("marcatore non seguito da JSON: esce subito", b"[tool_use] e' un marcatore" in mid, mid.decode())


# ---- 2. rete ---------------------------------------------------------------- #
FULL = [d(reasoning="perch\u00e9 "), d(content="citt\u00e0 \U0001f600 "), d(content="[tool_"),
        d(content="use]\n{\"name\": \"Bash\", \"input\": {\"command\": \"echo \u00e8\"}}"), d("stop"), USAGE]


def wire(chunks, done=True):
    return b"".join(b"data: " + json.dumps(c, ensure_ascii=False).encode() + b"\n\n" for c in chunks) \
        + (b"data: [DONE]\n\n" if done else b"")


class Up:
    """Upstream finto; lo scenario e' il primo messaggio della richiesta."""
    def __init__(self):
        self.seen, self.posts, self.closed = {}, {}, {}

    async def __call__(self, request):
        body = await request.json()
        case = body["messages"][0]["content"]
        self.seen[case] = body
        self.posts[case] = self.posts.get(case, 0) + 1
        if case == "err400":
            return web.json_response({"error": "prompt troppo lungo"}, status=400)
        if case == "loading" and self.posts[case] == 1:
            return web.json_response({"error": {"message": "Loading model"}}, status=503)
        if case in ("json", "nostream"):
            return web.json_response({"choices": [{"message": {"content": "intero"}, "finish_reason": "stop"}],
                                      "usage": {"prompt_tokens": 3, "completion_tokens": 1}})
        resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await resp.prepare(request)
        if case == "bytes":
            for byte in wire(FULL).replace(b"\n", b"\r\n"):
                await resp.write(bytes([byte]))
        elif case in ("full", "loading", "aggregate"):
            await resp.write(wire(FULL))
        elif case == "slow":
            await resp.write(b": keepalive 1/2\n\n")
            await asyncio.sleep(0.4)
            await resp.write(wire([d(content="uno")], False))
            await asyncio.sleep(0.8)
            await resp.write(wire([d(content=" due"), d("stop"), USAGE]))
        elif case in ("cut", "cuttool"):
            await resp.write(wire([d(content="mezza"), d(tool_calls=[tc(0, "a", "Bash", '{"command": "rm')])], False))
            if case == "cut":
                request.transport.abort()
        elif case == "donetool":
            await resp.write(wire([d(content="mezza"), d(tool_calls=[tc(0, "a", "Bash", '{"command": "rm')])]))
        elif case == "donetext":
            await resp.write(wire([d(content="ok")]))
        elif case == "together":
            await resp.write(wire([d(content="mezza"), {"error": {"message": "memoria esaurita"}}], False))
        elif case == "early":
            await resp.write(b"data: " + json.dumps({"error": {"message": "memoria esaurita"}}).encode() + b"\n\n")
        elif case in ("gone", "goneidle"):
            try:
                await resp.write(b": keepalive 1/2\n\n" + wire([d(content="x")], False))
                while True:
                    await asyncio.sleep(0.02)
                    if case == "gone":
                        await resp.write(wire([d(content="x")], False))
                    elif request.transport is None or request.transport.is_closing():
                        raise ConnectionResetError
            except ConnectionResetError:
                self.closed[case] = time.monotonic()
        return resp


async def serve(app):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


async def net():
    up = Up()
    app = web.Application()
    app.router.add_post("/v1/chat/completions", up)
    r1, uport = await serve(app)
    r2, pport = await serve(proxy.make_app())
    proxy.UPSTREAM = f"http://127.0.0.1:{uport}"
    proxy.IDLE_POLL, proxy.PING_EVERY = 0.1, 0.3
    url = f"http://127.0.0.1:{pport}/v1/messages"

    async with ClientSession() as s:
        async def ask(case, stream=True):
            async with s.post(url, json={"model": "big", "max_tokens": 9, "stream": stream,
                                         "messages": [{"role": "user", "content": case}]}) as r:
                t0, raw, times = time.monotonic(), b"", []
                async for data in r.content.iter_any():
                    raw += data
                    times.append((time.monotonic() - t0, data))
                return r.status, raw, times

        async def leave(case):
            r = await s.post(url, json={"model": "big", "stream": True, "messages": [{"role": "user", "content": case}]})
            await r.content.readany()
            await asyncio.sleep(0.1)
            t0 = time.monotonic()
            r.close()
            for _ in range(200):
                if case in up.closed:
                    return up.closed[case] - t0
                await asyncio.sleep(0.02)
            return None

        cases = ("bytes", "full", "loading", "json", "slow", "cut", "cuttool", "donetool", "donetext",
                 "together", "early", "err400")
        res = dict(zip(cases, await asyncio.gather(*map(ask, cases))))
        res["nostream"], res["aggregate"] = await asyncio.gather(ask("nostream", False), ask("aggregate", False))
        gone, idle = await asyncio.gather(leave("gone"), leave("goneidle"))

    want = ([("thinking", "perch\u00e9 "), ("text", "citt\u00e0 \U0001f600"), ("Bash", {"command": "echo \u00e8"})],
            "tool_use", {"input_tokens": 50, "output_tokens": 9})
    for case in ("bytes", "full", "loading"):
        got = message(parse(res[case][1]))
        check(f"stream {case}", got == want, str(got))
    check("chiede stream e usage", up.seen["full"]["stream"] is True
          and up.seen["full"]["stream_options"] == {"include_usage": True})
    check("modello in caricamento: riprova", up.posts["loading"] == 2)
    check("JSON nonostante stream", message(parse(res["json"][1])) == ([("text", "intero")], "end_turn", {"output_tokens": 1}))
    first = next((t for t, data in res["slow"][2] if b"uno" in data), 9)
    last = next((t for t, data in res["slow"][2] if b" due" in data), 0)
    check("i token arrivano man mano", last - first > 0.5, f"{first} {last}")
    pings = [t for t, data in res["slow"][2] if b"event: ping" in data]
    check("ping da keepalive e nel silenzio", len(pings) >= 3 and pings[0] < first, str(pings))
    check("[DONE] senza finish_reason, solo testo", message(parse(res["donetext"][1]))[0] == [("text", "ok")])
    for case in ("cut", "cuttool", "donetool", "together"):
        st, raw, _ = res[case]
        ev = parse(raw)
        check(f"stream troncato ({case}): errore, nessuna mezza tool call", st == 200 and ev[-1]["type"] == "error"
              and b"mezza" in raw and b"tool_use" not in raw and b"message_stop" not in raw, raw.decode())
    st, raw, _ = res["early"]
    check("errore prima del primo chunk: HTTP", st == 502 and json.loads(raw)["type"] == "error"
          and "memoria esaurita" in json.loads(raw)["error"]["message"], f"{st} {raw}")
    st, raw, _ = res["err400"]
    check("errore HTTP dell'upstream", st == 400 and json.loads(raw)["error"]["message"] == "prompt troppo lungo")
    check("client sparito: upstream fermato", gone is not None and gone < 1, str(gone))
    check("client sparito nel silenzio", idle is not None and idle < 1, str(idle))
    st, raw, _ = res["nostream"]
    check("non stream invariato", json.loads(raw)["content"] == [{"type": "text", "text": "intero"}]
          and up.seen["nostream"]["stream"] is False and "stream_options" not in up.seen["nostream"])
    check("non stream con upstream SSE", [c["type"] for c in json.loads(res["aggregate"][1])["content"]]
          == ["thinking", "text", "tool_use"])
    await r2.cleanup()
    await r1.cleanup()

asyncio.run(net())
print("\ntutti i test passati" if not failures else f"\nFALLITI: {failures}")
sys.exit(bool(failures))
