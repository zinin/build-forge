---
name: google-maven-updater
description: "Use when checking or updating the Android Gradle Plugin (com.android.tools.build:gradle), AndroidX, Firebase, Google Play Services, or other Google Maven dependencies. Use this skill to: (1) Find latest versions of androidx.* libraries, (2) Check Compose BOM versions, (3) Search for Google/Android libraries by name, (4) Get version history for any artifact in maven.google.com."
---

# Google Maven Updater

Fetches artifact versions from Google's Maven Repository (maven.google.com) using their XML index API.

## When to Use

- Checking/updating AndroidX dependencies (androidx.*)
- Checking Android Gradle Plugin versions (`com.android.tools.build:gradle`)
- Checking Compose BOM versions (sonatype-mcp doesn't index these)
- Checking Firebase, Play Services, Material Design versions
- Any dependency from maven.google.com

**For non-Google libraries:** Use the `sonatype-mcp` MCP server via your harness's MCP tool convention (for example, `mcp__sonatype-mcp__*` in Claude Code, `call_mcp_tool` on `sonatype-mcp` in Antigravity, `mcp__sonatype_mcp__*` in Codex, or `sonatype-mcp__*` in Grok).

## API Structure

Google Maven uses XML index files:
- `master-index.xml` — all available groups
- `{group-path}/group-index.xml` — artifacts and versions in a group

Base URL: `https://dl.google.com/dl/android/maven2`

## Running the Helper Script

- **Resolving `${CLAUDE_SKILL_DIR}`:** The command examples below use `${CLAUDE_SKILL_DIR}`, which Claude Code expands automatically. If `${CLAUDE_SKILL_DIR}` was not pre-expanded by your harness, resolve this skill's directory from the path of this skill's `SKILL.md` file (for example, the path listed in `<skills>`) and substitute the literal absolute path (`<skill-dir>/scripts/google_maven_helper.py`) before invoking `python3`.
- **Terminal sandbox & network retries:** The script fetches XML indexes over HTTPS from `dl.google.com` and exits with code `1` on errors (still printing JSON to stdout). Try running it sandboxed first. If it fails with `"error_type": "network"` (or a `URLError` / timeout):
  - **Antigravity (`agy` CLI & App):** When terminal sandboxing is active (`BypassSandbox` is exposed), retry the exact same command with `BypassSandbox: true` (keeping `toolSummary` identical) via the normal approval prompt.
  - **Other sandboxed hosts (e.g., Codex):** Request network escalation through your host's normal flow; if escalation is unavailable or denied, report the network block clearly instead of treating the group or artifact as missing.
  - **Script blocked by sandbox:** If `python3` cannot open the helper script itself (for example `can't open file …: [Errno 1] Operation not permitted` or `[Errno 13] Permission denied` because the installed skill directory lies outside the sandboxed workspace), treat it as a sandbox block — not as a path typo (`[Errno 2] No such file or directory`) and not as a network error: in Antigravity, when terminal sandboxing is active (`BypassSandbox` is exposed), retry the same command with `BypassSandbox: true` (identical `toolSummary`); on other sandboxed hosts request escalation through the host's normal flow; if that is denied, report that the sandbox blocks the installed helper script.

## Commands

### Search Groups

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" search <term>
```

Example:
```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" search compose
# Returns: androidx.compose, androidx.compose.ui, androidx.compose.material3, etc.
```

### List Artifacts in Group

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" artifacts <group>
```

Example:
```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" artifacts androidx.core
# Returns: core, core-ktx, core-splashscreen, etc. with all versions
```

### Get Latest Version

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" latest <group> <artifact>
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" latest <group> <artifact> --include-prerelease
```

Example:
```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" latest androidx.compose compose-bom
# Returns: latest_version: "2026.01.01", recent_versions: [...]
```

### Get All Versions

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" versions <group> <artifact>
```

Returns both stable and pre-release versions, sorted by version number.

## Common Dependencies

| Dependency | Group | Artifact |
|------------|-------|----------|
| Android Gradle Plugin | com.android.tools.build | gradle |
| Compose BOM | androidx.compose | compose-bom |
| Core KTX | androidx.core | core-ktx |
| Lifecycle | androidx.lifecycle | lifecycle-runtime-ktx |
| Activity Compose | androidx.activity | activity-compose |
| Navigation Compose | androidx.navigation | navigation-compose |
| DataStore | androidx.datastore | datastore-preferences |
| Hilt Navigation | androidx.hilt | hilt-navigation-compose |
| Material | com.google.android.material | material |

## Workflow: Update Dependencies

1. **Check current versions** in `build.gradle(.kts)`, `settings.gradle(.kts)`, and version catalogs (`gradle/libs.versions.toml`, other `*.versions.toml`), if used
2. **Get latest versions:**
   ```bash
   python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" latest androidx.core core-ktx
   python3 "${CLAUDE_SKILL_DIR}/scripts/google_maven_helper.py" latest androidx.compose compose-bom
   ```
3. **Update versions** in the build file or version catalog (for a `version.ref`, update the referenced key under `[versions]` — other entries may share it)
4. **Verify changes** by running the `build` skill (`/build-forge:build`, `$build-forge:build`, or skill `build` depending on your host)

## Version Filtering

- By default, `latest` returns only stable versions (no alpha/beta/rc/dev)
- Use `--include-prerelease` to include pre-release versions
- `versions` command shows both stable and pre-release

## Error Handling

The script prints JSON with `"success": false` and `"error_type"` and exits with status code `1`:
- **Not found (`"error_type": "not_found"`):** Group or artifact not found — check spelling, use `search` to find the correct group name, or use `artifacts <group>` to list available artifacts.
- **Network errors (`"error_type": "network"` / `URLError`):** In sandboxed terminals (such as Antigravity), retry with `BypassSandbox: true` (keeping `toolSummary` identical) or request network escalation; otherwise check internet connectivity. Never treat a network error as "group not found".
- **HTTP, XML parse, or unexpected errors (`"error_type": "http"`, `"parse"` or `"unexpected"`):** Inspect the `error` field and verify `https://dl.google.com/dl/android/maven2` availability.
- **Usage errors (`"error_type": "usage"`):** Missing arguments or an unknown command — fix the command line.
