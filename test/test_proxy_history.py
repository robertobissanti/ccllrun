#!/usr/bin/env python3
"""Storico in modalita' openai: immagini, tool call parallele, prefisso stabile, ripieghi
quando l'upstream rifiuta immagini o tool nativi (upstream finto, nessun modello).

    ~/.ccllrun/venv/bin/python test/test_proxy_history.py
"""
import asyncio
import copy
import json
import logging
import os
import re
import sys

from aiohttp import ClientSession, web

os.environ["CCRUN_UPSTREAM_API"] = "openai"
os.environ["CCRUN_CRASH_HINT"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proxy  # noqa: E402

logging.disable(logging.CRITICAL)
failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def user(*blocks):
    return {"role": "user", "content": blocks[0] if len(blocks) == 1 and isinstance(blocks[0], str) else list(blocks)}


def asst(*blocks):
    return {"role": "assistant", "content": list(blocks)}


def txt(t):
    return {"type": "text", "text": t}


def use(i, name="Read", **inp):
    return {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": inp}


def res(i, content, **kw):
    return {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": content, **kw}


def img(data="QUJD"):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


def conv(messages, images=True, native=False, **kw):
    body = {"model": "big", "max_tokens": 9, "messages": copy.deepcopy(messages), **kw}
    return proxy.anthropic_to_openai(body, images, native)["messages"]


def url(data="QUJD"):
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}


# ---- 1. resa come testo ----------------------------------------------------- #
one = [user("leggi"), asst(txt("ok"), use("a", p="x")), user(res("a", "uno"))]
check("una sola chiamata: resa di prima", [m["content"] for m in conv(one)] == [
    "leggi", 'ok\n[tool_use]\n{"input": {"p": "x"}, "name": "Read"}', "[tool_result]\nuno"], str(conv(one)))
two = [user("leggi"), asst(use("a", p="x"), use("b", "Bash", c="y")),
       user(res("b", "due", is_error=True), res("a", "uno"), txt("nota"))]
got = conv(two)
check("due chiamate: risultati numerati", got[2]["content"] ==
      "[tool_result call=2 name=Bash error]\ndue\n[tool_result call=1 name=Read]\nuno\nnota", got[2]["content"])
_, back = proxy.extract_text_tool_uses(got[1]["content"])
check("la forma numerata si recupera se il modello la imita",
      [(b["name"], b["input"]) for b in back] == [("Read", {"p": "x"}), ("Bash", {"c": "y"})], str(back))
got = conv([user("x"), asst(use("a"), use("b")), user(res("zz", "orfano"), res("b", "due"))])
check("orfano senza numero", got[2]["content"] == "[tool_result]\norfano\n[tool_result call=2 name=Read]\ndue", str(got))
reused = [user("x"), asst(use("a"), use("b")), user(res("a", "1"), res("b", "2")), asst(use("b")), user(res("b", "3"))]
check("id riusato in un altro turno", conv(reused)[-1]["content"] == "[tool_result]\n3", str(conv(reused)[-1]))

# ---- 2. immagini ------------------------------------------------------------ #
shots = [user("guarda"), asst(use("a", p="1"), use("b", p="2")),
         user(res("a", [txt("prima"), img("QQ==")]), res("b", [img("Qg==")]), txt("fine"))]
check("immagini nei tool_result, in ordine", conv(shots)[2]["content"] == [
    txt("[tool_result call=1 name=Read]\nprima"), url("QQ=="), txt("[tool_result call=2 name=Read]"), url("Qg=="),
    txt("fine")], str(conv(shots)[2]))
got = conv(shots, images=False)[2]["content"]
check("senza immagini: solo stringhe", isinstance(got, str) and got.count(proxy.IMAGE_OMITTED) == 2, str(got))
got = conv([user({"type": "image", "source": {"type": "url", "url": "http://x/a.png"}}, txt("cos'e'?")),
            user({"type": "image", "source": {"type": "file", "file_id": "f"}})])
check("immagine per url; sorgente ignota -> testo", got[0]["content"] == [
    {"type": "image_url", "image_url": {"url": "http://x/a.png"}}, txt("cos'e'?")]
    and got[1]["content"] == [txt(proxy.IMAGE_OMITTED)], str(got))
if proxy.HAVE_FITZ:
    import base64
    doc = proxy.fitz.open()
    doc.new_page(width=50, height=50)
    pdf = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                          "data": base64.b64encode(doc.tobytes()).decode()}}
    for name, msgs in (("nel messaggio", [user(pdf)]), ("nel tool_result", [user("x"), asst(use("a")), user(res("a", [pdf]))])):
        parts = conv(msgs)[-1]["content"]
        check(f"PDF scansionato {name} -> image_url", parts[-1]["type"] == "image_url", str(parts)[:200])
