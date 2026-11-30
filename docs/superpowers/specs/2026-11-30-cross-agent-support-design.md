# Cross-Agent Support for `build-forge`

## Intent & Why

Make `build-forge` work natively in Google Antigravity (`agy` CLI and App) alongside Claude Code, and operate reliably across other coding agents (Codex, Grok, OpenCode, and any Agent Skills-compatible host).

Today `build-forge` assumes Claude Code in every layer:
- Only `.claude-plugin/plugin.json` exists (`agy plugin validate` fails immediately).
- `agents/build-runner.md` fails `agy` validation on both `tools:` (comma-separated string with Claude command-prefix syntax `Bash(./gradlew:*)`) and `model: sonnet` (invalid model tier in `agy`), and its body relies on Claude-only `timeout: 1800000` and background polling (`until grep ...; do sleep 20; done`).
- `skills/build/SKILL.md` forbids falling back to a general-purpose subagent, leaving `/build-forge:build` broken on Codex and any host without custom `agents/*.md`.
- The updater skills depend on `${CLAUDE_SKILL_DIR}` (unexpanded outside Claude Code) and Claude-only `mcp__sonatype-mcp__*` tool names, while `google_maven_helper.py` silently swallows network failures as `"Group not found"` inside sandboxes without outbound network.

## Goals, Non-Goals, and Anti-Goals

### Goals
- Native Antigravity support: `.antigravity-plugin/plugin.json` passes `agy plugin validate --strict` with zero errors and zero warnings; all four skills work cleanly in `agy` CLI and App.
- Zero regression for Claude Code: keep the strict typed `build-forge:build-runner` subagent with its `tools: Bash(...)` allowlist, switch its model to `haiku` (user decision), and preserve all hardened Gradle hang-handling rules.
- Universal Agent Skills portability: every skill works when installed via marketplace, `agy plugin install`, or standalone skill symlinks (`~/.agents/skills/<skill>`), including hosts without custom agents or subagents.
- Reliable sandbox & error handling: helper scripts distinguish network/HTTP errors from "not found", and skills instruct agents how to handle terminal sandboxes (`BypassSandbox: true` in `agy`, escalation in Codex/others) without silent failures.
- Automated verification: Python stdlib unit tests for both helper scripts and plugin structural consistency (including body sync and `agy plugin validate --strict` when `agy` is installed).

### Non-Goals
- Adding new build stacks, new dependency ecosystems, or Gradle version catalog (`libs.versions.toml`) parsing (out of scope for cross-agent adaptation).
- Adding a `.codex-plugin/plugin.json` manifest (Codex reads `.claude-plugin/plugin.json` + `skills/` directly via the marketplace; separate Codex manifests are only needed for Codex-specific hooks).
- Adding a bundled plugin logo image (missing `logo` produces only an informational `note`, not a warning or error in `agy plugin validate --strict`).
- Bumping the plugin version or tagging a release (handled in a separate release commit; changes go under `## [Unreleased]` in `CHANGELOG.md`, keeping `version: "0.3.0"` in both manifests).

### Anti-Goals
- Dropping Claude Code's `tools: Bash(...)` allowlist on `build-runner` in exchange for a single shared `agents/build-runner.md`.
- Putting unmapped or surface-divergent tool names (`view_file` vs `read_file`) in an Antigravity agent's `tools:` frontmatter (known Antigravity risk of hanging subagents).
- Silently letting `google_maven_helper.py` report `"Group not found"` or `"success": true, "total": 0` when a sandbox blocks network access.
- Falling back to shell `sleep` polling loops inside Antigravity (`agy`), where `run_command` backgrounds automatically after ≤10 s and shell `sleep` timers are forbidden.

## Constraints

