#!/usr/bin/env bash
# Set up self_host on a fresh Ubuntu/Debian desktop, then start everything.
#
#   ./setup.sh               install what's missing, then ./selfhost.py up
#   ./setup.sh --autologin   also log in automatically at boot and lock the screen right
#                            away, so Moonlight can reach the machine after a reboot
#
# Safe to re-run: every step checks first and skips itself if it's already done.
# Asks for your sudo password once. Things only you can do (sign-ins, pairing) are
# listed at the end.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
ROOT=$PWD

SUNSHINE_VERSION=2026.914.233613
declare -A SUNSHINE_SHA256=(
  [x86_64]=6f80297a853bcf8cda114ff131b5c0a8c9a4d96a2a9c3dee1f04c39c54206846
  [aarch64]=d352134d9e6161ac1e3d7d1699fb0e5eff0a3460eee4d5cc131d52b04cb91152
)

AUTOLOGIN=0
for arg in "$@"; do
  case $arg in
    --autologin) AUTOLOGIN=1 ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $arg (try --help)"; exit 1 ;;
  esac
done

if [ -t 1 ]; then B=$'\e[1m' D=$'\e[2m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' C=$'\e[36m' N=$'\e[0m'
else B='' D='' G='' Y='' R='' C='' N=''; fi
step() { echo "${B}▸ $*${N}"; }
ok()   { echo "  ${G}✓${N} $*"; }
note() { echo "  ${Y}!${N} $*"; }
die()  { echo "${R}$*${N}" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

[ "$(id -u)" -ne 0 ] || die "Run this as your normal user, not with sudo. It asks for sudo when it needs it."
. /etc/os-release
[[ " ${ID:-} ${ID_LIKE:-} " == *" debian "* || ${ID:-} == ubuntu ]] || die "This script supports Ubuntu/Debian only (found $PRETTY_NAME)."
ARCH=$(uname -m)
[ -n "${SUNSHINE_SHA256[$ARCH]:-}" ] || die "Unsupported CPU architecture: $ARCH"

echo "${B}self_host setup${N}  ${D}$ROOT${N}"
sudo -v || die "Needs sudo to install packages."
# Keep sudo alive for the whole run (Docker and Tailscale installs can take a while).
while true; do sudo -n true; sleep 50; kill -0 "$$" 2>/dev/null || exit; done 2>/dev/null &
trap 'kill $! 2>/dev/null' EXIT

# ------------------------------------------------------------------ packages
step "System packages"
fuse=libfuse2; apt-cache show libfuse2t64 >/dev/null 2>&1 && fuse=libfuse2t64   # Ubuntu 24.04+
missing=()
for p in curl ca-certificates git python3 "$fuse"; do
  dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
done
if [ ${#missing[@]} -gt 0 ]; then
  echo "  Installing: ${missing[*]}"
  sudo apt-get update
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
fi
ok "curl, git, python3, $fuse"
PY=/usr/bin/python3   # the system Python, not whatever venv this terminal has active

# ------------------------------------------------------------------ docker
step "Docker"
if ! have docker; then
  curl -fsSL https://get.docker.com | sudo sh
fi
sudo systemctl enable --now docker >/dev/null 2>&1 || true
sudo docker info >/dev/null 2>&1 || die "Docker is installed but won't start. See: sudo systemctl status docker"
if [[ " $(id -nG "$USER") " != *" docker "* ]]; then
  sudo usermod -aG docker "$USER"
fi
# `id -nG` with no name is this login session. Joining the group only takes effect at the
# next login, so until then everything that talks to Docker runs under `sg docker`.
NEW_GROUP=0
[[ " $(id -nG) " == *" docker "* ]] || NEW_GROUP=1
ok "$(docker --version 2>/dev/null || sudo docker --version)"

# ------------------------------------------------------------------ tailscale
step "Tailscale"
if ! have tailscale; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
ts_state() { tailscale status --json 2>/dev/null | $PY -c 'import json,sys; print(json.load(sys.stdin).get("BackendState",""))' 2>/dev/null || true; }
if [ "$(ts_state)" != "Running" ]; then
  echo "  Sign in to your tailnet: open the link below in a browser. Setup carries on once you have."
  sudo tailscale up --operator="$USER"
fi
# --operator lets ./selfhost.py run `tailscale serve` without sudo.
prefs=$(tailscale debug prefs 2>/dev/null || true)
if [[ $prefs != *"\"OperatorUser\": \"$USER\""* ]]; then
  sudo tailscale set --operator="$USER"
fi
ok "signed in as $(tailscale status --json | $PY -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"

# ------------------------------------------------------------------ budget (python deps)
step "Budget app (Python environment)"
export PATH="$HOME/.local/bin:$PATH"
if ! have uv; then
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
fi
[ -x budget/.venv/bin/python ] || uv venv -q --python 3.13 budget/.venv
uv pip install -q -p budget/.venv/bin/python -r budget/requirements.txt
ok "budget/.venv"

[ -f budget/budget.yaml ] || cp budget/budget.example.yaml budget/budget.yaml
if [ ! -f budget/.env ]; then
  cp budget/.env.example budget/.env
  chmod 600 budget/.env
fi
if ! grep -qE '^PLAID_CLIENT_ID=.+' budget/.env && [ -t 0 ]; then
  echo "  The budget dashboard needs Plaid API keys (dashboard.plaid.com → Developers → Keys)."
  read -rp "  Plaid client ID (Enter to skip for now): " pid
  if [ -n "$pid" ]; then
    read -rsp "  Plaid secret: " psecret; echo
    read -rp "  Environment, sandbox or production [sandbox]: " penv
    read -rp "  Names shown on the connect page, comma-separated [Me,Partner]: " people
    sed -i -e "s|^PLAID_CLIENT_ID=.*|PLAID_CLIENT_ID=$pid|" \
           -e "s|^PLAID_SECRET=.*|PLAID_SECRET=$psecret|" \
           -e "s|^PLAID_ENV=.*|PLAID_ENV=${penv:-sandbox}|" \
           -e "s|^PEOPLE=.*|PEOPLE=${people:-Me,Partner}|" budget/.env
  fi
fi

# ------------------------------------------------------------------ systemd
step "Keep services running while logged out"
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]; then
  sudo loginctl enable-linger "$USER"
fi
ok "linger on"

# ------------------------------------------------------------------ sunshine
step "Sunshine (stream this desktop to Moonlight)"
mkdir -p sunshine   # git does not keep the empty folder
app=sunshine/sunshine.AppImage
want=${SUNSHINE_SHA256[$ARCH]}
if [ ! -f "$app" ] || [ "$(sha256sum "$app" | cut -d' ' -f1)" != "$want" ]; then
  url="https://github.com/SunshineStream/Sunshine/releases/download/v$SUNSHINE_VERSION/Sunshine_${SUNSHINE_VERSION}_$ARCH.AppImage"
  curl -fL --progress-bar -o "$app.part" "$url"
  [ "$(sha256sum "$app.part" | cut -d' ' -f1)" = "$want" ] || { rm -f "$app.part"; die "Sunshine download didn't match its checksum."; }
  mv "$app.part" "$app"
fi
chmod +x "$app"
ok "Sunshine $SUNSHINE_VERSION"

# Moonlight's mouse, keyboard and controllers are virtual devices made through /dev/uinput.
if [ ! -w /dev/uinput ]; then
  echo 'KERNEL=="uinput", SUBSYSTEM=="misc", OPTIONS+="static_node=uinput", TAG+="uaccess"' \
    | sudo tee /etc/udev/rules.d/60-sunshine.rules >/dev/null
  echo uinput | sudo tee /etc/modules-load.d/uinput.conf >/dev/null
  sudo modprobe uinput
  sudo udevadm control --reload-rules
  sudo udevadm trigger --property-match=DEVNAME=/dev/uinput
fi
[ -w /dev/uinput ] && ok "virtual input allowed" || note "Virtual input takes effect after you log out and back in."

conf=$HOME/.config/sunshine/sunshine.conf
if [ ! -f "$conf" ] && [ "${XDG_SESSION_TYPE:-}" = x11 ]; then
  mkdir -p "$(dirname "$conf")"
  echo "capture = x11" > "$conf"   # the default (KMS) capture needs root on X11 desktops
fi
if [ "${XDG_SESSION_TYPE:-}" = wayland ] && [ "$AUTOLOGIN" = 0 ]; then
  note "You're on Wayland. Sunshine can only capture it after someone at this computer"
  note "clicks \"Share\", so Moonlight can't unlock it remotely. Re-run with --autologin"
  note "(switches the login to Xorg), or pick \"GNOME on Xorg\" from the gear on the login screen."
fi

if [ "$AUTOLOGIN" = 1 ]; then
  step "Log in at boot, then lock"
  gdm=/etc/gdm3/custom.conf                        # Ubuntu
  [ -f "$gdm" ] || gdm=/etc/gdm3/daemon.conf       # Debian
  if [ -f "$gdm" ]; then
    if ! grep -qx "AutomaticLogin=$USER" "$gdm" || ! grep -qx "WaylandEnable=false" "$gdm"; then
      sudo sed -i -E '/^[[:space:]]*(AutomaticLogin(Enable)?|WaylandEnable)[[:space:]]*=/d' "$gdm"
      # Xorg, because Sunshine can't capture a Wayland desktop without a click at the screen.
      sudo sed -i "/^\[daemon\]/a AutomaticLoginEnable=true\nAutomaticLogin=$USER\nWaylandEnable=false" "$gdm"
      note "Takes effect at the next reboot."
    fi
    mkdir -p "$HOME/.config/autostart"
    cat > "$HOME/.config/autostart/self_host-lock-on-login.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Lock on login (self_host)
Comment=Auto-login starts Sunshine; this locks the screen right after.
Exec=sh -c 'sleep 5 && loginctl lock-session'
X-GNOME-Autostart-enabled=true
EOF
    ok "auto-login (Xorg) on, screen locks 5 s after boot"
  else
    note "Auto-login is only automated for GNOME (GDM). Set it up in your login manager's settings."
  fi
fi

# ------------------------------------------------------------------ start
step "Starting everything"
if [ "$NEW_GROUP" = 1 ]; then
  sg docker -c "$PY ./selfhost.py up"   # docker group is new: use it now, without logging out
else
  $PY ./selfhost.py up
fi

cat <<EOF
${B}Left for you${N}  ${D}(things a script can't do for you)${N}
  1. ${B}TV:${N} finish the Jellyfin, Prowlarr and Seerr setup in the browser.
     ${C}$PY okm_tv/main.py status${N} walks you through it and ticks off what's done.
  2. ${B}Budget:${N} $(grep -qE '^PLAID_CLIENT_ID=.+' budget/.env && echo "open the dashboard and link your banks." || echo "add Plaid keys to budget/.env, run ${C}./selfhost.py up budget${N}, then link your banks.")
  3. ${B}Sunshine:${N} open ${C}https://localhost:47990${N} on this machine and create the admin login.
     Then add this PC in Moonlight and type the PIN it shows into that page (PIN tab).
  4. ${B}Phone alerts:${N} follow "Notifications on your phone" above.
EOF
[ "$NEW_GROUP" = 1 ] && note "Log out and back in once so docker works in new terminals."
[ "$AUTOLOGIN" = 0 ] && echo "  ${D}Want Moonlight to work after a reboot too? Re-run with --autologin.${N}"
exit 0
