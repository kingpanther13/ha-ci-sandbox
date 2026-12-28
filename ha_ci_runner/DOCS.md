# HA CI Runner

Tests a revision for a GitHub workflow run against its own disposable copy of an application, then deletes
everything. Up to four run at once. It is separate from **HA CI Sandbox**, which keeps long-lived copies for
you to use.

## One run

1. A trusted job in the watched repository opens a mailbox behind a free one of a few permanent Cloudflare
   tunnels and publishes a sealed pointer to it as a git ref below `refs/ci-runner/`. The tunnels end on GitHub's
   machine, never here, and Cloudflare Access refuses everyone without the credentials.
2. The add-on lists those refs over anonymous git every 10 seconds, reads the sealed request from the mailbox
   and starts it in a free slot. With no free slot, or too little memory, the request waits.
3. The bundle's `prepare` fetches the revision and `start` runs the application.
4. `test/run` runs the revision's own tests next to it, in a second sandbox, and `report` turns their output
   into the files that go back through the mailbox.
5. When the results are delivered, or the job says it is done or goes silent for three minutes, every process
   is killed and the slot's folder is deleted. A slot that cannot be cleaned is not used again until the
   add-on restarts.

## What keeps it apart from your network

- **Nothing listens.** The add-on publishes no port and opens no tunnel. All its connections go out.
- **The application and the tests have no network.** Each gets a network namespace with loopback only, so
  there is no route to your LAN, to Home Assistant or to the internet.
- **They are locked in.** Each runs as its own unprivileged user without capabilities, in its own process, mount
  and IPC namespaces, under a system-call filter. They never see the options, the share or another slot.
- **The tests see the least,** because they are the requester's code: the fetched folders the bundle names, the
  session, their own script and a socket to the application. The bundle and its state are not there. That
  socket passes on one URL prefix of the application; everything else answers 404.
- **`prepare` reaches only the hosts the bundle lists**, on port 443.
- **The add-on's own network is closed to private addresses** by a firewall it sets up and tests before
  anything starts. If that fails, nothing runs. IPv6 is off.
- **Limits per slot:** `slot_memory_mb` of memory, the time of four CPUs at low priority, 1024 processes, 6 GB written to disk. If the system
  runs out of memory, a slot is killed before Home Assistant is.
- **It holds no GitHub login.** Requests are read anonymously. For a private bundle it makes its own key pair
  and needs only a read-only deploy key.

## When the internet drops

The application and the tests do not need it, so a run goes on. The add-on ends a run only when the requesting job
says so, or when the tunnel's own service reports the job's mailbox gone for three minutes. Results are kept and
offered for up to an hour. A failed fetch of a revision is tried again.

After a crash, a power cut or a restart, the add-on tells the jobs whose runs were lost, and each asks for its run
once more. The requesting job gives up when a request gets no answer within 5 minutes, when its run failed twice, or
when there is no result after an hour. `wait` then fails without a result, so the workflow can run the tests
somewhere else.

A request counts only when its pointer and its contents are sealed with the shared key, it is less than an hour
old and it was not used before.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `repository` | | The GitHub repository to watch, `owner/name` |
| `shared_key` | | At least 32 random characters; the same value is a secret in the repository. `sealed:` followed by base64 is the key encrypted to this add-on's public key (RSA-OAEP, SHA-256) |
| `tunnel_access` | | `{"hosts": "name-*.example.com", "client_id": "...", "client_secret": "..."}`: what the tunnels' names look like, and the Access service token they ask for. The add-on calls no other tunnel. May be `sealed:` too |
| `slots` | `4` | Copies that may run at once (1-4) |
| `bundle_dir` | `/share/ha-ci-runner` | The bundle, copied into the add-on on start |
| `bundle_repository` | unset | Instead of `bundle_dir`: `owner/name@branch` of a repository whose branch holds the bundle's files, fetched on every start. Add the public key from the add-on's log as a read-only deploy key there |
| `min_free_memory_mb` | `1500` | Memory that must stay free after a slot starts |
| `slot_memory_mb` | `2000` | A slot's memory limit |
| `min_free_disk_gb` | `20` | Below this, running slots end and none start |
| `keep_evidence` | `8` | Runs whose logs are kept in the add-on's config folder, under `logs` |

## Bundle

A folder with `runner.json` and the executables `prepare`, `start`, `test/run`, `report` and, optionally,
`refresh`. Restart the add-on after changing it.

| Path | Phase | |
| --- | --- | --- |
| `/bundle` | all but `test/run` | The bundle; read-only |
| `/in/request.json` | all but `refresh` | `revision`, `source_repository`, `kind`, `parameters` |
| `/in/session.json` | `test/run`, `report` | The `session` that `start` reported |
| `/job` | `prepare`, `start` | The fetched revision; read-only in `start` |
| `/results` | `start` | Logs, the socket and `session.json` |
| `/runner`, `/app/app.sock` | `test/run` | The bundle's `test` folder, and the way to the application |
| `/in/tests.json` | `report` | `exit_code` of `test/run` |
| `/out` | `test/run`, `report` | What the tests write, at most 200 files of 16 MB, 64 MB in all; `report` gets copies of the plain files |
| `/report` | `report` | The files to send back, named in `report_files` |
| `/state` | `prepare`, `start`, `refresh` | Files that `refresh` keeps up to date; read-only |
| `/work`, `/tmp` | all | Scratch space |
| `/new` | `refresh` | Files put here move to `/state`; `remove.txt` lists names to delete there |

When the application is ready, `start` opens a Unix socket in `/results` with group access and writes
`/results/session.json`:

```json
{"socket": "app.sock", "prefix": "/api/", "session": {"access_token": "..."}}
```

`report` exits with 0 when the tests passed and with 1 when they did not.

`runner.json` keys:

- `hostname`, `environment`, and `loopback_hosts` and `test_hosts`: names that resolve to 127.0.0.1 for the
  application and for the tests
- `prepare_hosts`, `refresh_hosts`, `refresh_hours`
- `prepare_timeout`, `start_timeout`, `test_timeout`
- `mounts`: extra read-only paths for the application, such as `{"/fixtures": "job/fixtures"}`
- `test_mounts`: the same for the tests, from `job/` only
- `report_files`
- `live_files` and `live_pattern`: files in `/out`, and what of their lines goes to the requesting job's log
  while the tests run: the part the pattern matches, from the start of the line, with the session's values of
  8 characters or more replaced

## The requesting side

`client/ci_runner_request.py` is all a workflow needs. Run it only in a job that never executes untrusted code,
because it holds the shared key (`CI_RUNNER_KEY`) and the tunnels (`CI_RUNNER_TUNNELS`):

```json
{"port": 8788, "client_id": "...", "client_secret": "...", "slots": [{"host": "name-1.example.com", "token": "..."}]}
```

Each tunnel is a remotely managed one of its own that leads to `http://127.0.0.1:<port>`. A job takes one by creating
the ref `refs/ci-runner-tunnel/<number>`, so the job's token needs `contents: write` and `actions: read`.
