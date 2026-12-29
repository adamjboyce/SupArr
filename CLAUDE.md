# SupArr — Media Stack

**Repo:** `git@github.com:adamjboyce/SupArr.git`
**Working directory:** `/home/jolly/SupArr/media-stack-final/`
**Production:** Privateer (`192.168.1.209`) at `/opt/suparr`

Two-machine Docker Compose stack with deploy wizard GUI. Spyglass (Plex + transcoding + disc ripping) and Privateer (*arr apps + downloads + automation).

## Architecture

**Spyglass (machine1-plex):** Plex, Tdarr, Kometa, Seerr, Tautulli, Stash + tagger, MakeMKV, Handbrake, Homepage, Uptime Kuma, Watchtower, backup.

**Privateer (machine2-arr):** Gluetun VPN (multi-provider), qBittorrent, SABnzbd, Radarr, Sonarr, Lidarr, Bookshelf, Whisparr, Bazarr, Prowlarr, FlareSolverr, Recyclarr, Autobrr, Notifiarr, Unpackerr, Immich (4 containers), Syncthing, Audiobookshelf, autoheal, Watchtower, Dozzle, Homepage, download-monitor, maintenance, weekly-digest, backup.

## Deploy Wizard

Web GUI at `deploy/`. 10-step wizard: Mode → Targets → Storage → Plex → *arr → Components → Notifications → Review → Deploy → Report.

**Key files:**
- `deploy/config.py` — Schema, validation, .env generation, component registry
- `deploy/server.py` — HTTP server + REST API + SSE streaming
- `deploy/deployer.py` — Orchestration, rsync, init execution
- `deploy/static/` — Vanilla JS/HTML/CSS wizard UI

### Component Picker

31 components across 6 tiers. Docker Compose profiles control which services start. `COMPOSE_PROFILES` written to `.env` by the wizard.

- **Always-on:** gluetun, autoheal, watchtower, homepage, dozzle, backup, maintenance, download-monitor, unpackerr
- **Deselectable infra (warn):** prowlarr, flaresolverr, bazarr, recyclarr, notifiarr
- **Download clients:** qbittorrent, sabnzbd
- **Content managers:** radarr, sonarr, lidarr, bookshelf, whisparr
- **Disc ripping:** makemkv, handbrake (Spyglass)
- **Plex add-ons:** stash, stash-tagger (auto-enabled with whisparr)
- **Optional:** tailscale (off by default; entering an auth key enables it), autobrr, weekly-digest, immich, syncthing, audiobookshelf

### Hardware Detection

`scripts/detect-hardware.sh` — sourced by both init scripts. Exports `HW_*` variables:
- GPU type/gen → Tdarr codec (AV1 vs HEVC, hardware vs software)
- Dual-GPU detection (iGPU + discrete) → dual Tdarr workers
- CPU cores → worker counts, SVT-AV1 for 8+ core CPU-only
- Optical drive → Blu-ray vs DVD capability
- `TDARR_DEDICATED=true` in .env flips GPU priority for dedicated transcode boxes

### Customization Options

All wired end-to-end (wizard → .env → init script):
- **VPN provider:** 10 providers + custom OpenVPN. Conditional credential fields.
- **Quality tier:** HD (1080p), 4K UHD, or Both. Drives Recyclarr template selection.
- **Media categories:** 11 toggleable categories. Drives folders, root folders, Plex/Tdarr libraries.
- **Import lists:** Trakt, TMDb, StevenLu, IMDb, MDBList — conditional API keys.
- **Tdarr schedule:** off-hours / 24-7 / overnight.
- **Download speed limits:** Applied to qBit + SABnzbd.

## System Crons (Phase 8g)

10 crons installed during deploy, all in root's crontab on Privateer:
- `*/15` disk_guard.sh — pause downloads when NVMe low
- `*/30` arr-health-monitor.sh — service health checks
- `*/30` auto-import.py — force-import stuck items
- `*/30` container-watchdog.sh --quiet — silent recovery (`docker compose up -d` if any service is exited). **Before maintenance that stops containers:** `sudo /opt/suparr/scripts/suparr-maintenance.sh on [minutes] [reason]` (default 120, max 1440; auto-expires with a Discord alert), then `... off`. Flag: `/var/lib/suparr/maintenance`. Tests: `bash tests/test_container_watchdog_maintenance.sh`
- `10 3` missing-search.sh — search for wanted content
- `0 4` download-cleanup.sh — dead usenet-incomplete >48h, stalled incomplete torrents >7d, and completed downloads (usenet/ and torrents/complete/) via `completed-cleanup.py --client usenet|torrents --apply --junk`: deletes only entries PROVEN imported (download id / source file in arr history, identical-size library copy, or recorded source release) + no-media junk; torrents still in qBit go through its API; cap 1 TB/run per client; plans at `/var/lib/suparr/{usenet,torrents}-cleanup-plan.tsv`. Dry run: `sudo python3 /opt/suparr/scripts/completed-cleanup.py --client torrents`. Tests: `python3 tests/test_completed_cleanup.py`
- `15 5` container-watchdog.sh — post-Watchtower recovery
- `0 6 */3` arr-trakt-refresh.sh — keep Trakt tokens alive
- `0 */6` queue-cleanup.sh — purge stale items
- `7,22,37,52` import-check.py — scans files imported in the last 48h (Sonarr/Radarr/Whisparr) for structural truncation; <90% complete → deletes the file record + marks the grab failed (blocklist + re-search), ≥90% or manual import → Discord alert only; max 5 fails/run. Since 2026-12-10 also judges grabbed Sonarr imports whose release title names a different episode (target season + Specials only). Since 2026-12-29 the default `IMPORT_CHECK_WRONG_EPISODE=refile` moves the file onto the named episode when that one has no file (ManualImport + rename, then re-searches the old slot, no blocklist); a duplicate of a filled episode is failed (blocklist + re-search) as before. `=fail` is the old always-fail behaviour; `=alert|off` also available. Added 2026-12-09, see `.mal/decisions.md`. Tests: `python3 tests/test_import_check.py`

