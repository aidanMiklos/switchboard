#!/usr/bin/env python3
"""switchboard: one page to watch, start, pause and stop the projects hosted on this machine,
and to keep an eye on the ones hosted online.

Every local project is a systemd user unit (proj-<id>.service, or any existing unit you point
it at), so it restarts on crash and logs to the journal whether or not this dashboard is running.

  switchboard.py install   write/refresh the proj-*.service units from projects.json
  switchboard.py serve     run the dashboard (http://localhost:7000)

projects.json is found at $SWITCHBOARD_CONFIG, else next to this file if it exists there,
else at $XDG_CONFIG_HOME/switchboard/projects.json (default ~/.config/switchboard/projects.json).
"""
import argparse
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def _config_path():
    if os.environ.get("SWITCHBOARD_CONFIG"):
        return Path(os.environ["SWITCHBOARD_CONFIG"]).expanduser().resolve()
    if (HERE / "projects.json").exists():
        return HERE / "projects.json"
    return XDG_CONFIG / "switchboard" / "projects.json"


CONFIG = _config_path()
UNIT_DIR = Path(os.environ.get("SWITCHBOARD_UNIT_DIR") or XDG_CONFIG / "systemd/user")
PORT = int(os.environ.get("SWITCHBOARD_PORT", "7000"))
MARKER = "# managed by switchboard"
REMOTE_EVERY = 60      # seconds between HTTP checks of online projects
GITHUB_EVERY = 300     # seconds between GitHub API refreshes


def load_config():
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    cfg.setdefault("local", [])
    cfg.setdefault("remote", [])
    for p in cfg["local"]:
        p["dir"] = str(Path(p["dir"]).expanduser())
        p.setdefault("unit", f"proj-{p['id']}.service")
    return cfg


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)


# ---------------------------------------------------------------- unit files

def _quote(arg):
    # systemd ExecStart quoting; % is the specifier character
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_text(p):
    cmd = p.get("cmd")
    if p.get("static"):
        cmd = ["/usr/bin/python3", "-m", "http.server", str(p["port"]), "--bind", "127.0.0.1", "--directory", p["dir"]]
    env = "".join(f"Environment={_quote(f'{k}={v}')}\n" for k, v in p.get("env", {}).items())
    return f"""{MARKER} ({CONFIG}); edit projects.json and rerun `switchboard.py install`
[Unit]
Description={p['name']} (switchboard)
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory={p['dir']}
ExecStart={' '.join(_quote(a) for a in cmd)}
{env}Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
"""


def switchboard_unit():
    # only pin the config path in the unit when it was chosen explicitly
    env = f"Environment={_quote(f'SWITCHBOARD_CONFIG={CONFIG}')}\n" if os.environ.get("SWITCHBOARD_CONFIG") else ""
    return f"""{MARKER}
[Unit]
Description=switchboard project dashboard
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 {_quote(str(HERE / 'switchboard.py'))} serve
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1
{env}
[Install]
WantedBy=default.target
"""


def install(quiet=False):
    say = (lambda *a: None) if quiet else print
    cfg = load_config()
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    wanted = {"switchboard.service": switchboard_unit()}
    for p in cfg["local"]:
        if p.get("cmd") or p.get("static"):
            wanted[p["unit"]] = unit_text(p)
    for name, text in wanted.items():
        path = UNIT_DIR / name
        if path.exists() and MARKER not in path.read_text():
            say(f"skip {name}: exists and was not written by switchboard")
            continue
        if not path.exists() or path.read_text() != text:
            path.write_text(text)
            say(f"wrote {name}")
    # drop units for projects removed from projects.json
    for path in UNIT_DIR.glob("proj-*.service"):
        if path.name not in wanted and MARKER in path.read_text():
            systemctl("disable", "--now", path.name)
            path.unlink()
            say(f"removed {path.name}")
    systemctl("daemon-reload")