- **Antigravity plugin loader (`agy` 1.5.20, verified via `agy plugin validate`):**
  - Requires `.antigravity-plugin/plugin.json` (or root `plugin.json`), validated against `https://antigravity.google/schemas/v1/plugin.json` (`additionalProperties: false`, max 3 `suggestedPrompts`).
  - Always scans root `agents/*.md` if `agents/` exists; rejects comma-separated `tools:` strings and rejects `model: sonnet` (valid tiers: `inherit`, `flash_lite`, `flash`, `pro`).
  - Tool names differ between Antigravity CLI (`read_file`, `run_command`, `manage_task`) and App/IDE (`view_file`, `grep_search`, `find_by_name`, `run_command`), and unmapped tool names in `agents/*.md` `tools:` can hang subagents.
  - `run_command` has `WaitMsBeforeAsync` capped at 10 s, automatically backgrounds longer commands, wakes reactively on completion, supports `NotificationTimeoutSeconds`, and exposes `manage_task` for status/logs. Terminal sandbox blocks network and paths outside workspace/`/tmp`; commands needing `~/.gradle`, `~/.m2`, host processes, or outbound HTTPS must retry with `BypassSandbox: true` using the same `toolSummary`.
  - MCP tools for `sonatype-mcp` appear under `# sonatype-mcp` in `<mcp_servers>` (typically Lazy via `call_mcp_tool` after reading `<appDataDir>/mcp/sonatype-mcp/<tool>.json`, or direct if Eager).
- **Claude Code plugin loader (verified via official `plugins-reference`):**
  - `.claude-plugin/plugin.json` supports `"agents": ["./claude-agents/build-runner.md"]`, which replaces the default `agents/` scan while keeping the agent identifier `build-forge:build-runner` (plugin `name` + frontmatter `name`).
  - `build-runner` runs under a strict `tools:` allowlist (`Bash(./gradlew:*)`, ..., `Glob`, `Grep`, `Read`), so instructions inside `build-runner` must not require unlisted shell commands (like `tee`, `ls`, or `test`) in Claude Code.
- **Standalone skill installs (OpenCode, Codex symlinks, other Agent Skills hosts):**
  - Users may symlink individual `skills/<name>` folders into `~/.agents/skills/`. Anything a skill needs at runtime (like the build-runner protocol) must live inside the skill directory itself.
  - `${CLAUDE_SKILL_DIR}` is only pre-expanded by Claude Code; other hosts must resolve paths relative to the skill's `SKILL.md` location.
- **No `claude` / `codex` / `grok` / `opencode` binaries in this sandbox:** only `agy` is available locally for live CLI validation; Claude Code manifest syntax is verified against the official schema and structural tests.

## Approaches Considered

Three architectures were evaluated for resolving the `agents/build-runner.md` incompatibility across harnesses:

### Approach A (Selected): Protocol in `skills/build/references/build-runner.md` + Claude agent in `claude-agents/build-runner.md` (no root `agents/`)
- Move the canonical cross-agent runner protocol into `skills/build/references/build-runner.md` (plain Markdown, no frontmatter).
- Register Claude Code's agent via `"agents": ["./claude-agents/build-runner.md"]` in `.claude-plugin/plugin.json`, preserving the exact `tools:` allowlist with `model: haiku` and a body verified byte-for-byte identical to `skills/build/references/build-runner.md`.
- Remove root `agents/`. In Antigravity (`agy`), `skills/build/SKILL.md` reads `references/build-runner.md` and dispatches `invoke_subagent(TypeName: "self", Model: "flash", Role: "Build Runner", ...)` — matching the proven `atlassian-scout` pattern.
- Other hosts (Codex, OpenCode, Grok fallback, generic agents) read `references/build-runner.md` from inside `skills/build/` and dispatch a general subagent (or run directly if no subagent tool exists).
- **Trade-offs:** Keeps Claude Code's hard allowlist intact, passes `agy plugin validate --strict` cleanly, avoids Antigravity `tools:` hang risks and `TypeName` namespacing ambiguity, and makes `skills/build/` self-contained for symlink installs. Costs two synced copies of the protocol body (enforced by automated test), does not list `build-runner` in Antigravity's Agents tab, and falls back to a general subagent on Grok if Grok ignores `"agents"` in `.claude-plugin/plugin.json` (Grok did not reliably enforce `tools:` allowlists anyway).

### Approach B (Rejected): Native `agents/build-runner.md` for `agy`/Grok + `claude-agents/build-runner.md` for Claude Code + `skills/build/references/build-runner.md`
- Keeps an `agy`-valid `agents/build-runner.md` (`subagent: true`, `mainAgent: false`, `model: inherit`, no `tools:`) at root alongside `claude-agents/build-runner.md` and `skills/build/references/build-runner.md`.
- **Why rejected:** Three synced copies of the protocol body and unverified `agy` plugin-agent `TypeName` namespacing across CLI/App, without gaining any tool restrictions over `TypeName: "self"` in Antigravity.

### Approach C (Rejected): Single root `agents/build-runner.md` without `tools:` and with `model: inherit`
- Strips Claude-specific `tools:` and `model:` so one file loads in Claude Code, `agy`, and Grok.
- **Why rejected:** Directly regresses Claude Code by removing both the `tools: Bash(...)` allowlist and fixed `model: haiku`.

