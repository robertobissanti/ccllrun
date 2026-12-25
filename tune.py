#!/usr/bin/env python3
"""ccllrun tune: measures prefill speed per -ub with llama-bench and picks a value.
Started by the ccllrun launcher, which passes the resolved configuration. Stdlib only.

ccllrun tune: misura con llama-bench la velocita' di prefill al variare di -ub e sceglie.
Lo avvia il launcher ccllrun, che passa la configurazione risolta. Solo libreria standard.

Rule: among the values tied with the fastest (within the measured noise) the SMALLEST
wins, because the compute buffer grows linearly with -ub.
Regola: tra i valori pari al piu' veloce (entro il rumore misurato) vince il PIU'
PICCOLO, perche' il buffer di calcolo cresce in proporzione a -ub.
"""
import argparse
import glob
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

import ggufinfo

VALUES = (256, 512, 1024, 2048)   # stessi valori del menu di Studio
ROUNDS = 3                        # giri di misura, in ordine alternato (crescente/decrescente)
EXTRA_ROUNDS = 2                  # giri in piu' se il rumore e' alto
MIN_TOL = 0.01                    # sotto l'1% la differenza non vale la memoria in piu'
NOISY_TOL, MAX_TOL = 0.03, 0.05   # oltre il primo: altri giri; oltre il secondo: nessuna proposta
WATCH = 5                         # s tra due controlli: e' partito un altro modello?
HEARTBEAT = 30                    # s; tiene vivo l'idle_timeout di Studio (90 s)
STALL = 900                       # s senza una misura = llama-bench bloccato

# Flag di llama-server che cambiano la velocita' e che llama-bench accetta uguali.
BENCH_FLAGS = {
    "-ctk": "-ctk", "--cache-type-k": "-ctk", "-ctv": "-ctv", "--cache-type-v": "-ctv",
    "-ngl": "-ngl", "--gpu-layers": "-ngl", "--n-gpu-layers": "-ngl", "-fa": "-fa", "--flash-attn": "-fa",
    "-t": "-t", "--threads": "-t", "-ncmoe": "-ncmoe", "--n-cpu-moe": "-ncmoe",
    "-ot": "-ot", "--override-tensor": "-ot", "-sm": "-sm", "--split-mode": "-sm",
    "-mg": "-mg", "--main-gpu": "-mg", "-ts": "-ts", "--tensor-split": "-ts", "-dev": "-dev", "--device": "-dev",
}
BATCH_FLAGS = ("-b", "--batch-size", "-ub", "--ubatch-size")


# Chiavi da cui dipende la misura: se cambiano mentre dura, il risultato non si salva.
CONFIG_KEYS = ("backend", "llama_bin", "kv_type", "ngl", "batch", "batch_small", "ubatch", "ubatch_small",
               "big_gguf", "small_gguf", "extra_big_flags", "extra_small_flags")


class TuneError(Exception):
    pass


def say(msg):
    print(f"[ccllrun] {msg}", flush=True)


# ------------------------------------------------------------------ ambiente
def find_bench(llama_bin):
    """llama-bench della stessa installazione di llama-server, altrimenti quello nel PATH."""
    server = shutil.which(llama_bin)
    beside = server and shutil.which(os.path.join(os.path.dirname(server), "llama-bench"))
    found = beside or shutil.which("llama-bench")
    if not found:
        raise TuneError("llama-bench non trovato: fa parte di llama.cpp "
                        "(macOS: brew install llama.cpp; altrove compilalo insieme a llama-server)")
    return found


def gpu_processes(llama_bin, own=None):
    """Processi (tranne `own`) che tengono un modello in GPU: con loro accesi le misure sono false."""
    def ps(field):
        out = subprocess.run(["ps", "-axww", "-o", f"pid=,{field}="], capture_output=True, text=True).stdout
        return dict(l.strip().split(None, 1) for l in out.splitlines() if len(l.split(None, 1)) == 2)
    names = {"llama-server", "llama-bench", "llama-cli", os.path.basename(llama_bin)}
    commands, found = ps("command"), []
    for pid, comm in ps("comm").items():
        base = os.path.basename(comm.strip())
        python = base.lower().startswith(("python", "mlx_lm"))
        if pid != str(own) and (base in names or python and "mlx_lm" in commands.get(pid, "")):
            found.append(f"{base} (pid {pid})")
    return found


