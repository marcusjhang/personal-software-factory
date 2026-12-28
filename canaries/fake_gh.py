"""A stand-in for `gh`, so the gate can be proven offline. State is a JSON file named by $FAKE_GH.

It answers only what the gate asks. Anything else fails, GitHub Actions included.
"""
import base64, json, os, subprocess, sys
from urllib.parse import unquote
state = os.environ["FAKE_GH"]
d = json.load(open(state))
a = sys.argv[1:]
def out(v): print(json.dumps(v)); sys.exit(0)
if a[:2] == ["pr", "comment"]:
    d["comments"].append({"id": len(d["comments"]) + 1, "body": a[a.index("--body") + 1], "user": {"login": "me"}})
    json.dump(d, open(state, "w")); sys.exit(0)
path = a[1]
if "/statuses/" in path and "?" not in path:
    d["statuses"].append([path.rsplit("/", 1)[1], *[a[i + 1] for i, x in enumerate(a) if x == "-f"]])
    json.dump(d, open(state, "w")); sys.exit(0)
if path.endswith("/permission"): out({"permission": "admin"})
if "/comments" in path: out([d["comments"]])
if "/files" in path: out([[{"filename": f, "status": "removed" if f in d.get("removed", []) else "modified",
                               **({"previous_filename": d["renamed"][f]} if f in d.get("renamed", {}) else {})} for f in d["files"]]])
if path.endswith("/commits/main"):
    out({"sha": subprocess.run(["git", "rev-parse", "main"], capture_output=True, text=True).stdout.strip()})
if "/compare/" in path:
    base, head = path.split("/compare/")[1].split("#")[0].split("?")[0].split("...")
    p = subprocess.run(["git", "rev-list", "--count", f"{head}..{unquote(base)}"], capture_output=True, text=True)
    if p.returncode: print("gh: Not Found (HTTP 404)", file=sys.stderr); sys.exit(1)
    out({"behind_by": int(p.stdout)})
if "/contents/" in path:
    name, ref = path.split("/contents/")[1].split("?ref=")
    p = subprocess.run(["git", "show", ref + ":" + name], capture_output=True)
    if p.returncode: print("gh: Not Found (HTTP 404)", file=sys.stderr); sys.exit(1)
    out({"content": base64.b64encode(p.stdout).decode()})
if "/pulls/" in path:
    out({"title": d["title"], "body": d["body"], "state": "open", "labels": [], "changed_files": len(d["files"]),
         "head": {"sha": d["head"]},
         "base": {"sha": d["base"], "ref": d.get("ref", "main"), "repo": {"default_branch": "main"}}})
print("unexpected", a, file=sys.stderr); sys.exit(1)
