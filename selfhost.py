#!/usr/bin/env python3
"""One entrypoint for everything hosted on this machine.

    ./selfhost.py up [app…]       start apps (all by default) and print where to reach them
    ./selfhost.py down [app…]     stop apps (all by default)
    ./selfhost.py restart [app…]
    ./selfhost.py status          what's running + URLs, without changing anything
    ./selfhost.py logs <app>      follow an app's logs (Ctrl+C to quit)
    ./selfhost.py test            send a test notification to every topic
    ./selfhost.py check           run the alert checks once (a timer does this every 15 min)

Apps: ntfy (notifications), tv (okm_tv stack), budget, chalk, materialious (ad-free YouTube), sunshine.

Docker apps restart on their own after a reboot. budget and chalk run as systemd user
services, so they do too (with "linger" on, even before you log in). Tailscale Serve
puts budget, chalk, ntfy and materialious on your tailnet over HTTPS without opening them to the LAN.
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
STATE = ROOT / ".state"
UNITS = pathlib.Path.home() / ".config" / "systemd" / "user"
sys.path.insert(0, str(ROOT / "notify"))
import push  # noqa: E402
import secrets  # noqa: E402

BOLD, DIM, GREEN, YELLOW, RED, CYAN, RESET = (
    ("\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[36m", "\033[0m")
    if sys.stdout.isatty() else ("",) * 7
)

# kind: "docker" (compose project), "okm_tv" (its own main.py), "unit" (systemd user service)
APPS = {
    "ntfy": {"kind": "docker", "dir": ROOT / "notify", "health": "http://127.0.0.1:2586/v1/health",
             "serve": (8443, 2586), "about": "phone notifications"},
    "tv": {"kind": "okm_tv", "dir": ROOT / "okm_tv", "health": "http://127.0.0.1:8096/health",
           "about": "Jellyfin + Seerr"},
    "budget": {"kind": "unit", "unit": "selfhost-budget.service", "health": "http://127.0.0.1:5000/api/config",
               "serve": (443, 5000), "about": "budget dashboard",
               "dir": ROOT / "budget", "exec": f"{ROOT / 'budget/.venv/bin/python'} src/app.py"},
    "chalk": {"kind": "unit", "unit": "selfhost-chalk.service", "health": "http://127.0.0.1:8787/api/profiles",
              "serve": (10000, 8787), "about": "training log",
              "dir": ROOT / "workout-tracker", "exec": f"{sys.executable} server.py"},
    "materialious": {"kind": "docker", "dir": ROOT / "materialious", "health": "http://127.0.0.1:3000/",
                     "serve": (8300, 3000), "about": "ad-free YouTube"},
    "sunshine": {"kind": "unit", "unit": "sunshine.service", "port": 47990, "graphical": True,
                 "about": "game streaming (Moonlight)",
                 "dir": ROOT / "sunshine", "exec": str(ROOT / "sunshine" / "sunshine.AppImage")},
}
CHECK_UNIT = "selfhost-check"
TOPICS = ["budget", "tv", "chalk"]


# ---------------------------------------------------------------- helpers
def run(*cmd, cwd=None, check=False, quiet=True, timeout=None):
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, timeout=timeout,
                          capture_output=quiet)


def systemctl(*args):
    return run("systemctl", "--user", *args)


def healthy(app):
    a = APPS[app]
    if "health" in a:
        try:
            urllib.request.urlopen(a["health"], timeout=4)
            return True
        except urllib.error.HTTPError:
            return True  # it answered
        except Exception:
            return False
    with socket.socket() as s:
        s.settimeout(2)
        return s.connect_ex(("127.0.0.1", a["port"])) == 0


def tailnet():
    """(MagicDNS name like okmtv.tail1234.ts.net, short name) or (None, None)."""
    try:
        d = json.loads(run("tailscale", "status", "--json", timeout=10).stdout)
    except Exception:
        return None, None
    if d.get("BackendState") != "Running":
        return None, None
    host = ((d.get("Self") or {}).get("DNSName") or "").rstrip(".")
    return (host or None), (host.split(".")[0] if host else None)


def https_url(app):
    host, _ = tailnet()
    port = APPS[app].get("serve", (None,))[0]
    if not host or not port:
        return None
    return f"https://{host}" + ("" if port == 443 else f":{port}")


def stopped():
    try:
        return set(json.loads((STATE / "stopped.json").read_text()))
    except (OSError, ValueError):
        return set()


def set_stopped(names, on):
    s = (stopped() | set(names)) if on else (stopped() - set(names))
    STATE.mkdir(exist_ok=True)
    (STATE / "stopped.json").write_text(json.dumps(sorted(s)))


def ensure_network():
    if run("docker", "network", "inspect", "selfhost").returncode != 0:
        run("docker", "network", "create", "selfhost", check=True)


def timezone():
    for line in (ROOT / "okm_tv" / ".env").read_text().splitlines() if (ROOT / "okm_tv" / ".env").exists() else []:
        if line.startswith("TZ="):
            return line[3:]
    return run("timedatectl", "show", "-p", "Timezone", "--value").stdout.strip() or "UTC"


# ---------------------------------------------------------------- systemd units
def unit_text(app):
    a = APPS[app]
    if a.get("graphical"):
        # Needs your desktop session (screen capture + virtual mouse/keyboard), so it starts
        # when you log in rather than at boot. ./setup.sh --autologin covers reboots.
        return f"""# Written by {ROOT / 'selfhost.py'}; edits are overwritten on `up`.
