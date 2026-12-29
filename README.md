# build-forge

Agent plugin: build/test/lint delegation and JVM/Android dependency
updates (Gradle plugins, Google Maven). Works in Claude Code, Google
Antigravity (`agy` CLI and App), Grok, Codex, OpenCode, and other
[Agent Skills](https://agentskills.io)-compatible hosts.

## Features

Command naming follows your host's convention:

- **Claude Code & Antigravity** (and Grok when loaded as a plugin): `/build-forge:build`, `/build-forge:deps-update`, `/build-forge:gradle-plugin-updater`, `/build-forge:google-maven-updater`
- **Codex:** `$build-forge:build`, `$build-forge:deps-update`, `$build-forge:gradle-plugin-updater`, `$build-forge:google-maven-updater`
- **OpenCode & standalone Agent Skills hosts:** plain skill names (`build`, `deps-update`, `gradle-plugin-updater`, `google-maven-updater`)

Included skills and runner:

- **`/build-forge:build`** — run build/test/lint for JVM (Gradle, Maven), Node.js, Go, or Python projects in a clean-context build runner (typed `build-forge:build-runner` in Claude Code, `flash` subagent via `invoke_subagent` in Antigravity, or a general-purpose subagent / direct fallback using `skills/build/references/build-runner.md`)
- **`/build-forge:deps-update`** — update project dependencies: Gradle plugins, AndroidX/Google artifacts, and other libraries via `sonatype-mcp`, then verify via the `build` skill
- **`build-runner` protocol & agent** — build verification engineer (`skills/build/references/build-runner.md`, plus Claude Code's typed `build-forge:build-runner` in `claude-agents/build-runner.md`): detects the project stack, resolves the JDK, runs builds under a non-destructive contract, and reports errors concisely
- **`/build-forge:gradle-plugin-updater`** — search plugins and check latest versions on `plugins.gradle.org` (bundled helper script, scanning `build.gradle(.kts)`, `settings.gradle(.kts)`, and `gradle/libs.versions.toml` version catalogs) plus Kotlin/JaCoCo versions via `sonatype-mcp` and Android Gradle Plugin via `google-maven-updater`
- **`/build-forge:google-maven-updater`** — check Android Gradle Plugin, AndroidX, Firebase, Play Services, and Compose BOM versions on `maven.google.com` (bundled helper script)

## Install

### Claude Code

```
/plugin marketplace add zinin/agent-plugins
/plugin install build-forge@zinin
```

A local checkout works without the marketplace: `claude --plugin-dir /path/to/build-forge`.

### Antigravity (CLI and App)

```bash
agy plugin install https://github.com/zinin/build-forge
# or from a local checkout:
agy plugin install ./build-forge
```

Plugins installed via `agy` sync automatically into Antigravity App
(`Customizations > Installed`); you can also place the plugin directory directly
under `~/.gemini/config/plugins/build-forge` (global) or
`.agents/plugins/build-forge` (workspace). Antigravity loads
`.antigravity-plugin/plugin.json` and exposes the skills under `/build-forge:...`.

To enable Maven Central / non-Google dependency checks, register the MCP server
under the exact name `sonatype-mcp` via `agy mcp add [flags] sonatype-mcp ...`
or in `~/.gemini/config/mcp_config.json` / `.agents/mcp_config.json`.

### Grok

Grok loads plugins installed by Claude Code (`~/.claude/plugins/installed_plugins.json`);
without Claude Code, install directly with `grok plugin install zinin/build-forge`.
Grok does not load the typed `build-forge:build-runner` from this plugin: it ignores file
paths in the manifest's `"agents"` field (checked with Grok 1.0.88), while Claude Code
requires a file path there. `/build-forge:build` still tries `spawn_subagent` with
`subagent_type: "build-forge:build-runner"` first and in practice runs a general-purpose
subagent; either way the runner's prompt carries the path of
`skills/build/references/build-runner.md` (read in full) and its Non-Destructive Contract
verbatim. Grok did not enforce the runner's `tools:` allowlist anyway, so the contract is
what keeps the runner from installing tools or managing daemons.

### Codex

```
codex plugin marketplace add zinin/agent-plugins
codex plugin add build-forge@zinin
```

Skills are invoked as `$build-forge:build`, `$build-forge:deps-update`,
`$build-forge:gradle-plugin-updater`, and `$build-forge:google-maven-updater`
(or install via `~/.agents/skills/` symlinks below). `deps-update` and both updaters
passed the smoke (`codex exec` 0.157) in a trusted folder or with `-s workspace-write`
(an untrusted folder gets a read-only sandbox) and with network on
(`-c sandbox_workspace_write.network_access=true`). `/build-forge:build` /
`$build-forge:build` is designed to work via graceful fallback (not yet smoke-tested
on Codex): it reads `skills/build/references/build-runner.md` and dispatches a
general-purpose subagent (or executes directly if no subagent tool is available)
under the same non-destructive contract, so `deps-update` can run its post-update
build check on Codex too. For `sonatype-mcp` checks, declare
`[mcp_servers.sonatype-mcp]` in `~/.codex/config.toml`.

### OpenCode & other Agent Skills hosts

Clone the repository and symlink the skill directories into `~/.agents/skills/`:

```bash
git clone https://github.com/zinin/build-forge.git /path/to/build-forge
mkdir -p ~/.agents/skills
ln -s /path/to/build-forge/skills/build ~/.agents/skills/build
ln -s /path/to/build-forge/skills/deps-update ~/.agents/skills/deps-update
ln -s /path/to/build-forge/skills/gradle-plugin-updater ~/.agents/skills/gradle-plugin-updater
ln -s /path/to/build-forge/skills/google-maven-updater ~/.agents/skills/google-maven-updater
```

Each skill folder is self-contained (including `skills/build/references/build-runner.md`
and the updater helper scripts), so symlinking individual skills works without a
plugin loader. OpenCode exposes them by plain skill name (`build`, `deps-update`,
`gradle-plugin-updater`, `google-maven-updater`) through its `skill` tool.

## Dependencies

- **Python 3.9+** (`python3` on PATH) — standard library only; helper scripts of both
  updater skills use modern type hints.
- **Network access** to `maven.google.com` (`dl.google.com`) and `plugins.gradle.org`.
- **MCP server registered under the exact name `sonatype-mcp`** (optional, recommended) —
  used by `deps-update` for non-Google libraries and by `gradle-plugin-updater` for
  Kotlin/JaCoCo versions (`getLatestComponentVersion` is called first as the version
  source of truth, optionally followed by `getRecommendedComponentVersions` for
  security/quality details). The skills discover `sonatype-mcp` using each harness's
  MCP convention:
  - **Claude Code:** `mcp__sonatype-mcp__*`
  - **Antigravity (`agy` CLI & App):** `# sonatype-mcp` in `<mcp_servers>` — lazy tools
    (default) via `call_mcp_tool(ServerName: "sonatype-mcp", ToolName: "<tool>", ...)`
    after reading `<appDataDir>/mcp/sonatype-mcp/<tool>.json`, or direct calls if listed
    under `Eager:`
  - **Codex:** `mcp__sonatype_mcp__*`
  - **Grok:** `sonatype-mcp__*` via `use_tool` (check availability with `search_tool`)
  - **Other harnesses:** invoke `getLatestComponentVersion` / `getRecommendedComponentVersions`
    on `sonatype-mcp` via the host's MCP mechanism
  - **When `sonatype-mcp` is unavailable:** the skills never guess versions — they skip
    `sonatype-mcp` checks and report unchecked libraries or Kotlin/JaCoCo plugins as
    skipped (`sonatype-mcp not connected`), while still updating Gradle Plugin Portal
    and Google Maven dependencies.

## Recommended host setup

Unix-like hosts. Configure host-specific settings and host-wide Gradle/JDK defaults
once for reliable long builds:

### Claude Code

The plugin cannot set Claude Code environment variables itself — these are user
settings (the background-build polling protocol relies on Claude Code ≥ 2.1.211):

- **Bash tool timeouts** — in `~/.claude/settings.json` (or project `.claude/settings.json`;
  merge the `env` block into your existing file):

  ```json
  { "env": { "BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "1800000" } }
  ```

  `BASH_MAX_TIMEOUT_MS` raises the per-call ceiling: the agent always asks for a 30-minute
  timeout, which is silently clamped to this ceiling (10 minutes on an unconfigured host) —
  with this setting long builds stay in the foreground instead of being moved to the
  background. `BASH_DEFAULT_TIMEOUT_MS` covers commands that pass no explicit timeout
  (main-session commands, recovery steps).
- **Recovery & script permissions** — the `build` skill's Daemon Recovery Procedure runs
  `jps`, `ps`, `kill`, and `jstack` in the MAIN session; allow `Bash(jps:*)`,
  `Bash(ps:*)`, `Bash(kill:*)`, `Bash(jstack:*)` (or confirm the prompts — the procedure
  is idempotent). The updater skills run `python3 "${CLAUDE_SKILL_DIR}/scripts/…"`; allow
  `Bash(python3:*)` (or a narrower rule) once to avoid per-call prompts.

### Antigravity (`agy` CLI and App)

- **Terminal sandbox (`BypassSandbox: true`)** — when terminal sandboxing is active
  (`BypassSandbox` is exposed), the default sandbox blocks outbound network, host PIDs,
  and paths outside the workspace and `/tmp`:
  - **Try sandboxed first, then retry with `BypassSandbox: true`** (keeping `toolSummary`
    identical) when builds need `~/.gradle`, `~/.m2`, external JDKs, Gradle daemon
    sockets, or network dependency downloads, or when updater helper scripts fail with
    `"error_type": "network"` fetching `dl.google.com` or `plugins.gradle.org`.
  - **Run with `BypassSandbox: true` directly** for `build-runner` Gradle lock diagnostics
    (`ps`, `jps`, `jstack`) and the main-session Daemon Recovery Procedure (`jps`,
    `./gradlew --stop`, `ps`, `kill`, `jstack`) so host daemons outside the sandbox are
    visible and signalable (a sandboxed `ps` hides live host PIDs and must never be used
    to classify a lock owner as dead).
- **Async builds & cooldowns** — `build-runner` runs builds via `run_command` with
  `WaitMsBeforeAsync: 10000` and `NotificationTimeoutSeconds: 600`, waits reactively
  without shell `sleep` polling, inspects progress via `manage_task`, and schedules a
  follow-up `schedule` timer if still running after the first 600 s notification; Daemon
  Recovery uses `schedule` timers for its 15 s / 20 s cooldown pauses. The `build` skill
  waits for the `flash` runner with a bounded `schedule` timer on the subagent id
  (25 minutes from dispatch), counts only a message that starts with a report header as
  its result, and the runner delivers that report with `send_message`.

### Codex

- Run in a trusted folder or pass `-s workspace-write`, and enable network access
  (`-c sandbox_workspace_write.network_access=true`) for updater scripts and dependency
  downloads.
- Approve sandbox escalations when builds need `~/.gradle`/`~/.m2` or external JDKs, or
  when Daemon Recovery needs access to host processes (if escalation is unavailable, the
  skill prints the recovery commands to run manually).

### Host-wide Gradle & JDK setup (all hosts)

- **Gradle daemon idle timeout** — in `~/.gradle/gradle.properties` (add or change the line):

  ```
  org.gradle.daemon.idletimeout=1800000
  ```

  30 minutes instead of the default 3 hours: fewer big idle daemons accumulating in RAM.
  Trade-off: the first build after a long pause pays a cold daemon start.
- **Multi-JDK hosts** — pin toolchain discovery in `~/.gradle/gradle.properties`:

  ```
  org.gradle.java.installations.auto-detect=false
  org.gradle.java.installations.paths=/path/to/jdk17,/path/to/jdk21
  ```

  Gradle probes every installed JDK with no timeout; one broken JDK can hang builds forever.
  Replace the paths with your actual JDKs; skip this if other projects on this machine rely
  on toolchain auto-detection.
- **Diagnostics on PATH** — keep a JDK `bin` directory on `PATH` so `jps` and `jstack` are
  available to `build-runner` and Daemon Recovery.
- **Quick manual diagnostics** — if a build looks stuck, check by hand:

  ```
  jps -lv | grep -E 'GradleDaemon|KotlinCompileDaemon'
  ps -o pid,stat,args -p <pid>
  jstack <pid> | head -100
  ```

  Keep the Gradle daemon enabled — never pass `--no-daemon`: it does not prevent lock
  contention and contradicts current Gradle guidance.

### Heavy runs on another machine (optional)

`remote-run -- <build command>` (shipped in `bin/remote-run`, placed on `PATH` by Claude
Code and Antigravity) offloads heavy Gradle or Cargo commands over SSH to whichever of your own machines
has room for them. By default the first heavy run stays on the local machine and
concurrent heavy runs go to the first configured machine that fits (takes this repository,
reachable over SSH, free slot, load below limit, enough free memory and disk, not on battery,
and matching `JAVA_HOME` when set). If no remote machine fits, the build runs locally instead. Output
streams live with remote paths rewritten to local paths, configured report directories are
copied back on both success and failure, and exit code `75` reports a missing result
(lost connection, timeout, or `--on` target unavailable) that is safe to retry. In Claude
Code and Antigravity, a `PreToolUse` hook (`claude-hooks/hooks.json` and `hooks.json`)
intercepts direct heavy build calls and asks the agent to re-run them through `remote-run`.

- **Requirements:**
  - **Local machine:** Linux, Python 3.11+ (`tomllib`), `git` 2.41+, and OpenSSH (`ssh`).
    (Outside Linux or on Python older than 3.11, remote offloading is disabled and
    `remote-run` falls back locally; the rest of the plugin still runs on Python 3.9+.)
  - **Remote machine:** Linux, Python 3.9+, `git` 2.41+, and a `systemd` user
    manager (`systemd-run --user`) so cancelled or disconnected runs leave no lingering
    processes. Nothing from this repository needs to be installed on the remote machine.
- **Configuration:** `~/.config/build-forge/remote.toml`. When this file is absent, the
  feature is off (the hook passes everything through, and `remote-run` runs commands
  locally). Start from [skills/build/references/remote.example.toml](skills/build/references/remote.example.toml).
  **Only the user edits this file** — agents must never modify it, since it lists the
  trusted machines and repositories. Note that `systemd` user services on remote machines
  do not read `~/.profile`, so tools installed under `~/.cargo/bin` need an explicit
  absolute `PATH` in `[[machine]].env` (for example
  `PATH = "/home/user/.cargo/bin:/usr/bin:/bin"`); `~` in `[[machine]].env` is expanded
  only in `JAVA_HOME`. A machine takes every configured repository unless `repos` in its
  `[[machine]]` table lists the ones it may take (the same paths as in `[[repo]].path`): use
  it when a machine lacks the JDK, Docker, or memory that another project needs. `--on` does
  not override that list.
- **What is sent and where:** `remote-run` snapshots the current git worktree and its
  initialized submodules — tracked files, untracked non-ignored files, and any ignored
  files already in the index, excluding ignored files outside the index — without modifying
  your worktree, index, or branches. Snapshots are pushed over SSH only into isolated bare
  repositories and per-worktree directories under the remote machine's `root` (for example
  `~/.cache/build-forge/remote/<repo>/git/…` and `<root>/<repo>/trees/<worktree>/`),
  **never to `origin`** (neither for the repository nor for any submodule). Only configured
  report directories are copied back; built files (such as JARs or Cargo artifacts) stay on
  the remote machine and `remote-run` warns that local built files are the old ones.
- **Inspecting machines and overriding placement:**
  - `remote-run status` — shows local load and slot state, probes every configured machine,
    and lists recent runs.
  - `remote-run --explain -- <command>` — shows where the command would run and why without
    sending files or starting a build.
  - `remote-run --on <name> -- <command>` — targets a specific configured machine (exits
    `75` without falling back locally if it is unavailable).
  - `remote-run --here -- <command>` — forces the build to run locally.
  - `remote-run --fresh -- <command>` — wipes the remote worktree directory before laying
    out the snapshot (combine with automatic placement or `--on <name>`).
- **Removing everything from a remote machine:** all remote repositories, worktrees, and
  locks live inside that machine's `root` directory (stale worktrees are also pruned
  automatically after 7 days or when disk space drops below `min_free_disk_gib`). To remove
  everything `remote-run` stored on the remote machine, delete its `root` directory (for
  example `rm -rf ~/.cache/build-forge/remote`). Deleting `root` leaves shared `~/.gradle`
  and `~/.cargo` caches intact, and `remote-run` never deletes or cleans them (remote
  builds still use those caches).
