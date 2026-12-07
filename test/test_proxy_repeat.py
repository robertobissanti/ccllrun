#!/usr/bin/env python3
"""
Test puro (niente rete) della guardia anti-ripetizione di proxy.py.
Pure test (no network) of proxy.py's repetition guard.
Esegui:  ~/.ccllrun/venv/bin/python test/test_proxy_repeat.py
"""
import copy
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proxy  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def turn(i, cmd, result):
    """One assistant tool_use + its user tool_result (ids change on every turn)."""
    return [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{i:04d}", "name": "Bash", "input": {"command": cmd}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i:04d}", "content": result}]},
    ]


def body_with(pairs):
    msgs = [{"role": "user", "content": "scrivi una calcolatrice"}]
    for i, (cmd, res) in enumerate(pairs):
        msgs += turn(i, cmd, res)
    return {"model": "qwen-big", "messages": msgs}


def results(body):
    return [b["content"] for m in body["messages"] if isinstance(m["content"], list)
            for b in m["content"] if b.get("type") == "tool_result"]


LOOP = ("./calc < t.txt", "   12 1")

# 1. identical call + result: note from the 3rd on / nota dalla 3a in poi
b = proxy.transform_body(body_with([LOOP] * 5))
res = results(b)
check("prime 2 ripetizioni senza nota", all("<system-reminder>" not in r for r in res[:2]))
check("dalla 3a ripetizione c'e' la nota", all("<system-reminder>" in r for r in res[2:]))
check("la nota conta le ripetizioni", "5 times" in res[4], res[4])
check("il risultato originale resta in testa", res[2].startswith("   12 1"))

# 2. same call, different results: no note / stessa chiamata, risultati diversi
b = proxy.transform_body(body_with([("make", f"build {i}") for i in range(5)]))
check("risultati diversi: nessuna nota", all("<system-reminder>" not in r for r in results(b)))

# 3. a different call breaks the run / una chiamata diversa interrompe la serie
b = proxy.transform_body(body_with([LOOP, LOOP, ("ls", "calc"), LOOP, LOOP]))
check("serie interrotta: nessuna nota", all("<system-reminder>" not in r for r in results(b)))

# 4. prompt cache: turn N's rendering is a prefix of turn N+1's
#    cache: la resa del turno N e' prefisso di quella del turno N+1
def rendered(body):
    return "\n".join(proxy.block_text(bl) for m in body["messages"]
                     if isinstance(m["content"], list) for bl in m["content"])

r4 = rendered(proxy.transform_body(body_with([LOOP] * 4)))
r5 = rendered(proxy.transform_body(body_with([LOOP] * 5)))
check("resa stabile turno su turno (prefisso)", r5.startswith(r4))

# 5. idempotent on an already transformed body / idempotente
b1 = proxy.transform_body(body_with([LOOP] * 4))
b2 = proxy.transform_body(copy.deepcopy(b1))
check("idempotente", json.dumps(results(b1)) != "" and results(b1)[:3] == results(b2)[:3])

# 6. array content (tool_reference) gets a text block / contenuto array
pairs = [("ToolSearch", [{"type": "text", "text": "x"}])] * 3
b = proxy.transform_body(body_with(pairs))
last = results(b)[-1]
check("contenuto array: nota come blocco testo",
      isinstance(last, (list, str)) and "<system-reminder>" in json.dumps(last))

print("tutti i test passati" if not failures else f"FALLITI: {failures}")
sys.exit(1 if failures else 0)
