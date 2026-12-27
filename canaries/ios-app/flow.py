"""Tap through the app on a simulator, reopen it, and keep the screenshots. Usage: flow.py <repo> <evidence folder>"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

repo, out = sys.argv[1:]
with tempfile.TemporaryDirectory() as d:
    bundle = f"{d}/flow.xcresult"
    subprocess.run(["./check.sh", "Flow", bundle], cwd=repo, check=True)
    subprocess.run(["xcrun", "xcresulttool", "export", "attachments", "--path", bundle, "--output-path", f"{d}/shots"],
                   check=True, capture_output=True)
    for test in json.loads(Path(d, "shots/manifest.json").read_text()):
        for shot in test["attachments"]:
            name = shot["suggestedHumanReadableName"].split("_")[0]
            Path(out, f"{name}.png").write_bytes(Path(d, "shots", shot["exportedFileName"]).read_bytes())
assert {p.name for p in Path(out).glob("*.png")} >= {"iphone-one.png", "iphone-reopened.png"}
print("ios flow ok")
