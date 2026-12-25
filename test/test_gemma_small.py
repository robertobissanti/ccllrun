#!/usr/bin/env python3
"""Gemma 4 come LLM piccolo: due modi in cui la risposta si perdeva senza errori.
1. Template di un'altra famiglia in extra_*_flags: risposta tutta nel blocco thinking.
   Il launcher lo toglie, il doctor di Studio lo segnala.
2. Messaggio user con tool_result + altro testo: llama.cpp mette il testo prima e il
   template di Gemma perde il risultato. Il proxy manda i risultati in un messaggio loro.
Nessun modello, nessun server.

    ~/.ccllrun/venv/bin/python test/test_gemma_small.py
"""
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["CCRUN_UPSTREAM_API"] = "anthropic"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ggufinfo  # noqa: E402
import proxy  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


# ---------- proxy ----------
def use(i):
    return {"type": "tool_use", "id": f"toolu_{i}", "name": "Read", "input": {"file_path": f"{i}.txt"}}


def res(i):
    return {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": f"codice {i}"}


def sent(messages):
    """What llama-server receives. / Cio' che riceve llama-server."""
    body = proxy.transform_body({"model": "llm-small", "messages": json.loads(json.dumps(messages))})
    return json.loads(proxy.native_payload(body))["messages"]


def shape(messages):
    return [(m["role"], [b["type"] for b in m["content"]] if isinstance(m["content"], list) else "str")
            for m in messages]


START = [{"role": "user", "content": "leggi"}, {"role": "assistant", "content": [use(1), use(2)]}]
NOTE = {"role": "system", "content": [{"type": "text", "text": "nota"}]}
RESULTS = ("user", ["tool_result", "tool_result"])

out = sent(START + [{"role": "user", "content": [res(1), res(2)]}, NOTE])
check("nota system dopo i risultati: messaggio a parte", shape(out)[2:] == [RESULTS, ("user", ["text"])], shape(out))
check("la nota resta un system-reminder", "<system-reminder>\nnota" in out[-1]["content"][0]["text"])
out = sent(START + [{"role": "user", "content": [{"type": "text", "text": "x"}, res(1), res(2)]}])
check("testo prima dei risultati: i risultati passano davanti", shape(out)[2:] == [RESULTS, ("user", ["text"])], shape(out))
out = sent(START + [{"role": "user", "content": [res(1), res(2)]}])
check("solo risultati: niente da separare", shape(out)[2:] == [RESULTS], shape(out))

data = {"messages": START + [{"role": "user", "content": [res(1), res(2), {"type": "text", "text": "x"}]}]}
before = json.dumps(data)
proxy.native_payload(data)
check("il body di partenza non cambia (serve ai nuovi tentativi)", json.dumps(data) == before)
check("body senza messages: passa com'e'", json.loads(proxy.native_payload({"a": 1})) == {"a": 1})

turn1 = START + [{"role": "user", "content": [res(1), res(2)]}, NOTE]
turn2 = turn1 + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "e poi?"}]
a, b = sent(turn1), sent(turn2)
check("prefisso stabile al turno dopo", b[:len(a)] == a)

# ---------- template ----------
GEMMA = "{{ '<|turn>' + role }}{{ '<|channel>thought' }}<turn|>"
QWEN = "{{ '<|im_start|>' + role }}<|im_end|><think>"


def gguf(path, template):
    def s(x):
        x = x.encode()
        return struct.pack("<Q", len(x)) + x
    meta = {"general.architecture": "gemma4", "tokenizer.chat_template": template}
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, len(meta))
                     + b"".join(s(k) + struct.pack("<I", 8) + s(v) for k, v in meta.items()))
    return path


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    model = gguf(tmp / "gemma.gguf", GEMMA)
    plain = gguf(tmp / "boh.gguf", "{{ messages }}")
    qwen, gemma, odd = tmp / "qwen.jinja", tmp / "gemma.jinja", tmp / "odd.jinja"
    qwen.write_text(QWEN), gemma.write_text(GEMMA + "{# patch #}"), odd.write_text("{{ messages }}")

    marks = ggufinfo.profile(model)["turn_markers"]
    check("marcatori letti dal GGUF", marks == ["<|turn>"], marks)
    check("template Qwen su Gemma: segnalato", ggufinfo.template_mismatch(marks, qwen))
    check("template Gemma modificato: va bene", not ggufinfo.template_mismatch(marks, gemma))
    check("nel dubbio va bene", not ggufinfo.template_mismatch(marks, odd)
          and not ggufinfo.template_mismatch([], qwen) and not ggufinfo.template_mismatch(marks, tmp / "manca"))
    flags = f"--jinja --chat-template-file {gemma}\n--chat-template-file {qwen} --top-k 5"
    check("vale l'ultimo --chat-template-file", ggufinfo.flag_template(flags) == str(qwen))
    check("nessun template nei flag", ggufinfo.flag_template("--jinja --chat-template-file") == "")

    sys.path.insert(0, str(ROOT / "studio"))
    import server  # noqa: E402
    check("Studio: segnala il template sbagliato", str(qwen) in server.template_problem(str(model), f"--jinja --chat-template-file {qwen}"))
    check("Studio: tace se va bene o manca", not server.template_problem(str(model), f"--chat-template-file {gemma}")
          and not server.template_problem(str(model), "--jinja") and not server.template_problem("", None))

    # Le funzioni vere del launcher, con /bin/bash (3.2 su macOS) e set -u.
    src = (ROOT / "ccllrun").read_text()
    funcs = "\n".join(re.search(p, src, re.M | re.S).group(0) for p in (
        r"^GGUF_VARS=.*?^}", r"^FIT_EXTRA=\(\)\nfit_template\(\) \{.*?^}"))

    def fit(path, *args):
        script = (f'set -uo pipefail\nGGUFINFO="{ROOT}/ggufinfo.py"\n{funcs}\ngguf_load "$1"; shift\n'
                  'fit_template extra_small_flags "$@"\nprintf "%s\\n" ${FIT_EXTRA[@]+"${FIT_EXTRA[@]}"}')
        r = subprocess.run(["/bin/bash", "-c", script, "x", str(path), *map(str, args)],
                           capture_output=True, text=True)
        return r.stdout.split(), r.stderr

    args, err = fit(model, "--jinja", "--chat-template-file", qwen, "--top-k", "5")
    check("launcher: toglie solo il template sbagliato", args == ["--jinja", "--top-k", "5"], (args, err))
    check("launcher: lo dice", "extra_small_flags" in err and str(qwen) in err, err)
    args, err = fit(model, "--jinja", "--chat-template-file", gemma)
    check("launcher: tiene quello giusto", args == ["--jinja", "--chat-template-file", str(gemma)] and not err, (args, err))
    args, err = fit(plain, "--chat-template-file", qwen)
    check("launcher: tiene quello dubbio", args == ["--chat-template-file", str(qwen)] and not err, (args, err))
    args, err = fit(model)
    check("launcher: nessun flag", args == [] and not err, (args, err))
check("launcher: usato per big e small", src.count("    fit_template extra_") == 2)

print(f"\n{'TUTTO OK' if not failures else 'FALLITI: ' + ', '.join(failures)}")
sys.exit(1 if failures else 0)
