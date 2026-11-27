#!/usr/bin/env python3
"""okm_tv entrypoint.

    ./main.py           start everything, wire it up, print what to do next + URLs
                        (--no-report: skip the checklist; ../selfhost.py uses this)
    ./main.py status    same report without starting anything
    ./main.py stop      stop the stack
    ./main.py logs [service]   follow logs (Ctrl+C to quit)
"""
import configparser
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
CONFIG = ROOT / "config"
sys.path.insert(0, str(ROOT / "scripts"))
import setup as wiring  # noqa: E402

# Seerr permission bits
AUTO_APPROVE, AUTO_APPROVE_MOVIE, AUTO_APPROVE_TV = 128, 256, 512

BOLD, DIM, GREEN, YELLOW, RED, CYAN, RESET = (
    ("\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[36m", "\033[0m")
    if sys.stdout.isatty() else ("",) * 7
)


def compose(*args, check=True):
    return subprocess.run(["docker", "compose", *args], cwd=ROOT, check=check)


def lan_ip():
    # Asks the OS which interface it would route out of; no packet is sent.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "localhost"


def get_json(url, headers=None):
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    except Exception:
        return None


def wait_for(port, path="/", timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://localhost:{port}{path}", timeout=3)
            return True
        except urllib.error.HTTPError:
            return True  # any HTTP answer means it's up
        except Exception:
            time.sleep(2)
    return False


# ---------------------------------------------------------------- checks
def jellyfin_status():
    info = get_json("http://localhost:8096/System/Info/Public")
    if info is None:
        return None, set()
    paths = set()
    for link in (CONFIG / "jellyfin" / "root" / "default").glob("*/*.mblink"):
        paths.add(link.read_text().strip().rstrip("/"))
    return info.get("StartupWizardCompleted", False), paths


def prowlarr_indexers():
    key = wiring.api_key("prowlarr")
    data = get_json("http://localhost:9696/api/v1/indexer", {"X-Api-Key": key})
    return None if data is None else len(data)


def seerr_status():
    try:
        s = json.loads((CONFIG / "seerr" / "settings.json").read_text())
    except Exception:
        return None
    perms = s.get("main", {}).get("defaultPermissions", 0)
    return {
        "initialized": s.get("public", {}).get("initialized", False),
        "radarr": bool(s.get("radarr")),
        "sonarr": bool(s.get("sonarr")),
        "auto_approve": bool(perms & AUTO_APPROVE)
        or bool(perms & AUTO_APPROVE_MOVIE and perms & AUTO_APPROVE_TV),
    }


# ---------------------------------------------------------------- report
def step(done, title, lines):
    mark = f"{GREEN}✓{RESET}" if done else f"{YELLOW}○{RESET}"
    print(f"  {mark} {BOLD if not done else DIM}{title}{RESET}")
    if not done:
        for line in lines:
            print(f"      {line}")
    return done


def tailscale_report():
    """Remote access via Tailscale (installed on the host, not in the stack)."""
    if not shutil.which("tailscale"):
        return
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        d = json.loads(out)
    except Exception:
        return
    print(f"\n{BOLD}Away from home{RESET}  {DIM}(Tailscale — only devices signed in to your tailnet){RESET}")
    if d.get("BackendState") != "Running":
        url = d.get("AuthURL")
        print(f"  {YELLOW}○{RESET} Not signed in. " + (f"Open {CYAN}{url}{RESET}" if url else f"Run: {BOLD}sudo tailscale up{RESET}"))
        return
    me = d.get("Self") or {}
    host = (me.get("DNSName") or "").rstrip(".")
    addr = next((a for a in me.get("TailscaleIPs") or [] if "." in a), None)
    target = host if host and (d.get("CurrentTailnet") or {}).get("MagicDNSEnabled") else addr
    if not target:
        return
    alt = f"   {DIM}or http://{addr}{RESET}" if addr and addr != target else ""
    print(f"  Watch                 {CYAN}http://{target}{RESET}{alt}")
    print(f"  Request + progress    {CYAN}http://{target}:5055{RESET}")
    print(f"  {DIM}Jellyfin app away from home: use http://{target}:8096 as the server{RESET}")


def report():
    ip = lan_ip()
    keys = {app: wiring.api_key(app) for app in ("radarr", "sonarr")}
    jf_done, jf_paths = jellyfin_status()
    n_idx = prowlarr_indexers()
    seerr = seerr_status() or {}

    print(f"\n{BOLD}okm_tv — setup checklist{RESET}")
    results = [
        step(bool(jf_done), "Jellyfin: create admin account", [
            f"Open {CYAN}http://localhost:8096{RESET} and follow the welcome wizard.",
        ]),
        step({"/data/media/movies", "/data/media/tv"} <= jf_paths, "Jellyfin: add Movies + Shows libraries", [
            "In the wizard (or Dashboard → Libraries → Add Media Library):",
            "  Movies → folder /data/media/movies",
            "  Shows  → folder /data/media/tv",
        ]),
        step(bool(n_idx), f"Prowlarr: add torrent indexers{f' ({n_idx} added)' if n_idx else ''}", [
            f"Open {CYAN}http://localhost:9696{RESET}, set a login, then Indexers → Add Indexer.",
            "They sync to Radarr/Sonarr automatically.",
        ]),
        step(seerr.get("initialized", False), "Seerr: connect to Jellyfin", [
            f"Open {CYAN}http://localhost:5055{RESET}, choose Jellyfin,",
            "host: jellyfin   port: 8096   then sign in with your Jellyfin admin.",
        ]),
        step(seerr.get("radarr", False), "Seerr: add Radarr (movies)", [
            "Settings → Services → Add Radarr Server:",
            f"host: radarr   port: 7878   API key: {keys['radarr']}",
            "Test → pick quality profile + /data/media/movies → tick Default Server.",
        ]),
        step(seerr.get("sonarr", False), "Seerr: add Sonarr (TV)", [
            "Settings → Services → Add Sonarr Server:",
            f"host: sonarr   port: 8989   API key: {keys['sonarr']}",
            "Test → pick quality profile + /data/media/tv → tick Default Server.",
        ]),
        step(seerr.get("auto_approve", False), "Seerr: auto-approve requests", [
            "Settings → Users → Default Permissions → tick Auto-Approve.",
        ]),
    ]
    remaining = results.count(False)

    free_gb = shutil.disk_usage(ROOT / "data").free / 1e9
    if free_gb < 30:
        print(f"\n  {RED}!{RESET} Only {free_gb:.0f} GB free for downloads.")

    name = socket.gethostname().split(".")[0] + ".local"
    print(f"\n{BOLD}Use it{RESET}  {DIM}(any device on this Wi-Fi){RESET}")
    print(f"  Watch (pick profile)  {CYAN}http://{name}{RESET}   {DIM}or http://{ip}{RESET}")
    print(f"  Request + progress    {CYAN}http://{name}:5055{RESET}   {DIM}or http://{ip}:5055"
          f"  (also linked in Jellyfin's side menu){RESET}")
    print(f"  {DIM}Google TV / Android: install the Jellyfin app and use the {ip} address "
          f"(they often can't resolve .local names){RESET}")
    print(f"\n{BOLD}Ad blocking{RESET}  {DIM}(Pi-hole){RESET}")
    print(f"  Set a device's DNS server to {CYAN}{ip}{RESET} to block ads on it and use {CYAN}http://tv.home{RESET}")
    tailscale_report()
    print(f"\n{DIM}  Admin (this laptop only, via localhost): Radarr :7878  Sonarr :8989  Prowlarr :9696  qBittorrent :8080  Pi-hole :8081/admin{RESET}")
    if remaining:
        print(f"\n{YELLOW}{remaining} setup step(s) left.{RESET} Re-run {BOLD}./main.py status{RESET} after doing them.")
    else:
        print(f"\n{GREEN}All set.{RESET} Request something in Seerr and it'll show up in Jellyfin.")
    print()


def tailscale_ip():
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5)
        ip = out.stdout.strip().splitlines()[0] if out.returncode == 0 and out.stdout.strip() else ""
    except (OSError, subprocess.TimeoutExpired):
        ip = ""
    return ip


