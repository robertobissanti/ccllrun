#!/usr/bin/env python3
"""/api/status di Studio: quante richieste fa ai server e cosa dice quando tardano.

server.py vero con HOME temporanea e server finti che contano le richieste: non tocca
~/.ccllrun e non avvia lo stack (~10 s).

    ~/.ccllrun/venv/bin/python test/test_studio_status.py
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
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CSRF = {"X-Requested-With": "ccllrun-studio"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        srv = self.server
        srv.hits[self.path] += 1
        time.sleep(srv.delay)
        code = srv.codes.get(self.path, srv.code)
        body = json.dumps({
            "status": "ok", "model_path": srv.model,
            "default_generation_settings": {"n_ctx": srv.ctx},
            "chat_template_caps": {"reasoning_effort_levels": srv.levels}}).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass            # Studio ha rinunciato: normale nei casi lenti


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port=0):
        super().__init__(("127.0.0.1", port), Handler)
        self.hits, self.delay, self.code, self.codes = Counter(), 0, 200, {}
        self.ctx, self.model, self.levels = 98304, "/m/uno.gguf", ["low", "high"]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def kill(self):
        self.shutdown()
        self.server_close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Studio:
    def __init__(self, **cfg):
        self.tmp = Path(tempfile.mkdtemp(prefix="studio_status_")).resolve()
        self.cc = self.tmp / ".ccllrun"
        self.cc.mkdir()
        self.big, self.small, self.proxy = Server(), Server(), Server()
        self.cfg = {"studio_autostart": False, "big_port": self.big.server_port,
                    "small_port": self.small.server_port, "proxy_port": self.proxy.server_port, **cfg}
        (self.cc / "config.json").write_text(json.dumps(self.cfg))
        self.port = free_port()
        self.proc = subprocess.Popen(
            [sys.executable, str(REPO / "studio/server.py")],
            env={**os.environ, "HOME": str(self.tmp), "STUDIO_PORT": str(self.port), "CLAUDE_BIN": "/usr/bin/true"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    return
            time.sleep(0.1)
        raise AssertionError("Studio non parte")

    def call(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body, {"Content-Type": "application/json", **CSRF})
        r = c.getresponse()
        return r.status, r.read()

    def status(self):
        t0 = time.time()
        code, body = self.call("GET", "/api/status")
        assert code == 200, body
        return json.loads(body), time.time() - t0

    def pid(self, name, pid):
        (self.cc / name).write_text(str(pid))

    def close(self):
        self.proc.terminate()
        self.proc.wait(10)
        shutil.rmtree(self.tmp, ignore_errors=True)


def test_requests_and_shape():
    s = Studio()
    try:
        j, _ = s.status()
        assert set(j) == {"doctor", "servers", "config", "studio"}, set(j)
        b = j["servers"]["big"]
        assert (b["up"], b["busy"], b["ctx"], b["effort_levels"], b["model_path"]) == \
            (True, False, 98304, ["low", "high"], "/m/uno.gguf"), b
        assert j["servers"]["proxy"]["up"] and "embed" not in j["servers"]
        # una sola richiesta per server, e il proxy non viene fatto passare dal modello
        assert s.big.hits == {"/props": 1} and s.small.hits == {"/props": 1}, (s.big.hits, s.small.hits)
        assert s.proxy.hits == {"/health": 1}, s.proxy.hits
        # in parallelo: tre server da 0.6 s costano 0.6 s, non 1.8
        for x in (s.big, s.small, s.proxy):
            x.delay = 0.6
        j, took = s.status()
        assert took < 1.2 and all(v["up"] for v in j["servers"].values()), took
    finally:
        s.close()


def test_slow_is_not_down():
    s = Studio()
    proc = subprocess.Popen(["sleep", "60"])         # il "nuovo processo" di piu' sotto
    try:
        s.pid("llama-big.pid", s.proc.pid)
        s.status()
        for x in (s.big, s.small, s.proxy):
            x.delay = 4
        j, took = s.status()
        for name, v in j["servers"].items():
            assert v["up"] and v["busy"], (name, v)
        assert j["servers"]["big"]["ctx"] == 98304 and j["servers"]["big"]["effort_levels"], j["servers"]["big"]
        assert took < 3, took
        # senza pid non si sa se e' lo stesso processo: su, ma niente dati ripescati
        assert j["servers"]["small"]["ctx"] is None, j["servers"]["small"]
        # processo diverso (riavviato) e occupato: su, ma senza i dati del modello precedente
        s.pid("llama-big.pid", proc.pid)
        b = s.status()[0]["servers"]["big"]
        assert b["up"] and b["busy"] and b["ctx"] is None and b["effort_levels"] == [], b
        # morto: la connessione e' rifiutata, quindi giu' subito anche se il pid file resta
        s.big.kill()
        b = s.status()[0]["servers"]["big"]
        assert not b["up"] and not b["busy"] and b["ctx"] is None, b
    finally:
        proc.kill()
        s.close()


def test_never_seen_busy_port():
    s = Studio()
    try:
        s.big.delay = 4             # nessun pid file, mai visto su: non e' il nostro server
        assert not s.status()[0]["servers"]["big"]["up"]
    finally:
        s.close()


def test_loading_restart_and_config():
    s = Studio()
    try:
        s.status()
        s.big.code = 503            # "Loading model"
        b = s.status()[0]["servers"]["big"]
        assert not b["up"] and b["ctx"] is None, b
        # nuovo modello: ctx, effort e percorso cambiano al primo giro utile
        s.big.code, s.big.ctx, s.big.model, s.big.levels = 200, 32768, "/m/due.gguf", []
        b = s.status()[0]["servers"]["big"]
        assert (b["up"], b["ctx"], b["model_path"], b["effort_levels"]) == (True, 32768, "/m/due.gguf", []), b
        # stesso processo, valori cambiati: nessuna copia vecchia
        s.big.ctx = 65536
        assert s.status()[0]["servers"]["big"]["ctx"] == 65536
        # /props protetto da --api-key: resta su grazie a /health
        s.big.codes["/props"] = 401
        assert s.status()[0]["servers"]["big"]["up"]
        # config salvata: visibile subito, porta compresa
        other = Server()
        other.ctx = 4096
        code, body = s.call("PUT", "/api/config", json.dumps(
            {**s.cfg, "big_port": other.server_port, "model_big": "nuovo", "no_small": True}))
        assert code == 200, body
        j = s.status()[0]
        assert j["servers"]["big"]["ctx"] == 4096 and j["servers"]["big"]["alias"] == "nuovo", j["servers"]
        assert j["config"]["no_small"] is True
    finally:
        s.close()


def test_mlx_and_embed():
    s = Studio(backend="mlx-lm")
    try:
        j, _ = s.status()
        assert s.big.hits == {"/v1/models": 1} and j["servers"]["big"]["up"], s.big.hits
    finally:
        s.close()
    e = Server()
    s = Studio(embed_gguf="/m/embed.gguf", embed_port=e.server_port)
    try:
        assert s.status()[0]["servers"]["embed"]["up"] and e.hits == {"/health": 1}, e.hits
    finally:
        s.close()


def test_chat_gate():
    """Il turno non viene rifiutato con "proxy fermo" se il proxy e' solo occupato."""
    s = Studio()
    try:
        body = json.dumps({"prompt": "ciao", "cwd": str(s.tmp)})
        s.proxy.delay = 4
        assert s.call("POST", "/api/claude", body)[0] == 409      # nessun pid: non e' il nostro proxy
        s.pid("proxy.pid", s.proc.pid)
        assert s.call("POST", "/api/claude", body)[0] != 409
        s.proxy.delay, s.proxy.code = 0, 502      # modello grande giu'
        assert s.call("POST", "/api/claude", body)[0] == 409
        s.proxy.kill()
        assert s.call("POST", "/api/claude", body)[0] == 409
    finally:
        s.close()


if __name__ == "__main__":
    failed = []

    def run(t):
        try:
            t()
            print("ok ", t.__name__)
        except Exception as exc:
            failed.append(t.__name__)
            print("FAIL", t.__name__, repr(exc))
    threads = [threading.Thread(target=run, args=(t,)) for n, t in list(globals().items()) if n.startswith("test_")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    sys.exit(1 if failed else 0)