## Detailed Design

### 1. Plugin Manifests

- **Add `.antigravity-plugin/plugin.json`** (our call on `suggestedPrompts` wording; mirrors `atlassian-scout` / `herdr-review`):
  - `$schema`: `"https://antigravity.google/schemas/v1/plugin.json"`
  - `name`: `"build-forge"`, `displayName`: `"Build Forge"`, `version`: `"0.3.0"`
  - `description`, `author`, `repository`, `license`, `keywords`: identical to `.claude-plugin/plugin.json`
  - `suggestedPrompts` (3 items): e.g. building/testing via `build-forge`, updating dependencies with `/build-forge:deps-update`, and checking Gradle plugin updates.
- **Update `.claude-plugin/plugin.json`**:
  - Add `"agents": ["./claude-agents/build-runner.md"]`. Keep all existing fields unchanged.

### 2. Build Runner (`skills/build/references/build-runner.md` & `claude-agents/build-runner.md`)

- **Remove `agents/build-runner.md`** (and empty `agents/` directory).
- **Create `skills/build/references/build-runner.md`** containing the canonical cross-agent protocol:
  - **Non-destructive behavioral contract (All Harnesses):**
    - Never edit, create, or delete repository source/config files (beyond outputs produced by explicitly requested build/format commands like `ktlintFormat` or `ruff check --fix .`).
    - Never install missing tools (`sudo`, `apt-get`, `brew`, `pip install`, `npm install -g`, `go install`, etc.) — report `BUILD FAILED` naming the missing tool. (Stack dependency installs such as `<pm> install` for missing `node_modules/` remain allowed.)
    - Never manage build daemons (`gradlew --stop`, `kill`, deleting `*.lock` files) — diagnose and report `INFRASTRUCTURE FAILURE`.
    - Explicit note: on harnesses without a hard tool allowlist, these rules are enforced by contract.
  - **Execution Rules split cleanly into Common Rules + Harness-Specific Execution:**
    - *Common:* one build at a time; never re-run a still-running background build; run build commands unmodified (no `| tee`, no `> file`); Gradle always appends `--console=plain` (unless already passed) and never `--no-daemon`; Maven always appends `-B` (unless already passed); ignore Gradle daemon registry `DEBUG` lock-polling noise; inspect full output on truncation rather than guessing from the tail.
    - *Claude Code:* keep exact v0.2.0 rules — `timeout: 1800000`, background move handled via single blocking `until grep -qE '<marker>' <output-file>; do sleep 20; done` with `timeout: 1800000`, ~20 min total / ~10 min no-growth wait budget, read tail before declaring `orphaned background build`.
    - *Antigravity (`agy` CLI & App):* *(our call on exact `WaitMsBeforeAsync`/`NotificationTimeoutSeconds` values)* run builds via `run_command` with `WaitMsBeforeAsync: 10000` and `NotificationTimeoutSeconds: 600`. When a command moves to the background after ≤10 s, end the turn without polling and wait for the system notification — never run shell `sleep` or an `until` loop. If `NotificationTimeoutSeconds` fires while still running, check progress with `manage_task(Action: "status", TaskId: "<id>")`; if output is still advancing and total time is under ~20 min, keep waiting (use `schedule` only if another check is needed, never shell `sleep`, and never re-run). If total elapsed time exceeds ~20 min or output has not grown for ~10 min with no completion marker, report `INFRASTRUCTURE FAILURE` (`orphaned background build`, with `TaskId`) for Gradle or `BUILD FAILED` (with `TaskId`) for other stacks. **Terminal sandbox:** try `BypassSandbox: false` first; if the command fails due to sandbox restrictions (blocked `~/.gradle`/`~/.m2`/Gradle daemon socket, inaccessible JDK outside workspace, or blocked network during dependency resolution), retry the same command with `BypassSandbox: true` (identical `toolSummary`) via the normal approval prompt.
    - *Other harnesses (Codex, Grok, OpenCode, generic):* pass a generous explicit timeout (up to 30 min or harness max) when supported; if backgrounded, wait via the host's native notification/status tool rather than re-running; respect the same ~20 min / ~10 min stall budget; if a sandbox blocks network or external caches/JDKs, request escalation through the host's normal flow and report clearly if still blocked.
  - **Stack & JDK detection:**
    - Read `AGENTS.md`, `GEMINI.md`, and `CLAUDE.md` (whichever exist) in Step 1 and Step 2.
    - Use harness-agnostic action verbs ("search files", "search file contents", "read file", "run shell command") rather than assuming Claude-only tool names outside the Claude Code section.
    - *Defensive Zulu JDK mapping (our call):* check whether `/usr/lib/jvm/zulu<VERSION>/bin/java` exists (using file-search/read tools so Claude Code's `tools:` allowlist is respected). If present, export `JAVA_HOME=/usr/lib/jvm/zulu<VERSION>` as today. If absent, check `java -version` (or existing `JAVA_HOME`): if the major version matches, run without overriding `JAVA_HOME`; otherwise report `BUILD FAILED` naming the required JDK major version and noting that `/usr/lib/jvm/zulu<VERSION>` was not found (never install a JDK).
  - **Gradle Infrastructure Failures diagnostics:**
    - Keep bare (unpiped) `ps -o pid,stat,args -p <X>`, `jps -lv`, and `jstack <X>` commands so Claude Code's allowlist remains satisfied.
    - In Antigravity, note that diagnostic commands need `BypassSandbox: true` when inspecting host processes outside the sandbox.
  - **Preserve verbatim output formats** (`BUILD SUCCESSFUL`, `BUILD FAILED`, `INFRASTRUCTURE FAILURE`, `MIXED PROJECT DETECTED`, `SCRIPT NOT FOUND`) and exact `Recommended Action` matching strings (`safe to retry`, `run daemon recovery procedure first`).
- **Create `claude-agents/build-runner.md`**:
  - YAML frontmatter: `name: build-runner`, existing `description`, exact existing `tools:` allowlist, `model: haiku` *(user-decided)*, `color: cyan`.
  - Markdown body: byte-for-byte identical to `skills/build/references/build-runner.md`.

### 3. `skills/build/SKILL.md`

- **Multi-harness dispatch (user-decided Option 1 — graceful fallback):**
  1. **Claude Code:** dispatch via `Agent` / `Task` tool with `subagent_type: "build-forge:build-runner"`. Do not substitute a general-purpose agent in Claude Code (preserve the hard `tools:` allowlist); if `build-forge:build-runner` is unavailable in Claude Code, stop and report the broken plugin load.
  2. **Grok:** attempt `spawn_subagent` with `subagent_type: "build-forge:build-runner"`. If the typed call fails (e.g., manifest `"agents"` not loaded), fall back to step 4.
  3. **Antigravity (`agy` CLI & App):** resolve `references/build-runner.md` inside this skill's directory (using the skill's `SKILL.md` path in `<skills>`), read it, and call `invoke_subagent` with `TypeName: "self"`, `Model: "flash"` *(user-decided)*, `Role: "Build Runner"`, and `Prompt` containing the full protocol from `references/build-runner.md` plus the user's build task (and known stack context). End the turn without polling and wait for its reply.
  4. **Other harnesses with subagents (Codex, OpenCode, etc.):** resolve and read `references/build-runner.md` from this skill's directory, then dispatch a general-purpose subagent with the full protocol, explicit non-destructive contract, and build task.
  5. **Harnesses without subagents:** resolve and read `references/build-runner.md` from this skill's directory and execute the build directly in the current session following the exact same protocol, non-destructive rules, and output format; note in the report that no isolated subagent was available.