- `45 *` grab-loop-cap.py — unmonitors a missing, monitored item (Sonarr episode / Radarr / Whisparr movie) once it has ≥5 failed grabs (history downloadFailed) in 30 days, alerts once, re-monitors it after 30 days and counts failures afresh. Stops the fail→blocklist→re-search loops between download-monitor, queue-cleanup, import-check and the nightly MissingEpisodeSearch (Impractical Jokers S03E18: 46 grabs). State `/var/lib/suparr/grab-loop-cap.json`. Dry run: `sudo python3 /opt/suparr/scripts/grab-loop-cap.py --dry-run`. Tests: `python3 tests/test_grab_loop_cap.py`

**Whisparr missing-scene search, by studio** (`scripts/whisparr-studio-search.py`, not a cron): monitored studios only (`WSS_ALL_STUDIOS=1` for all), then monitored performers (their missing scenes outside those studios; each scene searched once); one MoviesSearch per studio/performer (chunks of 250), the next only after the previous finishes; pauses for a 2,000-scenes/24 h budget, NZBgeek backed off in Prowlarr, or more than 50 items in Whisparr's queue. Resumable (`/var/lib/suparr/whisparr-studio-search.json`). Start: `sudo systemd-run --unit=suparr-whisparr-search -p StandardOutput=append:/var/log/suparr-whisparr-studio-search.log -p StandardError=append:/var/log/suparr-whisparr-studio-search.log /usr/bin/python3 /opt/suparr/scripts/whisparr-studio-search.py`; progress: `... --status`; stop: `sudo systemctl stop suparr-whisparr-search`. Transient unit: after a reboot, start it again and it resumes.

Two more crons, added outside the deploy wizard and only discovered/relocated 2026-08-12 (were sitting in jolly's personal crontab, undocumented — see `.mal/lessons-learned.md` 2026-08-12):
- `0 4` sonarr-history-trim.sh — trims Sonarr's `DownloadHistory` table >7 days old. **Active.**
- `0 */2` arr-maintenance.sh — qBit seed purge, DownloadHistory trim (all *arrs), Commands-table cap (docker stop/TRUNCATE/docker start when >500 rows), calls ghost-cleanup.sh. **DISABLED** (commented out in root's crontab) — the Commands-table truncate's hard container bounce was confirmed as the cause of SAB's queue appearing to periodically purge itself. Root cause of the Commands backlog itself is still open. `jolly`'s crontab also ran `container-watchdog.sh --quiet` independently of root's identical entry — redundant, left as-is for now.

**Spyglass** root crons (installed by `init-machine1-plex.sh` Phase 11b/11c):
- `*/30` stash-watchdog.sh — restarts Stash if a scan job wedges
- `*/15` tdarr-cache-guard.sh — trims oldest `tdarr-workDir*` when the transcode cache (`${APPDATA}/tdarr/transcode_cache`, root fs) passes 150 GB or free space drops under 50 GB; never touches the newest 2

Any script that can `docker stop`/`TRUNCATE`/restart a production *arr container on an automated schedule needs a home in this list and a `.mal/decisions.md` entry at install time — not a personal crontab nobody else checks.

## Bazarr Setup

Automatic subtitle downloads. Providers: Podnapisi, OpenSubtitles.com, Subf2m/Subscene, Animetosho, SubDL.
Language profile: "English + Forced". Searches every 6 hours, upgrades subs for 7 days.

## Key Decisions

- Stash lives on Spyglass (with Plex), not Privateer. Moved 2026-03-22.
- Bookshelf replaces Readarr (Readarr metadata server dead since June 2025).
- NVMe incomplete dirs for downloads (not NFS) — prevents GIL stalls.
- Recyclarr uses TRaSH Guide profiles, tier-selected (HD/4K/Both).
- SABnzbd host whitelist pre-seeded before first start.
- All download client additions guarded by `is_selected` per service.
- arr-postgres data lives at `${APPDATA}/arr-postgres/data` and is guarded: `create_host_path: false` + healthcheck requires `.suparr-live-datadir` in the data dir. If arr-postgres is unhealthy while `pg_isready` passes, it's mounted on the wrong cluster — do not "fix" it by touching the marker elsewhere. See `.mal/decisions.md` 2026-10-19.
- Never hand-edit `/opt/suparr` on a host without committing the same change here in the same session — a later sync reverts it (root cause of the 2026-07-22 arr DB rollback).
