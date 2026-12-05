# Craftsmith

A web app that manages Minecraft server and plugin versions for servers run by
[Crafty Controller 4](https://craftycontrol.com/) or [AMP](https://cubecoders.com/AMP). It checks what's
installed, finds what's newer, and tells you whether a Minecraft version jump will break any plugins. It
also applies updates safely through the panel: backup, stop, swap, start, then a check of the log.

It exists because "click Update" can jump a server to a new Minecraft version that half its plugins
don't support yet. The world gets upgraded on the first start and can't be downgraded.

## What it does

- **Knows what's installed.** It identifies the server jar (Paper, Folia, Velocity or Waterfall) down
  to the exact build from its sha256, and reads every plugin's name, version and dependencies.
- **Finds where each plugin comes from.** It tries these in order:
  1. A source you set yourself.
  2. Official sources it knows: luckperms.net, GeyserMC (Geyser, Floodgate), Hangar (ViaVersion,
     ViaBackwards, ViaRewind), SpigotMC (VentureChat) and GitHub (ProtocolLib).
  3. Modrinth's file-hash lookup.
  4. PluginPortal's records.

  The sources are Modrinth, Hangar, SpigotMC (through Spiget), GeyserMC, luckperms.net and GitHub
  releases. Each plugin links to its page there, or to the website in its `plugin.yml` when the
  source isn't known. Add `@beta` or `@snapshot` to a source to follow that channel for one plugin, e.g.
  `ViaVersion@snapshot`.
- **Replaces repackaged copies.** PluginPortal saves plugins as `[PP] Name (SOURCE).jar`. Craftsmith can
  swap each one for the official file under its official name: the newest compatible version, or the
  same version when nothing newer fits. It removes the `[PP]` copy, and rollback puts it back. Once
  nothing is left for PluginPortal, AutoUpdateGeyser or AutoViaUpdater to manage, disable them so they
  don't change jars behind Craftsmith's back.
- **Checks compatibility per Minecraft version.** Pick a target version and every plugin shows one of:
  - **update available:** a newer version exists.
  - **up to date**
  - **no declared version:** a blocker for that version.
  - **source unknown**

  *Upgrade readiness* runs the same check across every server.
- **Applies updates safely.** It downloads the files and checks their hashes, runs a Crafty backup and
  stops the server. Then it swaps the files, keeping the old ones for rollback, starts the server and
  reads `logs/latest.log`. Errors that appear in this start but not the last one are flagged as new.
- **Installs a specific version.** Each plugin has a dropdown of its five newest versions, with dates and
  which one is installed. Pick one to go up or down to it; *Apply selected* installs every picked
  version together with the checked updates as one normal job (backup, swap, start, log check,
  rollback). A picked version takes over that row's update checkbox. Versions that don't declare the target Minecraft version
  are marked, and the confirmation warns about downgrades. Modrinth, Hangar, GitHub and GeyserMC list
  past versions. SpigotMC and luckperms.net only offer their newest file. Craftsmith keeps offering the
  newest compatible version afterwards, so hold the plugin to stay on an older one.
- **Undoes changes.** You can roll back a job's files or restore the Crafty backup taken before it. If a
  job changed the Minecraft version, Craftsmith warns that rolling back files can't undo the world
  upgrade.
- **Finds broken things.** It reads the last start's log for plugins that failed to load or enable and
  their root cause, plugins that switched themselves off while the server was starting (with the reason
  they gave, even when they only logged it as INFO), and duplicate plugin jars.
- **Shows one plugin's log.** *log* on a plugin's row lists every log entry about it: lines it tagged
  with its name, other plugins' lines that name it, and stack traces that run through its code. From the
  last start or the last 5 or 20 log files, optionally only warnings and errors.
- **Installs and removes add-ons.** The *Add-ons* tab searches Modrinth, Hangar and SpigotMC (one source
  or all), or takes a pasted store link (Modrinth, Hangar, SpigotMC, GitHub, GeyserMC, luckperms.net) and
  finds that project. Each result shows whether it supports the server's Minecraft version (or proxy)
  and whether it's already installed. Installing picks a version, can back up first and restart the
  server, and refuses a plugin that's already installed or whose required plugins are missing. The
  add-on keeps updating from where it came from, and *Roll back* removes it. Removing moves the jar
  to Craftsmith's data folder so it can be put back, or deleted for good. Tick several servers to
  install onto or remove from all of them at once (one job per server, run one after another); the
  installed list then shows each add-on's version on each ticked server.
- **Queues changes to run together.** Next to *Apply selected*, *Install* and *Remove* there's *Add to
  queue*. The *Queue* tab lists the queued changes per server (reorder, take out, clear) and runs them:
  each server's changes merge into one job (one backup, one stop and start, one log check), and the
  servers' jobs run one after another. It also shows the jobs running or waiting (a waiting job can be
  cancelled) and the recent jobs on every server.
