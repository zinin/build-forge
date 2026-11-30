# Cross-Agent Support for `build-forge` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Adapt `build-forge` to work natively in Google Antigravity (`agy` CLI and App) alongside Claude Code, and operate reliably in Codex, Grok, OpenCode, and any Agent Skills-compatible host.

**Architecture:** Move the canonical cross-agent build-runner protocol into `skills/build/references/build-runner.md` (self-contained for standalone skill installs and Antigravity `invoke_subagent`), register Claude Code's strict `build-runner` (`model: haiku`, preserved `tools:` allowlist, synced body) via `.claude-plugin/plugin.json`'s `"agents"` field while removing root `agents/`, add `.antigravity-plugin/plugin.json`, adapt all four skills for multi-harness dispatch / `${CLAUDE_SKILL_DIR}` fallback / `sonatype-mcp` / terminal sandboxes, harden both Python helper scripts' error classification and exit codes, and back everything with a stdlib `unittest` suite.

**Tech Stack:** Markdown Agent Skills, JSON plugin manifests (Claude Code & Antigravity v1 schema), Python 3.9+ standard library (`urllib`, `xml.etree.ElementTree`, `html.parser`, `unittest`), `agy plugin validate`.

**Spec:** `docs/superpowers/specs/2026-11-30-cross-agent-support-design.md`

## Global Constraints

- **Python version & dependencies:** Python 3.9+ standard library only (`python3 -m unittest discover -s tests`, zero external dependencies).
- **Plugin version:** Keep `"version": "0.3.0"` in both `.claude-plugin/plugin.json` and `.antigravity-plugin/plugin.json`; document changes under `## [Unreleased]` in `CHANGELOG.md`.
- **Antigravity validation:** `.antigravity-plugin/plugin.json` must conform to `https://antigravity.google/schemas/v1/plugin.json` (`additionalProperties: false`, max 3 `suggestedPrompts`, no bundled `logo`), root `agents/` must not exist, and `agy plugin validate . --strict` must exit `0`.
- **Claude Code compatibility:** `.claude-plugin/plugin.json` declares `"agents": ["./claude-agents/build-runner.md"]`; `claude-agents/build-runner.md` keeps the exact existing `tools:` allowlist, sets `model: haiku`, keeps `color: cyan`, and its body after the closing `---` is byte-for-byte identical to `skills/build/references/build-runner.md`.
- **Antigravity runtime rules:** `skills/build/SKILL.md` dispatches `invoke_subagent` with `TypeName: "self"`, `Model: "flash"`, `Role: "Build Runner"`; `build-runner` uses `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 600`, `manage_task`, `BypassSandbox: true` retry on sandbox blocks, and NEVER shell `sleep` polling loops; Daemon Recovery uses `BypassSandbox: true` and `schedule` timers.
- **No `.codex-plugin/plugin.json`:** Codex reads `.claude-plugin/plugin.json` + `skills/` directly.
- **Git hygiene (before PR):** Keep all superpowers docs under `docs/superpowers/` on the feature branch during development; remove them before opening a PR.

## Review Focus

1. **Malformed XML / timeout / network errors in `google_maven_helper.py` across all commands (including `groups` and `search`)**: A sandbox without outbound network or a proxy returning HTML must yield `{"success": false, "error_type": "network" | "parse", ...}` and exit `1`, never `{"success": true, "total": 0}` or false `"Group not found"`. (Pinned in Task 1.)
2. **HTTP 5xx vs HTTP 404 distinction in `google_maven_helper.py`**: Only HTTP 404 produces `"error_type": "not_found"` (`Group not found`); HTTP 500/503 produces `"error_type": "http"` and exit `1`. (Pinned in Task 1.)
3. **CLI exit status and error classification in `gradle_plugin_helper.py`**: Every failure (`HTTPError` 404 → `not_found`, non-404 `HTTPError` → `http`, `URLError`/`TimeoutError`/`OSError` → `network`, generic exception → `unexpected`, missing args, unknown command) must print valid JSON with `"success": false` and exit `1`. (Pinned in Task 2.)
4. **Protocol drift or accidental root `agents/` reintroduction**: `claude-agents/build-runner.md` body must stay byte-for-byte identical to `skills/build/references/build-runner.md`, keep `model: haiku` and all 32 Claude `tools:` allowlist entries, and avoid unallowed shell tools for JDK checks; root `agents/` must stay absent so `agy` never skips/errors on Claude frontmatter. (Pinned in Task 3.)
5. **Cross-agent skill & manifest drift**: Every `SKILL.md` naming `${CLAUDE_SKILL_DIR}` must include fallback resolution when unexpanded; `sonatype-mcp` skills must document all four harness forms plus graceful skip; both plugin manifests must match on shared metadata and pass `agy plugin validate . --strict`. (Pinned in Tasks 3 & 4.)

---

## File Structure

