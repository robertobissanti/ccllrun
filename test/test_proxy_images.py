#!/usr/bin/env python3
"""Immagini nei risultati dei tool in modalita' anthropic (llama.cpp): passano solo se
/props dichiara la visione, con ripiego se l'upstream le rifiuta e prefisso stabile.
Upstream finto, nessun modello.

    ~/.ccllrun/venv/bin/python test/test_proxy_images.py
"""
import asyncio
import json
import logging
import os
import sys

from aiohttp import ClientSession, web

os.environ["CCRUN_UPSTREAM_API"] = "anthropic"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proxy  # noqa: E402

logging.disable(logging.CRITICAL)
failures = []
props = [200, {}]       # stato e corpo di /props
rules = []              # (testo cercato nella richiesta, stato, messaggio)
sent = []
UNSUPPORTED = "image input is not supported - hint: if this is unexpected, you may need to provide the mmproj"
BROKEN = "Failed to load image or audio file"
VISION = {"modalities": {"vision": True, "audio": False},
          "chat_template_caps": {"reasoning_effort_levels": ["low", "high"]}}


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def img(data="iVBORQUJD"):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


def read(i, *content, name="shot.png"):
    return [{"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": "Read", "input": {"file_path": name}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": list(content)}]}]


START = [{"role": "user", "content": "guarda"}]
SHOT = START + read(1, {"type": "text", "text": "letto"}, img())


async def upstream(request):
    if request.path == "/props":
        return web.json_response(props[1], status=props[0])
    body = await request.json()
    sent.append(body)
    raw = json.dumps(body)
    for text, status, message in rules:
        if text in raw:
            return web.json_response({"error": {"code": status, "message": message}}, status=status)
    return web.json_response({"type": "message", "content": [{"type": "text", "text": "ok"}]})


async def main():
    runners = []

    async def serve(app):
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    app = web.Application()
    app.router.add_route("*", "/{p:.*}", upstream)
    proxy.UPSTREAM = await serve(app)
    base = await serve(proxy.make_app())

    async def ask(messages=SHOT, upstream_props=(200, VISION), reject=(), forget=True, **kw):
        sent.clear()
        props[:] = upstream_props
        rules[:] = reject
        if forget:
            proxy._VISION.clear()
            proxy._BAD_IMAGES.clear()
            proxy._EFFORT_CACHE.clear()
        async with ClientSession() as s, s.post(base + "/v1/messages", json={"model": "big", "messages": messages, **kw}) as r:
            return r.status, await r.text()

    def result(n=-1):
        return sent[n]["messages"][-1]["content"][0]["content"]

    status, _ = await ask()
    check("visione: l'immagine arriva intatta", status == 200 and len(sent) == 1
          and result() == [{"type": "text", "text": "letto"}, img()], str(sent))
    for name, p in (("senza visione", (200, {"modalities": {"vision": False}})), ("senza modalities", (200, {})),
                    ("/props assente", (404, {}))):
        status, _ = await ask(upstream_props=p)
        check(f"{name}: tolta come prima", status == 200 and len(sent) == 1
              and result() == "letto\n[blocco 'image' nel tool_result rimosso]", str(sent))

    # /props che non risponde non deve cambiare il prefisso
    await ask()
    await ask(upstream_props=(503, {}), forget=False)
    check("/props in errore: vale l'ultima risposta", img() in result(), str(sent))
    await ask()
    await ask(upstream_props=(429, {}), forget=False)
    check("/props 429: vale l'ultima risposta", img() in result(), str(sent))
    await ask(upstream_props=(503, {}))
    check("/props mai letto: si prova", img() in result(), str(sent))
    status, _ = await ask(upstream_props=(503, {}), reject=[("QUJD", 500, UNSUPPORTED)], output_config={"effort": "high"})
    check("rifiutate tutte: riprova senza, effort tenuto", status == 200 and len(sent) == 2 and "QUJD" not in json.dumps(sent[-1])
          and sent[-1]["output_config"] == {"effort": "high"}, str(sent))
    status, _ = await ask(reject=[("QUJD", 500, UNSUPPORTED), ("effort", 500, "Conflicting thinking settings")],
                          output_config={"effort": "high"})
    check("rifiutati effort e immagini", status == 200 and "output_config" not in sent[-1]
          and "QUJD" not in json.dumps(sent[-1]), str(sent))

    # un'immagine illeggibile resta fuori da sola, anche nei turni dopo
    bad = [("QkFE", 400, BROKEN)]
    history = SHOT + read(2, img("QkFE"), name="x.webp")
    status, _ = await ask(history, reject=bad)
    first = sent[-1]["messages"]
    check("solo l'immagine illeggibile resta fuori", status == 200 and len(sent) == 2 and "QUJD" in json.dumps(first)
          and proxy.IMAGE_UNREADABLE in json.dumps(first), str(first))
    status, _ = await ask(history + [{"role": "assistant", "content": "no"}, {"role": "user", "content": "e poi?"}],
                          reject=bad, forget=False)
    check("turno dopo: un solo invio, stesso prefisso", len(sent) == 1 and sent[0]["messages"][:len(first)] == first, str(sent))
    # proxy riavviato: l'immagine rotta non e' piu' tra le nuove
    status, _ = await ask(history + [{"role": "assistant", "content": "no"}, {"role": "user", "content": "e poi?"}], reject=bad)
    check("proxy riavviato: la chat non si blocca", status == 200, str(sent))

    # lette insieme, o dopo un riavvio del proxy: il formato dice qual e' quella rotta
    status, _ = await ask(START + read(1, img("QkFE"), img()), reject=bad)
    check("lette insieme: la buona resta", status == 200 and len(sent) == 2 and img() in result(), str(sent))
    status, _ = await ask(START + read(1, img("QkFE")) + read(2, img()), reject=bad)
    check("rotta vecchia, proxy riavviato: la nuova arriva", status == 200 and len(sent) == 2 and img() in result(), str(sent))
    # formato comune ma file rotto e vecchio: quella nuova, buona, non resta esclusa
    status, _ = await ask(START + read(1, img("iVBORQkFE")) + read(2, img()), reject=bad)
    check("immagine rotta vecchia: quella nuova non viene incolpata", status == 200 and not proxy._BAD_IMAGES, str(proxy._BAD_IMAGES))

    status, text = await ask(reject=[("QUJD", 400, "request (40092 tokens) exceeds the available context size")])
    check("contesto pieno: nessun ripiego", status == 400 and len(sent) == 1 and "exceeds" in text, text)
    status, _ = await ask(reject=[("QUJD", 500, "out of memory")])
    check("altro errore: nessun ripiego", status == 500 and len(sent) == 1)
    status, _ = await ask([{"role": "user", "content": [img()]}], reject=[("QUJD", 500, UNSUPPORTED)])
    check("immagine incollata senza mmproj: l'errore arriva all'utente", status == 500 and len(sent) == 1)

    # schermate diverse non sono una ripetizione, schermate uguali si'
    await ask(START + [m for i in range(4) for m in read(i, img(f"iVBORQUJ{i}"))])
    check("schermate diverse: tutte tenute", len(sent[0]["messages"]) == 9, str(len(sent[0]["messages"])))
    await ask(START + [m for i in range(4) for m in read(i, img())])
    check("schermate uguali: ridotte a 2 con la nota", len(sent[0]["messages"]) == 5 and result()[0] == img()
          and "system-reminder" in result()[1]["text"], str(sent[0]["messages"][-1]))
    for runner in reversed(runners):
        await runner.cleanup()


asyncio.run(main())
print()
if failures:
    print(f"FALLITI {len(failures)}: {failures}")
    sys.exit(1)
print("tutti ok")