big = {"messages": [user(img("A" * 4_000_000), txt("ciao"))]}
check("stima token: il base64 non conta", proxy.estimate_tokens(big) < 2000, str(proxy.estimate_tokens(big)))

# ---- 3. resa nativa --------------------------------------------------------- #
got = conv(two, native=True)
calls = got[1]["tool_calls"]
check("native: ordine delle chiamate, errore, testo dopo", [m["role"] for m in got] ==
      ["user", "assistant", "tool", "tool", "user"] and got[2]["content"] == "uno"
      and got[3]["content"] == "[tool error]\ndue" and got[4]["content"] == "nota"
      and [c["id"] for c in calls] == [m["tool_call_id"] for m in got[2:4]], str(got))
check("native: id da 9 caratteri alfanumerici, argomenti JSON", all(
    re.fullmatch(r"[a-zA-Z0-9]{9}", c["id"]) and json.loads(c["function"]["arguments"]) for c in calls), str(calls))
got = conv(shots, native=True)
check("native: immagini nel messaggio user dopo i tool", [m["role"] for m in got[1:]] == ["assistant", "tool", "tool", "user"]
      and all(isinstance(m["content"], str) for m in got[2:4])
      and got[4]["content"] == [txt("[images from tool call 1: Read]"), url("QQ=="),
                                txt("[images from tool call 2: Read]"), url("Qg=="), txt("fine")], str(got))
got = conv([user("x"), asst(use("a"), use("b")), user("interrotto"), user(res("zz", "orfano"), res("b", "2"))], native=True)
check("native: mancante e orfano", [(m["role"], m["content"]) for m in got[2:]] == [
    ("tool", "[no result]"), ("tool", "2"), ("user", "interrotto"), ("user", "[tool_result]\norfano")], str(got))
got = conv([user("x"), asst(use("a"))], native=True)
check("native: nessun risultato inventato in coda", len(got) == 2, str(got))
got = conv([user("x"), asst(use("a")), {"role": "system", "content": "sys"}, user(res("a", "1"))], native=True)
check("native: system in mezzo, tool subito dopo l'assistant", [m["role"] for m in got] ==
      ["user", "assistant", "tool", "user"] and "sys" in got[3]["content"], str(got))

# ---- 4. prefisso stabile turno su turno, id diversi ------------------------- #
def session(turns, salt):
    """Sessione con tool paralleli, errori, immagini, un crash e poi un loop di Bash."""
    h = [user("vai")]
    for t in range(turns):
        a, b = f"{salt}{t}a", f"{salt}{t}b"
        if t < 4:
            think = {"type": "thinking", "thinking": salt, "signature": salt}
            h += [asst(think, txt(f"t{t}"), use(a, "Bash", c=f"{t}", b=1), use(b, p=str(t))),
                  user(res(b, [img("QUJD")] if t == 1 else "ok"),
                       res(a, "rc=139" if t == 2 else "fatto", is_error=t == 2), txt("promemoria"))]
        elif t < 6:     # sotto CCRUN_REPEAT_LIMIT: oltre cambia il conteggio della nota, voluto
            h += [asst(use(a, "Bash", c="ls")), user(res(a, "uguale"))]
        else:
            h += [asst(use(a, "Read", p=str(t))), user(res(a, "x"))]
    return h


for native in (False, True):
    for images in (True, False):
        prev, ok = [], True
        for t in range(9):
            now = conv(session(t, f"s{t}x"), images, native)
            ok = ok and now[:len(prev)] == prev and "toolu_" not in json.dumps(now) and f"s{t}x" not in json.dumps(now)
            prev = now
        check(f"prefisso stabile (native={native}, immagini={images})", ok)
loop = [user("vai"), asst(use("p"), use("q")), user(res("q", "2"), res("p", "1"))]
for t in range(5):
    loop += [asst(use(f"l{t}", "Bash", c="ls")), user(res(f"l{t}", [txt("x"), img()]))]
