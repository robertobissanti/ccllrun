#!/usr/bin/env python3
"""
Test PURI (nessun modello/server) per la traduzione Anthropic<->OpenAI di proxy.py:
thinking, errori upstream, reasoning_content, tool call, stabilita' del prefisso.
Esegui:  ~/.ccllrun/venv/bin/python test/test_proxy_openai.py
"""
import copy
import importlib.util
import json
import os
import sys
import types

if importlib.util.find_spec("aiohttp") is None:
    stub = types.ModuleType("aiohttp")
    stub.ClientSession = object
    stub.ClientTimeout = object
    stub.web = types.SimpleNamespace()
    sys.modules["aiohttp"] = stub

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("proxy", os.path.join(ROOT, "proxy.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok ' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def req(**kw):
    base = {"model": "big", "max_tokens": 100,
            "messages": [{"role": "user", "content": "ciao"}]}
    base.update(kw)
    return base


# --- thinking mapping ---
o = proxy.anthropic_to_openai(req(thinking={"type": "disabled"}))
check("thinking disabled -> enable_thinking false",
      o.get("chat_template_kwargs") == {"enable_thinking": False}, str(o))
for t in ({"type": "enabled", "budget_tokens": 1000}, None):
    o = proxy.anthropic_to_openai(req(**({"thinking": t} if t else {})))
    check(f"thinking {t} -> nessun kwargs", "chat_template_kwargs" not in o)
o = json.dumps(proxy.anthropic_to_openai(req(thinking={"type": "disabled"})))
check("mai reasoning_effort", "reasoning_effort" not in o)

# --- errori ---
raw = json.dumps({"error": {"code": 500, "message": "Jinja Exception: Conflicting thinking settings"}}).encode()
err = proxy.normalize_error_body(500, raw)
check("errore OpenAI -> Anthropic", err == {"type": "error", "error": {
    "type": "api_error", "message": "Jinja Exception: Conflicting thinking settings"}}, str(err))
native = {"type": "error", "error": {"type": "invalid_request_error", "message": "x"}}
check("errore gia' Anthropic invariato",
      proxy.normalize_error_body(400, json.dumps(native).encode()) == native)
check("errore non-JSON", proxy.normalize_error_body(502, b"Bad gateway")["error"]["message"] == "Bad gateway")
check("errore 429 tipo", proxy.anthropic_error(429, "m")["error"]["type"] == "rate_limit_error")

# --- reasoning_content -> thinking ---
resp = {"id": "c1", "choices": [{"finish_reason": "stop", "message": {
    "content": "risposta", "reasoning_content": "ragiono"}}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 7}}
m = proxy.anthropic_message_response(resp, "big")
check("thinking block first", m["content"][0] == {"type": "thinking", "thinking": "ragiono", "signature": ""})
check("text block dopo", m["content"][1] == {"type": "text", "text": "risposta"})
check("usage", m["usage"] == {"input_tokens": 5, "output_tokens": 7})
ev = b"".join(proxy.message_sse_events(m)).decode()
check("SSE thinking_delta", "thinking_delta" in ev and "signature_delta" in ev and "message_stop" in ev)

# --- tool call ---
resp = {"choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
    {"id": "aB3xRandom32", "type": "function",
     "function": {"name": "Bash", "arguments": "{\"command\": \"ls\"}"}}]}}]}
m = proxy.anthropic_message_response(resp, "big")
tu = m["content"][0]
check("tool_use id prefissato", tu["id"] == "toolu_aB3xRandom32" and tu["name"] == "Bash"
      and tu["input"] == {"command": "ls"}, str(tu))
check("stop_reason tool_use", m["stop_reason"] == "tool_use")
ev = b"".join(proxy.message_sse_events(m)).decode()
check("SSE input_json_delta", "input_json_delta" in ev)
check("max_tokens", proxy.anthropic_message_response(
    {"choices": [{"finish_reason": "length", "message": {"content": "a"}}]}, "m")["stop_reason"] == "max_tokens")

# --- aggregazione stream OpenAI ---
chunks = [
    {"choices": [{"delta": {"reasoning_content": "pen"}}]},
    {"choices": [{"delta": {"reasoning_content": "so"}}]},
    {"choices": [{"delta": {"content": "ok"}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "zz", "function": {"name": "Read", "arguments": "{\"a\":"}}]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}, "finish_reason": "tool_calls"}]},
]
raw = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
m = proxy.anthropic_message_response(proxy.aggregate_openai_stream(raw), "big")
check("aggregate stream", [c["type"] for c in m["content"]] == ["thinking", "text", "tool_use"]
      and m["content"][2]["input"] == {"a": 1} and m["content"][0]["thinking"] == "penso", str(m))

# --- stabilita' prefisso turno su turno (id diversi, thinking scartato) ---
def history(tool_id, thinking):
    return req(messages=[
        {"role": "user", "content": "lista file"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": thinking, "signature": "s"},
            {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"b": 1, "a": 2}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id,
             "content": [{"type": "text", "text": "a.txt"}]}]},
    ])
a = proxy.anthropic_to_openai(history("toolu_AAA", "uno"))
b = proxy.anthropic_to_openai(history("toolu_BBB", "due"))
check("prefisso identico con id/thinking diversi", a["messages"] == b["messages"])
check("nessun toolu_ nel prefisso", "toolu_" not in json.dumps(a["messages"]))
t2 = history("toolu_AAA", "uno")
t3 = copy.deepcopy(t2)
t3["messages"].append({"role": "assistant", "content": "fatto"})
pa = proxy.anthropic_to_openai(t2)["messages"]
pb = proxy.anthropic_to_openai(t3)["messages"]
check("turno N+1 estende il prefisso", pb[:len(pa)] == pa)

# --- system fold ---
o = proxy.anthropic_to_openai(req(messages=[
    {"role": "user", "content": "a"}, {"role": "system", "content": "agenti"}]))
check("system intermedio piegato in user", all(m["role"] != "system" for m in o["messages"])
      and "<system-reminder>" in o["messages"][-1]["content"])

print()
if failures:
    print(f"FALLITI {len(failures)}: {failures}")
    sys.exit(1)
print("tutti i test passati")
