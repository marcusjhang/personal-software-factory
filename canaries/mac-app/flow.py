"""Click through the real app, restart it, and capture its window. Usage: flow.py <repo> <evidence folder>

Needs Accessibility and Screen Recording for the terminal that runs it."""
import os
import subprocess
import sys
import time
import uuid

repo, out = sys.argv[1:]
subprocess.run(["swift", "build", "-q"], cwd=repo, check=True)
store = f"tally-canary-{uuid.uuid4()}"
FIND_WINDOW = """import CoreGraphics
let all = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as! [[String: Any]]
for w in all where w["kCGWindowOwnerPID"] as? Int == %d && w["kCGWindowLayer"] as? Int == 0 { print(w["kCGWindowNumber"]!); break }
"""


def ui(pid, script):
    p = subprocess.run(["osascript", "-e", f'tell application "System Events" to tell (first process whose unix id is {pid}) '
                        f'to tell window 1 to {script}'], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(p.stderr)
    return p.stdout.strip()


def session(steps):
    app = subprocess.Popen([f"{repo}/.build/debug/Tally"], env={**os.environ, "TALLY_STORE": store})
    try:
        for _ in range(100):
            try:
                ui(app.pid, "get name")
                break
            except RuntimeError:
                time.sleep(0.1)
        steps(app.pid)
    finally:
        app.terminate()
        app.wait()


count = lambda pid: ui(pid, "get value of static text 1 of group 1")


def shoot(pid, name):
    window = subprocess.run(["swift", "-"], input=FIND_WINDOW % pid, capture_output=True, text=True).stdout.strip()
    subprocess.run(["screencapture", "-x", "-o", f"-l{window}", f"{out}/{name}"], check=True)


def first(pid):
    assert count(pid) == "0"
    for _ in range(3):
        ui(pid, 'click button 1 of group 1')            # Add
    assert count(pid) == "3"
    shoot(pid, "app-added.png")


def second(pid):
    assert count(pid) == "3", "the count was not kept"
    ui(pid, 'click button 2 of group 1')                # Reset
    assert count(pid) == "0"
    shoot(pid, "app-reset.png")


try:
    session(first)
    session(second)
    session(lambda pid: None if count(pid) == "0" else sys.exit("the reset was not kept"))
finally:
    subprocess.run(["defaults", "delete", store], capture_output=True)
print("mac flow ok")
