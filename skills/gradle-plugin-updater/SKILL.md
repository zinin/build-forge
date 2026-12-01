---
name: gradle-plugin-updater
description: "Search and update Gradle plugins using the official Gradle Plugin Portal (plugins.gradle.org). Use this skill when users need to: (1) Find Gradle plugins by name or functionality, (2) Check the latest version of a specific plugin, (3) Update plugin versions in build.gradle(.kts), settings.gradle(.kts), or Gradle version catalogs (*.versions.toml), (4) Discover all Gradle build, settings, and version-catalog files in a project, or (5) Get information about available plugin versions."
---

# Gradle Plugin Updater

This skill helps find, inspect, and update Gradle plugins using the official Gradle Plugin Portal at https://plugins.gradle.org/.

## Types of Gradle Plugins

Not all Gradle plugins are published on the Gradle Plugin Portal. Different plugin types require different version check methods:

| Plugin Type | Examples | Version Check Source |
|-------------|----------|---------------------|
| **Gradle Portal** (3rd party) | `ktlint`, `git-properties` | `gradle_plugin_helper.py` → plugins.gradle.org |
| **Android Gradle Plugin** | `com.android.application`, `com.android.library` | `google-maven-updater` → maven.google.com (`com.android.tools.build:gradle`) |
| **Kotlin plugins** | `kotlin("jvm")`, `kotlin("kapt")` | MCP `sonatype-mcp` → Maven Central |
| **Built-in Gradle** | `jacoco` (toolVersion) | MCP `sonatype-mcp` → Maven Central |
| **Spring plugins** | `org.springframework.boot` | `gradle_plugin_helper.py` → plugins.gradle.org |

### Maven Coordinates (PURL) for MCP sonatype-mcp

**Kotlin plugins** (all use the same version):
- PURL: `pkg:maven/org.jetbrains.kotlin/kotlin-gradle-plugin`

**JaCoCo** (toolVersion):
- PURL: `pkg:maven/org.jacoco/org.jacoco.core`

### Checking Versions via MCP sonatype-mcp

For plugins not in Gradle Portal (Kotlin, JaCoCo), invoke `sonatype-mcp` using your harness's MCP convention:

| Harness | Discovery & Invocation |
|---------|------------------------|
| **Claude Code** | `mcp__sonatype-mcp__<tool>` (e.g., `mcp__sonatype-mcp__getLatestComponentVersion`) |
| **Antigravity (`agy` CLI & App)** | Check `# sonatype-mcp` in `<mcp_servers>`. For Lazy tools (default), read `<appDataDir>/mcp/sonatype-mcp/<tool>.json` and call `call_mcp_tool(ServerName: "sonatype-mcp", ToolName: "<tool>", Arguments: ...)`; call directly if listed under `Eager:`. |
| **Codex** | `mcp__sonatype_mcp__<tool>` |
| **Grok** | `sonatype-mcp__<tool>` via `use_tool` (check availability with `search_tool`) |
| **Other harnesses** | Invoke `getLatestComponentVersion` / `getRecommendedComponentVersions` on the `sonatype-mcp` MCP server (or whichever registered MCP server exposes those tools) through the host's MCP mechanism |

Use this algorithm:

**Step 1 (REQUIRED): Get latest version via `getLatestComponentVersion`.**
This is the primary source of truth. Compare returned version with current — if newer, update.

```
# Example (Claude Code naming; adapt to your harness from the table above)
mcp__sonatype-mcp__getLatestComponentVersion
  packageUrls: ["pkg:maven/org.jetbrains.kotlin/kotlin-gradle-plugin"]
```

**Step 2 (optional): Get security/quality analysis via `getRecommendedComponentVersions`.**
Use only for additional info (CVEs, license, trust score). Do NOT rely on this to decide whether an update exists — `toVersions` can be empty even when a newer version is available.

```
# Example (Claude Code naming; adapt to your harness from the table above)
mcp__sonatype-mcp__getRecommendedComponentVersions
  packageUrls: ["pkg:maven/org.jetbrains.kotlin/kotlin-gradle-plugin@2.3.0"]
```

**IMPORTANT:** `getRecommendedComponentVersions` returning empty `toVersions` does NOT mean the current version is the latest. Always check `getLatestComponentVersion` first.