- **Step 2 & Limitations:** reference "dispatch a new build-runner using Step 1's harness dispatch" (no Claude/Grok-only repetition), and change "other Claude sessions" to "other agent sessions".
- **Daemon Recovery Procedure (main session, all harnesses):**
  - Keep the exact surgical sequence (`jps` → `./gradlew --stop` → identity-checked `ps` → `kill` / `kill -9` → cooldown → single retry).
  - Add harness notes:
    - *Antigravity:* run `jps`, `./gradlew --stop`, `ps`, `kill`, `jstack` with `BypassSandbox: true` so host daemons outside the sandbox are visible and signalable; for the 15 s and 20 s cooldown pauses, use `schedule` (one-shot timer with `DurationSeconds: 15` / `20`) instead of standalone shell `sleep`.
    - *Claude Code:* keep explicit `600000` ms timeout on `./gradlew --stop`.
    - *Other sandboxed hosts (e.g., Codex):* request escalation outside the sandbox; if unavailable, print the exact recovery steps for the user to run manually.

### 4. `skills/google-maven-updater/`

- **`scripts/google_maven_helper.py`** *(our call on `error_type` schema & non-zero exit code)*:
  - Replace `fetch_xml` returning `Optional[ET.Element]` with explicit error discrimination:
    - HTTP 404 → `error_type: "not_found"` (`Group not found: <group>` for `group-index.xml`).
    - Non-404 `HTTPError` → `error_type: "http"`, `error: "HTTP error <code>: <reason>"`.
    - `URLError` / `TimeoutError` / `OSError` → `error_type: "network"`, `error: "Network error: <reason>"`.
    - `ET.ParseError` → `error_type: "parse"`, `error: "XML parse error: <reason>"`.
  - Propagate fetch errors in ALL commands — including `groups` and `search`, which currently return `{"success": true, "total": 0, "groups": []}` on network failure.
  - Exit with status code `1` whenever the printed JSON has `"success": false` (while still printing valid JSON to stdout).
