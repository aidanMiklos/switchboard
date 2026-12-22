#!/usr/bin/env python3
"""Run the dashboard on fake data, for screenshots and trying it out without systemd.

    python3 scripts/demo.py            # http://localhost:7099, nothing is started or written

Uses projects.example.json; systemctl, journalctl, the HTTP checks and `gh` are all faked.
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["SWITCHBOARD_CONFIG"] = str(ROOT / "projects.example.json")
os.environ.setdefault("SWITCHBOARD_PORT", "7099")
sys.path.insert(0, str(ROOT))
import switchboard as sb  # noqa: E402

now = int(time.time())
FAKE = {  # unit -> (ActiveState, SubState, FreezerState, mem bytes, cpu ns, started seconds ago, enabled)
    "proj-blog.service": ("active", "running", "running", 184_000_000, 0, 3 * 3600, "enabled"),
    "proj-chat-bot.service": ("active", "running", "frozen", 61_000_000, 0, 26 * 3600, "disabled"),
    "proj-notes-api.service": ("failed", "failed", "running", 0, 0, 0, "disabled"),
    "proj-photos.service": ("active", "running", "running", 22_000_000, 0, 9 * 86400, "enabled"),
    "start-page.service": ("inactive", "dead", "running", 0, 0, 0, "enabled"),
}
_cpu = {}


class R:
    def __init__(self, out=""):
        self.stdout, self.stderr, self.returncode = out, "", 0


def systemctl(*args):
    if args[0] != "show":
        return R()
    blocks = []
    for unit in [a for a in args if a.endswith(".service")]:
        active, sub, freezer, mem, _, ago, enabled = FAKE.get(unit, ("inactive", "dead", "running", 0, 0, 0, "disabled"))
        _cpu[unit] = _cpu.get(unit, 0) + (40_000_000 if active == "active" and freezer != "frozen" else 0)
        blocks.append("\n".join([
            f"Id={unit}", "LoadState=loaded", f"ActiveState={active}", f"SubState={sub}", f"FreezerState={freezer}",
            "MainPID=4242" if active == "active" else "MainPID=0", f"MemoryCurrent={mem}", f"CPUUsageNSec={_cpu[unit]}",
            f"ActiveEnterTimestamp=@{now - ago}", f"UnitFileState={enabled}",
            "NRestarts=2" if unit == "proj-notes-api.service" else "NRestarts=0",
            "Result=exit-code" if active == "failed" else "Result=success"]))
    return R("\n\n".join(blocks) + "\n")


sb.systemctl = systemctl
sb.port_open = lambda port: port in (3000, 3001, 8101)
sb.check_http = lambda url: {"code": 200, "ms": 87, "error": None} if "example.com" in url else {"code": 200, "ms": 143, "error": None}
sb.github_info = lambda repo, pages: {"pushed": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 5400)),
                                       "repo_url": f"https://github.com/{repo}",
                                       "build": {"status": "built", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 5000)),
                                                 "commit": "3f9c2ab", "error": None} if pages else None}
sb.logs = lambda cfg, pid, n: (200, {"lines": [f"2026-01-01T12:00:0{i}+0000 demo {pid}[4242]: line {i}" for i in range(5)]})
def _read_only(*a, **k):
    raise sb.Invalid("demo mode: the example registry is read-only")


sb.register = sb.unregister = _read_only
sb.act = lambda cfg, pid, action: (500, {"error": "demo mode: nothing to " + action})

if __name__ == "__main__":
    sb.serve()
