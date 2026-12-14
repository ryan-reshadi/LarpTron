# Remote access and phone readiness

The mission control plane is a local HTTP server. This page records what it
does today, what a safe phone connection needs, and what must **not** be done.

## What exists

- The API and `GET /ui` bind to loopback in the documented setup.
- The local page lists missions, shows tasks, changes and recent audit, and can
  approve, reject, pause, resume, cancel and create a mission.
- There is **no authentication**. Every caller who can reach the port has full
  control of the local orchestrator: it can start a mission, which runs a model
  and a shell in a worktree.
- The page loads no external resource, sends no telemetry, and is served with
  `Content-Security-Policy`, `X-Content-Type-Options: nosniff` and
  `Referrer-Policy: no-referrer`.

## Why it must not be exposed directly

An unauthenticated write endpoint on a public interface would let anyone start
missions on this computer. The orchestrator's permission model protects the
project scope and the route into a project, not the network. Port forwarding on
a home router is not acceptable.

## Requirements before any non-loopback binding

1. **Authentication.** A token or password with a constant-time check, stored as
   a hash, sent in a header over TLS. Not a query parameter, not a cookie without
   `Secure` and `SameSite`.
2. **TLS.** A real certificate for the chosen host name; no self-signed shortcut
   on the public path.
3. **Per-action authorization.** Starting or cancelling a mission is a write.
   A read-only token must not reach `POST`.
4. **Rate limits and audit.** Log the caller, keep the existing audit rows, and
   bound failed attempts.
5. **An explicit allow-list** of remote users, and a kill switch that stops the
   server without stopping the scheduler's durable state.

None of these exist yet. The mission forbids paid tunneling and paid hosting, so
the current recommendation is below.

## Zero-cost options that keep the machine closed

| Option | Cost | What it gives | Human step |
|---|---|---|---|
| SSH port forwarding (OpenSSH on Windows, Termius or similar on the phone) | free | The phone reaches `127.0.0.1:8000` through an SSH session on the same LAN or a private network | Enable OpenSSH server, add a key, forward the port |
| WireGuard or another self-hosted VPN on the LAN | free | Private network address for the phone; same loopback-bound server | Install the client, exchange keys |
| A hosted tunnel with an account | possibly paid | Public URL | Not allowed by this mission |

SSH forwarding is the smallest safe step: the server stays on loopback, the
phone authenticates to SSH with a key, and nothing new listens on the network.
It still gives the phone full control of the orchestrator, so treat the SSH key
like the orchestrator itself.

## What a future authenticated remote layer needs

- A session store with expiry and revocation.
- A CSRF story if cookies are used; a header token avoids it.
- A strict origin check on `POST`.
- A redaction pass over mission detail (paths, environment) before it leaves the
  machine.
- A test that an unauthenticated request is refused and that a read-only token
  cannot POST.

## Status

- Local page: implemented and tested over loopback.
- Phone access: **not implemented**. The plan above is the prerequisite list, not
  a working feature. Do not describe the page as remote-ready.
