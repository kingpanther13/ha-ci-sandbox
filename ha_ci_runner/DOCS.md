# HA CI Runner

Gives a GitHub workflow run its own disposable copy of an application, then deletes it. Up to four run
at once. It is separate from **HA CI Sandbox**, which keeps long-lived copies for you to use.

## One run

1. A trusted job in the watched repository opens a mailbox behind its own temporary tunnel and publishes a
   sealed pointer to it as a git ref below `refs/ci-runner/`.
2. The add-on lists those refs over anonymous git every 10 seconds, reads the sealed request from the mailbox
   and starts it in a free slot. With no free slot, or too little memory, the request waits.
3. The bundle's `prepare` fetches the revision and `start` runs the application.
4. A temporary Cloudflare tunnel leads to that copy. Its address and token go back through the mailbox,
   encrypted to the test job's public key.
5. When the job says it is done, goes silent for three minutes, or reaches `max_hold_minutes`, the tunnel
   closes, every process is killed and the slot's folder is deleted. A slot that cannot be cleaned is not used
   again until the add-on restarts.

## What keeps it apart from your network

- **Nothing listens.** The add-on publishes no port. All its connections go out.
- **The application has no network.** It gets a network namespace with loopback only, so there is no route
  to your LAN, to Home Assistant or to the internet.
- **It is locked in.** It runs as its own unprivileged user without capabilities, in its own process, mount
  and IPC namespaces, under a system-call filter. It sees the bundle, the fetched revision and its own
  folders, not the options, the share or another slot.
- **`prepare` reaches only the hosts the bundle lists**, on port 443.
- **The tunnel leads to one URL prefix** of the application. Everything else answers 404.
- **The add-on's own network is closed to private addresses** by a firewall it sets up and tests before
  anything starts. If that fails, nothing runs. IPv6 is off.
- **Limits per slot:** `slot_memory_mb` of memory, two CPUs at low priority, 1024 processes, 6 GB written to disk. If the system
  runs out of memory, a slot is killed before Home Assistant is.

- **It holds no GitHub login.** Requests are read anonymously. For a private bundle it makes its own key pair
  and needs only a read-only deploy key.

A request counts only when its pointer and its contents are sealed with the shared key, it is less than 30
minutes old and it was not used before.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `repository` | | The GitHub repository to watch, `owner/name` |
| `shared_key` | | At least 32 random characters; the same value is a secret in the repository. `sealed:` followed by base64 is the key encrypted to this add-on's public key (RSA-OAEP, SHA-256) |
| `slots` | `4` | Copies that may run at once (1-4) |
| `bundle_dir` | `/share/ha-ci-runner` | The bundle, copied into the add-on on start |
| `bundle_repository` | unset | Instead of `bundle_dir`: `owner/name@branch` of a repository whose branch holds the bundle's files, fetched on every start. Add the public key from the add-on's log as a read-only deploy key there |
| `min_free_memory_mb` | `1500` | Memory that must stay free after a slot starts |
| `slot_memory_mb` | `1500` | A slot's memory limit |
| `min_free_disk_gb` | `20` | Below this, running slots end and none start |
| `max_hold_minutes` | `60` | The longest a copy is kept for one run |
| `keep_evidence` | `8` | Runs whose logs are kept in the add-on's config folder, under `logs` |

## Bundle

A folder with `runner.json` and the executables `prepare`, `start` and, optionally, `refresh`. Restart the
add-on after changing it.

| Path | Phase | |
| --- | --- | --- |
| `/in/request.json` | prepare, start | `revision`, `source_repository`, `kind`, `parameters` |
| `/job` | prepare, start | The fetched revision; read-only in `start` |
| `/results` | prepare, start | Logs, the socket and `session.json` |
| `/state` | all | Files that `refresh` keeps up to date; read-only |
| `/work`, `/tmp` | all | Scratch space |
| `/new` | refresh | Files put here move to `/state`; `remove.txt` lists names to delete there |

When the application is ready, `start` opens a Unix socket in `/results` with group access and writes
`/results/session.json`:

```json
{"socket": "app.sock", "prefix": "/api/", "session": {"access_token": "..."}}
```

`session` is passed on to the test job together with the public address, under the name `url_field` sets.

`runner.json` keys: `url_field`, `hostname`, `loopback_hosts` (names that resolve to 127.0.0.1),
`prepare_hosts`, `refresh_hosts`, `refresh_hours`, `prepare_timeout`, `start_timeout`, `environment`, and
`mounts` (extra read-only paths, such as `{"/fixtures": "job/fixtures"}`).

## The requesting side

`client/ci_runner_request.py`, with `envelope.py` and `tunnel.py` from `ha_ci_runner/runner` beside it, is all a
workflow needs. Run them only in a job that never executes untrusted code, because it holds the shared key.
