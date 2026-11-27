# okm_tv

Household streaming stack, run with Docker Compose.

| Service | Port | What it's for |
|---|---|---|
| Jellyfin | 80 (and 8096) | Front door: profile picker, watch (apps for Google TV, phones). Side menu links to Seerr |
| Seerr | 5055 | Browse movies/shows, click **Request**, see download progress |
| Radarr / Sonarr | 7878 / 8989 | Find, grab, rename movies / shows |
| Prowlarr | 9696 | Torrent indexers, synced to Radarr + Sonarr |
| qBittorrent | 8080 | Downloads |
| Pi-hole | 53 (DNS), 8081 (admin) | Ad blocking and the `tv.home` name, for devices whose DNS server is set to this machine |

Only Jellyfin (80/8096) and Seerr (5055) are reachable from other devices. The admin
pages (Radarr, Sonarr, Prowlarr, qBittorrent) listen on 127.0.0.1, so open them on
this machine via `http://localhost:<port>`.

## Run

    ./main.py              # start, wire up, print remaining setup steps + URLs
    ./main.py status       # checklist + URLs, without starting anything
    ./main.py stop
    ./main.py logs [service]

## One-time setup in the browser

1. **Jellyfin** `:8096` - create the admin account, add two libraries:
   Movies -> `/data/media/movies`, Shows -> `/data/media/tv`.
2. **Prowlarr** `:9696` - set a login, then Indexers -> Add Indexer.
   They sync to Radarr and Sonarr automatically.
3. **Seerr** `:5055` - choose Jellyfin, host `jellyfin`, port `8096`, sign in with the
   Jellyfin admin. Add Radarr (host `radarr`, port `7878`) and Sonarr (host `sonarr`,
   port `8989`) with the API keys from `scripts/setup.py`; tick "Default server".
   In Settings -> Users, enable auto-approve so requests download without an admin.

Housemates use `http://<this machine's IP>:5055` to request and the Jellyfin app to watch.

## Moving to the Raspberry Pi

Use a 64-bit OS (Pi 4/5). Copy this folder including `config/` (and `data/` if wanted),
set `DATA_DIR` in `.env` to the external drive, and `docker compose up -d`.
All images are multi-arch.
