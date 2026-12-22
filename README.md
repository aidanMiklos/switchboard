# switchboard

[![tests](https://github.com/aidanMiklos/switchboard/actions/workflows/tests.yml/badge.svg)](https://github.com/aidanMiklos/switchboard/actions/workflows/tests.yml)

One page for every server you run on your own Linux machine, plus the sites you host online.
Start, pause, restart and stop them, see CPU, memory, uptime and logs, and check that your live sites answer.
One Python file, standard library only, no database, and a page that looks like 1998 on purpose.

![switchboard dashboard showing local servers and online sites](docs/screenshot.png)

- **Local projects** are systemd user units (`proj-<id>.service`, or any unit you already have).
  They restart on crash and log to the journal whether or not the dashboard is running.
  Pause uses the cgroup freezer (`systemctl --user freeze`): memory is kept and Resume is instant.
- **Online projects** get an HTTP check every 60 s, and (with the [`gh`](https://cli.github.com/) CLI logged in)
  the last GitHub push and GitHub Pages build status every 5 min.
- **Registering** is one command or one HTTP POST, so scripts and coding agents can add the apps they make.

## Install

Needs Linux with systemd (user session) and Python 3.11+ (CI tests 3.11 and 3.14).

    git clone https://github.com/aidanMiklos/switchboard ~/Projects/switchboard
    ln -s ~/Projects/switchboard/switchboard.py ~/.local/bin/switchboard
    switchboard install                          # writes ~/.config/systemd/user/switchboard.service
    systemctl --user enable --now switchboard    # dashboard on http://localhost:7000

Want to look first? `python3 scripts/demo.py` serves the dashboard on fake data at http://localhost:7099
(no systemd, nothing written). The screenshot above is that demo, taken with
`chrome-headless-shell --window-size=1100,760 --virtual-time-budget=5000 --screenshot=docs/screenshot.png http://localhost:7099/`.

### Where things live

| what | where |
| --- | --- |
| registry | `$SWITCHBOARD_CONFIG`, else `projects.json` next to `switchboard.py` if present, else `$XDG_CONFIG_HOME/switchboard/projects.json` (`~/.config/switchboard/projects.json`) |
| units | `$XDG_CONFIG_HOME/systemd/user/` (override with `$SWITCHBOARD_UNIT_DIR`) |
| port | 7000 (override with `$SWITCHBOARD_PORT`) |

See [`projects.example.json`](projects.example.json) for every kind of entry.

## CLI

    switchboard ports                                    # suggest free ports
    switchboard add local my-app --dir ~/Projects/my-app --cmd 'node server.js' \
        --port 3005 --env PORT=3005 --name "My app" --note "one line" --start
    switchboard add local my-site --dir ~/Projects/my-site --static --port 8105   # plain folder of HTML
    switchboard add local db --unit postgresql.service --dir ~ --port 5432          # show a unit you already have
    switchboard add remote my-site-live --url https://example.com --repo you/my-site --host "GitHub Pages"
    switchboard remove my-app                            # stops it and deletes its unit
    switchboard list
    switchboard install                                  # rewrite units after editing projects.json by hand
    switchboard api                                      # print the HTTP API description

The command must stay in the foreground (no daemonizing). `--autostart` starts it at login.
Units keep working without the dashboard: `systemctl --user start proj-my-app`, `journalctl --user -u proj-my-app -f`.

## HTTP API

`curl localhost:7000/api` describes it. Every POST needs the header `X-Switchboard: 1`.

| | |
| --- | --- |
| `GET /api/projects` | the registry plus `free_ports` |
| `GET /api/status` | live state of every project |
| `GET /api/page` | dashboard title and footer links |
| `POST /api/projects` | add or replace: `{"kind": "local"\|"remote", "project": {...}, "start": true, "autostart": false}` |
| `POST /api/projects/<id>/remove` | unregister |
| `POST /api/local/<id>/<action>` | `start`, `stop`, `restart`, `pause`, `resume`, `autostart-on`, `autostart-off` |
| `GET /api/local/<id>/logs?n=200` | journal lines |
| `POST /api/remote/refresh` | re-check online projects now |

    curl -X POST localhost:7000/api/projects -H 'X-Switchboard: 1' \
      -d '{"kind":"local","start":true,"project":{"id":"my-app","dir":"'"$HOME"'/Projects/my-app","cmd":"node server.js","env":{"PORT":"3005"},"port":3005}}'

**Local entry**: `id`, `dir`, `port`, and `cmd` (list or string, first word resolved to an absolute path)
or `"static": true` (serves `dir` with Python's http.server) or `"unit"` (an existing user unit); optional `name`, `env`, `note`.
**Remote entry**: `id`, `url`; optional `name`, `repo` (owner/name on GitHub), `host`, `note`.
**Page** (optional, top level): `{"title": "...", "links": [{"label", "sub", "url"}], "webring": {"name", "prev", "next"}}`.

## Security

Registering a project runs an arbitrary command as you, so the dashboard only listens on 127.0.0.1,
refuses requests whose `Host` isn't localhost (DNS rebinding), and requires the `X-Switchboard: 1` header on
every POST (a custom header forces a CORS preflight, which it never answers, so other websites can't press buttons).
switchboard only rewrites or deletes unit files that carry its `# managed by switchboard` marker.

## Tests

    python3 -m unittest discover -s tests

They fake `systemctl` and use a temp folder, so they run anywhere (CI runs them on every push).

## Aidan's notes

I run this on my Arch laptop for everything I host: dev servers, static sites, a database, bots, plus my
VPS and GitHub Pages sites in the bottom window. It's linked from my start page, and my coding agents are
told (in `~/.claude/CLAUDE.md`) to register anything that listens on a port with `switchboard add` instead
of leaving it in a terminal, so nothing ends up orphaned in tmux. `projects.json` sits next to the script
and is git-ignored. `CLAUDE.md` in this repo is the note for agents that change switchboard itself.

## License

[MIT](LICENSE)