[Unit]
Description=self_host: {app} ({a['about']})
StartLimitIntervalSec=500
StartLimitBurst=5
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecStart={a['exec']}
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=graphical-session.target
"""
    return f"""# Written by {ROOT / 'selfhost.py'}; edits are overwritten on `up`.
[Unit]
Description=self_host: {app} ({a['about']})
After=network-online.target

[Service]
WorkingDirectory={a['dir']}
ExecStart={a['exec']}
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


CHECK_SERVICE = f"""# Written by {ROOT / 'selfhost.py'}.
[Unit]
Description=self_host: alert checks (budget, chalk, tv)

[Service]
Type=oneshot
ExecStart={sys.executable} {ROOT / 'selfhost.py'} check
"""
CHECK_TIMER = """[Unit]
Description=self_host: run alert checks every 15 minutes

[Timer]
OnCalendar=*:0/15
Persistent=true

[Install]
WantedBy=timers.target
"""


def write_unit(name, text):
    """Returns True if the file changed."""
    UNITS.mkdir(parents=True, exist_ok=True)
    path = UNITS / name
    if path.exists() and path.read_text() == text:
        return False
    path.write_text(text)
    return True


def install_units():
    changed = {app for app in APPS if APPS[app]["kind"] == "unit"
               and write_unit(APPS[app]["unit"], unit_text(app))}
    timer = write_unit(f"{CHECK_UNIT}.service", CHECK_SERVICE) | write_unit(f"{CHECK_UNIT}.timer", CHECK_TIMER)
    if changed or timer:
        systemctl("daemon-reload")
    systemctl("enable", "--now", f"{CHECK_UNIT}.timer")
    return changed