for native in (False, True):
    got = conv(loop, native=native)
    check(f"serie identica collassata, anche con immagini (native={native})",
          json.dumps(got).count("repeated 3 more times") == 1 and json.dumps(got).count("image_url\": {") == 2, str(got))
got = conv([user("x"), asst(use("a", "Bash", c="./a"), use("b")), user(res("b", "1"), res("a", "zsh: trace trap  ./a"))])
check("suggerimento crash dentro il suo risultato", got[2]["content"].index("call=1") < got[2]["content"].index("DiagnosticReports"))

# ---- 5. tool_choice, disable_parallel_tool_use ------------------------------ #
TOOLS = [{"name": "Read", "input_schema": {"type": "object"}}]
for choice, want in ((None, "auto"), ({"type": "auto"}, "auto"), ({"type": "any"}, "required"),
                     ({"type": "tool", "name": "Read"}, "required"), ({"type": "none"}, "none")):
    out = proxy.anthropic_to_openai({"messages": [user("x")], "tools": TOOLS, **({"tool_choice": choice} if choice else {})})
    check(f"tool_choice {choice}", out["tool_choice"] == want and "parallel_tool_calls" not in out, str(out))
out = proxy.anthropic_to_openai({"messages": [user("x")], "tools": TOOLS,
                                 "tool_choice": {"type": "auto", "disable_parallel_tool_use": True}})
check("tool imposto: solo quello", [t["function"]["name"] for t in proxy.anthropic_to_openai(
    {"messages": [user("x")], "tools": TOOLS + [{"name": "Bash"}], "tool_choice": {"type": "tool", "name": "Bash"}})["tools"]] == ["Bash"])
check("disable_parallel_tool_use", out["parallel_tool_calls"] is False)
same = [{"index": i, "id": "c0", "function": {"name": "Read", "arguments": "{}"}} for i in range(2)]
check("id uguali nello stesso messaggio: resi unici", len({b["id"] for b in proxy.tool_use_blocks(same, [])}) == 2)
check("single: solo la prima chiamata", len(proxy.tool_use_blocks(same, [], True)) == 1)


# ---- 6. ripieghi, con un upstream finto ------------------------------------- #
seen = []       # (ha immagini, ha role=tool) di ogni richiesta arrivata
sent = []       # i messaggi di ogni richiesta
reject = {}     # {"image"|"tool"|"any": (status, corpo) | "sse"}


