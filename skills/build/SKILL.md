---
name: build
description: "Run build/test/lint tasks for JVM (Gradle, Maven), Node.js (npm, yarn, pnpm, bun), Go (go, golangci-lint, make), or Python (pytest, ruff, mypy, uv, poetry) by dispatching the build-runner agent (or the harness's subagent fallback). NEVER run build tools directly when a subagent mechanism is available — always delegate."
---

# Build

Run build, test, or lint tasks by dispatching the **build-runner** agent (or following the harness fallback hierarchy below).

## Protocol

### Step 1: Dispatch build-runner agent

Choose the dispatch tier that matches your harness:

**Locating `references/build-runner.md` (tiers 2–5):** Read `${CLAUDE_SKILL_DIR}/references/build-runner.md`. If `${CLAUDE_SKILL_DIR}` was not pre-expanded by your harness, resolve this skill's directory from the path of this `SKILL.md` file (for example, the path listed in `<skills>`) and read `<skill-dir>/references/build-runner.md`.

1. **Claude Code:** Dispatch via the `Agent` / `Task` tool with `subagent_type: "build-forge:build-runner"`. Never substitute a general-purpose agent in Claude Code — it lacks the runner's `tools:` allowlist; if `build-forge:build-runner` is unavailable in Claude Code, stop and report the broken plugin load to the user.
2. **Grok:** Read `references/build-runner.md` from this skill's directory, then attempt `spawn_subagent` with `subagent_type: "build-forge:build-runner"` (Grok accepts the key although its schema may not list it) and a prompt built as described under **Runner prompt (tiers 3–4)** below. Grok currently does not load the typed runner from this plugin (it ignores the file path in the manifest's `"agents"` field), so expect the typed call to fail; then dispatch a general-purpose subagent with the same prompt (tier 4). Because the prompt carries the protocol path and its Non-Destructive Contract, even an agent type Grok substitutes silently receives the protocol.
3. **Antigravity (`agy` CLI & App):** Read `references/build-runner.md` from this skill's directory, then call `invoke_subagent` with `TypeName: "self"`, `Model: "flash"` (if `flash` is not among `invoke_subagent`'s `Model` choices, omit `Model`), `Role: "Build Runner"`, and a `Prompt` built as described under **Runner prompt (tiers 3–4)** below. Note the dispatch time. Before ending each turn while the runner has not reported, arm a bounded wake-up with `schedule`: `TimerCondition: "<subagent id>"`, `DurationSeconds` = the time left until 25 minutes after dispatch (at least 60; 25 minutes exceeds the runner's ~20-minute wait budget), and `Prompt: "Check on build-runner subagent <subagent id>"`; then end your turn without polling. The runner's result is the first message from it — its `send_message`, or the most recent response quoted in an idle notice — that starts with a report header (`BUILD SUCCESSFUL`, `BUILD FAILED`, `INFRASTRUCTURE FAILURE`, `MIXED PROJECT DETECTED`, or `SCRIPT NOT FOUND`). An idle notice ("Subagent … has gone idle" / "… went idle without reporting anything back") or a message without such a header means the runner is waiting for its background build: it is not a result and not an agent that returned while its build is still running — arm the timer again as above and end your turn. If 25 minutes pass with no report, send the subagent one message asking it to report its result or its build's status, and arm one last 600-second timer the same way; if it still has not reported, tell the user that build-runner did not report back (give the subagent id) — do not dispatch a new build and do not run the Daemon Recovery Procedure on that basis alone.
4. **Other harnesses with subagents (Codex, OpenCode, etc.):** Read `references/build-runner.md` from this skill's directory, then dispatch a general-purpose subagent with a prompt built as described under **Runner prompt (tiers 3–4)** below.
5. **Harnesses without subagents:** Read `references/build-runner.md` from this skill's directory and execute the build directly in the current session following the exact same protocol, non-destructive constraints, and output format; note in your report that no isolated subagent was available. In this mode the session plays both roles — it follows the runner protocol (including its ban on managing daemons) while running the build, and after an INFRASTRUCTURE FAILURE report it switches to the caller role and handles it per Step 2 and the Daemon Recovery Procedure.

**Runner prompt (tiers 3–4):** Do not paste the whole protocol into the prompt. Build it from three parts: (1) the instruction "Before running any command, read the build-runner protocol at <path> in full — in several reads if your file tool caps the number of lines per read — and follow it exactly. If you cannot read it, run nothing and report BUILD FAILED stating that the protocol file at <path> could not be read.", with `<path>` replaced by the literal absolute path of `references/build-runner.md` resolved as described under "Locating `references/build-runner.md`" above; (2) the protocol's `### Non-Destructive Contract (All Harnesses)` section, copied verbatim from that file; (3) the user's build task and any known stack context. If the runner reports that it could not read the protocol file, dispatch it once more with the full protocol text pasted into the prompt in place of part (1); that re-dispatch ran no build and does not count toward the build-run limit.

Pass the user's requested task in the prompt. Examples:

**JVM projects:**
- User says "build" → prompt: "Run ./gradlew build"
- User says "build debug APK" → prompt: "Run ./gradlew assembleDebug"
- User says "build release AAB" → prompt: "Run ./gradlew bundleRelease"
- User says "run tests" → prompt: "Run ./gradlew test"
- User says "run lint" → prompt: "Run ./gradlew lintDebug"
- Project without a Gradle wrapper → use `gradle` in place of `./gradlew` in these prompts (e.g., "Run gradle build")

**Node.js projects:**
- User says "build" → prompt: "Run build"
- User says "run tests" → prompt: "Run tests"
- User says "run lint" → prompt: "Run lint"
- User says "npm test" → prompt: "Run npm test"
- User says "bun test" → prompt: "Run bun test"
- User says "type check" (Vue project) → prompt: "Run Vue type check"

**Go projects:**
- User says "build" → prompt: "Run go build ./..."
- User says "run tests" → prompt: "Run go test ./..."
- User says "run lint" → prompt: "Run golangci-lint run"
- User says "run vet" → prompt: "Run go vet ./..."
- User says "make build" → prompt: "Run make build"

**Python projects:**
- User says "run tests" → prompt: "Run pytest"
- User says "run lint" → prompt: "Run ruff check ."
- User says "run type check" → prompt: "Run mypy ."
- User says "pytest -k test_foo" → prompt: "Run pytest -k test_foo"
- User says "tox" → prompt: "Run tox"

**Unknown project type or generic request:**
- User says "build" (no obvious stack) → prompt: "Build the project"
- User says "run tests" (no obvious stack) → prompt: "Run tests"

The runner will auto-detect the project stack. If you know the stack from context, include it in the prompt for faster execution. If project rules or a hook name `remote-run`, keep `remote-run` in the command passed to the build-runner (for example, `remote-run -- ./gradlew build`).

**Do not run ANY build/test/lint/type-check command directly when a subagent mechanism is available — always delegate via Step 1. This includes not only the tools listed above, but also vue-tsc, tsc, eslint, prettier, cargo, and any other command whose purpose is building, testing, linting, or verifying code.**

### Dispatch discipline

- Strictly one build-runner at a time: never dispatch a new agent while a previous one has not returned its result — including chains like `ktlintFormat` → retry build.
- If an agent returns while its build is still running in the background (protocol violation or agent death), do not dispatch a new build right away: tell the user, and treat the next failure as an INFRASTRUCTURE FAILURE with a live lock owner (run the Daemon Recovery Procedure below before any retry). In Antigravity, an idle notice without a report header is not a return (see tier 3).
- If the user changes or refines the request while a build-runner is working, wait for its report first, then dispatch a new agent with the updated task.

### Step 2: Handle agent result

(All build-runner dispatches below use Step 1's harness dispatch.)

**Success** — report success, show build time

**INFRASTRUCTURE FAILURE** (lock timeout / daemon problem / orphaned background build, reported by the agent) —
1. Recommended Action `safe to retry` (lock owner dead) — dispatch one retry immediately.
2. Recommended Action `run daemon recovery procedure first` (lock owner alive, or an orphaned background build) — run the Daemon Recovery Procedure below, then dispatch ONE retry.
3. If the retry fails with another INFRASTRUCTURE FAILURE — stop and report to the user; do not loop.
4. Malformed report (INFRASTRUCTURE FAILURE without a recognizable Recommended Action) — treat as BUILD FAILED; never run daemon recovery on uncertain grounds.
5. If the build ran on another machine (`remote-run: running on "<machine>"` in the report), never run the Daemon Recovery Procedure for it, even when the user says the build is stuck: `gradlew --stop` would abort the heavy run that stayed on this machine and leave the remote one alone. To stop a remote run, stop its `remote-run` command.

**User reports a stuck/hung Gradle build** — when `remote-run` is in use, check the running build's output first: if it shows `remote-run: running on "<machine>"`, do not run the Daemon Recovery Procedure (stop its `remote-run` command instead); run the Daemon Recovery Procedure directly only once the build is confirmed local (it does not require a prior agent report).

**Ktlint / Spotless format errors** (Gradle, when configured) —
1. Dispatch new build-runner agent with `./gradlew ktlintFormat` or `./gradlew spotlessApply` (whichever plugin is configured in the project); use `gradle` instead of `./gradlew` when the project has no wrapper
2. If fixed — dispatch build-runner agent again to retry build
3. If not fixed — show remaining errors

**Checkstyle / Detekt style errors** (Gradle) —
1. Show style violations
2. Do not attempt to auto-fix

**Compilation errors** (all stacks) — show errors, do not attempt to fix

**Test failures** (all stacks) — show failed tests with reason

**Dependency issues** (go) — suggest `go mod tidy`

**Lint errors** (golangci-lint) — show violations, do not attempt to fix

**Dependency issues** (python) — suggest install command for detected package manager

**Lint errors** (ruff) —
1. Dispatch new build-runner agent with `ruff check --fix .`
2. If fixed — dispatch build-runner agent again to retry lint
3. If not fixed — show remaining errors

**Type errors** (mypy/pyright) — show errors, do not attempt to fix

**Mixed project detected** — report to user that multiple stacks were found, ask which to build

## Daemon Recovery Procedure

Run in the MAIN session on Unix-like hosts — the build-runner agent must never kill daemons. The commands below (`./gradlew --stop`, `jps`, `ps`, `kill`, `jstack`, and cooldown waits) are recovery commands, not build/test/lint commands: the "always delegate to build-runner" rule does NOT apply to them — run them directly, never dispatch them to build-runner. Use when an INFRASTRUCTURE FAILURE report says the lock owner is alive (or reports an orphaned background build), or when the user reports a stuck build that is confirmed local (when `remote-run` is in use, check the build's output first and stop the `remote-run` command instead if it shows `remote-run: running on "<machine>"`). On Windows, run it from Git Bash or WSL; when `ps` there cannot see the Gradle process (Git Bash's `ps` lists only its own processes), skip steps 3–4 and report the owner PID to the user instead of killing it.

**Harness notes:**
- **Antigravity (`agy` CLI & App):** When terminal sandboxing is active (`BypassSandbox` is exposed), run `jps`, `./gradlew --stop`, `ps`, `kill`, and `jstack` with `BypassSandbox: true` (keeping `toolSummary` identical if retrying after a sandbox block) so host daemons outside the sandbox are visible and signalable. For the 15 s and 20 s cooldown pauses in steps 4–5, use `schedule` (one-shot timers with `DurationSeconds: 15`, `Prompt: "Continue the Daemon Recovery Procedure: check whether the owner PID survived"` and `DurationSeconds: 20`, `Prompt: "Continue the Daemon Recovery Procedure at step 6 (dispatch one retry)"`) instead of standalone shell `sleep`, and end your turn to wait for the timer wakeup.
- **Claude Code:** Pass an explicit `600000` ms timeout on `./gradlew --stop` (or `gradle --stop`).
- **Other sandboxed hosts (e.g., Codex):** Request sandbox escalation so host daemons are visible and signalable; if escalation is unavailable or denied, print the exact recovery steps below for the user to run manually.

1. Run `jps -lv | grep -E 'GradleDaemon|KotlinCompileDaemon'` and note the list (to compare after `--stop`).
2. Run `./gradlew --stop` in the project directory. This stops EVERY Gradle daemon of this Gradle version on the host — daemons of other projects and IDEs on the same version included (the daemon is shared by version, not by project) — and it does NOT spare busy ones: a busy daemon aborts its in-flight build, failing that build with `Gradle build daemon has been stopped: stop command received`. That collateral is acceptable on a single-project host: recovery runs precisely because a hung daemon holding a global `~/.gradle` lock is already wedging the builds that share it. A hung daemon also does not acknowledge the stop request, so `--stop` can run for minutes — give the call a generous explicit timeout (`600000` ms in Claude Code), and if it is moved to the background anyway, do not wait for it: proceed to step 3 (steps 3–4 deal with the unresponsive owner directly). On a shared multi-project host, aborting neighbors' builds may be unacceptable — when the report names a live owner PID, skip `--stop` and go straight to the identity-checked owner kill in steps 3–4. If the project has no `gradlew` wrapper, run `gradle --stop` instead (the project builds with the installed `gradle`); skip this step only when neither is available.
3. Target ONLY the lock owner from the agent's report: run `ps -o pid,stat,args -p <owner pid>` and confirm it is still a Gradle/Kotlin daemon (guards against PID reuse; the command line does not reveal which project owns it). If it belongs to another project, an IDE, or another session — do NOT kill it; report to the user and ask. If the report has no owner PID (orphaned background build, manual trigger) — skip steps 3–4: `--stop` plus the pause usually suffices, and a persisting hang will surface a lock owner on the retry.
4. If confirmed and still alive: `kill <owner pid>`; wait 15 seconds (`sleep 15`, or a `schedule` one-shot timer with `DurationSeconds: 15`, `Prompt: "Continue the Daemon Recovery Procedure: check whether the owner PID survived"` in Antigravity); if it survives — `kill -9 <owner pid>`.
5. Wait 20 seconds (`sleep 20`, or a `schedule` one-shot timer with `DurationSeconds: 20`, `Prompt: "Continue the Daemon Recovery Procedure at step 6 (dispatch one retry)"` in Antigravity) before retrying — a cancelled daemon is not reused, and an instant retry spawns extra cold daemons.
6. Dispatch ONE retry via Step 1's harness dispatch. The retry will be slow (cold Gradle and Kotlin daemons) — slow is not hung. If it fails with ANOTHER live lock owner: repeat the identity check from step 3 for the new PID once, then stop — report to the user instead of looping. If it hangs again: find the daemon PID via `jps` and capture `jstack <pid> | head -200`, then report to the user.

## Limitations
- Maximum 4 build runs total per skill invocation: up to 3 attempts on build/code errors plus at most 1 retry after an INFRASTRUCTURE FAILURE. Auto-fix commands (`ktlintFormat`, `spotlessApply`, `ruff check --fix .`) do not count as build runs.
- Dispatch is strictly sequential — one build-runner at a time. This protects against self-duplication only: other agent sessions, IDEs and terminals still share `~/.gradle`.
- Never dispatch long-running/watch commands (`bootRun`, `--continuous`, dev servers) to build-runner — they never finish and break the wait protocol.
- No dispatch timeout: if build-runner itself hangs (harness/model error), the skill cannot detect it — known limitation. In Antigravity, tier 3 bounds the wait with a `schedule` timer on the subagent id.
- Each run — new agent with clean context

## Output format
Use format from build-runner agent:
- BUILD SUCCESSFUL + time
- BUILD FAILED + error details
- INFRASTRUCTURE FAILURE + cause, details, recommended action (handled per Step 2)
