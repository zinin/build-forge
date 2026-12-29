# Changelog

All notable changes to build-forge will be documented here.

## [0.6.0] - 2026-12-30

### Added
- **`repos` in the `[[machine]]` table of `remote.toml`:** limits a machine to the listed repositories, for a machine that lacks the JDK, Docker, or memory another project needs. `remote-run` skips such a machine for other repositories without contacting it and names the reason, `--on` refuses with exit code `75`, `remote-run status` shows the limit, and a path that no `[[repo]]` has is a config error.

## [0.5.0] - 2026-12-29

### Added
- **Optional remote build offloading (`remote-run`):** `bin/remote-run` and the `remote_run` package offload heavy Gradle and Cargo runs over SSH to another Linux machine configured in `~/.config/build-forge/remote.toml` (example in `skills/build/references/remote.example.toml`), syncing the git worktree and initialized submodules (excluding ignored files outside the index) under the remote `root` without touching `origin`, running inside a `systemd-run --user` transient service, copying configured reports back, and providing `remote-run status` and `remote-run --explain`.
- **`PreToolUse` hooks for Claude Code (`claude-hooks/hooks.json`, registered via `.claude-plugin/plugin.json`) and Antigravity (`hooks.json` in the plugin root):** intercept direct heavy Gradle/Cargo commands when `~/.config/build-forge/remote.toml` exists and ask the agent to re-run them through `remote-run`.

### Changed
- **`build-runner` protocol, `build` skill, and `tools:` allowlist:** added `Bash(remote-run:*)` to `claude-agents/build-runner.md` (expanding the allowlist to 44 entries), added the `Commands Run Through remote-run` rules to both `skills/build/references/build-runner.md` and `claude-agents/build-runner.md`, updated `skills/build/SKILL.md` to preserve `remote-run` in runner commands and never run local Daemon Recovery for builds running on another machine, told Antigravity runners to start `remote-run` with `BypassSandbox: true`, and documented remote runs and the personal settings of both agents in `README.md`.

## [0.4.0] - 2026-12-01

### Added
- **Native Antigravity plugin manifest** (`.antigravity-plugin/plugin.json`, schema v1, `suggestedPrompts`), passing `agy plugin validate . --strict` with 0 errors and 0 warnings.
- **Canonical cross-agent build-runner protocol** (`skills/build/references/build-runner.md`) with harness-specific execution rules for Claude Code, Antigravity (`agy` CLI & App), and other harnesses, plus an explicit non-destructive behavioral contract.
- **Standard-library `unittest` test suite** (`tests/`, Python 3.9+, runnable via `python3 -m unittest discover -s tests`) covering `google_maven_helper.py`, `gradle_plugin_helper.py`, plugin manifest parity, `claude-agents/build-runner.md` ↔ `skills/build/references/build-runner.md` body sync, skill/doc invariants, and `agy plugin validate . --strict` when `agy` is installed.

