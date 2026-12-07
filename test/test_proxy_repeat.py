#!/usr/bin/env python3
"""
Test puro (niente rete) della guardia anti-ripetizione di proxy.py:
collasso delle serie identiche, nota, interruzione del turno (breaker).
Pure test (no network) of proxy.py's repetition guard.
Esegui:  ~/.ccllrun/venv/bin/python test/test_proxy_repeat.py
"""
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proxy  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def turn(i, cmd, result, thinking=False):
    """assistant tool_use + user tool_result (ids change on every call)."""
    asst = [{"type": "tool_use", "id": f"toolu_{i:04d}", "name": "Bash", "input": {"command": cmd}}]
    if thinking:
        asst.insert(0, {"type": "thinking", "thinking": f"pensiero {i}", "signature": "x"})
    return [{"role": "assistant", "content": asst},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{i:04d}", "content": result}]}]


def body_with(pairs, tail=None, thinking=False):
    msgs = [{"role": "user", "content": "scrivi una calcolatrice"}]
    for i, (cmd, res) in enumerate(pairs):
        msgs += turn(i, cmd, res, thinking)
    msgs += tail or []
    return {"model": "llm-big", "messages": msgs}


def results(body):
    return [b["content"] for m in body["messages"] if isinstance(m["content"], list)
            for b in m["content"] if b.get("type") == "tool_result"]


def rendered(body):
    return "\n".join(proxy.block_text(bl) for m in body["messages"]
                     if isinstance(m["content"], list) for bl in m["content"])


LOOP = ("./calc < t.txt", "   12 1")
OTHER = ("ls", "calc")
CONTINUA = [{"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
            {"role": "user", "content": "continua"}]

# 1. collasso: 5 identiche -> restano le prime 2, nota sulla seconda
b = proxy.transform_body(body_with([LOOP] * 5))
res = results(b)
check("serie collassata a 2 coppie", len(res) == 2, str(len(res)))
check("nota di collasso sulla 2a", "repeated 3 more times" in res[1], res[1])
check("1a coppia intatta", res[0] == LOOP[1])
check("alternanza ruoli preservata",
      [m["role"] for m in b["messages"]] == ["user", "assistant", "user", "assistant", "user"])

# 2. sotto la soglia: nulla cambia
b = proxy.transform_body(body_with([LOOP] * 2))
check("2 ripetizioni: nessun collasso ne' nota",
      len(results(b)) == 2 and all("<system-reminder>" not in r for r in results(b)))

# 3. stessa chiamata, risultati diversi / serie interrotta: nessun collasso
b = proxy.transform_body(body_with([("make", f"build {i}") for i in range(5)]))
check("risultati diversi: nessun collasso", len(results(b)) == 5)
b = proxy.transform_body(body_with([LOOP, LOOP, OTHER, LOOP, LOOP]))
check("serie interrotta: nessun collasso", len(results(b)) == 5)

# 4. thinking ignorato nella chiave (i blocchi thinking cambiano a ogni chiamata)
b = proxy.transform_body(body_with([LOOP] * 4, thinking=True))
check("thinking non rompe la serie", len(results(b)) == 2)

# 5. cache: dopo la fine della serie la resa e' stabile turno su turno
r1 = rendered(proxy.transform_body(body_with([LOOP] * 6 + [OTHER])))
r2 = rendered(proxy.transform_body(body_with([LOOP] * 6 + [OTHER, ("pwd", "/x")])))
check("resa stabile dopo la serie (prefisso)", r2.startswith(r1))
# serie in corso: cambia solo la coda (il conteggio nella nota)
ra = rendered(proxy.transform_body(body_with([LOOP] * 4)))
rb = rendered(proxy.transform_body(body_with([LOOP] * 5)))
common = len(os.path.commonprefix([ra, rb]))
check("serie in corso: differisce solo la nota in coda", ra[common:].startswith("1 more")
      or "more times" in ra[common:], ra[common:][:60])

# 6. coppie non pulite (testo extra nel messaggio user): ripiego sulla nota
def dirty(i):
    t = turn(i, *LOOP)
    t[1]["content"].append({"type": "text", "text": "<system-reminder>todo</system-reminder>"})
    return t
msgs = [{"role": "user", "content": "x"}]
for i in range(4):
    msgs += dirty(i)
b = proxy.transform_body({"model": "llm-big", "messages": msgs})
check("non pulite: niente collasso", len(results(b)) == 4)
check("non pulite: nota dalla 3a", "<system-reminder>" in results(b)[2]
      and "<system-reminder>" not in results(b)[1])

# 7. breaker: serie in coda >= REPEAT_BREAK -> messaggio che chiude il turno
check("breaker sotto soglia", proxy.repeat_break_message(body_with([LOOP] * 5)) is None)
m = proxy.repeat_break_message(body_with([LOOP] * 6))
check("breaker a 6", m is not None and m["stop_reason"] == "end_turn"
      and "6 volte" in m["content"][0]["text"], str(m))
check("breaker non scatta dopo 'continua'",
      proxy.repeat_break_message(body_with([LOOP] * 20, tail=CONTINUA)) is None)
check("breaker con thinking", proxy.repeat_break_message(body_with([LOOP] * 7, thinking=True)) is not None)

# 8. SSE del messaggio del breaker ben formato
ev = b"".join(proxy.message_sse_events(m)).decode()
check("SSE breaker completo", ev.startswith("event: message_start") and "message_stop" in ev)

# 9. idempotenza: ritrasformare un body gia' trasformato non cambia nulla
b1 = proxy.transform_body(body_with([LOOP] * 5))
b2 = proxy.transform_body(copy.deepcopy(b1))
check("idempotente", results(b1) == results(b2))

print("tutti i test passati" if not failures else f"FALLITI: {failures}")
sys.exit(1 if failures else 0)
