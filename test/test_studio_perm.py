#!/usr/bin/env python3
"""Permessi senza risposta, Stop e tetto ai file in Studio (end-to-end).

Riproduce l'incidente dell'8 dicembre 2026: utente assente, il modello ritenta comandi
diversi a ogni permesso scaduto mentre un programma in background riempie il disco.
Usa server.py e Claude Code veri, un modello finto e una HOME temporanea: non tocca
~/.ccllrun e non avvia lo stack. Gli scenari girano in parallelo (~20 s).

    ~/.ccllrun/venv/bin/python test/test_studio_perm.py
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CSRF = {"X-Requested-With": "ccllrun-studio"}


class Model(BaseHTTPRequestHandler):
    """A ogni richiesta con il tool Bash emette il prossimo comando di server.cmds."""
    def log_message(self, *a):
        pass

    def _json(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self._json({"data": [], "chat_template_caps": {
            "reasoning_effort_levels": ["low", "high", "xhigh"]}})      # vale anche da /props

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if "count_tokens" in self.path:
            return self._json({"input_tokens": 10})
        srv, cmd = self.server, None
        if any(t.get("name") == "Bash" for t in body.get("tools", [])):
            srv.last = json.dumps(body["messages"])
            srv.effort = (body.get("output_config") or {}).get("effort")
            cmd = srv.cmds[srv.n] if srv.n < len(srv.cmds) else None
            srv.n += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def ev(t, **d):
            self.wfile.write(f"event: {t}\ndata: {json.dumps({'type': t, **d})}\n\n".encode())
        ev("message_start", message={"id": "m", "type": "message", "role": "assistant", "model": "m",
                                     "content": [], "stop_reason": None,
                                     "usage": {"input_tokens": 1, "output_tokens": 1}})
        if cmd:
            ev("content_block_start", index=0, content_block={
                "type": "tool_use", "id": f"toolu_{srv.n}", "name": "Bash", "input": {}})
            ev("content_block_delta", index=0,
               delta={"type": "input_json_delta", "partial_json": json.dumps(cmd)})
        else:
            ev("content_block_start", index=0, content_block={"type": "text", "text": ""})
            ev("content_block_delta", index=0, delta={"type": "text_delta", "text": "fine"})
        ev("content_block_stop", index=0)
        ev("message_delta", delta={"stop_reason": "tool_use" if cmd else "end_turn"},
           usage={"output_tokens": 5})
        ev("message_stop")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def running(marker):
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if marker in l and "ps -axo" not in l]


def wait(cond, secs):
    end = time.time() + secs
    while time.time() < end:
        r = cond()
        if r:
            return r
        time.sleep(0.2)
    return cond()


class Studio:
    def __init__(self, cmds, perm_timeout):
        self.tmp = Path(tempfile.mkdtemp(prefix="studio_perm_")).resolve()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.model.cmds, self.model.n, self.model.last = cmds, 0, ""
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        (self.tmp / ".ccllrun").mkdir()
        (self.tmp / ".ccllrun/config.json").write_text(json.dumps({
            "studio_autostart": False, "proxy_port": self.model.server_port,
            "big_port": self.model.server_port, "small_port": self.model.server_port, "cc_max_file_gb": 1}))
        self.port = free_port()
        env = {**os.environ, "HOME": str(self.tmp), "STUDIO_PORT": str(self.port),
               "STUDIO_PERM_TIMEOUT": str(perm_timeout), "CLAUDE_BIN": shutil.which("claude"),
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        self.proc = subprocess.Popen([sys.executable, str(REPO / "studio/server.py")], env=env,
                                     stdout=open(self.tmp / "log", "w"), stderr=subprocess.STDOUT)
        assert wait(self._up, 10), (self.tmp / "log").read_text()

    def _up(self):
        with socket.socket() as s:
            return s.connect_ex(("127.0.0.1", self.port)) == 0

    def call(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request(method, path, json.dumps(body) if body is not None else None,
                  {"Content-Type": "application/json", **CSRF})
        r = c.getresponse()
        return c, r

    def turn(self, **extra):
        c, r = self.call("POST", "/api/claude", {"prompt": "vai", "cwd": str(self.work), **extra})
        assert r.status == 200, r.read()
        self.token = r.getheader("X-Perm-Token")
        return c, r

    def card(self, secs=20):
        def get():
            p = json.loads(self.call("GET", f"/api/perm/pending?token={self.token}")[1].read())["pending"]
            return p and p[0]
        p = wait(get, secs)
        assert p, "nessuna card"
        return p

    def reply(self, card, behavior="allow"):
        _, r = self.call("POST", "/api/perm/reply",
                         {"id": card["id"], "token": self.token, "behavior": behavior})
        return json.loads(r.read())

    def close(self):
        self.proc.terminate()
        self.proc.wait(10)
        self.model.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)


def bg(marker):
    return {"command": f"perl -e 'sleep 120; # {marker}'", "run_in_background": True}


def test_timeout_ends_turn():
    mark = f"BGTIMEOUT{os.getpid()}"
    st = Studio([bg(mark)] + [{"command": f"perl -e {i}"} for i in range(5)], perm_timeout=4)
    try:
        _, r = st.turn()
        assert st.reply(st.card())["ok"]
        assert wait(lambda: running(mark), 10), "comando in background non partito"
        late = st.card()                               # nessuno risponde
        t0 = time.time()
        out = r.read().decode()
        assert time.time() - t0 < 20
        assert st.model.n == 2, f"il modello e' stato richiamato {st.model.n} volte"
        err = [json.loads(l) for l in out.splitlines() if '"studio_error"' in l]
        assert err and "nessuna risposta" in err[0]["error"], out[-500:]
        assert wait(lambda: not running(mark), 3), running(mark)
        assert st.reply(late)["ok"] is False           # risposta tardiva: rifiutata
    finally:
        st.close()


def test_stop_while_card_pending():
    mark = f"BGSTOP{os.getpid()}"
    st = Studio([bg(mark), {"command": "perl -e 1"}], perm_timeout=60)
    try:
        c, r = st.turn()
        st.reply(st.card())
        assert wait(lambda: running(mark), 10)
        st.card()
        c.sock and c.sock.close()
        r.close()
        c.close()                                      # Stop / pagina chiusa
        assert wait(lambda: not running(mark), 6), running(mark)
        assert wait(lambda: not running(str(st.tmp / ".claude")) and not running(st.token), 3)
        p = json.loads(st.call("GET", f"/api/perm/pending?token={st.token}")[1].read())
        assert p["pending"] == []
        assert st.proc.poll() is None
    finally:
        st.close()


def test_file_cap_and_normal_turn():
    # file sparso: supera 1 GiB senza scriverlo davvero
    st = Studio([{"command": "dd if=/dev/zero of=big bs=1048576 seek=1022 count=8; echo rc=$?"}], 60)
    try:
        _, r = st.turn()
        assert st.reply(st.card())["ok"]
        out = r.read().decode()
        assert "studio_error" not in out, out[-500:]
        assert st.model.n == 2 and "rc=153" in st.model.last, st.model.last[-400:]
        assert (st.work / "big").stat().st_size == 1 << 30
    finally:
        st.close()


def test_effort_and_tool_results():
    st = Studio([{"command": "echo uscita-visibile"}], 60)
    try:
        big = json.loads(st.call("GET", "/api/status")[1].read())["servers"]["big"]
        assert big["effort_levels"] == ["low", "high", "xhigh"], big
        for sent, want in (("low", "low"), ("", "high"), ("turbo; rm", "high")):
            st.model.n = 0
            out = st.turn(effort=sent)[1].read().decode()
            assert st.model.effort == want, (sent, st.model.effort)
        res = [b for l in out.splitlines() for e in [json.loads(l)] if e["type"] == "user"
               for b in e["message"]["content"] if b["type"] == "tool_result"]
        assert res and "uscita-visibile" in json.dumps(res), out[-400:]   # la GUI lo mostra
    finally:
        st.close()


if __name__ == "__main__":
    tests = [test_effort_and_tool_results, test_timeout_ends_turn, test_stop_while_card_pending, test_file_cap_and_normal_turn]
    bad = 0
    with ThreadPoolExecutor(len(tests)) as ex:
        for t, f in [(t, ex.submit(t)) for t in tests]:
            e = f.exception()
            bad += bool(e)
            print(("FAIL " if e else "ok   ") + t.__name__ + (f": {e!r}" if e else ""))
    sys.exit(bool(bad))