### Changed
- **`build-runner` layout, model, and allowlist:** moved Claude Code's typed agent from root `agents/build-runner.md` to `claude-agents/build-runner.md` (registered via `"agents": ["./claude-agents/build-runner.md"]` in `.claude-plugin/plugin.json`), expanded its build/read-only `tools:` allowlist to 43 entries (adding `./mvnw`, `gradle`, `/usr/libexec/java_home`, `tsc`, `vue-tsc`, `eslint`, `prettier`, `flake8`, `pylint`, `cargo`, `rustc`), switched `model` from `sonnet` to `haiku`, and removed the root `agents/` directory for Antigravity compatibility.
- **Cross-agent `/build-forge:build` dispatch and graceful fallback:** `skills/build/SKILL.md` keeps strict typed dispatch in Claude Code, tries typed `spawn_subagent` with fallback on Grok, dispatches `invoke_subagent(TypeName: "self", Model: "flash", Role: "Build Runner")` with reactive async waiting (`WaitMsBeforeAsync`, `NotificationTimeoutSeconds`, `manage_task`) and `BypassSandbox: true` retry guidance in Antigravity, and falls back to a general-purpose subagent (or direct execution when no subagent tool exists) on Codex, OpenCode, and other hosts. Daemon Recovery adds Antigravity `BypassSandbox: true` and `schedule` timer guidance and escalation guidance for other sandboxed hosts. On Grok the typed runner is no longer loaded (Grok ignores file paths in `"agents"`), so `build` sends the protocol path and its Non-Destructive Contract with the typed attempt and runs a general-purpose subagent with the same prompt when it fails — this replaces 0.3.0's rule of stopping instead of using a stand-in.
- **Vendor-agnostic JDK discovery and generalized build-runner rules:** removed hardcoded Ubuntu Azul Zulu paths (`/usr/lib/jvm/zulu17|21|25`), the hardcoded fallback to Java 21, and the hardcoded `ui/tsconfig.json` Vue path. `build-runner` now discovers JDKs across `AGENTS.md`/`GEMINI.md`/`CLAUDE.md` explicit paths, the build tool's own JDK (`./mvnw -v` / `./gradlew --version`, honoring a pre-set `JAVA_HOME` and `org.gradle.java.home`), `java -XshowSettings:properties -version`, macOS `/usr/libexec/java_home -F -v <N>`, `~/.gradle/gradle.properties` and project `gradle.properties` (`org.gradle.java.installations.paths`), and standard install roots (`/usr/lib/jvm/`, SDKMAN, `~/.jdks/`, Mise, asdf) via `release` files (build-file language levels are treated as minimums and Gradle `jvmToolchain` requests are left to Gradle's toolchain resolution, while a version in project instructions stays exact); supports `./mvnw` and wrapperless `gradle`, generic Vue `vue-tsc` checks, and both `ktlintFormat` and `spotlessApply` formatters. `build-runner` and `deps-update` inspect `AGENTS.md`, `GEMINI.md`, and `CLAUDE.md` project instruction files.
- **Cross-agent updater skills (`google-maven-updater`, `gradle-plugin-updater`, `deps-update`):** added `${CLAUDE_SKILL_DIR}` fallback resolution from `SKILL.md` (e.g. `<skills>`), Antigravity `BypassSandbox: true` and general sandbox escalation guidance for network errors, multi-harness `sonatype-mcp` tool conventions (`mcp__sonatype-mcp__*`, `# sonatype-mcp` / `call_mcp_tool`, `mcp__sonatype_mcp__*`, `sonatype-mcp__*` via `use_tool`), graceful skip when `sonatype-mcp` is not connected, bare and namespaced sibling skill references, Gradle Version Catalog (`gradle/libs.versions.toml` / `*.versions.toml`) and `settings.gradle(.kts)` discovery in `gradle_plugin_helper.py find-files` and updater skills, Android Gradle Plugin (`com.android.tools.build:gradle`) lookups via `google-maven-updater`, and post-update verification via the `build` skill instead of direct `./gradlew build`.
- **Documentation (`README.md`):** documented multi-host command conventions, install steps for Claude Code, Antigravity (CLI and App), Grok, Codex, and OpenCode / `~/.agents/skills/`, multi-harness `sonatype-mcp` and sandbox setup, `haiku` / `flash` runner configuration, and the `unittest` verification command.
- **Node.js auto-install keeps the lockfile:** when `node_modules/` is missing, `build-runner` installs with `npm ci` / `--frozen-lockfile` if the project has a lockfile (reporting `BUILD FAILED` when the lockfile is out of sync instead of rewriting it), and with a plain `<pm> install` only when there is no lockfile, naming the lockfile it created; the non-destructive contract lists these outputs explicitly.