# ---------------------------------------------------------------- registry (the API for new apps)

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
LOCAL_KEYS = {"id", "name", "dir", "cmd", "static", "env", "port", "note", "unit"}
REMOTE_KEYS = {"id", "name", "url", "repo", "host", "note"}
_cfg_lock = threading.Lock()


class Invalid(ValueError):
    pass


def save_config(cfg):
    home = str(Path.home())
    local = []
    for p in cfg["local"]:
        p = dict(p)
        if p["dir"] == home or p["dir"].startswith(home + "/"):
            p["dir"] = "~" + p["dir"][len(home):]
        if p.get("unit") == f"proj-{p['id']}.service":   # load_config fills this in
            del p["unit"]
        local.append(p)
    raw = {"local": local, "remote": cfg["remote"]}
    line = lambda p: "    " + json.dumps(p, ensure_ascii=False)
    parts = [f'  "{k}": [\n' + ",\n".join(map(line, raw[k])) + "\n  ]" for k in ("local", "remote")]
    # other top-level keys (e.g. "page") are kept as they are, one line each
    parts += [f'  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}' for k, v in cfg.items() if k not in raw]
    text = "{\n" + ",\n".join(parts) + "\n}\n"
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".json.tmp")
    tmp.write_text(text)
    tmp.replace(CONFIG)


def validate(kind, e, cfg):
    if kind not in ("local", "remote"):
        raise Invalid('kind must be "local" or "remote"')
    allowed = LOCAL_KEYS if kind == "local" else REMOTE_KEYS
    extra = set(e) - allowed
    if extra:
        raise Invalid(f"unknown fields: {sorted(extra)}; allowed: {sorted(allowed)}")
    if not ID_RE.match(str(e.get("id", ""))):
        raise Invalid("id must be lowercase letters, digits and dashes (e.g. my-app)")
    e.setdefault("name", e["id"])
    others = [p for p in cfg["local"] + cfg["remote"] if p["id"] != e["id"]]
    if kind == "remote":
        if not str(e.get("url", "")).startswith(("http://", "https://")):
            raise Invalid("remote projects need an http(s) url")
        return e
    d = Path(str(e.get("dir", ""))).expanduser()
    if not d.is_absolute() or not d.is_dir():
        raise Invalid("dir must be an absolute path to an existing folder")
    e["dir"] = str(d)
    if "unit" in e:
        if e.get("cmd") or e.get("static"):
            raise Invalid('give either "unit" (an existing systemd user unit) or "cmd"/"static", not both')
    elif e.get("static"):
        e.pop("cmd", None)
    else:
        cmd = e.get("cmd")
        if isinstance(cmd, str):
            cmd = shlex.split(cmd)
        if not cmd or not all(isinstance(a, str) for a in cmd):
            raise Invalid('local projects need "cmd" (list or string), "static": true, or "unit"')
        exe = cmd[0] if cmd[0].startswith("/") else shutil.which(cmd[0], path=os.environ.get("PATH"))
        if not exe or not os.access(exe, os.X_OK):
            raise Invalid(f"can't find executable {cmd[0]!r}; give an absolute path")
        e["cmd"] = [exe] + cmd[1:]
    if not e.get("port") and (e.get("static") or "unit" not in e):
        raise Invalid("port is required (the dashboard links to it and checks it is listening)")
    if e.get("port"):
        e["port"] = int(e["port"])
        clash = next((p for p in others if p.get("port") == e["port"]), None)
        if clash:
            raise Invalid(f"port {e['port']} is already used by {clash['id']}; free ports: {free_ports(cfg)[:5]}")
    if "env" in e and not (isinstance(e["env"], dict) and all(isinstance(v, str) for v in e["env"].values())):
        raise Invalid('env must be an object of string values, e.g. {"PORT": "3005"}')
    return e


def free_ports(cfg, start=3000, stop=9000):
    used = {p.get("port") for p in cfg["local"]}
    return [n for n in range(start, stop) if n not in used and not port_open(n)][:10]