**If `sonatype-mcp` is unavailable:** Never guess or fabricate versions — skip Kotlin/JaCoCo plugin updates and report them as skipped because `sonatype-mcp` is not connected, while still checking Gradle Plugin Portal plugins with `gradle_plugin_helper.py`.

### Where to Find GroupId/ArtifactId

Use only official sources:
- **MCP sonatype-mcp** - can be used for searching and verification
- **Gradle docs** - https://docs.gradle.org/current/userguide/plugin_reference.html
- **Kotlin docs** - https://kotlinlang.org/docs/gradle-configure-project.html
- **Spring docs** - https://docs.spring.io/spring-boot/docs/current/gradle-plugin/reference/html/

## Running the Helper Script & Reading References

- **Resolving `${CLAUDE_SKILL_DIR}`:** The examples below use `${CLAUDE_SKILL_DIR}` for both `scripts/gradle_plugin_helper.py` and `references/gradle_plugin_portal.md`, which Claude Code expands automatically. If `${CLAUDE_SKILL_DIR}` was not pre-expanded by your harness, resolve this skill's directory from the path of this skill's `SKILL.md` file (for example, the path listed in `<skills>`) and substitute the literal absolute path (`<skill-dir>/scripts/gradle_plugin_helper.py` or `<skill-dir>/references/gradle_plugin_portal.md`) before invoking `python3` or reading `references/`.
- **Terminal sandbox & network retries:** `search` and `versions` fetch HTML over HTTPS from `plugins.gradle.org` and exit with code `1` on errors (still printing JSON to stdout); `find-files` is local-only. Try running the script sandboxed first. If it fails with `"error_type": "network"` (or a `URLError` / timeout):
  - **Antigravity (`agy` CLI & App):** When terminal sandboxing is active (`BypassSandbox` is exposed), retry the exact same command with `BypassSandbox: true` (keeping `toolSummary` identical) via the normal approval prompt.
  - **Other sandboxed hosts (e.g., Codex):** Request network escalation through your host's normal flow; if escalation is unavailable or denied, report the network block clearly.
  - **Script blocked by sandbox:** If `python3` cannot open the helper script itself (for example `can't open file …: [Errno 1] Operation not permitted` or `[Errno 13] Permission denied` because the installed skill directory lies outside the sandboxed workspace), treat it as a sandbox block — not as a path typo (`[Errno 2] No such file or directory`) and not as a network error: in Antigravity, when terminal sandboxing is active (`BypassSandbox` is exposed), retry the same command with `BypassSandbox: true` (identical `toolSummary`); on other sandboxed hosts request escalation through the host's normal flow; if that is denied, report that the sandbox blocks the installed helper script.

## Core Workflow

### 1. Searching for Plugins

To search for plugins by name or keyword:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" search <search-term>
```

Example:
```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" search org.liquibase.gradle
```

Returns JSON with matching plugins including their IDs and URLs.

### 2. Getting Plugin Versions

To check available versions for a specific plugin:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" versions <plugin-id>
```

Example:
```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" versions org.liquibase.gradle
```

Returns JSON with:
- Latest version
- List of recent versions (up to 10)
- Total number of available versions
- Plugin page URL

### 3. Finding Gradle Build Files

To locate all Gradle build files in a project:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" find-files [path]
```

Example:
```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" find-files .
```

Returns paths to all `build.gradle`, `build.gradle.kts`, `settings.gradle`, `settings.gradle.kts`, and `*.versions.toml` (e.g., `gradle/libs.versions.toml`) files, excluding common directories like `.git`, `.gradle`, `build`, and `node_modules`.

### 4. Updating Plugin Versions

To update a plugin version in a Gradle build file or version catalog:

1. Use `versions` command to get the latest version (or `google-maven-updater` for Android Gradle Plugin `com.android.tools.build:gradle`, or `sonatype-mcp` for Kotlin/JaCoCo)
2. Read and edit the build file or version catalog (`gradle/libs.versions.toml`)
3. Look for patterns like:
    - `id 'plugin.id' version '1.0.0'` (Groovy DSL)
    - `id("plugin.id") version "1.0.0"` (Kotlin DSL)
    - `my-plugin = { id = "plugin.id", version.ref = "myPlugin" }` (Gradle Version Catalog `[plugins]`) — update the referenced key under `[versions]` (`myPlugin = "1.0.0"`); that key may be shared by other entries (e.g., one `agp` or `kotlin` key for several plugins and libraries), so check every entry that uses it before bumping
    - `my-plugin = { id = "plugin.id", version = "1.0.0" }` or shorthand `my-plugin = "plugin.id:1.0.0"` (Gradle Version Catalog, inline version)
    - `classpath "group:artifact:1.0.0"` (legacy format)

**Groovy DSL Update Example:**
```groovy
// Before
plugins {
    id 'org.liquibase.gradle' version '2.1.0'
}