- **Runs the queue later.** A daily time (optionally only once nobody is online, within a window), or
  "run each server as soon as it's empty".
- **Warns players.** Before a running server stops, an in-game countdown (default 60 s, only when someone
  is online, stopping early if everyone leaves). Velocity has no broadcast command, so a proxy's
  countdown goes to the backend servers with players, unless a proxy command is set.
- **Keeps its backups apart.** With a Crafty backup config named "Craftsmith" on a server (create it once
  in Crafty as an admin), Craftsmith's backups only replace each other and never push out scheduled
  ones; it keeps that config's "max backups" at the number in Settings. Other servers use the default.
- **Rolls back settings too.** Each changed plugin's settings folder (up to a size limit) goes into the
  rollback, and Roll back restores it.
- **Shows what's new.** Release notes from Modrinth, Hangar, GitHub, GeyserMC and SpigotMC for updates
  and in the install dialog.
- **Brings dependencies along.** Installing an add-on can add the plugins it needs (Modrinth and Hangar
  list them) to the same job.
- **Survives restarts.** Jobs that were waiting or running when Craftsmith stopped are marked
  interrupted (their server isn't left blocked) and can be run again.
- **Downloads once per batch.** A downloaded plugin or server jar is kept for 24 hours (adjustable in
  Settings, 0 turns it off) and reused by the other servers' jobs. Files with a checksum are checked
  again before reuse; files without one (SpigotMC, luckperms.net) are kept per version. Checking for
  updates (Check now, Refresh, the schedule) never uses cached answers.
- **Reports to Discord** (with `DISCORD_WEBHOOK_URL`): each job's changes, failures and new log errors.
- **Housekeeping.** Settings shows what rollback copies, removed add-ons, archives and leftovers take up,
  with cleanup. Deleting a removed add-on can keep, archive or delete its settings folder.
- **Edits config files.** The *Files* tab browses a server's folder and opens text configs
  (`server.properties`, `bukkit.yml`, plugin `.yml`/`.json`/`.toml`…) in an editor; logs are read-only.
  A save is refused if the file changed on disk since it was opened (plugins rewrite their configs),
  invalid JSON or tab-indented YAML needs "save anyway", ownership and permissions are kept, and the
  last 20 versions of each file are kept to restore. Paths can't leave the server's folder.
- **Rehearses a change on a copy.** Pick a sandbox server in Settings, which is a Crafty server Craftsmith
  may overwrite. *Rehearse* then copies the real server (world, plugins, settings) into it while the real
  one keeps running, runs the selected change on the copy, starts it and reads its log.
  - The copy listens on the sandbox's port, with RCON off.
  - LuckPerms in the copy uses a local H2 database, so a LuckPerms update can't migrate the shared database.
  - Plugins that reach the outside world (Discord bots, vote listeners, web maps, and plugins that need
    them) are left out. The list is in Settings.
  - Other plugins whose settings point at an external database stop the rehearsal unless you allow it.
  - "Port already in use" errors from the copy sharing ports with the real server aren't counted.
- **Manages PlaceholderAPI add-ons.** The add-ons in `plugins/PlaceholderAPI/expansions` are listed with the
  version PlaceholderAPI loaded and eCloud's newest, plus any that failed to load and why. They can be
  updated or removed with *Apply selected*. On their own they don't restart the server: Craftsmith runs
  `/papi reload`. When a plugin an add-on hooks into is being updated, Craftsmith warns you.
- **Checks the proxy too.** *Upgrade readiness* also checks that Velocity's and ViaVersion's version tables
  on the proxy include the target Minecraft version (read from inside their jars), and says whether
  Geyser's Java version is behind.
- **Shows version differences.** On the Add-ons tab with several servers ticked, a plugin whose version
  differs between servers is marked, the older copies are highlighted, and *only those* filters to them.
- **Pins Crafty's Update button.** *Pin it to this build* points Crafty's update link for a server at the
  exact build installed, and Settings can do that after every server-jar update. Then Crafty's own
  Update button can't jump Minecraft versions. This needs the Config permission on Craftsmith's Crafty role.
- **Reads the log again later.** Some minutes after a start (10 by default), Craftsmith reads the log again
  for errors that only show once the server has been running. A job with new ones is marked "done with
  errors" and reported to Discord.
- **Records who did what.** Each job stores who started it: the Authentik username when the request came
  through your reverse proxy (set `TRUSTED_PROXIES` to its address), otherwise "direct (IP)". Queued
  jobs keep who queued them. Shown in History, the job log and Discord.
- **Lets you accept harmless errors.** Accept an error from a job's log or a server's *Last start* card,
  for that server or all servers. It then no longer marks a job "done with errors" or fails a
  rehearsal. Settings lists what's accepted.
- **Turns a rehearsal into the real thing.** A finished rehearsal has *Apply for real*, which runs the
  same change on the real server with a backup first. Settings can require a passed rehearsal from the
  last 14 days before any Minecraft version change, and *Rehearse all* in *Upgrade readiness* queues
  one rehearsal per server for a target version, each showing its result next to the server.
- **Checks proxy forwarding.** It checks that every backend either checks accounts itself or only
  accepts players through Velocity's modern forwarding with the proxy's secret. A backend in offline
  mode without forwarding, which anyone can join under any name, is a problem. So are a mismatched
  secret, mismatched online-mode settings and a short secret.
- **Measures performance.** Before a running server is stopped for a change, Craftsmith asks spark
  (bundled with Paper) for TPS and tick times, then asks again at the second log check. A clear
  slowdown marks the job.
- **Checks backups.** Before a backup, it checks the backup disk has room for it (from the last
  backup's size). After it, it reads the zip back: the file list, every level.dat and a random sample
  of files.
- **Shows Bedrock servers.** Bedrock Dedicated Servers in Crafty are listed with the version they run
  and Mojang's newest. Updating them stays in Crafty.
- **Compares settings across servers.** On the Add-ons tab with several servers ticked, *compare
  settings* lists the keys in a plugin's settings files whose values differ between servers, with
  passwords and tokens masked.
- **Holds, disables and controls servers.** You can hold a plugin at its current version, disable a
  plugin by moving it out of `plugins/` so it can be re-enabled later, and start, stop, restart or back
  up the server through Crafty.
- **Checks on a schedule.** Optionally, it posts a Discord message when updates appear.

It never changes anything on its own. Every change is a job you click.

## Setup with AMP

1. **Make an AMP user for Craftsmith.** In the main panel (ADS): *Configuration → Role Management*, create
   a role that can start, stop and restart instances, use the console, change settings (for the version
   setting) and take, list and restore backups. Create a user `craftsmith` with only that role.
2. **Run Craftsmith on the AMP host**, with AMP's instances folder (`/home/amp/.ampdata/instances`) mounted
   at `/amp/instances` and the container running as AMP's user (so swapped jars keep their owner):

   ```env
   AMP_URL=http://<amp-host>:8080
   AMP_USERNAME=craftsmith
   AMP_PASSWORD=<password>
   ```

   Craftsmith lists the panel's Minecraft instances and reads each one's settings and files from the
   mounted folder. Backups before a change are AMP backups (titled "Craftsmith"); AMP's own backup
   settings decide how many are kept. After a server jar change Craftsmith sets AMP's version setting
   (e.g. *SpecificPaperVersion*) to the installed version, so AMP's Update button can't pull another one.
   Keep the instance's startup mode off *Update Application*, or AMP updates the jar itself on start.

## Setup with Crafty

1. **Make a Crafty account for Craftsmith.** Don't use a superuser. Crafty's *superMFA* setting blocks
   superuser credentials that didn't log in with MFA.
   - Create a role with every server you want managed. Give it the **Commands** (start, stop,
     restart, console commands) and **Backup** (run, list and restore backups) permissions. Add **Config**
   if you want Craftsmith to pin Crafty's Update button.
   - Create a user `craftsmith` that has the role but is not a superuser.
   - Log in as that user, open *Account → API Keys*, and create a key with those two permissions
     (not *full access*).
2. **Check Crafty's backup settings.** Each server needs a backup configured in Crafty, with *shutdown
   during backup* turned **off**. With it on, Crafty 4.11's backup thread crashes.
3. **Deploy it.** Use `compose.example.yml` and fill in `.env`:

   ```env
   CRAFTY_URL=https://<crafty-host>:8443
   CRAFTY_TOKEN=<api key>
   CRAFTY_SERVERS=/path/to/crafty/servers   # host folder Crafty mounts at /crafty/servers
   CRAFTY_BACKUPS=/path/to/crafty/backups   # host folder Crafty mounts at /crafty/backups (read-only here)
   DATA_PATH=/path/to/craftsmith/data
   PUID=1000                                 # owner of the server files
   PGID=100
   ```

   Mount the servers and backups folders at the same paths Crafty uses inside its own container
   (`/crafty/servers`, `/crafty/backups`). Crafty 4.11 doesn't report a zip backup as running,
   so Craftsmith reads the new zip to know the backup has finished before it stops a server.
   If the paths can't match, set `SERVERS_PATH_MAP=/crafty/servers=/your/path`.

There's no login in the app. Put it behind your reverse proxy's authentication.

## Settings

| Variable | Default | |
|---|---|---|
| `PANEL` | `amp` if `AMP_URL` is set, else `crafty` | Which panel runs the servers |
| `AMP_URL`, `AMP_USERNAME`, `AMP_PASSWORD` | | AMP main panel (ADS) login |
| `AMP_INSTANCES` | `/amp/instances` | Where AMP's instances folder is mounted |
| `AMP_VERIFY_TLS` | `true` | |
| `CRAFTY_URL`, `CRAFTY_TOKEN` | | Crafty API |
| `CRAFTY_VERIFY_TLS` | `false` | Crafty uses a self-signed certificate by default |
| `CRAFTY_BACKUP_NAME` | | Which Crafty backup to run (default: Crafty's default backup) |
| `CHECK_INTERVAL_HOURS` | `12` | Background check |
| `ALLOW_PRERELEASE` | `false` | Offer beta/alpha plugins and Minecraft pre-releases. A plugin that is already a beta keeps getting betas either way, and an add-on whose project publishes only pre-releases is still offered (marked as such) and keeps following that channel |
| `KEEP_ROLLBACKS` | `5` | Rollback sets kept per server |
| `BACKUP_TIMEOUT`, `STOP_TIMEOUT`, `START_TIMEOUT` | `3600`, `300`, `600` | Seconds |
| `DISCORD_WEBHOOK_URL` | | Post new updates here |
| `GITHUB_TOKEN` | | Raises the GitHub API rate limit for GitHub-sourced plugins |
| `TRUSTED_PROXIES` | | Reverse proxy address(es); only their `X-authentik-username` is trusted for job records |
| `PORT`, `DATA_DIR` | `8585`, `/data` | |

## Notes

- Modrinth's game-version tags are what plugin authors declare. A plugin that isn't tagged for a version
  may still work. That's why blockers can be overridden with *Go ahead despite the blockers*, and why
  you should check the log afterwards.
- SpigotMC, GitHub and GeyserMC don't declare Minecraft versions, so those plugins show as "MC support
  not declared".
- Crafty's own *Update* button downloads whatever its update URL points at, often the newest Paper, and
  can jump Minecraft versions. Craftsmith warns when a server is set up that way.

## Development

The app is plain Python 3 standard library: no packages, no build step. It runs with:

```sh
CRAFTY_URL=... CRAFTY_TOKEN=... DATA_DIR=./data python3 app/server.py
```

Tests (offline, no Crafty needed): `python3 -m unittest discover -s tests`. CI runs them before building.

Releases: bump `VERSION`, then push to `main`. CI builds `ghcr.io/adarack/craftsmith:latest` and
`:<version>` and creates a GitHub release.