- **Create:**
  - `tests/test_google_maven_helper.py` — Unit tests for `google_maven_helper.py`.
  - `tests/test_gradle_plugin_helper.py` — Unit tests for `gradle_plugin_helper.py`.
  - `tests/test_plugin_structure.py` — Manifest, agent sync, skill invariant, doc sanity, and `agy plugin validate --strict` tests.
  - `.antigravity-plugin/plugin.json` — Native Antigravity manifest.
  - `skills/build/references/build-runner.md` — Canonical cross-agent build-runner protocol (no frontmatter).
  - `claude-agents/build-runner.md` — Claude Code agent definition (frontmatter + identical body).
- **Modify:**
  - `skills/google-maven-updater/scripts/google_maven_helper.py` — Explicit fetch error types, error propagation in `groups`/`search`, exit `1` on failure.
  - `skills/gradle-plugin-updater/scripts/gradle_plugin_helper.py` — Add `error_type` classification, catch `TimeoutError`/`OSError`, exit `1` on failure.
  - `.claude-plugin/plugin.json` — Add `"agents": ["./claude-agents/build-runner.md"]`.
  - `skills/build/SKILL.md` — Multi-harness dispatch with graceful fallback and cross-agent Daemon Recovery.
  - `skills/google-maven-updater/SKILL.md` — `${CLAUDE_SKILL_DIR}` fallback, sandbox retry, portable `sonatype-mcp` & `build` references.
  - `skills/gradle-plugin-updater/SKILL.md` — `${CLAUDE_SKILL_DIR}` fallback, sandbox retry, multi-harness `sonatype-mcp` + graceful skip, harness-agnostic editing & `build` references.
  - `skills/deps-update/SKILL.md` — `AGENTS.md`/`GEMINI.md`/`CLAUDE.md`, portable skill names, `getLatestComponentVersion`-first + multi-harness `sonatype-mcp` + graceful skip.
  - `README.md` — Multi-agent install, usage, dependencies, host setup, notes, tests.
  - `CHANGELOG.md` — `## [Unreleased]` summary.
- **Delete:**
  - `agents/build-runner.md` (and empty `agents/` directory).

---

### Task 1: Harden `google_maven_helper.py` error handling and add unit tests

**Files:**
- Modify: `skills/google-maven-updater/scripts/google_maven_helper.py:31-271`
- Create: `tests/test_google_maven_helper.py`

**Interfaces:**
- Consumes: Python stdlib `urllib.request`, `urllib.error`, `xml.etree.ElementTree`, `unittest.mock`.
- Produces:
  - `MavenNotFoundError(Exception)` and `MavenFetchError(Exception)` (with `.error_type: str` in `{"http", "network", "parse"}`) in `google_maven_helper.py`.
  - `fetch_xml(url: str) -> ET.Element` (raises `MavenNotFoundError` on HTTP 404; `MavenFetchError` on non-404 `HTTPError`, `URLError`/`TimeoutError`/`OSError`, or `ET.ParseError`).
  - `get_all_groups() -> dict` returning `{"success": True, "total": int, "groups": list[str]}` or `{"success": False, "error": str, "error_type": str}`.
  - `search_groups(term: str) -> dict` returning `{"success": True, "term": str, "total": int, "groups": list[str]}` or propagating the failure dict.
  - `get_group_artifacts(group: str) -> dict`, `get_latest_version(group: str, artifact: str, stable_only: bool = True) -> dict`, `get_artifact_versions(group: str, artifact: str) -> dict` returning `"error_type"` on every `"success": False` result.
  - CLI `main()` printing valid JSON to stdout and exiting `1` whenever `"success"` is `False`, `0` when `True`.

- [ ] **Step 1: Write failing unit tests in `tests/test_google_maven_helper.py`**