def write_default_env(env):
    """First run on a new machine: this machine's user, timezone and a fresh Pi-hole password."""
    import secrets
    tz = subprocess.run(["timedatectl", "show", "-p", "Timezone", "--value"],
                        capture_output=True, text=True).stdout.strip() or "UTC"
    env.write_text(f"""PUID={os.getuid()}
PGID={os.getgid()}
TZ={tz}
# Where downloads + the library live. Point this at a big disk (on the Pi: an external drive).
DATA_DIR=./data
CONFIG_DIR=./config
# This machine's address on the home network. ./main.py rewrites it on every start.
LAN_IP=
# Pi-hole admin page password (http://localhost:8081/admin)
PIHOLE_PASSWORD={secrets.token_urlsafe(12)}
TS_IP=
""")
    env.chmod(0o600)


def sync_env_ips(ip):
    """Pi-hole binds its DNS port to LAN_IP (home network) and TS_IP (Tailscale).

    If Tailscale is down, TS_IP becomes an unused loopback address so Docker can
    still bind it and Pi-hole starts anyway.
    """
    values = {"LAN_IP": ip, "TS_IP": tailscale_ip() or "127.0.0.2"}
    env = ROOT / ".env"
    if not env.exists():
        write_default_env(env)
    lines = env.read_text().splitlines()
    new = []
    for line in lines:
        key = line.split("=", 1)[0]
        new.append(f"{key}={values.pop(key)}" if key in values else line)
    new += [f"{k}={v}" for k, v in values.items()]
    if new != lines:
        env.write_text("\n".join(new) + "\n")