### Fixed
- **`google_maven_helper.py` error discrimination and exit codes:** distinguishes HTTP 404 (`"not_found"`), non-404 HTTP errors (`"http"`), network/timeout/`HTTPException` errors (`"network"`), and XML parse errors (`"parse"`) via `"error_type"`, propagates errors in `groups` and `search` instead of reporting `"success": true, "total": 0` or misreporting network blocks as `"Group not found"`, and exits with code `1` on failures while still printing JSON to stdout.
- **`gradle_plugin_helper.py` error discrimination and exit codes:** reports `"error_type"` (`"not_found"`, `"http"`, `"network"`, `"parse"`, `"unexpected"`), classifies `TimeoutError`/`OSError`/`HTTPException` as `"network"`, and exits with code `1` whenever `"success"` is `false`; `versions` reports `"parse"` instead of guessing a version from page text when the page has neither version links nor the `plugin-id-version` tag.
- **`deps-update` MCP version check ordering:** aligned Gradle (`2c`) and Maven (`2a`) dependency checks to call `getLatestComponentVersion` first as the version source of truth and treat `getRecommendedComponentVersions` as optional, avoiding missed updates when `toVersions` is empty.
- **`gradle-plugin-updater` tool wording:** replaced legacy `view` / `str_replace` references with harness-agnostic wording.

## [0.3.0] - 2026-09-27

### Changed
- **Renamed from claude-forge to build-forge.** `/claude-forge:build` is `/build-forge:build`,
  the agent is `build-forge:build-runner`, the updater skills are `build-forge:*`. Permission
  rules that name the old skills (`Skill(claude-forge:…)`) need the new name.
- **`deps-update` is a skill now** (`skills/deps-update/`): Codex loads skills, not commands.
  The invocation stays `/build-forge:deps-update`.
- **On Grok, `build` dispatches build-runner by type**: `spawn_subagent` with
  `subagent_type: "build-forge:build-runner"`. The skill named only the Task tool, and Grok ran
  a general-purpose stand-in without the runner's tool limits. The skill now forbids a
  stand-in: if the typed call fails, it stops and tells the user (not yet exercised on Grok).
- **build-runner reports a missing tool instead of installing it**: no `sudo`, package manager
  or install command, just BUILD FAILED naming the tool. Grok may not enforce the agent's
  `tools:` allowlist, and a stand-in runner there ran `sudo apt-get install`.

## [0.2.0] - 2026-07-18

### Changed
- `build-runner` agent hardening against hung/slow builds: explicit 30-minute Bash timeout ask on every build command (dependency installs included; harness-clamped to the host ceiling), one-build-at-a-time rule, bounded wait protocol for commands moved to the background (until-loop polling of the task output file, wait budget, orphaned-build reporting — never a re-run), `--console=plain` on every Gradle invocation and `-B` on Maven, INFRASTRUCTURE FAILURE report format with lock-owner diagnostics and extended daemon-failure signatures (read-only `ps`/`jps`/`jstack` plus `sleep` pacing), model `haiku` → `sonnet`.
- `build` skill: strictly sequential agent dispatch, infrastructure-failure retry etiquette (recovery first, then at most one retry; at most 4 build runs total), surgical Daemon Recovery Procedure (`--stop` → identity-checked `kill` of the confirmed lock owner only) executed by the main session, INFRASTRUCTURE FAILURE in the output format.

### Added
- README section "Recommended host setup" (Bash timeout env vars, Gradle daemon idle timeout, multi-JDK toolchain pinning, recovery permissions, quick-diagnostics runbook).

## [0.1.0] - 2026-07-16

### Added
- Initial release: tools ported from the author's internal ai-tools monorepo (@ ad23588).
- `build-runner` agent — build/test/lint executor for Gradle/Maven/Node.js/Go/Python with JDK auto-detection.
- `build` skill — delegates any build/test/lint task to the `claude-forge:build-runner` agent.
- `deps-update` command — orchestrates dependency updates via the updater skills and sonatype-mcp.
- `gradle-plugin-updater` skill — Gradle Plugin Portal version lookups (bundled helper script).
- `google-maven-updater` skill — maven.google.com version lookups (bundled helper script).
