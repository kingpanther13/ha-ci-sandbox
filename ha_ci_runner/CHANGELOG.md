# Changelog

## 0.3.0

- Mailboxes are behind permanent Cloudflare tunnels guarded by Access, no longer behind temporary ones. The new
  option `tunnel_access` is required. The add-on still opens no tunnel and accepts no connection.

## 0.2.0

- The requester's tests run beside the application, in a sandbox of their own without a network. Only the request,
  live result lines and the results leave the add-on, which opens no tunnel any more. A bundle now needs `test/run`
  and `report`.
- Works on Home Assistant OS: the firewall uses only what its kernel has, DNS works through Docker, and Java's
  sockets are allowed.
- Copies are no longer tied to fixed CPUs, which could be a chip's slow cores.
- A run survives internet drops. A run lost to a restart, or one that failed, is asked for once more.
- Starts with Home Assistant.

## 0.1.0

- First version.
