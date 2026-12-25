#!/usr/bin/env python3
"""Accesso LAN di Studio: /v1 passa da proxy.py, il terminale resta sul computer.

server.py vero con HOME temporanea, in ascolto su tutte le interfacce come con "Accesso
LAN" attivo, e un proxy finto: non tocca ~/.ccllrun e non avvia lo stack (~5 s).

    ~/.ccllrun/venv/bin/python test/test_studio_lan.py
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class Proxy(BaseHTTPRequestHandler):
    seen, gone = [], threading.Event()

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Proxy.seen.append((self.path, dict(self.headers), body))
        if body.get("hang"):                     # prefill lungo: nessun byte finche' il client c'e'
            self.connection.settimeout(8)
            try:
                if self.connection.recv(1) == b"":
                    Proxy.gone.set()
            except OSError:
                pass
            self.close_connection = True
            return
        code = body.get("code", 200)
        self.send_response(code)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-Prova", "si")
        self.end_headers()
        for i in range(3):
            self.wfile.write(f"data: {i}\n\n".encode())
            self.wfile.flush()
            time.sleep(0.3)


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))          # UDP: sceglie l'interfaccia, non manda nulla
            ip = s.getsockname()[0]
        except OSError:
            return None
    return None if ip.startswith("127.") else ip


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post(host, port, body, path="/v1/messages?beta=true"):
    c = http.client.HTTPConnection(host, port, timeout=15)
    c.request("POST", path, json.dumps(body), {
        "Content-Type": "application/json", "anthropic-beta": "prova-1", "x-api-key": "k"})
    return c


def term(addr, port, host=None, origin=None):
    """Handshake WebSocket: 101 = shell aperta."""
    c = http.client.HTTPConnection(addr, port, timeout=10)
    h = {"Host": host or f"{addr}:{port}", "Connection": "Upgrade", "Upgrade": "websocket",
         "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "AAAAAAAAAAAAAAAAAAAAAA=="}
    if origin:
        h["Origin"] = origin
    c.request("GET", "/api/term?csrf=ccllrun-studio", headers=h)
    code = c.getresponse().status
    c.close()
    return code


def main():
    tmp = Path(tempfile.mkdtemp(prefix="studio_lan_")).resolve()
    (tmp / ".ccllrun").mkdir()
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    proxy.daemon_threads = True
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    (tmp / ".ccllrun/config.json").write_text(json.dumps({
        "studio_autostart": False, "proxy_port": proxy.server_port,
        "big_port": free_port(), "small_port": free_port()}))
    port = free_port()
    studio = subprocess.Popen(
        [sys.executable, str(REPO / "studio/server.py")],
        env={**os.environ, "HOME": str(tmp), "SHELL": "/bin/sh", "STUDIO_HOST": "0.0.0.0",
             "STUDIO_PORT": str(port), "CLAUDE_BIN": "/usr/bin/true"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        lan = lan_ip()
        addr = lan or "127.0.0.1"

        # percorso, query e intestazioni arrivano interi al proxy; lo stream non viene trattenuto
        r = post(addr, port, {"model": "small-fast"}).getresponse()
        first = r.read(9)
        t0 = time.time()
        rest = r.read()
        after = time.time() - t0                 # il resto arriva dopo, non tutto insieme
        path, head, body = Proxy.seen[-1]
        assert path == "/v1/messages?beta=true" and body == {"model": "small-fast"}, path
        assert head.get("anthropic-beta") == "prova-1" and head.get("x-api-key") == "k", head
        assert r.status == 200 and r.getheader("X-Prova") == "si"
        assert first == b"data: 0\n\n" and rest == b"data: 1\n\ndata: 2\n\n" and after > 0.3, (first, rest, after)
        # gli errori del proxy restano tali
        assert post(addr, port, {"code": 429}).getresponse().status == 429

        # un corpo oltre il limite dell'app (64 MB) passa: il limite lo decide il proxy
        assert post(addr, port, {"pdf": "A" * (70 << 20)}).getresponse().status == 200
        assert len(Proxy.seen[-1][2]["pdf"]) == 70 << 20

        # client sparito durante il prefill: la richiesta a monte cade
        c = post(addr, port, {"hang": 1})
        time.sleep(0.5)
        c.close()
        assert Proxy.gone.wait(5), "il proxy resta al lavoro per un client sparito"

        # proxy spento: 502 leggibile
        proxy.shutdown()
        proxy.server_close()
        r = post(addr, port, {}).getresponse()
        j = json.loads(r.read())
        assert r.status == 502 and j["type"] == "error" and "proxy" in j["error"]["message"], j

        # terminale: solo la pagina di Studio aperta su questo computer
        me = f"127.0.0.1:{port}"
        assert term("127.0.0.1", port, origin=f"http://{me}") == 101
        assert term("127.0.0.1", port, f"localhost:{port}", f"http://localhost:{port}") == 101
        assert term("127.0.0.1", port, origin="https://sito.example") == 403
        assert term("127.0.0.1", port, origin="null") == 403
        assert term("127.0.0.1", port, f"sito.example:{port}", f"http://sito.example:{port}") == 403
        if lan:
            assert term(lan, port, origin=f"http://{lan}:{port}") == 403
            assert term(lan, port, me, f"http://{me}") == 403     # Host e Origin falsificati
        print("ok" if lan else "ok (senza rete: casi LAN non provati)")
    finally:
        studio.terminate()
        studio.wait(10)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