// After
plugins {
    id 'org.liquibase.gradle' version '2.2.0'
}
```

**Kotlin DSL Update Example:**
```kotlin
// Before
plugins {
    id("org.liquibase.gradle") version "2.1.0"
}

// After
plugins {
    id("org.liquibase.gradle") version "2.2.0"
}
```

**Legacy Format Update Example:**
```groovy
// Before
dependencies {
    classpath "org.liquibase:liquibase-gradle-plugin:2.1.0"
}

// After
dependencies {
    classpath "org.liquibase:liquibase-gradle-plugin:2.2.0"
}
```

**Version Catalog Update Example** (`gradle/libs.versions.toml`):
```toml
# Before
[versions]
liquibase = "2.1.0"

[plugins]
liquibase = { id = "org.liquibase.gradle", version.ref = "liquibase" }

# After
[versions]
liquibase = "2.2.0"

[plugins]
liquibase = { id = "org.liquibase.gradle", version.ref = "liquibase" }
```

## Common Use Cases

### Check and Update a Specific Plugin

1. Get latest version: `python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" versions org.liquibase.gradle`
2. Find build files: `python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" find-files`
3. Read and edit each build file or version catalog to update the plugin version

### Search for a Plugin by Functionality

Use descriptive search terms:
- `python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" search docker`
- `python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" search spring boot`
- `python3 "${CLAUDE_SKILL_DIR}/scripts/gradle_plugin_helper.py" search kotlin`

### Audit All Plugins in a Project

1. Find all Gradle files
2. Read each file and extract plugin IDs
3. Check latest version for each plugin
4. Report which plugins can be updated

## Bundled Resources

### Scripts

- `scripts/gradle_plugin_helper.py` - Main helper script for interacting with Gradle Plugin Portal
    - `search` command: Search for plugins
    - `versions` command: Get available versions for a plugin
    - `find-files` command: Find Gradle build files in project

### References

- `${CLAUDE_SKILL_DIR}/references/gradle_plugin_portal.md` - Detailed documentation about:
    - Gradle Plugin Portal structure
    - Search and plugin page formats
    - Common plugin formats in build files
    - Version number patterns
    - Update patterns for both Groovy and Kotlin DSL

## Important Notes

- The script requires network access to plugins.gradle.org
- Returns JSON output for easy parsing
- Handles `build.gradle` (Groovy), `build.gradle.kts` (Kotlin), `settings.gradle(.kts)`, and Gradle Version Catalog (`gradle/libs.versions.toml` / `*.versions.toml`) files
- Skips common directories (`.git`, `.gradle`, `build`, `node_modules`)
- Plugin IDs are case-sensitive
- Always verify updates work by running the `build` skill (`/build-forge:build`, `$build-forge:build`, or skill `build` depending on your host) after changes

## Error Handling

If the script fails, it prints JSON with `"success": false` and `"error_type"` and exits with status code `1`:
- **Network errors (`"error_type": "network"` / `URLError`):** In sandboxed terminals (such as Antigravity), retry with `BypassSandbox: true` (keeping `toolSummary` identical) or request network escalation; otherwise check internet connectivity.
- **Plugin not found (`"error_type": "not_found"`):** Verify the plugin ID spelling or use `search`.
- **HTTP, parse or unexpected errors (`"error_type": "http"`, `"parse"` or `"unexpected"`):** Inspect the `error` field. `"parse"` means the fetched page carried no version information (a proxy or captive page, or a changed portal format) — never take a version from it; verify manually.
- **Usage errors (`"error_type": "usage"`):** Missing arguments or an unknown command — fix the command line.

For detailed reference information, see `${CLAUDE_SKILL_DIR}/references/gradle_plugin_portal.md` (or `<skill-dir>/references/gradle_plugin_portal.md` when `${CLAUDE_SKILL_DIR}` is unexpanded).
