# HA CI Sandbox

Runs a JVM application bundle inside a sandbox that has no network access of
its own. The application can be reached from your LAN on one port, and it can
reach a short allow-list of hostnames over HTTPS. Nothing else resolves or
connects.

## How it works

- The application runs in its own network namespace with only a loopback
  interface, and in a private mount namespace.
- Each instance runs as its own unprivileged user without capabilities. It sees
  neither the share nor another instance's data.
- Inbound: LAN port 8080 is relayed over a Unix socket into the sandbox, to
  the application's port 8080.
- Outbound: each allowed hostname is given a loopback alias (127.0.0.11,
  127.0.0.12, ...) in the sandbox's private `/etc/hosts`. A listener on that
  alias relays raw TCP to `<hostname>:443` outside the sandbox. TLS is
  negotiated end to end between the application and the real host; the add-on
  never terminates or inspects it.
- DNS is disabled inside the sandbox (empty `resolv.conf`), so only the
  aliases resolve.

## Bundle

The add-on does nothing until a bundle is present. A bundle is a directory
containing:

- `app.jar` — the application
- `launcher/start.sh` — an executable script that starts it (see the
  repository's `docs/BUNDLE.md` for the contract)

Provide it in one of two ways:

1. Copy it to the `share` folder at the path set by `bundle_dir`
   (default `/share/ha-ci-sandbox`).
2. Set `bundle_url` to a `.tar.gz` of the same layout; it is downloaded once
   into the add-on's private storage. Set `bundle_sha256` to have the download
   verified.

The bundle is copied to a writable work directory inside the add-on before the
launcher runs, so the `share` copy is never modified.

### Replacing only `app.jar`

Set `app_jar_url` to an HTTP(S) URL of a new `app.jar` and `app_jar_sha256` to its SHA-256
(required). On start the add-on downloads it once into its private storage (cached by
checksum), verifies it, and copies it over the bundle's `app.jar` in the instance's working
copy. The bundle on the share, the launcher and every database stay untouched, so moving an
instance to a new application version is an options change and a restart, with no file
copied onto the share. Jars no longer named by any instance are deleted on start.

An instance in `instance_profiles` may set its own `app_jar_url` / `app_jar_sha256`. Like the
bundle settings, the shared values apply only to instances without their own bundle source.
If the download or the checksum fails, that instance waits instead of starting the bundle's
original `app.jar`; fix the option and restart.

## Multiple instances

With `instances: N`, the add-on starts N copies of the launcher, each in its
own network namespace (so each may bind port 8080) with its own persistent
storage. The launcher always sees `/data/work` and `/data/hub`; for instance
N > 1 those are bind mounts of `/data/work-N` and `/data/hub-N`. Instance N is
reached on container port 8080+N-1; map the ports you need in the add-on's
Network section. Each instance runs the startup self-test on its own port.

### Different versions and saved data

Use `instance_profiles` to select a bundle and persistent data profile for an
individual instance. For example, keep the current instance unchanged and run
another version alongside it:

```yaml
instances: 2
bundle_dir: /share/ha-ci-sandbox
instance_profiles:
  - instance: 2
    profile: preview-v2
    bundle_dir: /share/app-preview-v2
```

Instance 1 keeps its existing database. Instance 2 uses the selected bundle
and a new database in `/data/profiles/preview-v2/instance-2/hub`. The launcher
still sees `/data/hub` and `/data/work`. Profile names allow letters, digits,
underscores and hyphens (1–64 characters, starting with a letter or digit).

Restart the add-on after changing profiles or bundles; this restarts every
instance. Choose a different profile when trying another version to give it
fresh data. Returning to the previous profile and instance number reuses that
profile's saved data. Removing an entry returns that instance to its original
storage; it does not delete the named profile. No database is copied or migrated
automatically. Even when two instances use the same profile name, they keep
separate databases.

Each entry may instead supply `bundle_url` and `bundle_sha256`. Downloads for
named profiles are cached separately by source and checksum; changing either
selects a new cache on restart. An explicit bundle source does not fall back to
the shared bundle or shared download URL. A profile with no source overrides
inherits the global bundle settings. Download or checksum failures leave only
that instance waiting for its bundle; other instances can still start. Restart
to retry a failed download. A missing directory bundle waits for it to appear.

## Sleeping instances

With `idle_minutes` set, an instance runs only while it is used. It starts when somebody opens its port and
stops after that many minutes without any use; its database and settings stay on disk. The application gets 45
seconds to close its files.

- While it starts, a browser gets a page that reloads by itself. Any other client gets HTTP 503 with
  `Retry-After` and should ask again.
- Use means data sent to the application. A page that is only left open does not keep an instance awake, unless
  that page keeps sending requests. Its web socket retries do not wake one either.
- An instance whose application ends by itself, for example to restart, is started again by its next use. This
  also holds without `idle_minutes`.
- An instance profile with `needs: N` wakes instance N together with itself and keeps it awake. Use it for an
  instance that is only a front for another one.

An application counts as ready when it answers HTTP at all, or when `ready_path` answers 200. An instance with
`needs` does not use `ready_path`.

## Shared network

Instances listed in `shared_network` also get a network interface with the address 10.99.0.1N/24, on which they
reach each other on any port. It leads nowhere else: it has no gateway, and the add-on itself is not on it. It is
built every time an instance starts, so it survives sleep and restarts.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `instances` | `1` | How many independent copies of the application to run (1-8). Instance N listens on container port 8080+N-1 (map the port in the Network section) and keeps its own storage, so all instances share one bundle but nothing else. |
| `instance_profiles` | `[]` | Per-instance overrides: `instance`, `profile`, and optional `bundle_dir`, `bundle_url`, `bundle_sha256`, `app_jar_url`, `app_jar_sha256`, `needs`. Unlisted instances keep the original shared bundle and existing data paths. |
| `bundle_dir` | `/share/ha-ci-sandbox` | Directory on the share holding the bundle |
| `bundle_url` | unset | Optional tarball to download when no bundle is present |
| `bundle_sha256` | unset | SHA-256 of that tarball; required when `bundle_url` is plain HTTP |
| `app_jar_url` | unset | Optional `app.jar` that replaces the bundle's own on start (databases untouched) |
| `app_jar_sha256` | unset | SHA-256 of that jar; required with `app_jar_url` |
| `allowed_hosts` | GitHub hostnames | Hostnames the application may reach on port 443 |
| `idle_minutes` | `0` | Stop an instance after this many minutes without use and start it on its next use; `0` keeps all running |
| `ready_path` | unset | Path that answers 200 once the application is ready, such as `/status` |
| `shared_network` | `[]` | Instances that can reach each other, such as `[1, 2]` |
| `java_opts` | `-Xms336m -Xmx336m ...` | Passed to the launcher as `JAVA_OPTS` |
| `log_level` | `info` | `debug` traces every shell command |
| `notes` | unset | Free text for operators (what the bundle is, how to reach it). Printed at the top of the add-on log on every start. |

## Startup self-test

On every start of an instance the add-on checks, from inside the sandbox, that each allowed
host resolves to its alias, that a TLS connection to the first allowed host
succeeds through the relay, that an unlisted host and a direct IP are
unreachable, and that port 8080 is reachable from outside. Results are in the
add-on log as `Self-test ...: OK` or `FAILED`.

## Lifecycle

If the launcher exits, the add-on stays up, and the next use of that instance
starts it again. The add-on is `boot: manual` and does not
start with Home Assistant.