def register(kind, entry, start=False, autostart=False):
    with _cfg_lock:
        cfg = load_config()
        entry = validate(kind, dict(entry), cfg)
        lst = cfg[kind]
        replaced = any(p["id"] == entry["id"] for p in lst)
        cfg[kind] = [p for p in lst if p["id"] != entry["id"]] + [entry]
        other = "remote" if kind == "local" else "local"
        if any(p["id"] == entry["id"] for p in cfg[other]):
            raise Invalid(f"id {entry['id']!r} is already a {other} project")
        save_config(cfg)
        if kind == "local":
            install(quiet=True)
            entry.setdefault("unit", f"proj-{entry['id']}.service")
            if replaced and systemctl("is-active", entry["unit"]).stdout.strip() == "active":
                systemctl("restart", entry["unit"])
            if autostart:
                systemctl("enable", entry["unit"])
            if start:
                r = systemctl("start", entry["unit"])
                if r.returncode:
                    raise Invalid("registered, but it failed to start: " + (r.stderr or r.stdout).strip())
        else:
            _remote_wake.set()
    return {"ok": True, "replaced": replaced, "project": entry,
            "dashboard": f"http://localhost:{PORT}/"}


def unregister(pid):
    with _cfg_lock:
        cfg = load_config()
        if not any(p["id"] == pid for p in cfg["local"] + cfg["remote"]):
            raise Invalid(f"no project {pid!r}")
        cfg["local"] = [p for p in cfg["local"] if p["id"] != pid]
        cfg["remote"] = [p for p in cfg["remote"] if p["id"] != pid]
        save_config(cfg)
        install(quiet=True)   # stops, disables and deletes its proj-*.service
        with _remote_lock:
            _remote.pop(pid, None)
    return {"ok": True, "removed": pid}


API_DOC = {
    "what": "switchboard: register apps hosted on this machine so its owner can start/pause/stop and open them at "
            f"http://localhost:{PORT}/. Each local app becomes a systemd user unit proj-<id>.service.",
    "auth": "localhost only; every POST needs the header 'X-Switchboard: 1'.",
    "endpoints": {
        "GET /api": "this description",
        "GET /api/projects": "registered projects (projects.json) plus free_ports",
        "GET /api/page": "dashboard title and footer links (the optional \"page\" object in projects.json)",
        "GET /api/status": "live status of every project",
        "POST /api/projects": "add or replace: {kind: 'local'|'remote', project: {...}, start?: bool, autostart?: bool}",
        "POST /api/projects/<id>/remove": "unregister (stops and deletes the unit)",
        "POST /api/local/<id>/<action>": "action = start|stop|restart|pause|resume|autostart-on|autostart-off",
        "GET /api/local/<id>/logs?n=200": "journal lines",
    },
    "local_project": {
        "id": "required, lowercase-dashes, unique",
        "name": "display name (default: id)",
        "dir": "required, absolute working directory",
        "cmd": "command as list or string; first word resolved to an absolute path. Must run in the foreground.",
        "static": "true to serve dir with python http.server instead of cmd",
        "port": "required: the port it listens on (must be unique; set it via env if the app reads PORT)",
        "env": "optional {NAME: 'value'}",
        "unit": "instead of cmd: an existing systemd user unit to show",
        "note": "optional one-line description",
    },
    "remote_project": {"id": "required", "name": "display name", "url": "required http(s) URL to check",
                       "repo": "optional owner/name on GitHub", "host": "e.g. 'GitHub Pages', 'Vercel', 'VPS'"},
    "cli": "switchboard add local <id> --dir . --cmd 'node server.js' --port 3005 [--env PORT=3005] [--start]; "
           "switchboard add remote <id> --url https://…; switchboard remove <id>; switchboard list; switchboard ports",
    "example": {"kind": "local", "start": True,
                "project": {"id": "my-app", "name": "My app", "dir": str(Path.home() / "Projects/my-app"),
                            "cmd": ["node", "server.js"], "env": {"PORT": "3005"}, "port": 3005}},
}


