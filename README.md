# HA CI Sandbox

A Home Assistant add-on repository with two add-ons. **HA CI Sandbox**
runs a JVM application bundle in a network-isolated sandbox: reachable from
your LAN on one port, able to reach only an allow-list of hostnames over
HTTPS, and nothing else.

## Install

1. In Home Assistant go to **Settings → Add-ons → Add-on store → ⋮ →
   Repositories** and add `https://github.com/kingpanther13/ha-ci-sandbox`.
2. Install **HA CI Sandbox**. The image is built on your machine (amd64 only).
3. Put a bundle in `/share/ha-ci-sandbox/` (or set `bundle_url`), then start
   the add-on. See `docs/BUNDLE.md` for what a bundle is.

The add-on's documentation tab describes the options, the sandbox, running
several instances with shared or separate bundles and data profiles, and the startup self-test.

## HA CI Runner

**HA CI Runner** tests a revision for a GitHub workflow run beside its own
disposable copy of an application, neither with a network, and deletes both once
the results are delivered. Its documentation tab describes the isolation, the
options and the bundle.