def swap_used():
    """Swap in uso in MiB, None se non si sa."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True).stdout
            return float(re.search(r"used = ([\d.]+)M", out).group(1))
        kb = dict(re.findall(r"(\w+):\s+(\d+) kB", open("/proc/meminfo").read()))
        return (int(kb["SwapTotal"]) - int(kb["SwapFree"])) / 1024
    except Exception:
        return None


def bench_flags(a):
    """Stesse condizioni del server: flash attention, layer in GPU, tipo di KV, flag extra."""
    flags = {"-fa": "on", "-ngl": a.ngl, "-ctk": a.kv, "-ctv": a.kv}
    extra = a.extra.split()
    for i, f in enumerate(extra):
        if f in BATCH_FLAGS:
            raise TuneError(f"extra_{a.role}_flags contiene {f}, che vince sulla configurazione: "
                            "toglilo, altrimenti il valore scelto non avrebbe effetto")
        if f in ("-nkvo", "--no-kv-offload"):
            flags["-nkvo"] = "1"
        elif f in BENCH_FLAGS and i + 1 < len(extra):
            flags[BENCH_FLAGS[f]] = extra[i + 1]
    return [x for kv in flags.items() for x in kv]


# -------------------------------------------------------------------- misure
class Bench:
    def __init__(self, exe, model, flags, batch, llama_bin):
        self.llama_bin = llama_bin
        self.cmd = [exe, "-m", model, "-n", "0", "-r", "1", "--no-warmup", "-o", "jsonl", "-v", *flags]
        self.batch = batch
        self.memory = {}      # ubatch -> {dispositivo: MiB} dei buffer di calcolo
        self.error = ""

    def run(self, values, prompt, on_result):
        """Un solo processo (il modello si carica una volta) per tutti i valori, in ordine.
        Ritorna quanti ne ha misurati: meno di len(values) = il successivo e' fallito."""
        cmd = [*self.cmd, "-p", str(prompt), "-b", str(max(self.batch, *values)), "-ub", ",".join(map(str, values))]
        done, lines = 0, queue.Queue()
        with tempfile.TemporaryFile("w+", errors="replace") as log:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log, stdin=subprocess.DEVNULL,
                                    text=True, errors="replace")
            try:
                def reader():
                    for line in proc.stdout:
                        lines.put(line)
                    lines.put(None)
                threading.Thread(target=reader, daemon=True).start()
                last, beat, stalled = time.time(), time.time(), False
                while done < len(values):
                    try:
                        line = lines.get(timeout=WATCH)
                    except queue.Empty:
                        line = ""
                    if other := gpu_processes(self.llama_bin, proc.pid):
                        raise TuneError(f"e' partito un altro modello ({', '.join(other)}): mi fermo e libero la GPU, "
                                        "i risultati non sarebbero affidabili")
                    now = time.time()
                    if now - last > STALL:
                        stalled = True
                        break
                    if now - beat >= HEARTBEAT:
                        beat = now
                        say(f"ubatch={values[done]}: misura in corso... ({now - last:.0f}s)")
                    if line is None:
                        break
                    try:
                        row = json.loads(line)
                        ub, tps = int(row["n_ubatch"]), float(row["avg_ts"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    if ub != values[done] or not tps > 0:
                        break
                    done, last, beat = done + 1, now, now
                    on_result(ub, tps)
            finally:                       # annullamento compreso: llama-bench non deve restare
                stop(proc)
            log.seek(0)
            self.read_log(log)
            if done < len(values):
                self.error = "nessuna risposta" if stalled else self.last_error or f"codice {proc.returncode}"
        return done

    def read_log(self, log):
        ub, errors, tail = None, [], ""
        for line in log:
            if m := re.search(r"n_ubatch\s*=\s*(\d+)", line):
                ub = int(m.group(1))
            elif ub and (m := re.search(r"(\S+)\s+compute buffer size =\s*([\d.]+) MiB", line)):
                dev = self.memory.setdefault(ub, {})
                dev[m.group(1)] = max(dev.get(m.group(1), 0), float(m.group(2)))
            if line.strip():
                tail = line.strip()
                if re.search(r"error|failed|unable|insufficient", line, re.I):
                    errors.append(tail)
        self.last_error = (errors or [tail])[-1][:300]


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
    proc.wait()


def measure(bench, queue_, prompt, samples, failed):
    """Misura i valori in coda. Uno fallito si riprova una volta; al secondo errore esce
    dalla scelta (gli altri proseguono: non tutti gli errori sono di memoria)."""
    tries, total, n = {}, len(queue_), 0

    def on_result(ub, tps):
        nonlocal n
        n += 1
        samples.setdefault(ub, []).append(tps)
        say(f"misura {n}/{total}: ubatch={ub} -> {tps:.0f} t/s")
    while queue_:
        queue_ = queue_[bench.run(queue_, prompt, on_result):]
        if not queue_:
            break
        ub = queue_[0]
        tries[ub] = tries.get(ub, 0) + 1
        say(f"ubatch={ub}: misura fallita ({bench.error})" + ("" if tries[ub] > 1 else ", riprovo"))
        if tries[ub] > 1:
            failed.add(ub)
            total -= queue_.count(ub)
            queue_ = [v for v in queue_ if v != ub]
    for ub in failed:
        samples.pop(ub, None)


def choose(samples):
    """(scelto, tolleranza relativa). La tolleranza e' due volte l'errore standard della
    differenza tra due medie, con la dispersione stimata su tutti i valori insieme."""
    mean = {ub: sum(v) / len(v) for ub, v in samples.items()}
    dof = sum(len(v) - 1 for v in samples.values())
    rel = sum((x / mean[ub] - 1) ** 2 for ub, v in samples.items() for x in v)
    sd = (rel / dof) ** 0.5 if dof else 0
    best = max(mean, key=mean.get)
    tol = max(MIN_TOL, 2 * sd * (2 / min(len(v) for v in samples.values())) ** 0.5)
    return min(ub for ub in mean if mean[ub] >= mean[best] * (1 - tol)), tol


# --------------------------------------------------------------- salvataggio
def plan(a, ub):
    """Chiavi da scrivere per usare `ub`; vuoto se e' gia' il valore in uso."""
    if ub == a.ubatch:
        return {}
    if a.role == "small":
        return {"ubatch_small": ub, **({"batch_small": ub} if ub > a.batch else {})}
    out = {"ubatch": ub}
    if ub > a.batch:                      # llama.cpp vuole -ub <= -b
        out["batch"] = ub
        if not a.batch_small:             # lo small eredita batch: il suo valore non deve cambiare
            out["batch_small"] = a.batch
    return out


def config_keys(path):
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        return {k: cfg.get(k) for k in CONFIG_KEYS}
    except (OSError, ValueError, AttributeError):
        return None


def save(path, updates):
    """Scrittura atomica che conserva le altre chiavi; copia precedente in <file>.bak.tune."""
    path = os.path.realpath(path)         # config.json puo' essere un symlink
    cfg, exists = {}, os.path.exists(path)
    if exists:
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        except ValueError as exc:
            raise TuneError(f"{path} non e' JSON valido ({exc}): non lo tocco")
        if not isinstance(cfg, dict):
            raise TuneError(f"{path} non contiene un oggetto JSON: non lo tocco")
        shutil.copy2(path, path + ".bak.tune")
    cfg.update(updates)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if exists:
            shutil.copymode(path, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    say(f"salvato in {path}: {show(updates)}" + (" (copia precedente: .bak.tune)" if exists else ""))
    say("vale dal prossimo avvio dei server (ccllrun stop, poi riavvio).")


def show(updates):
    return ", ".join(f"{k}={v}" for k, v in updates.items())


# ------------------------------------------------------------------- comando
def notes(a, ub, swap_before):
    out = []
    swap = swap_used()
    if swap is not None and swap_before is not None and swap - swap_before > 256:
        out.append(f"durante le misure lo swap e' cresciuto di {swap - swap_before:.0f} MiB: memoria al limite, "
                   "chiudi altre applicazioni e ripeti")
    if ub > a.ubatch:
        out.append("qui il modello era da solo: con gli altri modelli caricati e il contesto pieno la memoria e' "
                   "molto piu' stretta. Se il Mac va in swap o il log dice 'failed to find a memory slot', "
                   f"torna a {a.ubatch}")
    vision = a.mmproj != "off" and (a.mmproj or (a.role == "big" and glob.glob(
        os.path.join(glob.escape(os.path.dirname(a.model)), "mmproj-*.gguf"))))
    if ub < a.ubatch and vision:
        out.append("questo modello ha la visione: con alcuni modelli (es. Gemma) un ubatch piccolo riduce la "
                   "risoluzione delle immagini")
    return out


def table(result):
    print(f"\n  {'ubatch':>6}  {'prefill':>9}  {'rumore':>7}  {'memoria':>9}", flush=True)
    for r in result["rows"]:
        mark = " <- scelto" if r["ubatch"] == result["choice"] else ""
        mark += " (in uso)" if r["ubatch"] == result["current"] else ""
        if r["tps"] is None:
            print(f"  {r['ubatch']:>6}  {'fallito':>9}{mark}", flush=True)
            continue
        mem = f"{r['mib']} MiB" if r["mib"] else "-"
        print(f"  {r['ubatch']:>6}  {r['tps']:>5.0f} t/s  {r['noise'] * 100:>6.1f}%  {mem:>9}{mark}", flush=True)
    print("  (memoria = buffer di calcolo nel prefill, misurato con contesto corto)\n", flush=True)


def tune(a):
    bench_exe = find_bench(a.llama_bin)
    if not os.path.isfile(a.model):
        raise TuneError(f"GGUF non trovato: {a.model}")
    if reason := ggufinfo.profile(a.model)["embedding"]:
        raise TuneError(f"{a.model}: {reason}")
    if busy := gpu_processes(a.llama_bin):
        raise TuneError("c'e' gia' un modello in memoria: " + ", ".join(busy) +
                        ". Le misure sarebbero falsate e la memoria potrebbe non bastare: "
                        "ferma lo stack (ccllrun stop, o Studio -> Ferma) e riprova")
    values = sorted(set(a.values or VALUES) | {a.ubatch})
    bench = Bench(bench_exe, a.model, bench_flags(a), a.batch, a.llama_bin)
    say(f"taratura di ubatch, modello {a.role}: {os.path.basename(a.model)} (valore in uso: {a.ubatch})")
    say(f"misuro {', '.join(map(str, values))} con {bench_exe}. Di solito 2-5 minuti, con la GPU occupata; "
        "non usare altre applicazioni pesanti.")
    swap_before = swap_used()

    # Una misura corta carica il modello, scalda la GPU e dice quanto durera' il resto.
    probe = {}
    if not bench.run([min(values)], max(1024, min(values)), probe.__setitem__):
        raise TuneError(f"llama-bench non riesce a misurare questo modello: {bench.error}")
    speed = next(iter(probe.values()))
    prompt = max(8192 if speed >= 150 else 4096, 2 * max(values))
    order = [v for r in range(ROUNDS) for v in (values if r % 2 == 0 else values[::-1])]
    say(f"{len(order)} misure da {prompt} token: circa {max(1, round(1.25 * len(order) * prompt / speed / 60))} min.")

    samples, failed = {}, set()
    measure(bench, order, prompt, samples, failed)
    for r in range(EXTRA_ROUNDS):
        if not samples or choose(samples)[1] <= NOISY_TOL:
            break
        say("misure poco stabili: faccio un altro giro.")
        measure(bench, sorted(samples, reverse=r % 2 == 0), prompt, samples, failed)
    if not samples:
        raise TuneError(f"nessuna misura riuscita: {bench.error}")
    choice, tol = choose(samples)

    rows = []
    for ub in values:
        v = samples.get(ub)
        mean = sum(v) / len(v) if v else None
        rows.append({"ubatch": ub, "tps": mean and round(mean, 1),
                     "noise": round((max(v) - min(v)) / 2 / mean, 4) if v else None,
                     "mib": round(sum(bench.memory.get(ub, {}).values())) or None})
    problem = ""
    if tol > MAX_TOL:
        problem = f"misure troppo instabili (rumore {tol * 100:.0f}%): nessuna proposta, ripeti a Mac scarico"
        choice = None
    elif a.overridden:
        problem = "misura fatta con opzioni diverse dal file di configurazione: non la salvo"
    updates = {} if problem else plan(a, choice)
    return {"role": a.role, "model": a.model, "prompt": prompt, "rows": rows, "choice": choice,
            "current": a.ubatch, "tolerance": round(tol, 4), "updates": updates, "problem": problem,
            "notes": notes(a, choice or a.ubatch, swap_before)}


def positive(text):
    n = int(text)
    if n < 1:
        raise ValueError
    return n


def main():
    p = argparse.ArgumentParser(
        prog="ccllrun tune", add_help=False, allow_abbrev=False,
        usage="ccllrun tune [big|small] [--values 512,1024] [--save]",
        description="Misura la velocita' di prefill al variare di ubatch (solo llama.cpp, a stack spento) "
                    "e propone il valore migliore; chiede conferma prima di salvarlo.")
    p.add_argument("role", nargs="?", default="big", choices=("big", "small"), help="modello da misurare (default: big)")
    p.add_argument("--values", type=lambda s: [positive(x) for x in s.split(",")],
                   help="valori da provare, separati da virgola (default: 256,512,1024,2048)")
    p.add_argument("--save", action="store_true", help="salva il valore scelto senza chiedere")
    p.add_argument("-h", "--help", action="help", help="questo aiuto")
    # Passati dal launcher e da Studio. / Passed by the launcher and by Studio.
    for name in ("config", "llama-bin", "model", "kv", "ngl", "extra", "mmproj"):
        p.add_argument(f"--{name}", default="", help=argparse.SUPPRESS)
    for name in ("batch", "ubatch"):
        p.add_argument(f"--{name}", type=positive, required=True, help=argparse.SUPPRESS)
    p.add_argument("--batch-small", default="", help=argparse.SUPPRESS)      # grezzo: vuoto = eredita
    p.add_argument("--overridden", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--json", action="store_true", help=argparse.SUPPRESS)    # ultima riga = risultato
    p.add_argument("--apply", type=positive, help=argparse.SUPPRESS)         # salva senza misurare
    a = p.parse_args()
    a.ubatch = min(a.ubatch, a.batch)     # llama.cpp fa lo stesso

    if a.apply:
        if a.overridden:
            raise TuneError("opzioni diverse dal file di configurazione: non salvo")
        updates = plan(a, a.apply)
        save(a.config, updates) if updates else say(f"ubatch={a.apply} e' gia' il valore in uso.")
        return 0

    before = config_keys(a.config)
    result = tune(a)
    if a.json:
        print(json.dumps(result), flush=True)
        return 0
    table(result)
    for n in result["notes"]:
        say("nota: " + n)
    updates = result["updates"]
    if result["problem"]:
        say(result["problem"])
        return 1 if a.save else 0
    say(f"a parita' entro il {result['tolerance'] * 100:.1f}% vince il valore piu' piccolo: ubatch={result['choice']}")
    if not updates:
        say("e' gia' il valore in uso: niente da salvare.")
    elif a.save or (sys.stdin.isatty() and
                    input(f"Salvare {show(updates)} in {a.config}? [s/N] ").strip().lower() in ("s", "si", "y")):
        if config_keys(a.config) != before:
            raise TuneError("la configurazione e' cambiata durante la misura: non salvo, ripeti la taratura")
        save(a.config, updates)
    else:
        say(f"non salvato. Per salvare: {show(updates)} in {a.config}, oppure ripeti con --save")
    return 0


if __name__ == "__main__":
    def on_signal(num, _frame):
        raise SystemExit(128 + num)
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, on_signal)
    try:
        sys.exit(main())
    except (TuneError, OSError) as exc:
        print(f"[ccllrun] {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        say("taratura interrotta.")
        sys.exit(130)
