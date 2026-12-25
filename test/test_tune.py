#!/usr/bin/env python3
"""`ccllrun tune` e la sua azione in Studio, con un llama-bench finto.

Launcher e server.py veri, HOME e PATH temporanei: nessun modello, ~/.ccllrun non toccato.

    ~/.ccllrun/venv/bin/python test/test_tune.py
"""
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CSRF = {"X-Requested-With": "ccllrun-studio"}

# Velocita', errori e attese arrivano da plan.json, riletto a ogni processo.
BENCH = """#!%s
import json, os, sys, time
d = os.path.dirname(os.path.abspath(__file__))
a = sys.argv[1:]
open(d + "/calls", "a").write(json.dumps(a) + "\\n")
open(d + "/pid", "w").write(str(os.getpid()))
plan = json.load(open(d + "/plan.json"))
p = int(a[a.index("-p") + 1])
state = d + "/count"
seen = json.load(open(state)) if os.path.exists(state) else {}
for ub in a[a.index("-ub") + 1].split(","):
    k = seen.get(ub, 0) if p >= 4096 else 0
    if p >= 4096:
        seen[ub] = k + 1
        json.dump(seen, open(state, "w"))
    time.sleep(plan.get("sleep", 0))
    if plan.get("broken") or p >= 4096 and k in plan.get("fail", {}).get(ub, []):
        sys.exit("error: failed to create context: insufficient memory")
    print("llama_context: n_ubatch      = " + ub, file=sys.stderr)
    print("sched_reserve:       MTL0 compute buffer size =  %%s.0 MiB" %% ub, file=sys.stderr)
    v = plan["speed"][ub]
    print(json.dumps({"n_ubatch": int(ub), "avg_ts": v[k %% len(v)]}), flush=True)
""" % sys.executable
SPEED = {"256": [700, 702, 701], "512": [785, 787, 783], "1024": [851, 853, 849], "2048": [853, 851, 855],
         "4096": [860, 861, 862]}


