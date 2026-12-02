# Security model

MobileLab runs a device control plane on a GitHub Actions runner and exposes it
over the public internet for the length of one session. This document states
exactly what is exposed, what is not, and what an attacker would need.

## Threat model

An attacker can:

- reach any URL the tunnel publishes (quick tunnels are public hostnames),
- read anything a workflow logs or uploads as an artifact,
- open a pull request (if the repository accepts untrusted PRs).

An attacker cannot (by design): reach `127.0.0.1` on the runner, read repository
secrets from a fork PR, or see another workflow run's traffic.

## What is exposed

| Surface | Exposure | Protection |
| --- | --- | --- |
| MobileLab HTTP API | via cloudflared quick tunnel | bearer token on every route except `/v1/health` |
| Web UI | same origin | token exchanged for an `HttpOnly`, `SameSite=Strict` cookie; the token travels in the URL fragment, never a query string |
| Device stream | same origin, `/v1/sessions/{id}/stream.mjpeg` | same token/cookie gate |
| `serve-sim` preview | loopback only | never published; no `--auth-token` is needed because nothing outside the runner can reach it |
| ADB | loopback `127.0.0.1:5554/5555` | never forwarded, never tunnelled |
| Runner shell | not exposed | `--allow-exec` is never passed to `serve-sim`; MobileLab has no exec endpoint |

`/v1/health` is the only unauthenticated route: it returns `{"ok": true, "service":
"mobilelab", "version": ...}` plus the session count, and is used by the CLI to
tell "wrong URL" from "wrong token". It reveals nothing an attacker could use.

## Tokens

- Generated per run with `secrets.token_urlsafe(32)` (256 bits) unless
  `MOBILELAB_TOKEN` is supplied by the caller.
- Compared with `secrets.compare_digest` (constant time).
- Masked in logs (`::add-mask::`) and never written to the step summary.
- Written to `runs/connection.json` only so a client job can pick it up from an
  artifact; artifacts from a public repository are public, so **do not flip
  `publish_connection` on a public repo with real devices** (see
  `.github/workflows/e2e-remote.yml`, which passes the token through a
  job-scoped artifact in a private-workflow pattern).
- Expires with the job: the daemon dies, the tunnel dies, the simulator is
  destroyed.

Failed auth attempts are counted per process; more than 10 failures in 60 s is
logged as a warning (a token of this size cannot be brute-forced; the counter
exists to make abuse visible in the run log).

## Session isolation

Each session gets its own CoreSimulator device (iOS) or AVD (Android), its own
artifact directory, its own log file and its own locks. Two sessions never share
a device: iOS sessions always resolve to a distinct UDID, Android sessions bind
to a fixed `emulator-5554` port inside a single job, so the daemon refuses a
second concurrent Android session in the same runner (documented limitation in
`docs/LIMITATIONS.md`).

## Untrusted code

- The reusable workflows take `permissions: contents: read` and do not check out
  with persisted credentials.
- Interactive/agentic sessions are started by `workflow_dispatch` (or by trusted
  `workflow_call` sites), never from a `pull_request` trigger.
- App installation requires a file already on the runner; nothing in the API can
  fetch arbitrary URLs to install.
- `install_app` on iOS refuses device `.ipa` archives (simulator bundles only),
  which removes the easiest "run someone else's signed code" path.

## Reporting

Open a private security advisory on the repository. Do not file a public issue
for a token leak or an auth bypass.