async def upstream(request):
    body = await request.json()
    raw = json.dumps(body["messages"])
    sent.append(body["messages"])
    kinds = {"image:QkFE": "QkFE" in raw, "image": "image_url" in raw, "tool": '"role": "tool"' in raw, "any": True}
    seen.append((kinds["image"], kinds["tool"]))
    for kind, how in reject.items():
        if kinds[kind]:
            if how == "sse":
                return web.Response(text='data: {"error": {"message": "Model does not support images"}}\n\n',
                                    content_type="text/event-stream")
            return web.Response(status=how[0], text=json.dumps({"error": how[1]}), content_type="application/json")
    call = {"id": "k", "type": "function", "function": {"name": "Read", "arguments": "{}"}}
    if body["stream"]:
        delta = {"tool_calls": [dict(call, index=0), dict(call, index=1, id="j")]}
        chunk = {"choices": [{"delta": delta, "finish_reason": "tool_calls"}]}
        return web.Response(text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n", content_type="text/event-stream")
    return web.json_response({"choices": [{"message": {"tool_calls": [call, dict(call, id="j")]}, "finish_reason": "tool_calls"}]})


async def network():
    runners = []

    async def serve(app):
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    app = web.Application()
    app.router.add_post("/v1/chat/completions", upstream)
    proxy.UPSTREAM = await serve(app)
    base = await serve(proxy.make_app())

    async def ask(rules, messages=shots, **kw):
        seen.clear()
        reject.clear()
        reject.update(rules)
        async with ClientSession() as s, s.post(base + "/v1/messages", json={"model": "big", "messages": messages, **kw}) as r:
            return r.status, await r.text()

    mlx = (404, "Only 'text' content type is supported.")
    for stream in (False, True):
        proxy._NO_IMAGES.clear()
        status, _ = await ask({}, stream=stream)
        check(f"immagini accettate, un solo invio (stream={stream})", status == 200 and seen == [(True, False)], str(seen))
        status, _ = await ask({"image": mlx}, stream=stream)
        check(f"mlx_lm le rifiuta: riprova senza (stream={stream})", status == 200 and seen == [(True, False), (False, False)], str(seen))
        status, _ = await ask({"image": mlx}, stream=stream)
        check(f"poi se lo ricorda (stream={stream})", status == 200 and seen == [(False, False)], str(seen))
    proxy._NO_IMAGES[proxy.UPSTREAM] -= proxy.NO_IMAGES_TTL
    await ask({"image": mlx})
    check("ricordo scaduto: riprova", len(seen) == 2)
    proxy._NO_IMAGES.clear()
    status, _ = await ask({"image": "sse"}, stream=True)
    check("rifiuto dentro lo stream", status == 200 and len(seen) == 2 and proxy._NO_IMAGES, str(seen))
    proxy._NO_IMAGES.clear()
    status, _ = await ask({"image": (400, "Failed to load image or audio file")})
    check("immagini nuove illeggibili: ripiego", status == 200 and len(seen) == 2 and not proxy._NO_IMAGES, str(seen))
    # quelle illeggibili restano fuori, le altre no: prima, durante e nei turni dopo
    proxy._BAD_IMAGES.clear()
    old = [user(img("iVBORT0s"), txt("ok")), asst(txt("vista"))]
    rule = {"image:QkFE": (400, "Failed to load image or audio file")}
    status, _ = await ask(rule, old + [user(img("QkFE"))])
    first = sent[-1]
    check("solo l'immagine rotta resta fuori", status == 200 and len(seen) == 2 and "iVBORT0s" in json.dumps(first)
          and proxy.IMAGE_UNREADABLE in json.dumps(first), str(first))
    status, _ = await ask(rule, old + [user(img("QkFE")), asst(txt("no")), user("e poi?")])
    check("turno dopo: un solo invio, stesso prefisso", len(seen) == 1 and sent[-1][:len(first)] == first, str(sent[-1]))
    proxy._BAD_IMAGES.clear()
    status, _ = await ask(rule, old + [user(img("QkFE"), img("iVBORT0s"))])
    first, second = json.dumps(sent[-1][0]), json.dumps(sent[-1][-1])
    check("un'immagine gia' vista non viene tolta insieme a quella rotta", status == 200 and "iVBORT0s" in first and "iVBORT0s" in second
          and "QkFE" not in second, second)
    proxy._BAD_IMAGES.clear()
    for stream in (False, True):
        status, text = await ask({"any": "sse"}, [user("x")], stream=stream)
        check(f"errore in SSE prima di rispondere (stream={stream})", status == 502 and "does not support" in text, text)
    status, text = await ask({"image": (400, "request (40092 tokens) exceeds the available context size")})
    check("contesto pieno: nessun ripiego", status == 400 and len(seen) == 1 and "exceeds" in text, text)
    status, _ = await ask({"any": (500, "out of memory")})
    check("500 generico: nessun ripiego", status == 500 and len(seen) == 1, str(seen))
    status, _ = await ask({"any": (400, "rotto")})
    check("errore che resta: si ferma", status == 400 and len(seen) == 2, str(seen))

    proxy.OPENAI_TOOLS_NATIVE = True
    roles = (404, "Only user, system and assistant roles are supported!")
    status, _ = await ask({})
    check("native accettata", status == 200 and seen == [(True, True)], str(seen))
    status, _ = await ask({"tool": roles})
    check("native rifiutata dal template: testo, immagini tenute",
          status == 200 and seen == [(True, True), (True, False)], str(seen))
    status, _ = await ask({"tool": roles, "image": mlx}, stream=True)
    check("rifiutate entrambe", status == 200 and seen[-1] == (False, False) and len(seen) == 3, str(seen))
    proxy.OPENAI_TOOLS_NATIVE = False
    proxy._NO_IMAGES.clear()

    for stream in (False, True):
        _, text = await ask({}, tools=TOOLS, stream=stream, tool_choice={"type": "auto", "disable_parallel_tool_use": True})
        one = text.count('"type": "tool_use"')
        _, text = await ask({}, tools=TOOLS, stream=stream)
        check(f"tool paralleli in risposta: 1 se vietati, 2 altrimenti (stream={stream})",
              (one, text.count('"type": "tool_use"')) == (1, 2), text)
    for runner in reversed(runners):
        await runner.cleanup()


asyncio.run(network())
print()
if failures:
    print(f"FALLITI {len(failures)}: {failures}")
    sys.exit(1)
print("tutti i test passati")
