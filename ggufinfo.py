#!/usr/bin/env python3
"""ggufinfo — tiny, stdlib-only GGUF metadata reader shared by the launcher and Studio.
ggufinfo — lettore minimale (solo stdlib) dei metadati GGUF, condiviso da launcher e Studio.

Why / Perche':
  Both `ccllrun` (bash) and `studio/server.py` need the same answers about a GGUF:
  is it an embedding model? which pre-tokenizer? recommended sampling? MTP layers?
  One parser here avoids two copies drifting apart.
  Sia `ccllrun` (bash) sia `studio/server.py` devono sapere le stesse cose su un GGUF:
  e' un embedding? che pre-tokenizer usa? sampling consigliato? layer MTP?
  Un solo parser qui evita due copie che divergono.

CLI:
  python3 ggufinfo.py profile <file.gguf>   -> JSON profile (see `profile()`)
  python3 ggufinfo.py env <file.gguf>       -> shell-safe KEY=value lines (for `eval`)
  python3 ggufinfo.py template "<markers>" <file.jinja>
      -> why the template does not fit a model with those markers (empty = fits)

Exit code is always 0; an unreadable file yields an empty profile ("ok": false).
Il codice di uscita e' sempre 0; un file illeggibile produce un profilo vuoto ("ok": false).
"""
import json
import shlex
import struct
import sys
from pathlib import Path

# GGUF value types -> struct format for fixed-size scalars.
# Tipi di valore GGUF -> formato struct per gli scalari a dimensione fissa.
_SCALAR = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i",
           6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
_STRING, _ARRAY = 8, 9

# Pre-tokenizers that older llama.cpp builds may not know, mapped to a compatible one.
# The launcher tries the native one first and uses this only if the load fails
# (Qwen4: native since llama.cpp 1.1.1, rejected by 1.1.0). Qwen4 uses the same BPE regex/vocab family as
# Qwen3.5 (248320 tokens), so "qwen35" tokenizes it identically.
# Pre-tokenizer che le build vecchie di llama.cpp potrebbero non conoscere, mappati su
# uno compatibile. Il launcher prova prima quello nativo e usa questo solo se il
# caricamento fallisce (Qwen4: nativo da llama.cpp 1.1.1, rifiutato dalla 1.1.0). Qwen4 usa la stessa regex/vocabolario di Qwen3.5.
PRETOKENIZER_FALLBACK = {"qwen4": "qwen35"}


def read_metadata(path, wanted=None):
    """Return {key: value} for scalar/string metadata (large arrays are skipped).
    If `wanted` is given, stop as soon as all those keys (or suffixes starting with
    '.') have been seen — tokenizer arrays come late, so this is much faster.
    Restituisce {chiave: valore} per i metadati scalari/stringa (gli array grandi
    vengono saltati). Con `wanted` si ferma appena ha visto tutte le chiavi richieste."""
    meta = {}
    p = Path(path).expanduser()
    with open(p, "rb") as f:
        if f.read(4) != b"GGUF":
            raise ValueError("not a GGUF file / non e' un file GGUF")
        f.read(4)   # version / versione
        f.read(8)   # tensor count / numero di tensori
        n_kv, = struct.unpack("<Q", f.read(8))

        def rd_str():
            n, = struct.unpack("<Q", f.read(8))
            return f.read(n).decode("utf-8", "replace")

        def rd_val(t):
            if t in _SCALAR:
                fmt = _SCALAR[t]
                return struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
            if t == _STRING:
                return rd_str()
            if t == _ARRAY:
                et, = struct.unpack("<I", f.read(4))
                ln, = struct.unpack("<Q", f.read(8))
                if et in _SCALAR:
                    size = struct.calcsize(_SCALAR[et])
                    if ln > 64:   # skip big numeric arrays / salta array numerici grandi
                        f.seek(size * ln, 1)
                        return None
                    return [rd_val(et) for _ in range(ln)]
                if et == _STRING and ln > 64:   # e.g. tokenizer.ggml.tokens
                    for _ in range(ln):
                        n, = struct.unpack("<Q", f.read(8))
                        f.seek(n, 1)
                    return None
                return [rd_val(et) for _ in range(ln)]
            raise ValueError(f"unknown GGUF type {t}")

        pending = set(wanted or ())
        for _ in range(n_kv):
            key = rd_str()
            t, = struct.unpack("<I", f.read(4))
            val = rd_val(t)
            if val is not None:
                meta[key] = val
            if pending:
                pending = {w for w in pending
                           if not (key == w or (w.startswith(".") and key.endswith(w)))}
                if not pending:
                    break
    return meta