- **Claude Code personal settings:** merge the following into `~/.claude/settings.json`
  (replacing `laptop.example` with your machine's SSH host or alias) so Claude Code can
  invoke `remote-run` without per-call prompts and auto mode recognizes your own machine:

  ```json
  {
    "permissions": { "allow": ["Bash(remote-run:*)"] },
    "autoMode": { "environment": ["$defaults", "laptop.example is my own machine. remote-run sends the working trees of the repositories listed in ~/.config/build-forge/remote.toml there to build and test them."] }
  }
  ```
- **Antigravity personal settings:** add `"command(remote-run)"` to `permissions.allow` in
  `~/.gemini/antigravity-cli/settings.json`. Install the plugin with `agy plugin install`:
  `agy` puts the `bin/` of a globally installed plugin on `PATH`, but not that of a copy in
  `.agents/plugins/`. With the terminal sandbox on, `remote-run` needs `BypassSandbox: true`,
  because it uses SSH and files outside the workspace.

## Notes

- **Build runner model & layout:**
  - In Claude Code, `.claude-plugin/plugin.json` registers `./claude-agents/build-runner.md`
    (`build-forge:build-runner`) on `model: haiku` with a 44-entry build/read-only `tools:`
    allowlist (including `./gradlew`, `gradle`, `./mvnw`, `mvn`, `cargo`, `remote-run`,
    `tsc`, `vue-tsc`, `eslint`, `prettier`, `flake8`, `pylint`, `/usr/libexec/java_home`,
    and standard Node/Go/Python/JVM tools). Change `model:` in a fork (or use
    `claude --plugin-dir`) if you prefer another model — editing the installed marketplace
    cache does not persist across updates.
  - In Antigravity, `skills/build/SKILL.md` dispatches `invoke_subagent(TypeName: "self", Model: "flash", Role: "Build Runner", ...)`
    with a prompt that gives the runner the absolute path of `skills/build/references/build-runner.md`
    to read in full and carries the protocol's Non-Destructive Contract verbatim (the full
    protocol is pasted in only if the runner cannot read the file). There is intentionally
    no root `agents/` directory so `.antigravity-plugin/plugin.json` validates cleanly under
    `agy plugin validate . --strict` without surface-divergent `tools:` frontmatter.
  - Other hosts dispatch a general-purpose subagent with the same kind of prompt (or execute
    `skills/build/references/build-runner.md` directly when no subagent tool exists) under
    the same non-destructive behavioral contract.
