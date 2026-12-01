---
name: deps-update
description: Update project dependencies (Gradle plugins, Google Maven artifacts, other libraries via sonatype-mcp)
---

Update project dependencies.

## Step 1: Detect stack

Determine project stack by checking project instruction files (`AGENTS.md`, `GEMINI.md`, `CLAUDE.md`, whichever exist) and project files:
- `pom.xml` → **maven-java**
- `build.gradle(.kts)` + `AndroidManifest.xml` → **gradle-android**
- `build.gradle.kts` + `.kt` files → **gradle-kotlin**
- `build.gradle` + `.java` files → **gradle-java**

## Step 2: Update dependencies

### Gradle projects (gradle-android, gradle-kotlin, gradle-java)

#### 2a. Gradle Plugins
Use skill **`gradle-plugin-updater`** (`build-forge:gradle-plugin-updater`):
- Check plugins in `build.gradle(.kts)`, `settings.gradle(.kts)`, and `gradle/libs.versions.toml` (plus any other `*.versions.toml` catalog)
- Skip Android Gradle Plugin (`com.android.application`, `com.android.library`, etc.) here: step 2b checks it as `com.android.tools.build:gradle` via **`google-maven-updater`** (`build-forge:google-maven-updater`)
- Update to latest stable versions

#### 2b. AndroidX/Google Libraries (whenever Google Maven artifacts are used)
Use skill **`google-maven-updater`** (`build-forge:google-maven-updater`):
- Check Android Gradle Plugin (`com.android.tools.build:gradle`), AndroidX dependencies (`androidx.*`, Compose BOM), and Google libraries (Material, Play Services, Firebase) across `build.gradle(.kts)` of all modules, `settings.gradle(.kts)`, and every version catalog (`gradle/libs.versions.toml` plus any other `*.versions.toml`)
- Update to latest stable versions
- For Android Gradle Plugin, take the newest stable version that the project's Gradle wrapper (`gradle/wrapper/gradle-wrapper.properties`) and JDK support — the AGP release notes list the minimum Gradle and JDK versions for each AGP version — and never change the wrapper or the JDK in this step. List newer AGP versions that need a newer Gradle or JDK under `## Not updated (reason)` with that requirement. If you cannot establish the minimum Gradle version, stay within the current AGP major version.

#### 2c. Other Libraries
Use MCP **`sonatype-mcp`** (see [Using MCP `sonatype-mcp`](#using-mcp-sonatype-mcp) below):
- Check dependencies in `build.gradle(.kts)` of all modules and in `gradle/libs.versions.toml` (plus any other `*.versions.toml` catalog)
- Call `getLatestComponentVersion` first as the primary version source of truth; optionally follow with `getRecommendedComponentVersions` for security/quality details
- Update to latest stable compatible versions
- If `sonatype-mcp` is unavailable, skip this step cleanly and list unchecked libraries under `## Not updated (reason)` as `sonatype-mcp not connected` (still complete steps 2a and 2b)

### Maven projects (maven-java)

#### 2a. All Dependencies
Use MCP **`sonatype-mcp`** (see [Using MCP `sonatype-mcp`](#using-mcp-sonatype-mcp) below):
- Check dependencies in `pom.xml` of all modules
- Call `getLatestComponentVersion` first as the primary version source of truth; optionally follow with `getRecommendedComponentVersions` for security/quality details
- Update to latest stable compatible versions
- If `sonatype-mcp` is unavailable, do not guess versions — report unchecked libraries under `## Not updated (reason)` as `sonatype-mcp not connected`

## Using MCP `sonatype-mcp`

| Harness | Discovery & Invocation |
|---------|------------------------|
| **Claude Code** | `mcp__sonatype-mcp__<tool>` (e.g., `mcp__sonatype-mcp__getLatestComponentVersion`) |
| **Antigravity (`agy` CLI & App)** | Check `# sonatype-mcp` in `<mcp_servers>`. For Lazy tools (default), read `<appDataDir>/mcp/sonatype-mcp/<tool>.json` and call `call_mcp_tool(ServerName: "sonatype-mcp", ToolName: "<tool>", Arguments: ...)`; call directly if listed under `Eager:`. |
| **Codex** | `mcp__sonatype_mcp__<tool>` |
| **Grok** | `sonatype-mcp__<tool>` via `use_tool` (check availability with `search_tool`) |
| **Other harnesses** | Invoke `getLatestComponentVersion` / `getRecommendedComponentVersions` on the `sonatype-mcp` MCP server (or whichever registered MCP server exposes those tools) through the host's MCP mechanism |

**Version check algorithm:**
1. **Primary (`getLatestComponentVersion`):** Always call `getLatestComponentVersion` first as the source of truth for whether a newer version exists.
2. **Optional (`getRecommendedComponentVersions`):** Call only for additional security/quality details (CVEs, license, trust score). Never rely on `getRecommendedComponentVersions` alone to detect updates — `toVersions` can be empty even when a newer version is available.
3. **Graceful skip when unavailable:** If `sonatype-mcp` is not connected in your harness, never guess or fabricate versions. Skip `sonatype-mcp` checks and list those libraries under `## Not updated (reason)` with reason `sonatype-mcp not connected`, while still running Gradle Plugin Portal (`gradle-plugin-updater`) and Google Maven (`google-maven-updater`) updates.

## Files to check

**Gradle:**
- `build.gradle` / `build.gradle.kts` (root)
- `**/settings.gradle` / `**/settings.gradle.kts` (root and nested builds such as `build-logic/`)
- `**/*.versions.toml` (version catalogs, e.g. `gradle/libs.versions.toml`)
- `**/build.gradle` / `**/build.gradle.kts` (all modules)

**Maven:**
- `pom.xml` (root)
- `**/pom.xml` (all modules)

## After update
1. Run the `build` skill (`/build-forge:build`, `$build-forge:build`, or skill `build` depending on your host) to verify compatibility
2. On errors — rollback problematic dependency

## Output format
```
## Updated plugins (Gradle only)
- plugin-name: old -> new

## Updated libraries
- group:artifact: old -> new

## Not updated (reason)
- ...
```