# ---------------------------------------------------------------- local status

PROPS = "Id,LoadState,ActiveState,SubState,FreezerState,MainPID,MemoryCurrent,CPUUsageNSec,ActiveEnterTimestamp,UnitFileState,NRestarts,Result"
_cpu_prev = {}
_cpu_lock = threading.Lock()


def _num(v):
    return int(v) if v.isdigit() and int(v) < 2**63 else None


def port_open(port):
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.3):
                return True
        except OSError:
            pass
    return False


def local_status(cfg):
    units = [p["unit"] for p in cfg["local"]]
    out = systemctl("show", "--timestamp=unix", "-p", PROPS, *units).stdout
    blocks = {}
    for chunk in out.strip().split("\n\n"):
        d = dict(line.split("=", 1) for line in chunk.splitlines() if "=" in line)
        blocks[d.get("Id")] = d
    now = time.monotonic()
    result = []
    for p in cfg["local"]:
        d = blocks.get(p["unit"], {})
        cpu_ns = _num(d.get("CPUUsageNSec", ""))
        cpu = None
        with _cpu_lock:
            prev = _cpu_prev.get(p["unit"])
            if cpu_ns is not None:
                if prev and now - prev[0] > 0.5 and cpu_ns >= prev[1]:
                    cpu = (cpu_ns - prev[1]) / 1e9 / (now - prev[0]) * 100
                _cpu_prev[p["unit"]] = (now, cpu_ns)
        since = d.get("ActiveEnterTimestamp", "")
        active = d.get("ActiveState", "unknown")
        result.append({
            "id": p["id"], "name": p["name"], "unit": p["unit"], "dir": p["dir"],
            "port": p.get("port"), "note": p.get("note", ""),
            "loaded": d.get("LoadState") == "loaded",
            "active": active, "sub": d.get("SubState", ""),
            "frozen": d.get("FreezerState") == "frozen",
            "result": d.get("Result", ""),
            "pid": _num(d.get("MainPID", "")) or None,
            "mem": _num(d.get("MemoryCurrent", "")) if active == "active" else None,
            "cpu": cpu if active == "active" else None,
            "since": int(since[1:]) if since.startswith("@") and active == "active" else None,
            "restarts": _num(d.get("NRestarts", "")) or 0,
            "autostart": d.get("UnitFileState") == "enabled",
            "listening": port_open(p["port"]) if p.get("port") and active == "active" else False,
        })
    return result


ACTIONS = {
    "start": ["start"], "stop": ["stop"], "restart": ["restart"],
    "pause": ["freeze"], "resume": ["thaw"],
    "autostart-on": ["enable"], "autostart-off": ["disable"],
}


def act(cfg, pid, action):
    p = next((p for p in cfg["local"] if p["id"] == pid), None)
    if not p or action not in ACTIONS:
        return 404, {"error": "unknown project or action"}
    if action in ("stop", "restart"):
        systemctl("thaw", p["unit"])   # a frozen unit can't be stopped cleanly
    r = systemctl(*ACTIONS[action], p["unit"])
    if r.returncode:
        return 500, {"error": (r.stderr or r.stdout).strip()}
    return 200, {"ok": True}


def logs(cfg, pid, n):
    p = next((p for p in cfg["local"] if p["id"] == pid), None)
    if not p:
        return 404, {"error": "unknown project"}
    r = subprocess.run(["journalctl", "--user", "-u", p["unit"], "-n", str(n), "--no-pager", "-o", "short-iso"],
                       capture_output=True, text=True, timeout=30)
    return 200, {"lines": r.stdout.splitlines()}


# ---------------------------------------------------------------- remote status

_remote = {}
_remote_lock = threading.Lock()
_remote_wake = threading.Event()


def check_http(url):
    req = urllib.request.Request(url, headers={"User-Agent": "switchboard-monitor"})
    t = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read(2048)
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:
        return {"code": None, "ms": None, "error": str(getattr(e, "reason", e))[:120]}
    return {"code": code, "ms": round((time.monotonic() - t) * 1000), "error": None}


