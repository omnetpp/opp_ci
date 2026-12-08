# Running opp_ci as a systemd service

On Linux (Ubuntu and other systemd distros) opp_ci installs and manages
itself as a system service straight from the CLI — no repo checkout, no
venv under `/opt`. The service runs opp_ci from GitHub via
[`uvx`](https://docs.astral.sh/uv/concepts/tools/), re-fetching the
pinned ref on **every (re)start**, so a restart picks up the latest code
on that ref.

> On **macOS**, which has no systemd, run workers as launchd
> LaunchDaemons instead — see [launchd.md](launchd.md). (macOS packaging
> is worker-only; the coordinator side stays on Linux.)
>
> On **NixOS**, units are owned declaratively, so `service install`
> *renders* a NixOS module instead of mutating the system — see
> [nixos.md](nixos.md).

There is no single "opp_ci" process: the service layer wraps the
existing `opp_ci coordinator start` and `opp_ci worker start` subcommands. The host
role — coordinator, worker, or combined — is a matter of which units you
install.

## How it runs (uvx)

Each unit's `ExecStart` is a single `uvx` command, for example the coordinator
unit:

```
uvx --from "opp_ci[web,postgres,client,podman] @ git+https://github.com/omnetpp/opp_ci.git@main" \
    --with "opp_repl[all] @ git+https://github.com/omnetpp/opp_repl.git@opp_ci" \
    --with "opp-env @ git+https://github.com/omnetpp/opp_env.git@opp_ci" \
    --refresh \
    opp_ci coordinator start
```

- The `opp_ci[...]` extras are **role-determined**: the coordinator gets
  `web,postgres,client,podman`; a worker gets `client,podman`.
- `@main` is the opp_ci GitHub ref; set it with `--ref` at install time
  (a tag bounds surprise upgrades).
- `opp_repl` **and** `opp_env` are pulled from their **`opp_ci` branches**
  (neither from PyPI). Bundling `opp_env` into the same uvx env puts its
  `opp_env` console script on PATH for the worker (host-nix builds) and the
  coordinator (dependency-lock / compatibility queries) — see
  `OPP_CI_OPP_ENV_CMD` below.
- `--refresh` is what delivers "latest each restart": it forces uv to re-resolve
  **everything**, including the `--from` opp_ci tool environment. Plain
  `--refresh-package` is **not** enough — it refreshes only the `--with` overlays
  (opp_repl/opp_env) and leaves the cached opp_ci tool env pinned to the first
  commit it ever resolved on a branch, so a branch advance never reaches the host.

The `opp_ci coordinator start` / `opp_ci worker start` command line carries **no**
runtime options — all runtime config comes from env files (below).

## Units

| Unit | Purpose | Multiplicity |
|---|---|---|
| `opp_ci-coordinator.service` | Runs `opp_ci coordinator start` (web UI + API + scheduler) | Singleton |
| `opp_ci-worker@.service` | Templated unit; each instance runs `opp_ci worker start` for one worker name | One per worker name |
| `opp_ci.target` | Umbrella for whichever services are installed on this host | Singleton |
| `opp_ci-coordinator-cert.path` + `…-cert-reload.service` | Optional TLS cert-watch auto-reload (`coordinator service install --tls`) | Optional |

## Install

### Prerequisites

`service install` does not install packages. On Ubuntu:

```bash
sudo apt install git curl python3
sudo apt install postgresql       # coordinator, unless --no-postgres
sudo apt install podman uidmap    # worker, for --isolation podman
```

Install `uv` where root finds it too — `sudo` resets `PATH`, so a copy in
your own `~/.local/bin` is not enough:

```bash
curl -LsSf https://astral.sh/uv/install.sh | \
    sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
```

`service install` copies `uv` and `uvx` into the service user's
`~/.local/bin/` (e.g. `/var/lib/opp_ci/.local/bin/`) and the unit references
that absolute path. If they are missing it warns and continues.

opp_ci is not on PyPI. Install the admin CLI from GitHub, readable by the
service user as well:

```bash
sudo env UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin \
    uv tool install --python /usr/bin/python3 \
    --with "opp_repl[all] @ git+https://github.com/omnetpp/opp_repl.git@opp_ci" \
    --with-executables-from "opp-env @ git+https://github.com/omnetpp/opp_env.git@opp_ci" \
    "opp_ci[web,postgres,client,podman] @ git+https://github.com/omnetpp/opp_ci.git@main"
```

The services do not use this copy; they run their own through `uvx`.

For host-nix jobs (`--toolchain nix` without podman) the worker also needs
Nix. The unit's `PATH` does not include the Nix profile, so link it:
`sudo ln -s /nix/var/nix/profiles/default/bin/nix* /usr/local/bin/`.

### Coordinator host

```bash
sudo opp_ci coordinator service install --host 0.0.0.0 --port 8080
```

Commands that use the database run as the service user, because PostgreSQL
authenticates it by its OS account. Create the first web login:

```bash
cd / && sudo -u opp_ci -H opp_ci user create --username admin --role admin
```

With `--no-postgres`, set `OPP_CI_DATABASE_URL` in `/etc/opp_ci/opp_ci.env`
yourself; until then the coordinator uses SQLite in `/var/lib/opp_ci`.

### Worker host

```bash
# 1. Register the worker to mint a token. Run this on the worker host, because
#    --auto-tags describes the machine it runs on. Needs an admin API token.
export OPP_CI_COORDINATOR_URL=https://ci.example.org OPP_CI_API_TOKEN=<admin-token>
opp_ci --remote worker register --name builder-1 --auto-tags
# 2. Install + start the worker service with that token:
sudo opp_ci worker service install --name builder-1 \
    --coordinator https://ci.example.org --token <token>
```

### Both on one host

Install the coordinator as above, then register directly in its database and
point the worker at localhost:

```bash
cd / && sudo -u opp_ci -H opp_ci worker register --name builder-1 --auto-tags
sudo opp_ci worker service install --name builder-1 \
    --coordinator http://127.0.0.1:8080 --token <token>
```

### Starting and enabling

By default `install` **enables-on-boot and starts** the service
(`systemctl enable --now`, plus `systemctl enable opp_ci.target`, which pulls
the services in at boot). Opt out with `--no-enable` / `--no-start`.

**Worker token guard:** if you pass no `--token` and none is already in
the env file, auto-start is skipped with a message; set the token, then
`opp_ci worker service start --name <name>`.

### Install options

`coordinator service install`:

| Option | Effect |
|---|---|
| `--host`, `--port`, `--cert`, `--key` | → `coordinator.env` |
| `--user` (default `opp_ci`) | run-as user (`User=`) |
| `--ref` (default `main`) | opp_ci GitHub ref in the uvx command |
| `--no-postgres` | skip local PostgreSQL provisioning |
| `--tls` | also install the cert-watch auto-reload units |
| `--no-enable`, `--no-start` | don't enable-on-boot / start now |
| `--dry-run` | render + print all artifacts, change nothing |

`worker service install`:

| Option | Effect |
|---|---|
| `--name` (default `default`) | instance → `opp_ci-worker@<name>.service` + `workers/<name>.env` |
| `--coordinator`, `--token`, `--poll-interval`, `--heartbeat-interval`, `--niceness` | → `workers/<name>.env` |
| `--user`, `--ref`, `--no-enable`, `--no-start`, `--dry-run` | as above |

### What install provisions

- The `--user` system account and its group (default `opp_ci`, home `/var/lib/opp_ci`).
- `/etc/opp_ci`, `/etc/opp_ci/workers`, `/var/lib/opp_ci`, the TLS dir.
- uv/uvx copied to the service user (see above).
- coordinator: a generated `OPP_CI_SESSION_SECRET`.
- coordinator: a role and an `opp_ci` database in the local PostgreSQL, and the
  matching `OPP_CI_DATABASE_URL` (peer authentication, default port). Skipped with
  `--no-postgres`, when another URL is already configured, or when the
  coordinator already has a SQLite database in `/var/lib/opp_ci`.
- worker: rootless podman (subuid/subgid, `enable-linger`, `podman system migrate`).

A re-install keeps existing env files. It only adds the database URL and the
session secret if they are missing.

## Configuration (env files)

Runtime options live in env files; the command line stays generic.

| File | Read by | Mode | Keys |
|---|---|---|---|
| `/etc/opp_ci/opp_ci.env` | both | 0640 root:opp_ci | `OPP_CI_DATABASE_URL` |
| `/etc/opp_ci/coordinator.env` | coordinator | 0640 root:opp_ci | `OPP_CI_COORDINATOR_HOST/PORT/TLS_CERT_FILE/TLS_KEY_FILE`, `OPP_CI_SESSION_SECRET`, `OPP_CI_OPP_ENV_CMD` |
| `/etc/opp_ci/workers/<name>.env` | one worker | 0600 opp_ci:opp_ci | `OPP_CI_COORDINATOR_URL`, `OPP_CI_WORKER_TOKEN`, `OPP_CI_WORKER_POLL_INTERVAL`, `OPP_CI_WORKER_HEARTBEAT_INTERVAL`, `OPP_CI_WORKER_NICENESS`, `OPP_CI_OPP_ENV_CMD` |

`OPP_CI_OPP_ENV_CMD` is set to `opp_env` on both roles — the bare console
script of the `opp_env` bundled into the uvx env at its `opp_ci` branch (see
above). The worker uses it for host-nix builds; the coordinator for
dependency-lock / compatibility resolution.

To change a setting, edit the env file and restart:
`sudo opp_ci worker service restart --name <name>`.

## Lifecycle

```bash
sudo opp_ci coordinator service {start|stop|restart|status}
sudo opp_ci worker service {start|stop|restart|status} --name <name>
```

These drive `systemctl` directly. Logs:
`journalctl -fu opp_ci-coordinator` / `journalctl -fu opp_ci-worker@<name>`.

## Uninstall

```bash
sudo opp_ci coordinator service uninstall            # stop + disable + remove units
sudo opp_ci worker service uninstall --name X   # only that instance
```

Conservative by default: removes the unit files and `daemon-reload`s but
**preserves** `/etc/opp_ci` config + env files (tokens), `/var/lib/opp_ci`
state, the database, and the service user. `--purge` additionally removes
config + state after a confirmation prompt (never drops the database or
deletes the user without further confirmation).

A worker uninstall removes only that instance; the shared
`opp_ci-worker@.service` template and `opp_ci.target` stay while any
other worker remains.

## No-sudo / dry-run

Every `service` operation does one up-front `geteuid()==0` check. Run
unprivileged (or pass `--dry-run`) and the CLI mutates nothing — it
prints a complete, copy-pasteable manual transcript: every file (path,
owner, mode, exact contents), the uv/uvx copy, user/dir creation, and
the `systemctl` enable/start commands. `--dry-run` prints the same
transcript even as root, for review before applying.

## TLS

Drop `fullchain.pem` + `privkey.pem` into `/etc/opp_ci/tls/` (use
`opp_ci tls-selfsign` for a lab cert, or paste a Cloudflare Origin
Certificate), set the TLS paths in `coordinator.env`, and install with `--tls`
to also get the cert-watch auto-reload units. See [ssl.md](ssl.md).

## Migrating from the venv-based install

A re-install transparently migrates a host that used the old shell-script
venv layout: `coordinator service install` overwrites the same-named unit files
(now pointing at uvx) and `daemon-reload`s; the next restart runs the uvx
model. It does **not** delete `/opt/opp_ci`, `/opt/opp_env`,
`/opt/opp_repl`, or the service user's `.profile`/`setenv` shim
(operator-owned, possibly in use) — instead it prints a note listing
those now-unused paths for manual removal.
