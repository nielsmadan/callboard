# Isolated OpenCode QA

This recipe verifies Callboard's exact native-session claiming, same-PID multi-root isolation,
exact outbound delivery, hold behavior, and startup autojoin coordination against a real OpenCode
server and Bellhop's opt-in OpenCode v2 plugin without credentials or live user state.

## Prerequisites

- `callboard` (from a checkout virtual environment or an installed binary on `PATH`)
- `bellhop` with the `opencode` v2 plugin (`bellhop integration export opencode`) and `send --session-only`
- `hooklinesinker` with OpenCode hook support (`hooklinesinker hooks install --agent opencode`)
- `opencode` (verified on `v2.2.5`)

## Isolation rules

Run everything inside a disposable directory created with `mktemp -d` (`chmod 700`):

- Set `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`, and `TMPDIR`
  inside that directory.
- Point `BELLHOP_RUNTIME_DIR` to a private `0700` subdirectory (keeping socket paths under 104 bytes).
- Install a private `hooklinesinker` consumer (`hooklinesinker install --consumer cb-oc-qa` and
  `hooklinesinker hooks install --agent opencode`) and export `BELLHOP_HOOKLINESINKER` to that binary.
- Export Bellhop's packaged plugin into `$XDG_CONFIG_HOME/opencode/plugins` with
  `bellhop integration export opencode --to "$XDG_CONFIG_HOME/opencode/plugins" --json`.
- Point `opencode.json` at a local scripted OpenAI-compatible HTTP mock on `127.0.0.1:0` so no
  external credentials, `OPENCODE_PASSWORD`, or OpenCode HTTP service state (`service.json`) files
  are needed or created.

## Scenario checklist

1. **Two simultaneous roots on one server PID.** Start one `opencode run --standalone` process with
   a disposable seeder plugin that creates two root sessions (`rootA`, `rootB`) and a child session
   (`parentID: rootA`), prompts both roots once, and waits until `bellhop sessions --json` lists
   both roots as reachable `opencode-plugin` sessions.
2. **Startup autojoin in both orders.** Configure `[autojoin]` with a generic `[[autojoin.skip]]`
   rule (for example `cwd_name_regex`):
   - Before claim: `callboard autojoin --cwd <skipped-repo> --wait 0 --json` returns
     `outcome: "skipped"`, `reason: "skip_rule"` and does not create the Callboard store.
   - After claim: the same command skips and leaves the binding unchanged; a non-skipped
     `callboard autojoin --cwd <normal-repo> --wait 0 --json` for an already-claimed root returns
     `outcome: "already_joined"` with `existing: true` and never moves the binding.
3. **Exact claims, idempotency, and rejections.**
   - With `OPENCODE_SESSION_ID=<rootA>`, `callboard join worker-a --native-session <rootA> --json`
     binds `worker-a` and succeeds identically on retry; repeat for `worker-b` with `<rootB>`.
   - Mismatched claims on either occupied handle (`rootB` claiming `worker-a`, `rootA` claiming
     `worker-b`) exit `1` with `handle_taken` and leave both bindings unchanged.
   - Wrong requested ID, cross-harness UUID, malformed ID, and child session claims fail closed
     without mutating bindings.
4. **Addressed DM, durable receipt, sibling isolation, and reply.**
   - `callboard --as driver dm worker-a "<token>" --json` delivers to `rootA` via `opencode-plugin`,
     records a confirmed Callboard receipt (`ping_state: "confirmed"`, `read_at` set, `bellhop_id`
     present), and verifies `bellhop status <bellhop_id> --json` targeted `target.kind == "session"`,
     `target.session_id == <rootA>`, and the server's `process_generation.pid`.
   - With `OPENCODE_SESSION_ID=<rootA>` (no `--as`), `callboard who --json` resolves `worker-a` and
     `callboard dm driver "<reply>" --json` sends from `worker-a`; `driver` reads the reply.
   - With `OPENCODE_SESSION_ID=<rootB>`, `callboard who --json` resolves `worker-b`, `callboard inbox --json`
     is empty, and `callboard sessions --json` agrees with caller resolution for both roots.
5. **OpenCode hold limitation.** Mark `worker-a` away (`callboard away ...`), send a DM from `driver`,
   and verify a truthful no-ring receipt (`ping: "none"`, `ping_state: null`, `bellhop_id: null`,
   `read_at: null`), zero Bellhop delivery to the mock LLM, unread visibility in `callboard inbox`,
   and clean `callboard read` + `callboard back`.
6. **Reclaim eligibility unchanged.** With `auto_reclaim_handles = ["worker-a"]`,
   `callboard doctor --reclaim-handle worker-a --json` reports `designated: true`,
   `provenance: "unverified"`, and `eligibility: "ineligible"`.
7. **Clean exit, stale-root fail-closed, and zero HTTP service state.** Verify no OpenCode
   `service.json` exists under the temporary root, stop the OpenCode server cleanly so
   `<runtime>/opencode-<pid>.sock` is removed, then send a DM to `worker-a` and confirm it fails
   closed (`ping_state: "failed"`, `bellhop_id: null`) and appears in
   `callboard admin recovery-candidates --json`.

## Running against a checkout or installed build

To re-verify an installed or development build, run the checklist in a disposable `mktemp -d`
environment passing the `callboard` and `bellhop` binaries under test (for example
`.venv/bin/callboard` from a checkout or `callboard` and `bellhop` on `PATH`) with
`ping_command = ["<path-to-bellhop>"]` in `$XDG_CONFIG_HOME/callboard/config.toml` and no
environment variables pointing at live stores or credentials.