def embedding_reason(meta):
    """Non-empty reason if the GGUF is an embedding model (no stop token -> chat loops).
    The reliable signal is '<arch>.pooling_type'; NOT 'embedding_length' (generative
    models have it too). Fallback: 'embedding' in general.name.
    Motivo non vuoto se il GGUF e' un modello di embedding. Segnale affidabile:
    '<arch>.pooling_type'; NON 'embedding_length'. Fallback: 'embedding' nel nome."""
    if any(k.endswith(".pooling_type") for k in meta):
        return "embedding model (pooling_type present) / modello di embedding (pooling_type presente)"
    if "embedding" in str(meta.get("general.name", "")).lower():
        return "name says embedding / il nome indica un modello di embedding"
    return ""


# Tokens that open a turn, one group per template family. / Token che aprono un turno.
TURN_MARKERS = ("<|im_start|>", "<|turn>", "<start_of_turn>", "<|start_header_id|>",
                "[INST]", "<|start|>", "<|user|>", "<\uff5cUser\uff5c>")


def turn_markers(template):
    """Turn markers found in a chat template. / Marcatori di turno di un template."""
    return {m for m in TURN_MARKERS if m in str(template or "")}


def template_mismatch(gguf_markers, template_path):
    """Reason if the external chat template belongs to another model family, else "".
    A Qwen template on Gemma 4 leaves the whole answer in the thinking block. Only a
    sure case counts: both sides have known markers and none in common.
    Motivo se il template esterno e' di un'altra famiglia di modelli, altrimenti ""."""
    try:
        text = Path(template_path).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    own, other = set(gguf_markers or ()), turn_markers(text)
    if not own or not other or own & other:
        return ""
    return f"usa {' '.join(sorted(other))}, il modello {' '.join(sorted(own))}"


def flag_template(flags):
    """Path given to --chat-template-file in an extra-flags string (last wins), or ""."""
    words = str(flags or "").split()
    found = [b for a, b in zip(words, words[1:]) if a == "--chat-template-file"]
    return found[-1] if found else ""


def profile(path):
    """High-level facts used to compose llama-server flags and the setup doctor.
    Fatti di alto livello usati per comporre i flag di llama-server e il setup doctor."""
    out = {"ok": False, "arch": "", "name": "", "embedding": "", "pre_tokenizer": "",
           "pretok_override": "", "temp": None, "top_p": None, "top_k": None,
           "min_p": None, "mtp_layers": 0, "context_length": 0, "chat_template": False,
           "turn_markers": []}
    try:
        meta = read_metadata(path)
    except Exception:
        return out
    arch = str(meta.get("general.architecture", ""))
    pre = str(meta.get("tokenizer.ggml.pre", ""))
    out.update({
        "ok": True,
        "arch": arch,
        "name": str(meta.get("general.name", "")),
        "embedding": embedding_reason(meta),
        "pre_tokenizer": pre,
        "pretok_override": PRETOKENIZER_FALLBACK.get(pre, ""),
        "temp": meta.get("general.sampling.temp"),
        "top_p": meta.get("general.sampling.top_p"),
        "top_k": meta.get("general.sampling.top_k"),
        "min_p": meta.get("general.sampling.min_p"),
        "mtp_layers": int(meta.get(f"{arch}.nextn_predict_layers", 0) or 0),
        "context_length": int(meta.get(f"{arch}.context_length", 0) or 0),
        "chat_template": "tokenizer.chat_template" in meta,
        "turn_markers": sorted(turn_markers(meta.get("tokenizer.chat_template"))),
    })
    # Round floats stored as float32 (0.949999988 -> 0.95) for readable flags.
    # Arrotonda i float32 (0.949999988 -> 0.95) per flag leggibili.
    for k in ("temp", "top_p", "min_p"):
        if isinstance(out[k], float):
            out[k] = round(out[k], 4)
    return out


def _env_lines(prof):
    """Shell-safe assignments: GGUF_ARCH=..., GGUF_TEMP=... (empty when unknown).
    Assegnazioni sicure per la shell (vuote se il valore non e' noto)."""
    for k, v in prof.items():
        if isinstance(v, bool):
            v = "1" if v else ""
        elif v is None:
            v = ""
        elif isinstance(v, list):
            v = " ".join(v)
        yield f"GGUF_{k.upper()}={shlex.quote(str(v))}"


def main(argv):
    if len(argv) == 4 and argv[1] == "template":
        print(template_mismatch(argv[2].split(), argv[3]))
        return 0
    if len(argv) != 3 or argv[1] not in ("profile", "env"):
        print(__doc__.strip(), file=sys.stderr)
        return 0
    prof = profile(argv[2])
    if argv[1] == "profile":
        print(json.dumps(prof, sort_keys=True))
    else:
        print("\n".join(_env_lines(prof)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