def write_jellyfin_web_config(ip):
    """Jellyfin web client config with a sidebar link to Seerr at the current IP.

    Written in place (not replaced) so the container's file bind-mount stays valid.
    """
    base = json.loads((CONFIG / "jellyfin-web.base.json").read_text())
    base["menuLinks"] = [
        {"name": "Request a title", "icon": "add_circle", "url": f"http://{ip}:5055"},
    ]
    target = CONFIG / "jellyfin-web.json"
    new = json.dumps(base, indent=2)
    if not target.exists() or target.read_text() != new:
        with open(target, "w") as f:
            f.write(new)


LOGIN_PATCH = r'''
cd /jellyfin/jellyfin-web || exit 2
tag=okmtv1
copy="session-login.$tag.chunk.js"
f=$(grep -l 'data-haspw' session-login.*.chunk.js 2>/dev/null | grep -v "^$copy$" | head -1)
[ -n "$f" ] || exit 3
if grep -q '"false"==[a-zA-Z_$][a-zA-Z0-9_$]*?' "$f"; then
  sed -i 's/"false"==[a-zA-Z_$][a-zA-Z0-9_$]*?/!0?/' "$f" || exit 4
elif ! grep -q '):!0?[a-zA-Z_$][a-zA-Z0-9_$]*(' "$f"; then
  exit 5   # neither the original nor the patched pattern: login page changed
fi
# Browsers cache scripts for a long time, so serve the patched script under a new
# name and point the (never-cached) index.html at a fresh runtime that knows it.
h=$(echo "$f" | sed 's/^session-login\.\(.*\)\.chunk\.js$/\1/')
cp "$f" "$copy" || exit 6
sed -i "s/$h/$tag/g" runtime.bundle.js
sed -i "s/runtime\.bundle\.js?[0-9a-zA-Z]*/runtime.bundle.js?$tag/g" index.html
grep -q "$tag" runtime.bundle.js && grep -q "runtime.bundle.js?$tag" index.html || exit 7
'''


# What a new qBittorrent gets wrong for this stack. Its WebUI wants a login (with a random
# password printed to its log), which Radarr/Sonarr don't have, and it saves into /downloads,
# a folder they can't see. Its WebUI port only listens on 127.0.0.1 and the Docker networks
# (172.16.0.0/12), so skipping the login there is no wider than the port itself.
QBITTORRENT = {
    "BitTorrent": {"Session\\DefaultSavePath": "/data/torrents"},
    "WebUI": {"AuthSubnetWhitelist": "172.16.0.0/12", "AuthSubnetWhitelistEnabled": "true",
              "LocalHostAuth": "false"},
}


