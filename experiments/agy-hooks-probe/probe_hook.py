#!/usr/bin/env python3
"""Logging hook for measuring agy's hook behaviour. Writes one JSON line per event."""

import json
import os
import sys
import time

event = sys.argv[1]
t0 = time.time()
raw = sys.stdin.read()
try:
    data = json.loads(raw)
except Exception:
    data = {"_raw": raw}
# The log holds hook input, including the person's last prompt (lastUserInput), so it
# is private: the default is under ~/.cache/agy-probe, mode 0700, and the file 0600.
_default_dir = os.path.expanduser("~/.cache/agy-probe")
log = os.environ.get("PROBE_LOG") or os.path.join(_default_dir, "probe.log")
os.makedirs(os.path.dirname(log), mode=0o700, exist_ok=True)
ppid = os.getppid()
presence = os.path.expanduser("~/.gemini/antigravity-cli/presence")
inodes = {}
try:
    for n in os.listdir(presence):
        st = os.stat(os.path.join(presence, n))
        inodes[st.st_ino] = n
except OSError:
    pass
held = []
try:
    with open("/proc/locks") as locks:
        lines = locks.read().splitlines()
    for line in lines:
        f = line.split()
        if len(f) >= 6 and f[1] == "FLOCK":
            pid = int(f[4])
            ino = int(f[5].split(":")[2])
            if pid == ppid and ino in inodes:
                held.append(inodes[ino])
except OSError as e:
    held.append(f"err {e}")
env = {
    k: v for k, v in os.environ.items() if k.startswith(("ANTIGRAVITY_", "SPANREED_", "PLUGIN_"))
}
env.pop("ANTIGRAVITY_SERVER_CSRF_TOKEN", None) and env.__setitem__(
    "ANTIGRAVITY_SERVER_CSRF_TOKEN", "<present>"
)
if "ANTIGRAVITY_CSRF_TOKEN" in env:
    env["ANTIGRAVITY_CSRF_TOKEN"] = "<present>"
rec = {"t": t0, "event": event, "ppid": ppid, "held_presence": held, "env": env, "input": data}
out = {}
conv = str(data.get("conversationId", ""))[-4:]
if event == "PreInvocation":
    out = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": f"Probe codeword: CODE-{data.get('invocationNum')}-{conv}-{int(t0) % 1000}"
                }
            }
        ]
    }
elif event == "SessionStart":
    out = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "Session codeword: SS-7731",
                    "renderInfo": {"markdown": "probe: **session start** seen"},
                }
            }
        ]
    }
rec["output"] = out
with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
    f.write(json.dumps(rec) + "\n")
sys.stdout.write(json.dumps(out))
sys.stdout.flush()