- **`skills/google-maven-updater/SKILL.md`**:
  - Document `${CLAUDE_SKILL_DIR}` fallback resolution: if `${CLAUDE_SKILL_DIR}` was not pre-expanded by the harness, resolve this skill's directory from the path of this `SKILL.md` (e.g. from `<skills>`) and pass the literal absolute path to `python3`.
  - Document sandbox retry: try sandboxed first; in Antigravity, if the script fails with a network error (`error_type: "network"` / `URLError`), retry the same command with `BypassSandbox: true` (identical `toolSummary`); on other sandboxed hosts (e.g., Codex), request network escalation or report the network block clearly.
  - Clarify non-Google libraries use `sonatype-mcp` via the harness's MCP tool convention.
  - In Workflow step 4, verify updates via the `build` skill (`/build-forge:build` or host equivalent) instead of running `./gradlew build` directly.

### 5. `skills/gradle-plugin-updater/`

- **`scripts/gradle_plugin_helper.py`** *(our call on `error_type` & exit code parity)*:
  - Add `error_type` (`"not_found"` for HTTP 404, `"http"` for other HTTP errors, `"network"` for `URLError`/timeout, `"unexpected"` for other exceptions) to failure dicts and exit with code `1` when `result["success"]` is `False` (still printing valid JSON to stdout).
- **`skills/gradle-plugin-updater/SKILL.md`**:
  - Document `${CLAUDE_SKILL_DIR}` fallback resolution for both `scripts/gradle_plugin_helper.py` and `references/gradle_plugin_portal.md`.
  - Document Antigravity sandbox (`BypassSandbox: true`) and general sandbox escalation for network errors.
  - Add cross-agent `sonatype-mcp` discovery and invocation rules:
    - *Claude Code:* `mcp__sonatype-mcp__<tool>`
    - *Antigravity:* check `# sonatype-mcp` in `<mcp_servers>`; for Lazy tools (default), read `<appDataDir>/mcp/sonatype-mcp/<tool>.json` and call `call_mcp_tool(ServerName: "sonatype-mcp", ToolName: "<tool>", Arguments: ...)`; call directly if listed under `Eager:`.
    - *Codex:* `mcp__sonatype_mcp__<tool>`
    - *Grok:* `sonatype-mcp__<tool>` via `use_tool` (check with `search_tool`)
    - *Other harnesses:* invoke `getLatestComponentVersion` / `getRecommendedComponentVersions` on the `sonatype-mcp` MCP server through the host's MCP mechanism.
    - *If `sonatype-mcp` is unavailable:* never guess or fabricate versions — report Kotlin/JaCoCo plugins as skipped because `sonatype-mcp` is not connected, while still checking Portal plugins with `gradle_plugin_helper.py`.
  - Replace legacy `view` / `str_replace` references with harness-agnostic wording ("read and edit the build file").
  - Update Important Notes to verify via the `build` skill (`/build-forge:build` or host equivalent) rather than direct `./gradlew build`.

### 6. `skills/deps-update/SKILL.md`

- Step 1: check `AGENTS.md`, `GEMINI.md`, and `CLAUDE.md` (whichever exist) alongside project files.
- Step 2:
  - Name sibling skills both bare and namespaced (`gradle-plugin-updater` / `build-forge:gradle-plugin-updater`, `google-maven-updater` / `build-forge:google-maven-updater`) so hosts without plugin prefixes match cleanly.
  - Align `sonatype-mcp` usage (Gradle step 2c & Maven step 2a) with `gradle-plugin-updater`: call `getLatestComponentVersion` first as the version source of truth, optionally followed by `getRecommendedComponentVersions` for security/quality details *(our call — fixes silent missed updates when `toVersions` is empty)*; include the same multi-harness MCP mapping and graceful skip (list unchecked libraries under `Not updated (reason)` if `sonatype-mcp` is unavailable, while still updating plugins and Google Maven artifacts).
