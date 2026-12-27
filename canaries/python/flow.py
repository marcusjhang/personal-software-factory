"""Run the real command on good, empty and missing files. Usage: flow.py <repo> <evidence folder>"""
import subprocess
import sys
import tempfile
from pathlib import Path

repo, out = sys.argv[1:]
log = []
with tempfile.TemporaryDirectory() as d:
    Path(d, "good.txt").write_text("a b a\n")
    Path(d, "empty.txt").write_text("")
    for name, code, stdout, stderr in (("good.txt", 0, "2\ta\n1\tb\n", ""), ("empty.txt", 0, "", "no words\n"),
                                       ("gone.txt", 1, "", "no such file: gone.txt\n")):
        p = subprocess.run([sys.executable, f"{repo}/tally.py", name], cwd=d, capture_output=True, text=True)
        log.append(f"$ tally.py {name}\n{p.stdout}{p.stderr}exit {p.returncode}\n")
        assert (p.returncode, p.stdout, p.stderr) == (code, stdout, stderr), log[-1]
Path(out, "run.txt").write_text("\n".join(log))
print("python flow ok")
