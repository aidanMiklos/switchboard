# switchboard — notes for Claude

The owner's dashboard for every project they host (http://localhost:7000, runs as `switchboard.service`).
Read README.md first. To *add an app* you don't need to touch this code: use `switchboard add …` (see
`~/.claude/CLAUDE.md` or `switchboard api`).

- One file, `switchboard.py`, Python standard library only; the page is `index.html` (plain HTML/CSS/JS, 1990s look on
  purpose; keep it). After server changes: `systemctl --user restart switchboard`, then `curl -s localhost:7000/api`.
- `projects.json` is the source of truth (git-ignored; `projects.example.json` shows the format), written one entry
  per line by `save_config`. `install()` generates `proj-<id>.service` files marked `# managed by switchboard` and
  deletes marked units no longer listed; it never touches units it didn't write (entries with `"unit"` are only
  referenced). The page title and footer links come from the optional `"page"` object.
- No personal paths or project names in tracked files; derive paths from `$HOME`/XDG.
- Security: binds 127.0.0.1, rejects other Host headers, and every POST needs `X-Switchboard: 1`. Registering runs
  arbitrary commands as the owner, so keep those checks.
- Testing: `python3 -m unittest discover -s tests` (no systemd needed). On the live dashboard, register throwaway
  projects with a `zz-` id and remove them afterwards; don't start/stop the owner's projects without saying so
  (some hold live data).