- After update: invoke the `build` skill (`/build-forge:build`, `$build-forge:build`, or skill `build` depending on host) — now works on Codex and other hosts too via graceful fallback.

### 7. Tests & Validation (`tests/`)

Python standard-library `unittest` suite runnable with `python3 -m unittest discover -s tests` *(our call)*:
- `tests/test_google_maven_helper.py`: unit tests with mocked `urllib.request.urlopen` covering XML parsing, version sorting/pre-release filtering, HTTP 404 → `not_found` + exit 1, and `URLError`/timeout/parse errors → `network`/`parse` + exit 1 across `groups`, `search`, `artifacts`, `versions`, and `latest`.
- `tests/test_gradle_plugin_helper.py`: unit tests with mocked `urlopen` covering `search`, `versions` (HTML links + `plugin-id-version`), HTTP 404 / `URLError` + exit 1, and `find-files` directory exclusions.
- `tests/test_plugin_structure.py`:
  - Both `.claude-plugin/plugin.json` and `.antigravity-plugin/plugin.json` parse as valid JSON and agree on shared metadata (`name`, `version`, `displayName`, `description`, `license`, `repository`, `author`, `keywords`).
  - `.claude-plugin/plugin.json` sets `"agents": ["./claude-agents/build-runner.md"]` and the file exists; root `agents/` does not exist.
  - `claude-agents/build-runner.md` frontmatter declares `name: build-runner`, `model: haiku`, and a non-empty `tools:` allowlist, and its body after the closing `---` is byte-for-byte identical to `skills/build/references/build-runner.md`.
  - Every `skills/*/SKILL.md` has valid YAML frontmatter whose `name` matches its parent directory name.
  - Every `SKILL.md` referencing `${CLAUDE_SKILL_DIR}` includes fallback resolution guidance when unexpanded.
  - When `agy` is available on PATH, invokes `agy plugin validate . --strict` and asserts exit code 0 (skips cleanly if `agy` is not installed).

### 8. Documentation (`README.md`, `CHANGELOG.md`)

- **`README.md`**:
  - Document multi-host usage and command naming (Claude Code & Antigravity `/build-forge:...`, Codex `$build-forge:...`, OpenCode plain skill names).
  - Add Install sections for **Claude Code**, **Antigravity (CLI and App)** (`agy plugin install https://github.com/zinin/build-forge`, local checkout, `~/.gemini/config/plugins/build-forge`, `.agents/plugins/build-forge`, `sonatype-mcp` setup), **Grok**, **Codex** (updating the previous note — `/build-forge:build` / `$build-forge:build` now works via fallback!), and **OpenCode & other Agent Skills hosts** (symlinking `skills/*` into `~/.agents/skills/`).
  - Update **Dependencies** with multi-harness `sonatype-mcp` tool naming and graceful degradation note.
  - Update **Recommended host setup** to distinguish Claude Code env vars, Antigravity terminal sandbox (`BypassSandbox` prompts), Codex flags, and host-wide Gradle/JDK settings.
  - Update **Notes**: `model: haiku` in Claude Code, `Model: "flash"` in Antigravity, defensive Zulu JDK lookup, `${CLAUDE_SKILL_DIR}` fallback, and test command (`python3 -m unittest discover -s tests`).
- **`CHANGELOG.md`**:
  - Add `## [Unreleased]` with `### Added`, `### Changed`, and `### Fixed` entries summarizing all changes.

## What Is Left to the Builder

- Exact prose wording and formatting of the skill/protocol markdown files and `README.md` / `CHANGELOG.md` sections, as long as all behavioral rules, harness mappings, and verbatim report formats above are preserved.
- Exact `suggestedPrompts` text in `.antigravity-plugin/plugin.json` (up to 3 concise prompts matching `build-forge` capabilities).
- Internal implementation structure of `fetch_xml` refactoring in `google_maven_helper.py` and test helper scaffolding in `tests/`.
- Any minor wording cleanups noticed while editing touched files (keeping changes strictly scoped to cross-agent support).
