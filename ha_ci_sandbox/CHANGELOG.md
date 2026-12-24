# Changelog

## 0.5.0

- `idle_minutes`: instances sleep when nobody uses them and wake on their next use. Data is kept.
- `shared_network`: chosen instances can reach each other, rebuilt on every start.
- `ready_path`, `needs` for an instance profile, and an optional `launcher/ready.sh` in the bundle that runs once
  the application is ready.
- Applications run as an unprivileged user per instance, and no longer see `/share` or each other's data. A bundle
  that shared a socket in `/run/sb` must use `/run/sb/shared`.
- `bundle_url` needs `bundle_sha256` when it is plain HTTP, and a changed `bundle_sha256` now replaces the
  downloaded bundle.
- An application that ends by itself starts again on its next use instead of staying down until the add-on restarts.
- Stopping the add-on gives applications up to 45 seconds to close their files.

## 0.4.0

- New `app_jar_url` + `app_jar_sha256` options, shared or per instance: replace only the
  bundle's `app.jar` with a verified download on start. Databases and profiles stay as they
  are, so a new application version needs only an options change and a restart.

## 0.3.0

- Select application bundles and persistent data profiles per instance.
- Keep existing instances and databases unchanged when no profiles are configured.
- Keep named-profile downloads separate by source and checksum.

## 0.2.0

- New `instances` option (1-8): run several independent copies of the
  application from one bundle, each in its own namespace with its own storage,
  on container ports 8080, 8081, ...

## 0.1.2

- New `notes` option: free text shown in the configuration tab and printed at
  the top of the add-on log on every start.

## 0.1.1

- A failed bundle download no longer stops the add-on; it logs and waits.
- `allowed_hosts` entries are validated as DNS names and de-duplicated.
- Stopping the add-on sends SIGTERM to the launcher instead of killing it.
- The download URL is logged without its query string.
- The container hostname resolves to 127.0.0.1 inside the sandbox.

## 0.1.0

- Initial release: network-isolated JVM bundle runner with inbound relay on
  port 8080, allow-listed HTTPS egress relays, and a startup self-test.