- **Vendor-agnostic JDK discovery:** `build-runner` has no hardcoded JDK vendor or fixed
  version table. When a JVM project declares a Java version (in `AGENTS.md` / `GEMINI.md` /
  `CLAUDE.md`, `pom.xml`, `build.gradle(.kts)`, or `gradle/libs.versions.toml`), it checks an
  explicit path from project instructions, the JDK the build tool itself would use
  (`./mvnw -v` / `./gradlew --version`, which honor a pre-set `JAVA_HOME` and Gradle's
  `org.gradle.java.home`), the current `java` on `PATH`
  (`java -XshowSettings:properties -version`), macOS `/usr/libexec/java_home -F -v <N>`,
  `org.gradle.java.installations.paths` in `~/.gradle/gradle.properties` or the project's
  `gradle.properties`, and standard JDK install roots (`/usr/lib/jvm/`,
  `~/.sdkman/candidates/java/`, `~/.jdks/`, Mise, asdf) by reading each candidate's plain-text
  `release` file (following symlinks); Java 8 JDKs that ship none, such as Debian/Ubuntu
  packages, are recognized by their `bin/javac` and `jre/lib/rt.jar`. A version in project
  instructions is an exact requirement; build-file language levels (`sourceCompatibility`,
  `maven.compiler.*`, `java.version`) are minimums, so the build tool's or the host's JDK is
  used when it is new enough; Gradle `jvmToolchain` requests are left to Gradle's own toolchain
  resolution; when no version is declared at all, it runs the build on the environment's
  default JDK (`JAVA_HOME` or `java` on `PATH`). It never installs a JDK itself; Gradle may
  download a toolchain only when the project itself configures toolchain provisioning (for
  example, the foojay resolver plugin). It targets Linux and macOS; on Windows, run under Git
  Bash or WSL, where a pre-set `JAVA_HOME` and `java` on `PATH` are honored (standard Windows
  install directories are not searched).
- **`${CLAUDE_SKILL_DIR}` fallback resolution:** Claude Code pre-expands `${CLAUDE_SKILL_DIR}`
  for bundled scripts and references. On other hosts (Antigravity, Codex, OpenCode, etc.), the
  skills resolve their directory from their `SKILL.md` path (for example, the path listed in
  `<skills>`) and pass literal absolute paths.
- **Tests:** Run the Python standard-library test suite (Python 3.9+, no third-party dependencies):

  ```bash
  python3 -m unittest discover -s tests
  agy plugin validate . --strict   # optional standalone check (also covered by the test suite when agy is installed)
  ```

## See also

- [atlassian-scout](https://github.com/zinin/atlassian-scout) — Jira ticket and Confluence page analysis plugin by the same author