class Env:
    def __init__(self, cfg=None, speed=None, **plan):
        self.tmp = Path(tempfile.mkdtemp(prefix="tune_")).resolve()
        self.cc, self.bin = self.tmp / ".ccllrun", self.tmp / "bin dir"
        self.cc.mkdir()
        self.bin.mkdir()
        for name, text in {"llama-bench": BENCH, "llama-server": "#!/bin/sh\n",
                           "ps": f'#!/bin/sh\ncat "{self.bin}/ps.txt" 2>/dev/null\n'}.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.bin / "python3").symlink_to(sys.executable)
        for m in ("big", "small"):
            (self.tmp / f"{m}.gguf").write_bytes(b"")
        self.plan(speed={**SPEED, **(speed or {})}, **plan)
        self.config = self.cc / "config.json"
        self.config.write_text(json.dumps({
            "llama_bin": str(self.bin / "llama-server"), "big_gguf": str(self.tmp / "big.gguf"),
            "small_gguf": str(self.tmp / "small.gguf"), "kv_type": "q8_0", "batch": 2048, "ubatch": 512,
            "nota": "è mia", **(cfg or {})}, ensure_ascii=False))
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("ccllrun_")},
                    "HOME": str(self.tmp), "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin"}

    def plan(self, **plan):
        (self.bin / "plan.json").write_text(json.dumps(plan))

    def cfg(self):
        return json.loads(self.config.read_text())

    def calls(self):
        f = self.bin / "calls"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def cmd(self, *args):
        return ["/bin/bash", str(REPO / "ccllrun"), *args]

    def run(self, *args):
        r = subprocess.run(self.cmd("tune", *args), env=self.env, text=True, timeout=60, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return r.returncode, r.stdout

    def bench_dead(self):
        pid = int((self.bin / "pid").read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except OSError:
                return True
            time.sleep(0.1)
        return False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.tmp, ignore_errors=True)


def after(argv, flag):
    return argv[argv.index(flag) + 1]


def test_choice_and_conditions():
    with Env() as e:
        before = e.config.read_bytes()
        code, out = e.run()
        assert code == 0 and "ubatch=1024" in out and "non salvato" in out, out     # 2048 e' pari: vince 1024
        assert e.config.read_bytes() == before and not (e.cc / "config.json.bak.tune").exists()
        probe, bench = e.calls()
        assert after(probe, "-ub") == "256"
        assert [after(bench, f) for f in ("-b", "-fa", "-ngl", "-ctk", "-ctv")] == ["2048", "on", "99", "q8_0", "q8_0"]
        assert int(after(bench, "-p")) >= 4096
        ubs = after(bench, "-ub").split(",")
        assert ubs[:4] == ubs[4:8][::-1] == ubs[8:], ubs                            # ordine alternato
        assert "1024 MiB" in out, out


def test_save_keeps_the_rest():
    with Env() as e:
        real = e.tmp / "vera.json"
        e.config.rename(real)
        real.chmod(0o600)
        e.config.symlink_to(real)
        old = e.cfg()
        code, out = e.run("--save")
        assert code == 0, out
        assert e.cfg() == {**old, "ubatch": 1024} and list(e.cfg()) == list(old)
        assert e.config.is_symlink() and real.stat().st_mode & 0o777 == 0o600
        assert json.loads((e.tmp / "vera.json.bak.tune").read_text()) == old
        assert "è mia" in real.read_text() and not list(e.tmp.glob(".config-*"))
        assert "niente da salvare" in e.run("--save")[1]


def test_broken_config_is_not_touched():
    with Env() as e:
        e.config.write_text('{"llama_bin": "x",')
        code, out = e.run("--apply", "1024")
        assert code == 1 and "non e' JSON valido" in out and e.config.read_text() == '{"llama_bin": "x",', out


def test_batch_never_below_ubatch():
    win = {"2048": [1000, 1001, 1002]}
    with Env({"batch": 1024, "ubatch": ""}, win) as e:          # lo small eredita batch: va fissato
        code, out = e.run("--save")
        assert code == 0 and "piu' stretta" in out, out
        c = e.cfg()
        assert (c["ubatch"], c["batch"], c["batch_small"]) == (2048, 2048, 1024), c
        assert after(e.calls()[1], "-b") == "2048"
    with Env({"batch": 1024, "batch_small": 512}, win) as e:
        assert e.run("--save")[0] == 0 and e.cfg()["batch_small"] == 512
    with Env({"batch": 4096, "batch_small": 512, "ubatch_small": "", "extra_small_flags": "--jinja -ctk q4_0"},
             win) as e:
        old = e.cfg()
        code, out = e.run("--save", "small")                    # il ruolo puo' stare dopo i flag
        assert code == 0 and "small.gguf" in out, out
        assert e.cfg() == {**old, "ubatch_small": 2048, "batch_small": 2048}
        b = e.calls()[1]
        assert (after(b, "-m"), after(b, "-ctk"), after(b, "-ctv")) == (str(e.tmp / "small.gguf"), "q4_0", "f16")


def test_noise():
    noisy = {"1024": [700, 1000, 850, 600, 1100], "2048": [1000, 650, 900, 1200, 700]}
    with Env(speed=noisy) as e:
        old = e.cfg()
        code, out = e.run("--save")
        assert code == 1 and "instabili" in out and "<- scelto" not in out and e.cfg() == old, out
        assert len(e.calls()) == 4, "attesi due giri in piu'"
    # differenza dentro il rumore misurato (oltre l'1%): vince il piu' piccolo
    with Env(speed={"512": [830, 855, 842], "1024": [846, 857, 842], "2048": [851, 851, 853]}) as e:
        code, out = e.run()
        assert "ubatch=512" in out and "gia' il valore in uso" in out, out


def test_config_changed_meanwhile():
    with Env({"batch": 1024}, sleep=0.05) as e:
        res = []
        t = threading.Thread(target=lambda: res.append(e.run("--save")))
        t.start()
        while not (e.bin / "calls").exists():
            time.sleep(0.02)
        new = {**e.cfg(), "batch": 512, "ubatch": 256}
        e.config.write_text(json.dumps(new))
        t.join()
        assert res[0][0] == 1 and "cambiata durante la misura" in res[0][1] and e.cfg() == new, res


ACTIONS = """
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
import server as s
s.kill_proc_group.__defaults__ = (1,)
step = [(("tune",), {"idle_timeout": 30})]

async def main():
    # due richieste nello stesso istante: una sola passa
    assert s.start_server_action("tune", step) and not s.start_server_action("start", step)
    # annullata prima ancora di partire: non resta "in corso"
    await s.cancel_action(s.CURRENT_ACTION_TASK)
    await asyncio.sleep(0)
    assert not s.SERVER_ACTION["running"]
    # due annullamenti: il secondo attende, e il processo che ignora SIGTERM muore lo stesso
    assert s.start_server_action("tune", step)
    task, pidfile = s.CURRENT_ACTION_TASK, os.environ["PIDFILE"]
    while not os.path.exists(pidfile):
        await asyncio.sleep(0.02)
    one = asyncio.create_task(s.cancel_action(task))
    await asyncio.sleep(0.2)
    await asyncio.gather(s.cancel_action(task), one)
    try:
        os.kill(int(open(pidfile).read()), 0)
        raise SystemExit("processo orfano")
    except ProcessLookupError:
        pass
    # avvio annullato: finche' `ccllrun stop` non ha finito non ne parte un altro
    os.unlink(pidfile)
    s.require_csrf = lambda request: None
    assert s.start_server_action("start", [(("servers",), {"idle_timeout": 30})])
    while not os.path.exists(pidfile):
        await asyncio.sleep(0.02)
    cancel, refused, execs = asyncio.create_task(s.api_cancel(None)), 0, []
    await asyncio.sleep(0)
    s.os.execv = lambda *a: execs.append(s.CLEANING)
    await s.api_relaunch(None)          # "Riavvia Studio" aspetta la fine dello stop
    while not cancel.done():
        assert not s.start_server_action("start", step)
        refused += not s.SERVER_ACTION["running"]      # annullata, ma stop ancora in corso
        await asyncio.sleep(0.02)
    await s.RELAUNCH_TASK
    assert execs == [False], execs
    assert refused and s.start_server_action("tune", step)
    await s.cancel_action(s.CURRENT_ACTION_TASK)
asyncio.run(main())
"""


def test_concurrent_actions():
    with Env() as e:
        fake = e.tmp / "fake.sh"
        fake.write_text("[ $1 = stop ] && { sleep 0.3; exit 0; }\ntrap '' TERM\necho $$ > \"$PIDFILE.tmp\"; mv \"$PIDFILE.tmp\" \"$PIDFILE\"\n"
                        "while :; do sleep 0.2; done\n")
        r = subprocess.run([sys.executable, "-c", ACTIONS, str(REPO / "studio")], capture_output=True, text=True, timeout=30,
                           env={**e.env, "CCLLRUN_BIN": str(fake), "PIDFILE": str(e.tmp / "pidfile")})
        assert r.returncode == 0, r.stdout + r.stderr


def test_failures():
    with Env(speed={"2048": [2000]}, fail={"2048": list(range(9))}) as e:           # memoria insufficiente
        code, out = e.run("--save")
        assert code == 0 and "fallito" in out and "insufficient memory" in out and e.cfg()["ubatch"] == 1024, out
    with Env(fail={"512": list(range(9))}) as e:                    # un errore in mezzo non scarta i piu' grandi
        code, out = e.run("--save")
        assert code == 0 and e.cfg()["ubatch"] == 1024, out
        assert out.count("misura fallita") == 2 and "misura 9/9" in out, out
    with Env(speed={"2048": [2000]}, fail={"2048": [0]}) as e:                      # errore passeggero
        code, out = e.run("--save")
        assert code == 0 and "riprovo" in out and e.cfg()["ubatch"] == 2048, out
    with Env(fail={u: list(range(9)) for u in SPEED}) as e:
        code, out = e.run()
        assert code == 1 and "nessuna misura riuscita" in out, out
    with Env(broken=True) as e:
        code, out = e.run()
        assert code == 1 and "non riesce a misurare" in out and "insufficient memory" in out, out


def test_refusals():
    with Env() as e:
        old = e.cfg()
        assert "opzioni diverse" in e.run("--kv", "f16", "--save")[1] and e.cfg() == old
        e.env["ccllrun_KV_TYPE"] = "f16"
        assert e.run("--apply", "1024")[0] == 1 and e.cfg() == old
        del e.env["ccllrun_KV_TYPE"]
        n = len(e.calls())
        (e.bin / "ps.txt").write_text("  77 /opt/x/llama-server\n")
        code, out = e.run()
        assert code == 1 and "llama-server (pid 77)" in out and "ccllrun stop" in out, out
        (e.bin / "ps.txt").unlink()
        for bad, text in (({"backend": "mlx-lm"}, "solo per il backend llama.cpp"),
                          ({"extra_big_flags": "--jinja -ub 512"}, "contiene -ub"),
                          ({"big_gguf": "/no.gguf"}, "GGUF non trovato")):
            e.config.write_text(json.dumps({**old, **bad}))
            code, out = e.run()
            assert code != 0 and text in out, out
        e.config.write_text(json.dumps({**old, "no_small": True}))
        assert "non e' configurato" in e.run("small")[1]
        (e.bin / "llama-bench").unlink()
        e.config.write_text(json.dumps(old))
        code, out = e.run()
        assert code == 1 and "llama-bench non trovato" in out, out
        assert len(e.calls()) == n


def test_other_model_started_meanwhile():
    with Env(sleep=0.5) as e:
        p = subprocess.Popen(e.cmd("tune", "--save"), env=e.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        while not (e.bin / "pid").exists():
            time.sleep(0.05)
        (e.bin / "ps.txt").write_text("  77 /opt/x/llama-server\n")
        out = p.communicate(timeout=20)[0]
        assert p.returncode == 1 and "partito un altro modello" in out and e.bench_dead(), out
        assert e.cfg()["ubatch"] == 512 and len(e.calls()) == 1


def test_interrupt_kills_bench():
    with Env(sleep=30) as e:
        p = subprocess.Popen(e.cmd("tune"), env=e.env, stdout=subprocess.DEVNULL, start_new_session=True)
        while not (e.bin / "pid").exists():
            time.sleep(0.05)
        p.send_signal(signal.SIGTERM)            # solo al processo principale, non al gruppo
        assert p.wait(10) == 143 and e.bench_dead()


def test_studio():
    with Env({"studio_autostart": False}, sleep=0.05) as e:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        proc = subprocess.Popen([sys.executable, str(REPO / "studio/server.py")],
                                env={**e.env, "STUDIO_PORT": str(port), "CLAUDE_BIN": "/usr/bin/true",
                                     "CCLLRUN_BIN": str(REPO / "ccllrun")},
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def call(method, path, headers=CSRF):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            c.request(method, path, headers=headers)
            r = c.getresponse()
            text = r.read()
            return r.status, json.loads(text) if r.status not in (403, 404) else text

        def studio():
            return call("GET", "/api/status")[1]["studio"]

        def wait_end():
            for _ in range(200):
                s = studio()
                if not s["action"]["running"]:
                    return s
                time.sleep(0.1)
            raise AssertionError("azione mai finita")
        try:
            for _ in range(100):
                with socket.socket() as s:
                    if s.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.1)
            for path in ("/api/tune?role=big", "/api/tune/save"):
                assert call("POST", path, {})[0] == 403
            assert call("POST", "/api/tune?role=x")[0] == 400
            assert call("POST", "/api/tune/save")[0] == 409
            old = e.cfg()
            assert call("POST", "/api/tune?role=big")[1]["accepted"]
            assert call("POST", "/api/tune?role=big")[0] == 409
            assert call("POST", "/api/start")[1]["accepted"] is False
            s = wait_end()
            assert s["action"]["ok"] and s["action"]["kind"] == "tune" and "{" not in s["action"]["output"], s
            r = s["tune"]["result"]
            assert r["choice"] == 1024 and r["updates"] == {"ubatch": 1024} and e.cfg() == old, r
            e.config.write_text(json.dumps({**old, "batch": 1024}))              # cambiata dopo la misura
            assert call("POST", "/api/tune/save")[0] == 409
            e.config.write_text(json.dumps({**old, "studio_lan_enabled": True}))  # chiave che non c'entra
            assert call("POST", "/api/tune/save")[0] == 200
            assert e.cfg() == {**old, "studio_lan_enabled": True, "ubatch": 1024}
            assert studio()["tune"]["saved"] and call("POST", "/api/tune/save")[0] == 409
            # annullamento: llama-bench muore e lo stack non viene toccato
            (e.cc / "proxy.pid").write_text("999999")
            (e.bin / "pid").unlink()
            e.plan(speed=SPEED, sleep=30)
            call("POST", "/api/tune?role=small")
            while not (e.bin / "pid").exists():
                time.sleep(0.05)
            assert call("POST", "/api/cancel")[1]["output"] == "taratura annullata"
            assert e.bench_dead() and (e.cc / "proxy.pid").exists()
            s = studio()
            assert s["action"]["ok"] is False and s["tune"]["result"] is None
            # riavvio e chiusura di Studio a meta' misura
            for end in (lambda: call("POST", "/api/relaunch"), proc.terminate):
                (e.bin / "pid").unlink()
                for _ in range(100):         # dopo il riavvio Studio torna sulla stessa porta
                    try:
                        if call("POST", "/api/tune?role=big")[1]["accepted"]:
                            break
                    except OSError:
                        time.sleep(0.1)
                while not (e.bin / "pid").exists():
                    time.sleep(0.05)
                end()
                assert e.bench_dead()
                time.sleep(0.6)              # l'exec arriva 0.4 s dopo la risposta
            proc.wait(15)
        finally:
            proc.kill()
            proc.wait()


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