def configure_qbittorrent():
    conf = CONFIG / "qbittorrent" / "qBittorrent" / "qBittorrent.conf"
    for _ in range(30):  # written on qBittorrent's first start
        if conf.exists():
            break
        time.sleep(1)
    else:
        print(f"{YELLOW}qBittorrent hasn't written {conf} yet; Radarr/Sonarr may not reach it.{RESET}")
        return

    def load():
        c = configparser.ConfigParser(interpolation=None, strict=False)
        c.optionxform = str  # keep key case: qBittorrent's keys are case-sensitive
        c.read(conf)
        return c

    if all(load().get(sec, key, fallback=None) == val for sec, d in QBITTORRENT.items() for key, val in d.items()):
        return
    print("Setting up qBittorrent for Radarr/Sonarr…")
    compose("stop", "qbittorrent")  # it rewrites its config on exit, so edit only while it's stopped
    c = load()
    for sec, d in QBITTORRENT.items():
        if not c.has_section(sec):
            c.add_section(sec)
        for key, val in d.items():
            c.set(sec, key, val)
    with open(conf, "w") as f:
        c.write(f, space_around_delimiters=False)
    compose("start", "qbittorrent")
    if not wait_for(8080):
        sys.exit(f"{RED}qBittorrent didn't come back on :8080. Check: ./main.py logs qbittorrent{RESET}")


def patch_jellyfin_login():
    """One-click profile tiles.

    Jellyfin 12 always reports HasPassword=true to the login screen, so tapping a
    tile opens the password form even for passwordless users. This makes a tile
    tap sign in with an empty password instead. Accounts with a password
    (keep them hidden from the login screen) use "Manual Login".
    Re-applied on every start because recreating the container restores the file.
    """
    r = subprocess.run(["docker", "compose", "exec", "-T", "-u", "0", "jellyfin", "sh", "-c", LOGIN_PATCH],
                       cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"{YELLOW}Couldn't apply the one-click login patch (Jellyfin's login page changed?). "
              f"Profile tiles will ask for a password.{RESET}")


# ---------------------------------------------------------------- commands
def start():
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        sys.exit(f"{RED}Docker isn't running (or you lack permission). Start it and retry.{RESET}")
    # Create every bind-mounted folder ourselves. If one is missing, Docker creates it
    # owned by root and the service (running as our uid) crash-loops on "permission denied".
    dirs = ["data", "data/torrents", "data/media", "data/media/movies", "data/media/tv", "config"] + [
        f"config/{d}" for d in ("jellyfin", "jellyfin-cache", "seerr", "radarr", "sonarr", "prowlarr", "qbittorrent", "pihole")]
    for d in dirs:
        (ROOT / d).mkdir(parents=True, exist_ok=True)
    root_owned = [d for d in dirs if (ROOT / d).stat().st_uid != os.getuid()]
    if root_owned:
        print(f"{YELLOW}Fixing ownership of: {', '.join(root_owned)}{RESET}")
        subprocess.run(["docker", "run", "--rm", "-u", "0", "--entrypoint", "chown",
                        *[a for d in root_owned for a in ("-v", f"{ROOT / d}:/fix/{d.replace('/', '_')}")],
                        "jellyfin/jellyfin:latest", "-R", f"{os.getuid()}:{os.getgid()}",
                        *[f"/fix/{d.replace('/', '_')}" for d in root_owned]], check=True)
    ip = lan_ip()
    sync_env_ips(ip)
    write_jellyfin_web_config(ip)
    # Shared with ../notify so Seerr/Radarr/Sonarr can reach ntfy for phone notifications.
    if subprocess.run(["docker", "network", "inspect", "selfhost"], capture_output=True).returncode != 0:
        subprocess.run(["docker", "network", "create", "selfhost"], capture_output=True, check=True)
    print("Starting containers…")
    compose("up", "-d")
    print("Waiting for services…")
    for name, port in [("Jellyfin", 8096), ("Seerr", 5055), ("Radarr", 7878),
                       ("Sonarr", 8989), ("Prowlarr", 9696), ("qBittorrent", 8080)]:
        if not wait_for(port):
            sys.exit(f"{RED}{name} didn't come up on :{port}. Check: ./main.py logs{RESET}")
    print("Wiring services together…")
    configure_qbittorrent()
    wiring.main(quiet=True)
    patch_jellyfin_login()
    if "--no-report" not in sys.argv:
        report()


def main():
    sys.stdout.reconfigure(line_buffering=True)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cmd = args[0] if args else "start"
    if cmd == "start":
        start()
    elif cmd == "status":
        if not wait_for(8096, timeout=3):
            sys.exit("Stack isn't running. Start it with: ./main.py")
        report()
    elif cmd == "stop":
        compose("stop")
    elif cmd == "logs":
        try:
            compose("logs", "-f", "--tail", "100", *sys.argv[2:], check=False)
        except KeyboardInterrupt:
            pass
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