def gh(path, jq):
    r = subprocess.run(["gh", "api", path, "--jq", jq], capture_output=True, text=True, timeout=30)
    return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None


def github_info(repo, pages):
    info = {"pushed": None, "build": None}
    meta = gh(f"repos/{repo}", "{pushed: .pushed_at, html: .html_url}")
    if meta:
        info.update(pushed=meta["pushed"], repo_url=meta["html"])
    if pages:
        info["build"] = gh(f"repos/{repo}/pages/builds/latest",
                           "{status: .status, at: .updated_at, commit: .commit[:7], error: .error.message}")
    return info


def remote_loop():
    last_gh = 0.0
    while True:
        cfg = load_config()
        do_gh = time.time() - last_gh > GITHUB_EVERY
        for p in cfg["remote"]:
            res = check_http(p["url"])
            res["checked"] = int(time.time())
            if p.get("repo") and do_gh:
                res["github"] = github_info(p["repo"], p.get("host") == "GitHub Pages")
            with _remote_lock:
                old = _remote.get(p["id"], {})
                if "github" not in res and "github" in old:
                    res["github"] = old["github"]
                _remote[p["id"]] = res
        if do_gh:
            last_gh = time.time()
        _remote_wake.wait(REMOTE_EVERY)
        _remote_wake.clear()


def remote_status(cfg):
    with _remote_lock:
        return [{**p, **_remote.get(p["id"], {})} for p in cfg["remote"]]


# ---------------------------------------------------------------- web

PAGE_DEFAULTS = {"title": "SwItChBoArD", "links": [], "webring": None}


def page_settings(cfg):
    """Optional "page" object in projects.json: dashboard title and footer links, e.g.
    {"title": "Ada's SwItChBoArD", "links": [{"label": "HOME", "sub": "start page", "url": "http://localhost:7070/"}],
     "webring": {"name": "Ada's Server Webring", "prev": "http://localhost:7070/", "next": "https://example.com/"}}"""
    return {**PAGE_DEFAULTS, **(cfg.get("page") or {})}


ALLOWED_HOSTS = {f"{h}:{PORT}" for h in ("localhost", "127.0.0.1", "[::1]")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def guard(self):
        # Host check blocks DNS rebinding; the custom header on POST forces a CORS
        # preflight, which we never answer, so other websites can't press the buttons.
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            self.send(403, {"error": "bad host"})
            return False
        if self.command == "POST" and self.headers.get("X-Switchboard") != "1":
            self.send(403, {"error": "missing header"})
            return False
        return True

    def do_GET(self):
        if not self.guard():
            return
        url = urlparse(self.path)
        parts = url.path.strip("/").split("/")
        cfg = load_config()
        if url.path == "/":
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path in ("/favicon.svg", "/favicon.ico"):
            return self.send(200, (HERE / "favicon.svg").read_bytes(), "image/svg+xml")
        if url.path in ("/api", "/api/"):
            return self.send(200, API_DOC)
        if url.path == "/api/projects":
            raw = json.loads(CONFIG.read_text()) if CONFIG.exists() else {"local": [], "remote": []}
            return self.send(200, {**raw, "free_ports": free_ports(cfg)})
        if url.path == "/api/page":
            return self.send(200, page_settings(cfg))
        if url.path == "/api/status":
            return self.send(200, {"local": local_status(cfg), "remote": remote_status(cfg)})
        if len(parts) == 4 and parts[:2] == ["api", "local"] and parts[3] == "logs":
            n = min(int(parse_qs(url.query).get("n", ["200"])[0]), 2000)
            return self.send(*logs(cfg, parts[2], n))
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if not self.guard():
            return
        parts = urlparse(self.path).path.strip("/").split("/")
        if parts == ["api", "remote", "refresh"]:
            _remote_wake.set()
            return self.send(200, {"ok": True})
        if len(parts) == 4 and parts[:2] == ["api", "local"]:
            return self.send(*act(load_config(), parts[2], parts[3]))
        try:
            if parts == ["api", "projects"]:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict) or not isinstance(body.get("project"), dict):
                    raise Invalid('body must be {"kind": "local"|"remote", "project": {...}} (see GET /api)')
                return self.send(200, register(body.get("kind", "local"), body["project"],
                                               bool(body.get("start")), bool(body.get("autostart"))))
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "remove":
                return self.send(200, unregister(parts[2]))
        except (Invalid, json.JSONDecodeError) as e:
            return self.send(400, {"error": str(e), "help": "GET /api"})
        self.send(404, {"error": "not found"})


