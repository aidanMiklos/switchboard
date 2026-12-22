"""Tests for the registry, unit files, CLI and HTTP API. No systemd needed: systemctl is faked and
projects.json / the unit folder live in a temp dir.  Run: python3 -m unittest discover -s tests"""
import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="switchboard-test-"))
os.environ["SWITCHBOARD_CONFIG"] = str(TMP / "projects.json")
os.environ["SWITCHBOARD_UNIT_DIR"] = str(TMP / "units")
os.environ["SWITCHBOARD_PORT"] = "7999"
sys.path.insert(0, str(ROOT))
import switchboard as sb  # noqa: E402


class Done:
    def __init__(self, out="", code=0):
        self.stdout, self.stderr, self.returncode = out, "", code


class Base(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.dir = TMP / "app"
        self.dir.mkdir(exist_ok=True)
        for f in TMP.glob("projects.json*"):
            f.unlink()
        if sb.UNIT_DIR.exists():
            for f in sb.UNIT_DIR.iterdir():
                f.unlink()
        for name, kw in (("systemctl", {"side_effect": self.fake_systemctl}), ("port_open", {"return_value": False})):
            p = mock.patch.object(sb, name, **kw)
            p.start()
            self.addCleanup(p.stop)

    def fake_systemctl(self, *args):
        self.calls.append(args)
        return Done("inactive\n" if args[0] == "is-active" else "")

    def local(self, **kw):
        return {"id": "zz-app", "dir": str(self.dir), "cmd": "python3 -m http.server", "port": 3456, **kw}


class Paths(unittest.TestCase):
    def test_env_overrides(self):
        self.assertEqual(sb.CONFIG, TMP / "projects.json")
        self.assertEqual(sb.UNIT_DIR, TMP / "units")

    def test_xdg_default(self):
        env = {k: v for k, v in os.environ.items() if k not in ("SWITCHBOARD_CONFIG", "SWITCHBOARD_UNIT_DIR")}
        env["XDG_CONFIG_HOME"] = str(TMP / "xdg")
        code = ("import switchboard as s; print(s.CONFIG if not (s.HERE / 'projects.json').exists() "
                "else s.XDG_CONFIG / 'switchboard/projects.json'); print(s.UNIT_DIR)")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(out.stdout.split(), [str(TMP / "xdg/switchboard/projects.json"), str(TMP / "xdg/systemd/user")])


class Validate(Base):
    def test_missing_config_is_empty(self):
        self.assertEqual(sb.load_config(), {"local": [], "remote": []})

    def test_cmd_resolved_to_absolute(self):
        e = sb.validate("local", self.local(), sb.load_config())
        self.assertTrue(Path(e["cmd"][0]).is_absolute())
        self.assertEqual(e["cmd"][1:], ["-m", "http.server"])
        self.assertEqual(e["name"], "zz-app")

    def test_rejects(self):
        cases = [
            ("local", self.local(id="Bad_ID"), "id must be"),
            ("local", self.local(dir="relative/path"), "dir must be"),
            ("local", self.local(cmd="no-such-binary-xyz"), "can't find executable"),
            ("local", self.local(port=None), "port is required"),
            ("local", self.local(bogus=1), "unknown fields"),
            ("local", self.local(env={"A": 1}), "env must be"),
            ("local", self.local(unit="x.service"), "either"),
            ("remote", {"id": "r", "url": "ftp://x"}, "http\\(s\\) url"),
            ("other", {"id": "r"}, "kind must be"),
        ]
        for kind, e, msg in cases:
            with self.subTest(msg=msg), self.assertRaisesRegex(sb.Invalid, msg):
                sb.validate(kind, e, {"local": [], "remote": []})
        with self.assertRaisesRegex(sb.Invalid, "already used by other"):
            sb.validate("local", self.local(), {"local": [{"id": "other", "port": 3456}], "remote": []})

    def test_static_drops_cmd(self):
        self.assertNotIn("cmd", sb.validate("local", self.local(static=True), sb.load_config()))


class Units(Base):
    def test_unit_text_quotes(self):
        p = {"id": "x", "name": "X", "dir": "/srv/x", "cmd": ["/bin/echo", 'say "hi" 100%'], "env": {"A": "b c"}}
        t = sb.unit_text(p)
        self.assertIn('ExecStart="/bin/echo" "say \\"hi\\" 100%%"', t)
        self.assertIn('Environment="A=b c"', t)
        self.assertIn(sb.MARKER, t)

    def test_static_unit(self):
        t = sb.unit_text({"id": "s", "name": "S", "dir": "/srv/s", "static": True, "port": 8101})
        self.assertIn('"http.server" "8101" "--bind" "127.0.0.1"', t)

    def test_install_writes_skips_and_removes(self):
        sb.UNIT_DIR.mkdir(parents=True, exist_ok=True)
        (sb.UNIT_DIR / "proj-foreign.service").write_text("[Service]\n")       # not ours: kept
        (sb.UNIT_DIR / "proj-stale.service").write_text(sb.MARKER + "\n")      # ours, unlisted: removed
        sb.save_config({"local": [{"id": "a", "name": "A", "dir": str(self.dir), "cmd": ["/bin/true"], "port": 1},
                                  {"id": "h", "name": "H", "dir": str(self.dir), "unit": "h.service"}],
                        "remote": []})
        sb.install(quiet=True)
        names = sorted(p.name for p in sb.UNIT_DIR.iterdir())
        self.assertEqual(names, ["proj-a.service", "proj-foreign.service", "switchboard.service"])
        self.assertIn(("disable", "--now", "proj-stale.service"), self.calls)
        self.assertIn("SWITCHBOARD_CONFIG=", (sb.UNIT_DIR / "switchboard.service").read_text())


class Registry(Base):
    def test_register_roundtrip(self):
        sb.save_config({"local": [], "remote": [], "page": {"title": "T"}})
        res = sb.register("local", self.local(env={"PORT": "3456"}), start=True)
        self.assertTrue(res["ok"])
        self.assertFalse(res["replaced"])
        self.assertIn(("start", "proj-zz-app.service"), self.calls)
        self.assertTrue((sb.UNIT_DIR / "proj-zz-app.service").exists())
        raw = json.loads(sb.CONFIG.read_text())
        self.assertNotIn("unit", raw["local"][0])                 # default unit not stored
        self.assertEqual(raw["page"], {"title": "T"})               # extra keys preserved
        self.assertTrue(sb.register("local", self.local(port=3457))["replaced"])
        sb.register("remote", {"id": "zz-live", "url": "https://example.com"})
        with self.assertRaisesRegex(sb.Invalid, "already a remote"):
            sb.register("local", self.local(id="zz-live", port=3999))
        sb.unregister("zz-app")
        self.assertFalse((sb.UNIT_DIR / "proj-zz-app.service").exists())
        self.assertEqual([p["id"] for p in sb.load_config()["remote"]], ["zz-live"])
        with self.assertRaisesRegex(sb.Invalid, "no project"):
            sb.unregister("zz-app")

    def test_home_dirs_saved_with_tilde(self):
        home = str(Path.home())
        sb.save_config({"local": [{"id": "a", "name": "a", "dir": home + "/x", "unit": "proj-a.service"}], "remote": []})
        self.assertIn('"dir": "~/x"', sb.CONFIG.read_text())
        self.assertEqual(sb.load_config()["local"][0]["dir"], home + "/x")

    def test_free_ports_skip_used(self):
        cfg = {"local": [{"port": 3000}, {"port": 3002}], "remote": []}
        self.assertEqual(sb.free_ports(cfg)[:3], [3001, 3003, 3004])

    def test_act(self):
        sb.save_config({"local": [{"id": "a", "name": "a", "dir": str(self.dir), "cmd": ["/bin/true"], "port": 1}], "remote": []})
        self.assertEqual(sb.act(sb.load_config(), "a", "pause")[0], 200)
        self.assertIn(("freeze", "proj-a.service"), self.calls)
        self.assertEqual(sb.act(sb.load_config(), "a", "explode")[0], 404)
        self.assertEqual(sb.act(sb.load_config(), "nope", "start")[0], 404)


class Cli(Base):
    def run_cli(self, *argv):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["switchboard", *argv]), contextlib.redirect_stdout(out):
            sb.cli()
        return out.getvalue()

    def test_add_list_remove(self):
        out = json.loads(self.run_cli("add", "local", "zz-cli", "--dir", str(self.dir), "--cmd", "python3 app.py",
                                      "--port", "3460", "--env", "PORT=3460", "--note", "hi"))
        self.assertEqual(out["project"]["env"], {"PORT": "3460"})
        self.run_cli("add", "local", "zz-static", "--dir", str(self.dir), "--static", "--port", "8199")
        self.run_cli("add", "remote", "zz-site", "--url", "https://example.com", "--repo", "o/r", "--host", "GitHub Pages")
        listing = self.run_cli("list")
        self.assertRegex(listing, r"local\s+zz-cli\s+:3460\s+proj-zz-cli.service")
        self.assertRegex(listing, r"remote\s+zz-site\s+https://example.com")
        self.assertEqual(self.run_cli("ports").split()[0], "3000")
        self.assertIn("endpoints", json.loads(self.run_cli("api")))
        self.run_cli("remove", "zz-cli")
        self.assertNotIn("zz-cli", self.run_cli("list"))

    def test_error_exits(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_cli("remove", "zz-missing")
        self.assertIn("no project", str(cm.exception.code))


class Http(Base):
    def setUp(self):
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), sb.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        h = {"Host": f"localhost:{sb.PORT}", **(headers or {})}
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if r.getheader("Content-Type") == "application/json" else data)

    def test_guards(self):
        self.assertEqual(self.req("GET", "/api", headers={"Host": "evil.example:7999"})[0], 403)
        self.assertEqual(self.req("POST", "/api/remote/refresh")[0], 403)
        self.assertEqual(self.req("POST", "/api/remote/refresh", headers={"X-Switchboard": "1"})[0], 200)

    def test_pages(self):
        code, body = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"switchboard", body)
        self.assertEqual(self.req("GET", "/api/page")[1]["title"], "SwItChBoArD")
        self.assertIn("endpoints", self.req("GET", "/api")[1])
        self.assertEqual(self.req("GET", "/nope")[0], 404)

    def test_register_over_http(self):
        h = {"X-Switchboard": "1"}
        code, body = self.req("POST", "/api/projects", {"kind": "local", "project": self.local()}, h)
        self.assertEqual(code, 200, body)
        body = self.req("GET", "/api/projects")[1]
        self.assertEqual([p["id"] for p in body["local"]], ["zz-app"])
        self.assertIn("free_ports", body)
        show = ("Id=proj-zz-app.service\nLoadState=loaded\nActiveState=active\nSubState=running\n"
                "FreezerState=running\nMainPID=12\nMemoryCurrent=1048576\nCPUUsageNSec=5\n"
                "ActiveEnterTimestamp=@1700000000\nUnitFileState=enabled\nNRestarts=0\nResult=success\n")
        with mock.patch.object(sb, "systemctl", return_value=Done(show)):
            st = self.req("GET", "/api/status")[1]["local"][0]
        self.assertEqual((st["active"], st["pid"], st["mem"], st["autostart"]), ("active", 12, 1048576, True))
        self.assertEqual(self.req("POST", "/api/projects", {"kind": "local", "project": {"id": "BAD"}}, h)[0], 400)
        self.assertEqual(self.req("POST", "/api/projects", [1], h)[0], 400)
        self.assertEqual(self.req("POST", "/api/projects/zz-app/remove", None, h)[0], 200)


if __name__ == "__main__":
    unittest.main()