Load `skills/google-maven-updater/scripts/google_maven_helper.py` via `importlib.util.spec_from_file_location` (or `sys.path`) and add `unittest.TestCase` methods mocking `urllib.request.urlopen`:
- `test_groups_success`: parses `<metadata><androidx.core/><com.google.android.material/></metadata>` → `success is True`, `groups == ["androidx.core", "com.google.android.material"]`, `total == 2`.
- `test_groups_network_error_not_swallowed` *(Review Focus #1)*: `urlopen` raises `urllib.error.URLError("Temporary failure in name resolution")` → `success is False`, `error_type == "network"`, `"Network error"` in `error`.
- `test_search_propagates_timeout_and_parse_errors` *(Review Focus #1)*: `urlopen` raises `TimeoutError("timed out")` → `success is False`, `error_type == "network"`; returning `b"<html>not xml"` → `success is False`, `error_type == "parse"`.
- `test_artifacts_http_404_vs_503` *(Review Focus #2)*: `HTTPError(..., 404, "Not Found", ...)` → `success is False`, `error_type == "not_found"`, `"Group not found"` in `error`; `HTTPError(..., 503, "Service Unavailable", ...)` → `success is False`, `error_type == "http"`, `"503"` in `error`.
- `test_artifacts_network_error_does_not_report_group_not_found` *(Review Focus #1)*: `URLError("Network is unreachable")` → `success is False`, `error_type == "network"`, `"Group not found"` NOT in `error`.
- `test_latest_and_versions_sorting_and_prerelease_filtering`: group XML with `1.9.0,1.10.0,1.11.0-alpha01,1.10.1` → `latest(..., stable_only=True)` returns `"1.10.1"`; `stable_only=False` returns `"1.11.0-alpha01"`; missing artifact returns `success is False`, `error_type == "not_found"`.
- `test_cli_exits_nonzero_on_failure_and_zero_on_success`: invoke `main()` (patching `sys.argv` and `urlopen`, capturing stdout) — on `latest` network failure, asserts `SystemExit` with `code == 1` and stdout parses as JSON with `success is False`, `error_type == "network"`; on `latest` success, exits cleanly (no `SystemExit` or `code == 0`) with `success is True`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_google_maven_helper.py -v`
Expected: FAIL (`groups` returns `list` instead of `dict` / swallows errors as `[]`, `artifacts` returns `"Group not found"` on `URLError`/`503`, `main()` exits `0` on failure).

- [ ] **Step 3: Refactor `skills/google-maven-updater/scripts/google_maven_helper.py`**

Implement `MavenNotFoundError`, `MavenFetchError(message: str, error_type: str)`, and updated `fetch_xml(url: str) -> ET.Element`:
- Catch `urllib.error.HTTPError` → raise `MavenNotFoundError` if `e.code == 404`, else `MavenFetchError(f"HTTP error {e.code}: {e.reason}", "http")`.
- Catch `(urllib.error.URLError, TimeoutError, OSError)` → raise `MavenFetchError(f"Network error: {getattr(e, 'reason', e)}", "network")`.
- Catch `ET.ParseError` → raise `MavenFetchError(f"XML parse error: {e}", "parse")`.
Update `get_all_groups() -> dict`, `search_groups(term: str) -> dict`, `get_group_artifacts(group: str) -> dict`, `get_latest_version(...) -> dict`, `get_artifact_versions(...) -> dict` to propagate `MavenNotFoundError` / `MavenFetchError` with `"error_type"` (`"not_found"`, `"http"`, `"network"`, `"parse"`), and update `main()` to print the JSON dict and call `sys.exit(1)` whenever `not result.get("success")`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest tests/test_google_maven_helper.py -v`
Expected: PASS (all tests OK).

- [ ] **Step 5: Commit**

```bash
git add skills/google-maven-updater/scripts/google_maven_helper.py tests/test_google_maven_helper.py
git commit -m "fix(google-maven-updater): report network/HTTP/parse errors and exit non-zero on failure"
```

---

### Task 2: Harden `gradle_plugin_helper.py` error classification / exit codes and add unit tests

**Files:**
- Modify: `skills/gradle-plugin-updater/scripts/gradle_plugin_helper.py:74-257`
- Create: `tests/test_gradle_plugin_helper.py`

**Interfaces:**
- Consumes: Python stdlib `urllib.request`, `urllib.error`, `html.parser`, `tempfile`, `unittest.mock`.
- Produces:
  - `search_plugins(search_term: str) -> dict` and `get_plugin_versions(plugin_id: str) -> dict` returning `"error_type"` in `{"not_found", "http", "network", "unexpected"}` on every `"success": False` response.
  - CLI `main()` printing valid JSON to stdout and calling `sys.exit(1)` whenever `not result.get("success")`.

- [ ] **Step 1: Write failing unit tests in `tests/test_gradle_plugin_helper.py`**

Load `skills/gradle-plugin-updater/scripts/gradle_plugin_helper.py` and add `unittest.TestCase` methods:
- `test_search_plugins_parses_unique_ids`: mocked HTML with `/plugin/org.liquibase.gradle` (twice) and `/plugin/org.liquibase.gradle/version/2.2.0` → `success is True`, `plugins == [{"id": "org.liquibase.gradle", "url": "https://plugins.gradle.org/plugin/org.liquibase.gradle"}]`.
- `test_get_plugin_versions_parses_links_and_latest_tag`: mocked HTML with `<p id="plugin-id-version">3.0.2</p>` and `<a href="/plugin/org.liquibase.gradle/3.0.1">3.0.1</a>` → `success is True`, `latest_version == "3.0.2"`, `versions[:2] == ["3.0.2", "3.0.1"]`.
- `test_versions_error_types_404_500_network_timeout_unexpected` *(Review Focus #3)*:
  - `HTTPError(..., 404, ...)` → `success is False`, `error_type == "not_found"`.
  - `HTTPError(..., 500, ...)` → `success is False`, `error_type == "http"`.
  - `URLError("DNS error")` and `TimeoutError("timed out")` → `success is False`, `error_type == "network"`.
  - `RuntimeError("boom")` → `success is False`, `error_type == "unexpected"`.
- `test_search_error_types` *(Review Focus #3)*: same `error_type` checks (`not_found`, `http`, `network`, `unexpected`) for `search_plugins`.
- `test_find_gradle_files_excludes_ignored_dirs`: creates a temp tree with root `build.gradle.kts`, `app/build.gradle`, and ignored `build.gradle` inside `.git/`, `.gradle/`, `build/`, `node_modules/` → returns only the two valid project build files.
- `test_cli_exits_nonzero_on_failure_and_zero_on_success` *(Review Focus #3)*: invokes `main()` for (a) `versions` with `URLError` → `SystemExit(1)` + valid JSON with `error_type == "network"`, (b) missing argument (`["prog", "versions"]`) → `SystemExit(1)` + valid JSON with `success is False`, (c) unknown command (`["prog", "bogus"]`) → `SystemExit(1)` + valid JSON with `success is False`, (d) `find-files` on a temp dir → exits `0` + `success is True`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_gradle_plugin_helper.py -v`
Expected: FAIL (missing `error_type`, `TimeoutError` classified as unexpected, `main()` exits `0` on failure).

- [ ] **Step 3: Update `skills/gradle-plugin-updater/scripts/gradle_plugin_helper.py`**

In `search_plugins` and `get_plugin_versions`:
- On `HTTPError`: add `'error_type': 'not_found' if e.code == 404 else 'http'`.
- Catch `(URLError, TimeoutError, OSError)`: return `'success': False`, `'error_type': 'network'`, `'error': f'URL error: {e.reason}'` for `URLError` or `f'Network error: {e}'` for `TimeoutError`/`OSError`.
- On generic `Exception`: add `'error_type': 'unexpected'`.
In `main()`: after `print(json.dumps(result, indent=2))`, call `if not result.get('success'): sys.exit(1)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest tests/test_gradle_plugin_helper.py -v`
Expected: PASS (all tests OK).

- [ ] **Step 5: Commit**

```bash
git add skills/gradle-plugin-updater/scripts/gradle_plugin_helper.py tests/test_gradle_plugin_helper.py
git commit -m "fix(gradle-plugin-updater): classify fetch errors and exit non-zero on failure"
```

---

### Task 3: Add Antigravity manifest, restructure `build-runner` (Approach A), and adapt `skills/build/SKILL.md`

**Files:**
- Create: `.antigravity-plugin/plugin.json`
- Modify: `.claude-plugin/plugin.json`
- Create: `skills/build/references/build-runner.md`
- Create: `claude-agents/build-runner.md`
- Delete: `agents/build-runner.md`
- Modify: `skills/build/SKILL.md`
- Create: `tests/test_plugin_structure.py`

**Interfaces:**
- Consumes: Existing `agents/build-runner.md` protocol content and `tools:` allowlist, `.claude-plugin/plugin.json` metadata, `agy` binary on PATH (optional, skipped if absent).
- Produces:
  - `.antigravity-plugin/plugin.json` (Antigravity v1 manifest).
  - `.claude-plugin/plugin.json` with `"agents": ["./claude-agents/build-runner.md"]`.
  - `skills/build/references/build-runner.md` (canonical body, no frontmatter) and `claude-agents/build-runner.md` (frontmatter with `model: haiku` + preserved `tools:` allowlist + byte-for-byte identical body).
  - `skills/build/SKILL.md` (5-tier harness dispatch + cross-agent Daemon Recovery).
  - `tests/test_plugin_structure.py` (extended in Tasks 4 & 5).

- [ ] **Step 1: Write failing structural tests in `tests/test_plugin_structure.py`**

Create `tests/test_plugin_structure.py` with stdlib-only helpers (simple YAML frontmatter splitter on leading `---\n...\n---\n`) and `TestPluginStructure(unittest.TestCase)` methods *(Review Focus #4 & #5)*:
- `test_manifests_match_and_valid`: both `.claude-plugin/plugin.json` and `.antigravity-plugin/plugin.json` exist, parse as JSON, match on `name` (`"build-forge"`), `version` (`"0.3.0"`), `displayName`, `description`, `author`, `repository`, `license`, `keywords`; `.antigravity-plugin/plugin.json` has `$schema == "https://antigravity.google/schemas/v1/plugin.json"` and `suggestedPrompts` with `1 <= len <= 3` non-empty strings; `.claude-plugin/plugin.json` has `agents == ["./claude-agents/build-runner.md"]`.
- `test_no_root_agents_dir`: `(REPO_ROOT / "agents").exists()` is `False`.
- `test_claude_agent_frontmatter_and_body_sync`:
  - `claude-agents/build-runner.md` frontmatter declares `name: build-runner`, `model: haiku`, `color: cyan`, and `tools:` contains all 32 expected entries (`Bash(./gradlew:*)`, `Bash(mvn:*)`, `Bash(java:*)`, `Bash(npm:*)`, `Bash(npx:*)`, `Bash(yarn:*)`, `Bash(pnpm:*)`, `Bash(bun:*)`, `Bash(bunx:*)`, `Bash(node:*)`, `Bash(go:*)`, `Bash(golangci-lint:*)`, `Bash(make:*)`, `Bash(python:*)`, `Bash(python3:*)`, `Bash(pytest:*)`, `Bash(ruff:*)`, `Bash(mypy:*)`, `Bash(pyright:*)`, `Bash(pip:*)`, `Bash(pip3:*)`, `Bash(poetry:*)`, `Bash(uv:*)`, `Bash(pipenv:*)`, `Bash(tox:*)`, `Bash(jps:*)`, `Bash(jstack:*)`, `Bash(ps:*)`, `Bash(sleep:*)`, `Glob`, `Grep`, `Read`).
  - `skills/build/references/build-runner.md` does NOT start with `---\n`.
  - Markdown body of `claude-agents/build-runner.md` (stripped of its frontmatter block) is byte-for-byte equal to `skills/build/references/build-runner.md`.
- `test_build_runner_protocol_invariants`: `skills/build/references/build-runner.md` contains:
  - Claude Code rules (`timeout: 1800000`, `until grep -qE`).
  - Antigravity rules (`WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 600`, `manage_task`, `BypassSandbox: true`, `schedule`).
  - Project instruction discovery (`AGENTS.md`, `GEMINI.md`, `CLAUDE.md`).
  - Defensive Zulu JDK check (`/usr/lib/jvm/zulu`, checking existence without unlisted shell commands).
  - Non-destructive contract (never edit/modify project files, never install missing tools, never manage daemons).
  - Verbatim recovery phrases (`safe to retry`, `run daemon recovery procedure first`) and `--console=plain`, `-B`.
- `test_build_skill_dispatch_and_recovery_invariants`: `skills/build/SKILL.md` contains:
  - Claude Code (`build-forge:build-runner`), Grok (`spawn_subagent`), Antigravity (`invoke_subagent`, `TypeName: "self"`, `Model: "flash"`, `Role: "Build Runner"`), `references/build-runner.md`, generic subagent fallback, and direct-execution fallback when no subagent tool exists.
  - Antigravity Daemon Recovery guidance (`BypassSandbox: true`, `schedule` timer).
  - Does NOT contain `"other Claude sessions"`.
- `test_all_skills_frontmatter_match_directory_name`: every `skills/*/SKILL.md` starts with YAML frontmatter whose `name` equals its parent folder name and has a non-empty `description`.
- `test_agy_plugin_validate_strict`: if `shutil.which("agy")` is None, `self.skipTest("agy not on PATH")`; otherwise runs `["agy", "plugin", "validate", str(REPO_ROOT), "--strict"]` and asserts `returncode == 0`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_plugin_structure.py -v`
Expected: FAIL (missing `.antigravity-plugin/plugin.json`, `agents/` exists, missing `skills/build/references/build-runner.md` and `claude-agents/build-runner.md`, `agy plugin validate --strict` fails).

- [ ] **Step 3: Create `.antigravity-plugin/plugin.json` and update `.claude-plugin/plugin.json`**

- Create `.antigravity-plugin/plugin.json` with `$schema: "https://antigravity.google/schemas/v1/plugin.json"`, matching metadata (`name`, `version: "0.3.0"`, `displayName`, `description`, `author`, `repository`, `license`, `keywords`), and 3 concise `suggestedPrompts`.
- Add `"agents": ["./claude-agents/build-runner.md"]` to `.claude-plugin/plugin.json`.

- [ ] **Step 4: Create `skills/build/references/build-runner.md`, create `claude-agents/build-runner.md`, and remove `agents/build-runner.md`**

Port the full content of `agents/build-runner.md` (body only, no YAML frontmatter) into `skills/build/references/build-runner.md`, updating it per Spec Section 2:
- Add an explicit **Non-Destructive Contract (All Harnesses)** block at the top of Execution Rules (never edit/create/delete project files beyond explicitly requested build/format tool outputs, never install missing tools, never manage/kill daemons; enforced by contract when the harness has no tool allowlist).
- Split Execution Rules into **Common Rules** (one build at a time, no re-running background builds, unmodified commands without `| tee` / redirection, Gradle `--console=plain` and never `--no-daemon`, Maven `-B`, ignore daemon registry DEBUG noise, inspect full output on truncation) + **Harness-Specific Execution**:
  - **Claude Code:** preserve verbatim v0.2.0 `timeout: 1800000` and `until grep -qE '<marker>' <output-file>; do sleep 20; done` polling protocol and ~20 min / ~10 min wait budget.
  - **Antigravity (`agy` CLI & App):** `run_command` with `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 600`; stop calling tools / end turn after backgrounding (never shell `sleep` or `until` polling); on notification check `manage_task(Action: "status", TaskId: "<id>")`, use `schedule` only if another check is needed, and apply the ~20 min total / ~10 min no-growth budget; try `BypassSandbox: false` first and retry the same command with `BypassSandbox: true` (identical `toolSummary`) when sandbox blocks `~/.gradle`/`~/.m2`/Gradle daemon socket/external JDK/network.
  - **Other harnesses (Codex, Grok, OpenCode, generic):** generous explicit timeout (up to 30 min or harness max) when supported; wait via native notification/status mechanism with ~20 min / ~10 min stall budget; escalate through the host's normal sandbox flow when caches/JDK/network are blocked, and report clearly if still blocked.
- Update Step 1 & Step 2 to read `AGENTS.md`, `GEMINI.md`, and `CLAUDE.md` (whichever exist) and use harness-agnostic search/read phrasing outside the Claude Code section.
- Update Step 2 JDK mapping to check `/usr/lib/jvm/zulu<VERSION>/bin/java` via file-search/read tools (never unlisted shell commands like `ls`/`test`): if found, export `JAVA_HOME=/usr/lib/jvm/zulu<VERSION>`; if absent, check `java -version` / existing `JAVA_HOME` and use it if the major version matches, otherwise report `BUILD FAILED` naming the missing JDK version.
- In Gradle Infrastructure Failures, keep bare (unpiped) `ps`, `jps -lv`, `jstack <X>` and add the Antigravity `BypassSandbox: true` note for inspecting host processes.
- Create `claude-agents/build-runner.md` with Claude YAML frontmatter (`name: build-runner`, existing `description`, exact 32-entry `tools:` allowlist, `model: haiku`, `color: cyan`) followed by the exact byte-for-byte body of `skills/build/references/build-runner.md`.
- Delete `agents/build-runner.md` (and remove empty `agents/` directory).

- [ ] **Step 5: Update `skills/build/SKILL.md`**

Update `skills/build/SKILL.md` per Spec Section 3:
- Step 1: document resolving `references/build-runner.md` inside this skill's directory (using the skill's `SKILL.md` path in `<skills>` when `${CLAUDE_SKILL_DIR}` is not pre-expanded) and the 5-tier dispatch hierarchy:
  1. Claude Code: `Agent` / `Task` with `subagent_type: "build-forge:build-runner"` (never substitute in Claude Code; stop and report if broken).
  2. Grok: try `spawn_subagent` with `subagent_type: "build-forge:build-runner"`; on failure fall back to tier 4.
  3. Antigravity (`agy` CLI & App): read `references/build-runner.md`, call `invoke_subagent` with `TypeName: "self"`, `Model: "flash"`, `Role: "Build Runner"`, and full protocol + task in `Prompt`, then end turn without polling.
  4. Other harnesses with subagents (Codex, OpenCode, etc.): read `references/build-runner.md` and dispatch a general-purpose subagent with the full protocol, non-destructive contract, and task.
  5. Harnesses without subagents: read `references/build-runner.md` and execute directly under the exact same protocol/constraints/output format, noting that no isolated subagent was available.
- Step 2: refer to Step 1's harness dispatch rather than repeating Claude/Grok-only wording.
- Daemon Recovery Procedure: preserve the surgical sequence and add harness notes — Antigravity (`BypassSandbox: true` on `jps`/`./gradlew --stop`/`ps`/`kill`/`jstack`; `schedule` one-shot timers of `15` s and `20` s instead of standalone shell `sleep`), Claude Code (`600000` ms timeout on `./gradlew --stop`), and other sandboxed hosts (request escalation or print manual recovery steps).
- Limitations: change `"other Claude sessions"` to `"other agent sessions"`.

- [ ] **Step 6: Run tests and `agy plugin validate` to verify they pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS (all unit + structural tests, including `test_agy_plugin_validate_strict`, OK).

- [ ] **Step 7: Commit**

```bash
git add .antigravity-plugin/plugin.json .claude-plugin/plugin.json claude-agents/build-runner.md skills/build/SKILL.md skills/build/references/build-runner.md tests/test_plugin_structure.py
git rm agents/build-runner.md
git commit -m "feat: add Antigravity manifest and cross-agent build-runner architecture"
```

---

### Task 4: Adapt `google-maven-updater`, `gradle-plugin-updater`, and `deps-update` skills for cross-agent execution

**Files:**
- Modify: `skills/google-maven-updater/SKILL.md`
- Modify: `skills/gradle-plugin-updater/SKILL.md`
- Modify: `skills/deps-update/SKILL.md`
- Modify: `tests/test_plugin_structure.py`

**Interfaces:**
- Consumes: Updated `google_maven_helper.py` (`error_type: "network"` + non-zero exit), updated `gradle_plugin_helper.py` (`error_type: "network"` + non-zero exit), and `skills/build/SKILL.md` from Tasks 1–3.
- Produces: Cross-agent updater & `deps-update` skills with `${CLAUDE_SKILL_DIR}` fallback, sandbox retry instructions, multi-harness `sonatype-mcp` mapping + graceful skip, and structural test coverage in `tests/test_plugin_structure.py`.

- [ ] **Step 1: Add failing updater-skill invariant tests to `tests/test_plugin_structure.py`**

Add test methods *(Review Focus #5)*:
- `test_claude_skill_dir_has_fallback_guidance`: for every `skills/*/SKILL.md` containing `${CLAUDE_SKILL_DIR}`, asserts the file also explains resolving the skill directory from `SKILL.md` / `<skills>` when unexpanded.
- `test_updater_skills_sandbox_and_build_guidance`: both `skills/google-maven-updater/SKILL.md` and `skills/gradle-plugin-updater/SKILL.md` mention `BypassSandbox: true`, `error_type` / network error retry, and verify changes via `build-forge:build` (not bare `./gradlew build` as the recommended verify step).
- `test_sonatype_mcp_multi_harness_and_graceful_skip`: both `skills/gradle-plugin-updater/SKILL.md` and `skills/deps-update/SKILL.md` mention all four harness conventions (`mcp__sonatype-mcp__`, `call_mcp_tool`, `mcp__sonatype_mcp__`, `sonatype-mcp__`), `getLatestComponentVersion` as the primary version check, and skipping cleanly when `sonatype-mcp` is unavailable.
- `test_gradle_plugin_updater_no_legacy_tool_names`: `skills/gradle-plugin-updater/SKILL.md` contains neither `str_replace` nor `` `view` ``.
- `test_deps_update_cross_agent_discovery`: `skills/deps-update/SKILL.md` mentions `AGENTS.md`, `GEMINI.md`, `CLAUDE.md`, and references `gradle-plugin-updater` and `google-maven-updater`.

- [ ] **Step 2: Run test to verify the new tests fail**

Run: `python3 -m unittest tests/test_plugin_structure.py -v`
Expected: FAIL on all 5 new test methods.

- [ ] **Step 3: Update `skills/google-maven-updater/SKILL.md`, `skills/gradle-plugin-updater/SKILL.md`, and `skills/deps-update/SKILL.md`**

- **`skills/google-maven-updater/SKILL.md`** (per Spec Section 4):
  - Add a **Running the Helper Script** note explaining `${CLAUDE_SKILL_DIR}` fallback (when not pre-expanded, resolve this skill's directory from this skill's `SKILL.md` path in `<skills>` and pass the literal absolute path to `python3`) and terminal sandbox handling (try sandboxed first; in Antigravity retry with `BypassSandbox: true` and identical `toolSummary` on `error_type: "network"` / `URLError`; on other sandboxed hosts request network escalation or report clearly).
  - Clarify non-Google libraries use `sonatype-mcp` via the harness's MCP tool convention.
  - Update Workflow step 4 to verify via the `build` skill (`/build-forge:build` or host equivalent).
- **`skills/gradle-plugin-updater/SKILL.md`** (per Spec Section 5):
  - Add `${CLAUDE_SKILL_DIR}` fallback resolution note covering both `scripts/gradle_plugin_helper.py` and `references/gradle_plugin_portal.md`, plus Antigravity `BypassSandbox: true` / general sandbox escalation guidance for network errors (`error_type: "network"` / `URLError`).
  - Add the 4-harness + generic `sonatype-mcp` discovery/invocation table (`mcp__sonatype-mcp__<tool>`, Antigravity `# sonatype-mcp` + `<appDataDir>/mcp/sonatype-mcp/<tool>.json` + `call_mcp_tool` / eager, Codex `mcp__sonatype_mcp__<tool>`, Grok `sonatype-mcp__<tool>` via `use_tool` / `search_tool`, generic host MCP) and graceful skip when `sonatype-mcp` is unavailable (report Kotlin/JaCoCo plugins as skipped without guessing versions; still check Portal plugins via `gradle_plugin_helper.py`).
  - Replace `view` / `str_replace` with "read and edit the build file".
  - Update Important Notes to verify via the `build` skill (`/build-forge:build` or host equivalent).
- **`skills/deps-update/SKILL.md`** (per Spec Section 6):
  - Step 1: check `AGENTS.md`, `GEMINI.md`, and `CLAUDE.md` (whichever exist) alongside project files.
  - Step 2: name sibling skills portably (`gradle-plugin-updater` / `build-forge:gradle-plugin-updater`, `google-maven-updater` / `build-forge:google-maven-updater`).
  - Align `sonatype-mcp` steps (2c Gradle, 2a Maven) with `gradle-plugin-updater`: call `getLatestComponentVersion` first as source of truth, optionally followed by `getRecommendedComponentVersions` for security/quality details; document the multi-harness MCP mapping and graceful skip (list skipped libraries under `Not updated (reason)` as `sonatype-mcp not connected`, while still running Portal and Google Maven updates).
  - After update: invoke the `build` skill (`/build-forge:build`, `$build-forge:build`, or skill `build` depending on host).

- [ ] **Step 4: Run full test suite to verify everything passes**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS (all unit + structural tests OK).

- [ ] **Step 5: Commit**

```bash
git add skills/google-maven-updater/SKILL.md skills/gradle-plugin-updater/SKILL.md skills/deps-update/SKILL.md tests/test_plugin_structure.py
git commit -m "feat(skills): add cross-agent path, MCP, and sandbox support to updater skills"
```

---

### Task 5: Update `README.md` and `CHANGELOG.md`

**Files:**
- Modify: `README.md`
- Modify: `CHANGELOG.md`
- Modify: `tests/test_plugin_structure.py`

**Interfaces:**
- Consumes: Final plugin layout, skill behavior, model settings (`haiku` / `flash`), and test command from Tasks 1–4.
- Produces: Multi-host user documentation in `README.md` and `## [Unreleased]` release notes in `CHANGELOG.md`.

- [ ] **Step 1: Add failing documentation sanity tests to `tests/test_plugin_structure.py`**

Add `test_docs_reflect_cross_agent_support`:
- `README.md` documents `agy plugin install`, `model: haiku`, `flash`, `python3 -m unittest discover -s tests`, `call_mcp_tool`, and `~/.agents/skills/`, and does NOT contain the outdated claim `"which Codex lacks, so deps-update skips its build check there"` or `"runs on \`model: sonnet\`"`.
- `CHANGELOG.md` starts its first release heading with `## [Unreleased]`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_plugin_structure.py -k test_docs_reflect_cross_agent_support -v`
Expected: FAIL on outdated `README.md` and missing `## [Unreleased]` in `CHANGELOG.md`.

- [ ] **Step 3: Update `README.md` and `CHANGELOG.md`**

- **`README.md`** (per Spec Section 8, matching `atlassian-scout` / `herdr-review` style):
  - Multi-host Features intro naming command conventions (Claude Code & Antigravity `/build-forge:...`, Codex `$build-forge:...`, OpenCode plain skill names).
  - Install subsections: **Claude Code**, **Antigravity (CLI and App)** (`agy plugin install https://github.com/zinin/build-forge`, local checkout, `~/.gemini/config/plugins/build-forge`, `.agents/plugins/build-forge`, `sonatype-mcp` setup via `agy mcp add` or `mcp_config.json`), **Grok**, **Codex** (note that `/build-forge:build` / `$build-forge:build` now works via graceful fallback), and **OpenCode & other Agent Skills hosts** (symlinking `skills/*` into `~/.agents/skills/`).
  - Dependencies: multi-harness `sonatype-mcp` tool conventions (`mcp__sonatype-mcp__*`, `# sonatype-mcp` / `call_mcp_tool`, `mcp__sonatype_mcp__*`, `sonatype-mcp__*`) + graceful skip when absent.
  - Recommended host setup: separate Claude Code Bash timeout env vars, Antigravity terminal sandbox (`BypassSandbox` prompts for builds/network scripts/daemon recovery), Codex flags, and host-wide Gradle/JDK tips.
  - Notes: `model: haiku` in Claude Code (`claude-agents/build-runner.md`), `Model: "flash"` in Antigravity, defensive Zulu JDK fallback, `${CLAUDE_SKILL_DIR}` fallback resolution, and Tests (`python3 -m unittest discover -s tests`).
- **`CHANGELOG.md`**:
  - Add `## [Unreleased]` with `### Added`, `### Changed`, and `### Fixed` summarizing `.antigravity-plugin/plugin.json`, `build-runner` restructuring (`skills/build/references/build-runner.md` + `claude-agents/build-runner.md` on `haiku`), `agy` `Model: "flash"` + async/sandbox handling, graceful fallback for `/build-forge:build`, cross-agent `${CLAUDE_SKILL_DIR}` & `sonatype-mcp` support in updater skills, `google_maven_helper.py` / `gradle_plugin_helper.py` error discrimination & non-zero exit codes, and `unittest` test suite.

- [ ] **Step 4: Run full verification suite**

Run: `python3 -m unittest discover -s tests -v && agy plugin validate . --strict`
Expected: All tests PASS and `agy plugin validate . --strict` exits `0` with 0 errors and 0 warnings.

- [ ] **Step 5: Commit**

```bash
git add README.md CHANGELOG.md tests/test_plugin_structure.py
git commit -m "docs: document cross-agent support and update changelog"
```