# ---------------------------------------------------------------- tailscale serve
def serve(app):
    """Map tailnet HTTPS port -> local port. Returns None if fine, else a message."""
    https, local = APPS[app]["serve"]
    try:
        r = run("tailscale", "serve", "--bg", f"--https={https}", f"http://127.0.0.1:{local}", timeout=15)
        out = (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        r = None
    if r is not None and r.returncode == 0:
        return None
    if "not enabled" in out:
        link = next((w for w in out.split() if w.startswith("https://login.tailscale.com")), "the Tailscale admin console")
        return f"Tailscale Serve isn't enabled on your tailnet yet. Enable it (and HTTPS) here, then re-run up:\n      {CYAN}{link}{RESET}"
    if "Access denied" in out or "access denied" in out:
        return f"Tailscale needs permission once: {BOLD}sudo tailscale set --operator=$USER{RESET}, then re-run up."
    return f"tailscale serve failed: {out.strip()[:300]}"


def serve_ports():
    try:
        d = json.loads(run("tailscale", "serve", "status", "--json", timeout=10).stdout or "{}")
    except Exception:
        return set()
    return {int(p) for p in (d.get("TCP") or {})}


# ---------------------------------------------------------------- start / stop
def start(app, units_changed):
    a = APPS[app]
    if a["kind"] == "docker":
        ensure_network()
        (a["dir"] / "cache").mkdir(exist_ok=True)
        host, _ = tailnet()
        env = {"PUID": os.getuid(), "PGID": os.getgid(), "TZ": timezone(),
               "NTFY_BASE_URL": f"https://{host}:{a['serve'][0]}" if host else "http://127.0.0.1:2586"}
        if app == "materialious":
            env["COOKIE_SECRET"] = made_once(a["dir"] / ".cookie_secret", 32)
        (a["dir"] / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        run("docker", "compose", "up", "-d", "--quiet-pull", cwd=a["dir"], check=True, quiet=False)
        for _ in range(30):
            if healthy(app):
                break
            time.sleep(1)
    elif a["kind"] == "okm_tv":
        r = run(sys.executable, "main.py", "start", "--no-report", cwd=a["dir"], quiet=False)
        if r.returncode != 0:
            print(f"{RED}tv: okm_tv/main.py failed; see above.{RESET}")
    else:
        missing = not_ready(app)
        if missing:
            print(f"{YELLOW}{app}: skipped. {missing}{RESET}")
            return
        if not healthy(app) and port_busy(app):
            print(f"{YELLOW}{app}: something else is already using its port. If it's a copy you started by hand, "
                  f"stop it and run ./selfhost.py up {app}.{RESET}")
            return
        systemctl("enable", a["unit"])
        if a.get("graphical") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            return  # no desktop session here (e.g. over SSH); it starts at your next login
        systemctl("restart" if app in units_changed else "start", a["unit"])


def not_ready(app):
    """Why an app can't start yet (something only you can supply), or None."""
    if app == "budget":
        env = ROOT / "budget" / ".env"
        keys = dict(line.split("=", 1) for line in env.read_text().splitlines()
                    if "=" in line and not line.startswith("#")) if env.exists() else {}
        if not keys.get("PLAID_CLIENT_ID", "").strip() or not keys.get("PLAID_SECRET", "").strip():
            return "Add your Plaid keys to budget/.env (see budget/.env.example), then: ./selfhost.py up budget"
    if app == "sunshine" and not pathlib.Path(APPS[app]["exec"]).exists():
        return "sunshine/sunshine.AppImage is missing. Run ./setup.sh to download it."
    return None


def made_once(path, nbytes):
    """A random secret, generated the first time and kept in `path` after that."""
    if not path.exists():
        path.write_text(secrets.token_hex(nbytes))
        path.chmod(0o600)
    return path.read_text().strip()


def port_busy(app):
    a = APPS[app]
    port = a.get("port") or int(a["health"].split(":")[2].split("/")[0])
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def stop(app):
    a = APPS[app]
    if a["kind"] == "docker":
        run("docker", "compose", "stop", cwd=a["dir"], quiet=False)
    elif a["kind"] == "okm_tv":
        run(sys.executable, "main.py", "stop", cwd=a["dir"], quiet=False)
    else:
        systemctl("stop", a["unit"])


def pick(names):
    bad = [n for n in names if n not in APPS]
    if bad:
        sys.exit(f"Unknown app: {', '.join(bad)}. Apps: {', '.join(APPS)}")
    return names or list(APPS)


def cmd_up(names):
    if run("docker", "info").returncode != 0:
        sys.exit(f"{RED}Docker isn't running (or you lack permission). Start it and retry.{RESET}")
    apps = pick(names)
    set_stopped(apps, False)
    changed = install_units()
    # ntfy first, so okm_tv's setup can point Seerr/Radarr/Sonarr at it.
    for app in sorted(apps, key=lambda a: a != "ntfy"):
        print(f"{BOLD}▸ {app}{RESET}")
        start(app, changed)
    problems = []
    for app in apps:
        if "serve" in APPS[app]:
            msg = serve(app)
            if msg and msg not in problems:
                problems.append(msg)
    if run("loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger", "--value").stdout.strip() != "yes":
        if run("loginctl", "enable-linger").returncode != 0:
            problems.append(f"To keep budget/chalk running while logged out: {BOLD}sudo loginctl enable-linger $USER{RESET}")
    time.sleep(2)
    cmd_status(problems)


def cmd_down(names):
    apps = pick(names)
    for app in apps:
        print(f"{BOLD}▸ stopping {app}{RESET}")
        stop(app)
    set_stopped(apps, True)
    if set(apps) == set(APPS):
        systemctl("stop", f"{CHECK_UNIT}.timer")


def cmd_status(problems=()):
    host, short = tailnet()
    served = serve_ports() if host else set()
    print(f"\n{BOLD}self_host{RESET}   {DIM}tailnet: {host or 'Tailscale not connected'}{RESET}\n")
    for app, a in APPS.items():
        up = healthy(app)
        mark = f"{GREEN}●{RESET}" if up else (f"{DIM}○{RESET}" if app in stopped() else f"{RED}●{RESET}")
        print(f"  {mark} {BOLD}{app:13}{RESET}{DIM}{a['about']}{RESET}")
        urls = []
        if "serve" in a and host:
            port = a["serve"][0]
            if port in served:
                urls.append(https_url(app))
            else:
                urls.append(f"{DIM}(tailnet HTTPS not set up yet){RESET}")
        if app == "tv" and short:
            urls += [f"http://{short}  {DIM}watch{RESET}", f"http://{short}:5055  {DIM}request{RESET}"]
        if app == "chalk" and short:
            urls.append(f"http://{short}:8787")
        if app == "sunshine":
            urls.append(f"https://localhost:47990  {DIM}admin; Moonlight pairs with {short or 'this machine'}{RESET}")
        if app == "budget":
            urls.append(f"http://127.0.0.1:5000  {DIM}this machine{RESET}")
        for u in urls:
            print(f"      {CYAN}{u}{RESET}")
    if "ntfy" in APPS and host and APPS["ntfy"]["serve"][0] in served:
        print(f"\n{BOLD}Notifications on your phone{RESET}  {DIM}(once){RESET}")
        print(f"  1. Install the ntfy app. Settings → Default server → {CYAN}{https_url('ntfy')}{RESET}")
        print(f"  2. Subscribe to: {', '.join(BOLD + t + RESET for t in TOPICS)}")
        print(f"  3. Run {BOLD}./selfhost.py test{RESET} to check each one arrives.")
    for p in problems:
        print(f"\n  {YELLOW}!{RESET} {p}")
    print()


def cmd_logs(names):
    if len(names) != 1:
        sys.exit("Usage: ./selfhost.py logs <app>")
    a = APPS[pick(names)[0]]
    try:
        if a["kind"] == "unit":
            subprocess.run(["journalctl", "--user", "-u", a["unit"], "-f", "-n", "100"])
        else:
            subprocess.run(["docker", "compose", "logs", "-f", "--tail", "100"], cwd=a["dir"])
    except KeyboardInterrupt:
        pass


def cmd_test(_):
    if not healthy("ntfy"):
        sys.exit("ntfy isn't running. Start it with: ./selfhost.py up ntfy")
    for t in TOPICS:
        ok = push.send(t, f"Test from self_host. Alerts on '{t}' will look like this.", title=f"{t}: test",
                       tags=["white_check_mark"])
        print(f"  {GREEN + '✓' if ok else RED + '✗'}{RESET} {t}")


# ---------------------------------------------------------------- alert checks
def cmd_check(_):
    """Each app's own alert script. The only alerts: budget paychecks, Chalk morning
    weigh-in, tv downloads that failed (finished ones come straight from Radarr/Sonarr)."""
    if not healthy("ntfy"):
        return  # nothing could be delivered anyway
    env = {**os.environ}
    if tailnet()[0]:
        env["BUDGET_URL"] = https_url("budget")
        env["CHALK_URL"] = https_url("chalk")
    off = stopped()
    if "chalk" not in off:
        subprocess.run([sys.executable, "-I", "alerts.py"], cwd=ROOT / "workout-tracker", env=env)
    if "budget" not in off and healthy("budget"):
        subprocess.run([sys.executable, "-I", "src/alerts.py"], cwd=ROOT / "budget", env=env)
    if "tv" not in off and healthy("tv"):
        subprocess.run([sys.executable, "-I", "scripts/alerts.py"], cwd=ROOT / "okm_tv", env=env)


COMMANDS = {"up": cmd_up, "down": cmd_down, "status": lambda _: cmd_status(), "logs": cmd_logs,
            "test": cmd_test, "check": cmd_check,
            "restart": lambda n: (cmd_down(n), cmd_up(n))}


def main():
    sys.stdout.reconfigure(line_buffering=True)
    cmd, *names = sys.argv[1:] or ["status"]
    if cmd not in COMMANDS:
        print(__doc__)
        sys.exit(1)
    COMMANDS[cmd](names)


if __name__ == "__main__":
    main()
