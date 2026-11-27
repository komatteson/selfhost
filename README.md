# self_host

Everything this machine hosts, behind one script:

| App | What it is |
|---|---|
| tv (`okm_tv/`) | Jellyfin + Seerr + Radarr/Sonarr/Prowlarr/qBittorrent + Pi-hole |
| budget | Budget dashboard on Plaid |
| chalk (`workout-tracker/`) | Training log |
| materialious | Ad-free YouTube |
| ntfy (`notify/`) | Phone notifications for the apps above |
| sunshine | Stream this desktop to Moonlight |

Reached from your devices over [Tailscale](https://tailscale.com). Nothing is exposed to the internet.

## Set up on a new machine (Ubuntu/Debian desktop)

    git clone <this repo> self_host && cd self_host
    ./setup.sh               # or: ./setup.sh --autologin

It installs Docker, Tailscale, uv and Sunshine, asks you to sign in to Tailscale, asks
for Plaid keys (Enter skips them), then starts everything. Re-running it is safe.
`--autologin` logs you in at boot and locks the screen right away, so Moonlight can
reach the machine after a reboot.

When it finishes, it lists what's left, all of which needs you in a browser or on a device:

1. **Tailscale Serve**: enable HTTPS for your tailnet (it prints the link if needed).
2. **TV**: Jellyfin, Prowlarr and Seerr setup. `python3 okm_tv/main.py status` is the checklist.
3. **Budget**: link your banks on the dashboard.
4. **Sunshine**: create the admin login at `https://localhost:47990`, then pair Moonlight with the PIN.
5. **Phone**: install ntfy and subscribe to the topics it shows.

## Day to day

    ./selfhost.py status | up [app…] | down [app…] | restart [app…] | logs <app> | test

## Not in git

Secrets (`.env` files, Plaid tokens) and personal data (`budget/budget.yaml`, `*/data/`,
`okm_tv/config/`) are gitignored. To move to a new machine with your data, copy those
over yourself before running `./setup.sh`.
