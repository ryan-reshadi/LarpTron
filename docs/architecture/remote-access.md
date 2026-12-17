# Remote access and phone readiness

The OpenUltron control plane is a local HTTP server plus a local Vite HUD. This
page records what runs today, the limits of the current setup, and the work
needed before any non-loopback access.

## What runs today

- Magnitude binds loopback at `http://127.0.0.1:10100/inference/v1`.
- OpenCode runs as a local shared service or as a private `opencode serve` per
  workspace.
- The slim Ultron API binds `127.0.0.1:8000`. It serves the canonical Work
  Item / Agent Run, conversation, notification, diagnostics and local-speech
  routes.
- The HUD runs on `http://localhost:5173/`. Its routes are `/` (Chat),
  `/ultron` (Voice Mode), `/dashboard`, `/settings` and `/logs`. Legacy
  `/agents`, `/data-sources` and `/get-started` routes redirect to `/dashboard`.
- The API `/ui` page was removed and returns 404. The HUD has no `/ui` route.

There is **no authentication**. Every caller that can reach port 8000 has full
control of the local orchestrator: it can create Work Items, start or approve
Agent Runs, send messages, and change state. Agent Runs execute an OpenCode
implementer with the user's account and a shell that is not OS-sandboxed.

The slim app adds only timezone middleware and CORS for these local origins:

- `http://localhost:5173` and `http://127.0.0.1:5173`
- `http://localhost:8000` and `http://127.0.0.1:8000`

CORS is not authentication. The slim app does not implement login, token
authorization, CSRF middleware, DNS-rebinding middleware, rate limiting or
security headers, and it does not implement a remote access layer. Rely on the
loopback bind and do not expose either port.

## Why it must not be exposed directly

An unauthenticated write endpoint on a public interface would let anyone start
runs on this computer. The orchestrator's project-scope checks, worktrees,
patch validation and CIM integration limit the configured path into a project;
they do not secure the network or confine an arbitrary implementer shell.

Port forwarding on a home router is not acceptable. Do not bind the API or HUD
to a LAN or public interface.

## Requirements before any non-loopback binding

1. **Authentication.** A token or password with a constant-time check, stored
   as a hash, sent in a header over TLS. Not a query parameter, not a cookie
   without `Secure` and `SameSite`.
2. **TLS.** A real certificate for the chosen host name; no self-signed shortcut
   on the public path.
3. **Per-action authorization.** Starting, approving or cancelling a run is a
   write. A read-only token must not reach a write route.
4. **Rate limits and audit.** Log the caller, keep the existing audit rows, and
   bound failed attempts.
5. **An explicit allow-list** of remote users, and a kill switch that stops the
   server without stopping the scheduler's durable state.

None of these exist yet. The project's zero-cost constraint rules out paid
tunneling or paid hosting.

## Zero-cost options that keep the machine closed

| Option | Cost | What it gives | Human step |
|---|---|---|---|
| SSH port forwarding (OpenSSH on Windows, Termius or a similar client on the phone) | free | The phone reaches `127.0.0.1:8000` and `localhost:5173` through an SSH session | Enable OpenSSH server on the PC, add a key, forward both ports |
| WireGuard or another self-hosted VPN on the LAN | free | Private network access while the services remain loopback-bound | Install the client, exchange keys |

SSH forwarding is the smallest safe step: the services stay on loopback, the
phone authenticates to SSH with a key, and nothing new listens on the network.
It still gives the phone full control of the orchestrator, so treat the SSH
key like the orchestrator itself.

## What a future authenticated remote layer needs

- A session store with expiry and revocation.
- A CSRF story if cookies are used; a header token avoids it.
- A strict origin check on every write route.
- A redaction pass over Work Item, run and conversation detail before it leaves
  the machine.
- A test that an unauthenticated request is refused and that a read-only token
  cannot write.

## Status

- Local API and HUD: implemented and used over loopback.
- Phone access: **not implemented**. The list above is a prerequisite plan, not
  a working feature. Do not describe the app as remote-ready.