def serve():
    threading.Thread(target=remote_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"switchboard on http://localhost:{PORT}")
    srv.serve_forever()


def cli():
    ap = argparse.ArgumentParser(prog="switchboard", description="Register apps with the switchboard dashboard "
                                 f"(http://localhost:{PORT}). Full API: curl localhost:{PORT}/api")
    sub = ap.add_subparsers(dest="action")
    sub.add_parser("serve", help="run the dashboard (normally switchboard.service does this)")
    sub.add_parser("install", help="rewrite proj-*.service units from projects.json")
    sub.add_parser("list", help="show registered projects")
    sub.add_parser("ports", help="suggest free ports")
    sub.add_parser("api", help="print the API description")
    add = sub.add_parser("add", help="register (or replace) a project")
    add.add_argument("kind", choices=["local", "remote"])
    add.add_argument("id")
    add.add_argument("--name")
    add.add_argument("--note")
    add.add_argument("--dir", help="working directory (local; default: current folder)")
    add.add_argument("--cmd", help="command to run in the foreground, e.g. 'node server.js'")
    add.add_argument("--static", action="store_true", help="serve --dir as static files")
    add.add_argument("--unit", help="show an existing systemd user unit instead of --cmd")
    add.add_argument("--port", type=int)
    add.add_argument("--env", action="append", default=[], metavar="NAME=VALUE")
    add.add_argument("--url", help="remote: URL to check")
    add.add_argument("--repo", help="remote: GitHub owner/name")
    add.add_argument("--host", help="remote: where it is hosted, e.g. 'GitHub Pages'")
    add.add_argument("--start", action="store_true", help="start it now")
    add.add_argument("--autostart", action="store_true", help="start it at login")
    rm = sub.add_parser("remove", help="unregister a project (stops it, deletes its unit)")
    rm.add_argument("id")
    a = ap.parse_args()
    if a.action in (None, "serve"):
        return serve()
    if a.action == "install":
        return install()
    if a.action == "api":
        return print(json.dumps(API_DOC, indent=2))
    if a.action == "ports":
        return print(*free_ports(load_config()))
    if a.action == "list":
        cfg = load_config()
        for p in cfg["local"]:
            print(f"local   {p['id']:26} :{p.get('port') or '-':<6} {p['unit']:34} {p['dir']}")
        for p in cfg["remote"]:
            print(f"remote  {p['id']:26} {p['url']}")
        return
    try:
        if a.action == "remove":
            res = unregister(a.id)
        else:
            e = {k: v for k, v in {"id": a.id, "name": a.name, "note": a.note}.items() if v}
            if a.kind == "local":
                e["dir"] = os.path.abspath(a.dir or ".")
                for k in ("cmd", "unit", "port"):
                    if getattr(a, k):
                        e[k] = getattr(a, k)
                if a.static:
                    e["static"] = True
                if a.env:
                    e["env"] = dict(x.split("=", 1) for x in a.env)
            else:
                e.update({k: getattr(a, k) for k in ("url", "repo", "host") if getattr(a, k)})
            res = register(a.kind, e, a.start, a.autostart)
    except (Invalid, ValueError) as err:
        sys.exit(f"switchboard: {err}")
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    cli()
