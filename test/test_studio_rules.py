#!/usr/bin/env python3
"""writes_outside(): le regole salvate non coprono le scritture fuori dal progetto.

    ~/.ccllrun/venv/bin/python test/test_studio_rules.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "studio"))
import server  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    P = Path(tmp) / "il progetto"
    (P / ".claude").mkdir(parents=True)
    (P / "src").mkdir()
    names = "printf ./calc echo cd ls cat sort cc cp tee head dd".split()
    (P / ".claude/settings.local.json").write_text(json.dumps(
        {"permissions": {"allow": [f"Bash({n}:*)" for n in names]}}))
    ASK = [
        "printf '5+5\\r' | ./calc > /tmp/o1.txt 2>&1; echo \"rc=$?\"",   # l'incidente
        "echo x >> ~/.zshrc", "echo x >$HOME/f", "echo x &> /tmp/f", "echo x >| /tmp/f",
        "cd /tmp && echo x > f", "cd && echo x > f", "cd src && echo x > ../../f",
        "echo x > ../f", "echo x | tee /tmp/f", "cp a /tmp/a", "cc -o /tmp/calc a.c",
        "cc -o/tmp/calc a.c", "dd if=a of=/tmp/a", "(cd /tmp; echo x > f)",
        "echo a # nota\nrm -rf src", "echo 'aperto > f",
    ]
    OK = [
        "printf '1+2\\n' | ./calc 2>&1 | head -5", "echo x > out.txt", "ls 2>/dev/null",
        f"cd \"{P}\" && ./calc > src/out.txt", f"echo x > '{P}/f'", "cd src && echo x > ../f",
        "echo 'a > /tmp/b'", "cat < /etc/hosts", "cat /etc/hosts", "cc -O2 -o calc a.c",
        "cat <<'EOF' > f\n> /tmp/x\nEOF", "cp a src/a", "cd /tmp && ls",
    ]
    bad = [("ASK", c) for c in ASK if server.already_allowed(str(P), "Bash", {"command": c})]
    bad += [("OK", c) for c in OK if not server.already_allowed(str(P), "Bash", {"command": c})]
for want, c in bad:
    print(f"FAIL atteso {want}: {c!r}")
print("tutti i test passati" if not bad else f"{len(bad)} falliti")
sys.exit(bool(bad))
