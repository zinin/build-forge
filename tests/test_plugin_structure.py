import json
import pathlib
import re
import shutil
import subprocess
import unittest
from typing import Dict, Tuple

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

EXPECTED_BUILD_RUNNER_TOOLS = [
    "Bash(./gradlew:*)",
    "Bash(gradle:*)",
    "Bash(./mvnw:*)",
    "Bash(mvn:*)",
    "Bash(java:*)",
    "Bash(/usr/libexec/java_home:*)",
    "Bash(npm:*)",
    "Bash(npx:*)",
    "Bash(yarn:*)",
    "Bash(pnpm:*)",
    "Bash(bun:*)",
    "Bash(bunx:*)",
    "Bash(node:*)",
    "Bash(tsc:*)",
    "Bash(vue-tsc:*)",
    "Bash(eslint:*)",
    "Bash(prettier:*)",
    "Bash(go:*)",
    "Bash(golangci-lint:*)",
    "Bash(make:*)",
    "Bash(cargo:*)",
    "Bash(rustc:*)",
    "Bash(remote-run:*)",
    "Bash(python:*)",
    "Bash(python3:*)",
    "Bash(pytest:*)",
    "Bash(ruff:*)",
    "Bash(flake8:*)",
    "Bash(pylint:*)",
    "Bash(mypy:*)",
    "Bash(pyright:*)",
    "Bash(pip:*)",
    "Bash(pip3:*)",
    "Bash(poetry:*)",
    "Bash(uv:*)",
    "Bash(pipenv:*)",
    "Bash(tox:*)",
    "Bash(jps:*)",
    "Bash(jstack:*)",
    "Bash(ps:*)",
    "Bash(sleep:*)",
    "Glob",
    "Grep",
    "Read",
]

SHARED_MANIFEST_FIELDS = (
    "name",
    "version",
    "displayName",
    "description",
    "author",
    "repository",
    "license",
    "keywords",
)

ANTIGRAVITY_V1_ALLOWED_KEYS = frozenset(
    {
        "$schema",
        "name",
        "displayName",
        "description",
        "version",
        "disabled",
        "logo",
        "suggestedPrompts",
        "skills",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }
)


def split_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """Split leading YAML frontmatter (`---\\n...\\n---\\n`) from Markdown body."""
    if not text.startswith("---\n"):
        raise ValueError("Missing opening YAML frontmatter delimiter '---\\n'")

    closing_marker = "\n---\n"
    end_idx = text.find(closing_marker, 3)
    if end_idx == -1:
        if text.endswith("\n---"):
            end_idx = len(text) - 4
            body = ""
        else:
            raise ValueError("Missing closing YAML frontmatter delimiter '---'")
    else:
        body = text[end_idx + len(closing_marker) :]
        if body.startswith("\n"):
            body = body[1:]

    frontmatter_block = text[4 : max(4, end_idx)]
    metadata = {}  # type: Dict[str, str]
    for raw_line in frontmatter_block.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError("Invalid frontmatter line: %r" % (raw_line,))
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and (
            (value[0] == '"' and value[-1] == '"')
            or (value[0] == "'" and value[-1] == "'")
        ):
            value = value[1:-1]
        metadata[key] = value

    return metadata, body


class TestPluginStructure(unittest.TestCase):
    def test_split_frontmatter_empty_block(self):
        self.assertEqual(split_frontmatter("---\n---\nbody"), ({}, "body"))
        self.assertEqual(split_frontmatter("---\n---\n\nbody"), ({}, "body"))
        self.assertEqual(split_frontmatter("---\n---"), ({}, ""))

    def test_manifests_match_and_valid(self):
        claude_path = REPO_ROOT / ".claude-plugin" / "plugin.json"
        agy_path = REPO_ROOT / ".antigravity-plugin" / "plugin.json"

        self.assertTrue(claude_path.is_file(), "Missing .claude-plugin/plugin.json")
        self.assertTrue(agy_path.is_file(), "Missing .antigravity-plugin/plugin.json")
        self.assertFalse(
            (REPO_ROOT / ".codex-plugin" / "plugin.json").exists(),
            "Unexpected .codex-plugin/plugin.json",
        )

        claude_manifest = json.loads(claude_path.read_text(encoding="utf-8"))
        agy_manifest = json.loads(agy_path.read_text(encoding="utf-8"))

        self.assertEqual(claude_manifest.get("name"), "build-forge")
        self.assertRegex(
            claude_manifest.get("version", ""),
            r"^\d+\.\d+\.\d+$",
            "Plugin version must follow MAJOR.MINOR.PATCH semver",
        )

        for field in SHARED_MANIFEST_FIELDS:
            self.assertIn(field, claude_manifest, "Missing %s in Claude manifest" % field)
            self.assertIn(field, agy_manifest, "Missing %s in Antigravity manifest" % field)
            self.assertEqual(
                claude_manifest[field],
                agy_manifest[field],
                "Manifest mismatch on field %r" % (field,),
            )

        self.assertEqual(
            agy_manifest.get("$schema"),
            "https://antigravity.google/schemas/v1/plugin.json",
        )
        unexpected_agy_keys = set(agy_manifest.keys()) - ANTIGRAVITY_V1_ALLOWED_KEYS
        self.assertEqual(
            unexpected_agy_keys,
            set(),
            "Unexpected top-level keys in .antigravity-plugin/plugin.json: %r"
            % (sorted(unexpected_agy_keys),),
        )
        self.assertNotIn("logo", agy_manifest)

        suggested = agy_manifest.get("suggestedPrompts")
        self.assertIsInstance(suggested, list)
        self.assertGreaterEqual(len(suggested), 1)
        self.assertLessEqual(len(suggested), 3)
        for prompt in suggested:
            self.assertIsInstance(prompt, str)
            self.assertTrue(prompt.strip(), "suggestedPrompts entry must be non-empty")

        self.assertEqual(
            claude_manifest.get("agents"),
            ["./claude-agents/build-runner.md"],
        )
        self.assertTrue(
            (REPO_ROOT / "claude-agents" / "build-runner.md").is_file(),
            "Referenced claude-agents/build-runner.md does not exist",
        )
        self.assertEqual(
            claude_manifest.get("hooks"),
            "./claude-hooks/hooks.json",
        )
        hooks_path = REPO_ROOT / "claude-hooks" / "hooks.json"
        self.assertTrue(
            hooks_path.is_file(),
            "Referenced claude-hooks/hooks.json does not exist",
        )
        hooks_config = json.loads(hooks_path.read_text(encoding="utf-8"))
        pre_tool_use = hooks_config.get("hooks", {}).get("PreToolUse")
        self.assertIsInstance(pre_tool_use, list)
        self.assertGreaterEqual(len(pre_tool_use), 1)
        bash_entries = [entry for entry in pre_tool_use if entry.get("matcher") == "Bash"]
        self.assertEqual(len(bash_entries), 1, "Expected one PreToolUse Bash hook entry")
        bash_hooks = bash_entries[0].get("hooks", [])
        self.assertIsInstance(bash_hooks, list)
        self.assertGreaterEqual(len(bash_hooks), 1)
        self.assertEqual(bash_hooks[0].get("type"), "command")
        self.assertEqual(bash_hooks[0].get("timeout"), 10)
        self.assertIn("remote-run", bash_hooks[0].get("command", ""))
        # Antigravity reads hooks.json from the plugin root, in a format of its own
        (agy_group,) = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8")).values()
        self.assertEqual([entry["matcher"] for entry in agy_group["PreToolUse"]], ["run_command"])

    def test_no_root_agents_dir(self):
        self.assertFalse(
            (REPO_ROOT / "agents").exists(),
            "Root agents/ directory must be removed for Antigravity compatibility",
        )

    def test_no_root_hooks_dir(self):
        self.assertFalse(
            (REPO_ROOT / "hooks").exists(),
            "Root hooks/ directory must not exist for Antigravity compatibility",
        )

    def test_claude_agent_frontmatter_and_body_sync(self):
        claude_agent_path = REPO_ROOT / "claude-agents" / "build-runner.md"
        reference_path = REPO_ROOT / "skills" / "build" / "references" / "build-runner.md"

        self.assertTrue(claude_agent_path.is_file(), "Missing claude-agents/build-runner.md")
        self.assertTrue(
            reference_path.is_file(),
            "Missing skills/build/references/build-runner.md",
        )

        claude_text = claude_agent_path.read_text(encoding="utf-8")
        reference_text = reference_path.read_text(encoding="utf-8")

        self.assertFalse(
            reference_text.startswith("---\n"),
            "skills/build/references/build-runner.md must not contain YAML frontmatter",
        )
        self.assertFalse(
            reference_text.startswith("\n"),
            "skills/build/references/build-runner.md should not start with a blank line",
        )

        metadata, claude_body = split_frontmatter(claude_text)
        self.assertEqual(metadata.get("name"), "build-runner")
        self.assertEqual(metadata.get("model"), "haiku")
        self.assertEqual(metadata.get("color"), "cyan")
        self.assertTrue(metadata.get("description", "").strip())

        raw_tools = metadata.get("tools", "")
        parsed_tools = [entry.strip() for entry in raw_tools.split(",") if entry.strip()]
        self.assertEqual(parsed_tools, EXPECTED_BUILD_RUNNER_TOOLS)

        self.assertEqual(
            claude_body.encode("utf-8"),
            reference_text.encode("utf-8"),
            "Body of claude-agents/build-runner.md must be byte-for-byte identical "
            "to skills/build/references/build-runner.md",
        )

    def test_build_runner_protocol_invariants(self):
        reference_path = REPO_ROOT / "skills" / "build" / "references" / "build-runner.md"
        self.assertTrue(
            reference_path.is_file(),
            "Missing skills/build/references/build-runner.md",
        )
        text = reference_path.read_text(encoding="utf-8")

        # Claude Code execution rules
        self.assertIn("timeout: 1800000", text)
        self.assertIn("until grep -qE", text)

        # Antigravity execution rules
        self.assertIn("WaitMsBeforeAsync: 10000", text)
        self.assertIn("NotificationTimeoutSeconds: 600", text)
        self.assertIn("manage_task", text)
        self.assertIn("BypassSandbox: true", text)
        self.assertIn("`schedule`", text)
        self.assertIn("TimerCondition", text)
        self.assertIn('Prompt: "', text)
        self.assertIn("send_message", text)
        self.assertNotIn("only if another status check is needed", text)
        self.assertNotIn("BypassSandbox: false", text)
        self.assertIn("omit `BypassSandbox`", text)
        self.assertIn(
            "terminal sandboxing is active (`BypassSandbox` is exposed)", text
        )

        # Anti-false-dead sandboxed ps rule for Gradle lock diagnostics
        self.assertIn(
            "never classify an Owner PID as dead from a sandboxed `ps`", text
        )
        self.assertNotIn(
            "if sandboxed `ps`/`jps`/`jstack` cannot see host daemons", text
        )

        # Project instruction discovery
        for filename in ("AGENTS.md", "GEMINI.md", "CLAUDE.md"):
            self.assertIn(filename, text)

        # Generic JDK discovery (no vendor-specific Zulu or hardcoded Vue path)
        self.assertNotIn("/usr/lib/jvm/zulu", text)
        self.assertNotIn("ui/tsconfig.json", text)
        for jdk_marker in (
            "/usr/libexec/java_home",
            "/usr/lib/jvm/",
            ".sdkman/candidates/java",
            "org.gradle.java.installations.paths",
            "jvmToolchain",
            "unlisted shell commands",
            "java -version",
            "-XshowSettings:properties",
            "JAVA_HOME",
            "./mvnw",
            "`gradle`",
        ):
            self.assertIn(jdk_marker, text)

        # Non-destructive contract
        self.assertIn("Non-Destructive Contract", text)
        lowered = text.lower()
        self.assertIn("never edit", lowered)
        self.assertIn("never install", lowered)
        self.assertIn("never manage", lowered)
        self.assertIn("npm ci", text)
        self.assertIn("--frozen-lockfile", text)

        # Verbatim recovery phrases and stack flags
        self.assertIn("safe to retry", text)
        self.assertIn("run daemon recovery procedure first", text)
        self.assertIn("--console=plain", text)
        self.assertIn("`-B`", text)

        # Commands run through remote-run
        for marker in (
            "remote-run: exit",
            'remote-run: running on "',
            "Exit code 75",
            "at least every 5 minutes",
        ):
            self.assertIn(marker, text)

        # Preserved stack sections and report formats
        for marker in (
            "## Gradle Stacks",
            "## Maven Stack",
            "## Node.js Stack",
            "### Vue Type Checking",
            "## Go Stack",
            "## Python Stack",
            "MIXED PROJECT DETECTED",
            "SCRIPT NOT FOUND",
            "BUILD SUCCESSFUL",
            "BUILD FAILED",
            "INFRASTRUCTURE FAILURE",
        ):
            self.assertIn(marker, text)

    def test_build_skill_dispatch_and_recovery_invariants(self):
        skill_path = REPO_ROOT / "skills" / "build" / "SKILL.md"
        self.assertTrue(skill_path.is_file(), "Missing skills/build/SKILL.md")
        text = skill_path.read_text(encoding="utf-8")

        # 5-tier dispatch hierarchy and skill-dir fallback
        for marker in (
            "${CLAUDE_SKILL_DIR}",
            "<skills>",
            "build-forge:build-runner",
            "spawn_subagent",
            "invoke_subagent",
            'TypeName: "self"',
            'Model: "flash"',
            'Role: "Build Runner"',
            "references/build-runner.md",
            "general-purpose subagent",
        ):
            self.assertIn(marker, text)

        self.assertIn("Runner prompt (tiers 3–4)", text)
        self.assertIn("Non-Destructive Contract", text)

        # Direct-execution fallback when no subagent tool exists
        lowered = text.lower()
        self.assertTrue(
            "without subagents" in lowered or "no subagent" in lowered,
            "skills/build/SKILL.md must document direct execution when no subagent tool exists",
        )

        # Daemon Recovery cross-agent guidance
        self.assertIn("BypassSandbox: true", text)
        self.assertNotIn("BypassSandbox: false", text)
        self.assertIn(
            "terminal sandboxing is active (`BypassSandbox` is exposed)", text
        )
        self.assertIn("`schedule`", text)
        self.assertIn("DurationSeconds: 15", text)
        self.assertIn("DurationSeconds: 20", text)
        self.assertIn('Prompt: "', text)
        self.assertIn("send_message", text)
        self.assertIn('TimerCondition: "<subagent id>"', text)
        self.assertIn("600000", text)

        # Harness-agnostic limitation wording
        self.assertNotIn("other Claude sessions", text)
        self.assertIn("other agent sessions", text)

        # remote-run guidance
        self.assertIn('remote-run: running on "', text)
        self.assertIn("never run the Daemon Recovery Procedure for it", text)

    def test_all_skills_frontmatter_match_directory_name(self):
        skills_dir = REPO_ROOT / "skills"
        skill_dirs = sorted(p for p in skills_dir.iterdir() if p.is_dir())
        self.assertGreaterEqual(len(skill_dirs), 4)

        for skill_dir in skill_dirs:
            skill_file = skill_dir / "SKILL.md"
            self.assertTrue(skill_file.is_file(), "Missing SKILL.md in %s" % skill_dir)
            text = skill_file.read_text(encoding="utf-8")
            metadata, _ = split_frontmatter(text)
            self.assertEqual(
                metadata.get("name"),
                skill_dir.name,
                "Frontmatter name mismatch in %s" % skill_file,
            )
            self.assertTrue(
                metadata.get("description", "").strip(),
                "Empty description in %s" % skill_file,
            )

    def test_claude_skill_dir_has_fallback_guidance(self):
        skills_dir = REPO_ROOT / "skills"
        checked = []
        for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
            text = skill_file.read_text(encoding="utf-8")
            if "${CLAUDE_SKILL_DIR}" not in text:
                continue
            checked.append(skill_file.parent.name)
            self.assertIn(
                "SKILL.md",
                text,
                "%s uses ${CLAUDE_SKILL_DIR} without SKILL.md fallback resolution" % skill_file,
            )
            self.assertIn(
                "<skills>",
                text,
                "%s uses ${CLAUDE_SKILL_DIR} without <skills> fallback resolution" % skill_file,
            )
            lowered = text.lower()
            self.assertTrue(
                "not pre-expanded" in lowered or "unexpanded" in lowered,
                "%s uses ${CLAUDE_SKILL_DIR} without explaining unexpanded fallback" % skill_file,
            )

        for expected_skill in ("build", "google-maven-updater", "gradle-plugin-updater"):
            self.assertIn(expected_skill, checked)

    def test_updater_skills_sandbox_and_build_guidance(self):
        updater_skills = (
            REPO_ROOT / "skills" / "google-maven-updater" / "SKILL.md",
            REPO_ROOT / "skills" / "gradle-plugin-updater" / "SKILL.md",
        )
        for skill_file in updater_skills:
            self.assertTrue(skill_file.is_file(), "Missing %s" % skill_file)
            text = skill_file.read_text(encoding="utf-8")
            self.assertIn("BypassSandbox: true", text, "Missing BypassSandbox retry in %s" % skill_file)
            self.assertIn("toolSummary", text, "Missing toolSummary guidance in %s" % skill_file)
            self.assertIn(
                '"error_type": "network"',
                text,
                'Missing paired JSON contract "error_type": "network" in %s' % skill_file,
            )
            self.assertIn("URLError", text, "Missing URLError mention in %s" % skill_file)
            self.assertIn("build-forge:build", text, "Missing build-forge:build verification in %s" % skill_file)
            self.assertNotIn(
                "./gradlew build",
                text,
                "Stale direct ./gradlew build recommendation in %s" % skill_file,
            )

    def test_sonatype_mcp_multi_harness_and_graceful_skip(self):
        mcp_sections = (
            (
                REPO_ROOT / "skills" / "gradle-plugin-updater" / "SKILL.md",
                (
                    ("Step 1/Step 2 algorithm section", "Use this algorithm:", "### Where to Find GroupId/ArtifactId"),
                ),
            ),
            (
                REPO_ROOT / "skills" / "deps-update" / "SKILL.md",
                (
                    ("Gradle 2c section", "#### 2c. Other Libraries", "### Maven projects"),
                    ("Maven 2a section", "#### 2a. All Dependencies", "## Using MCP"),
                    ("Version check algorithm section", "**Version check algorithm:**", "## Files to check"),
                ),
            ),
        )
        for skill_file, sections in mcp_sections:
            self.assertTrue(skill_file.is_file(), "Missing %s" % skill_file)
            text = skill_file.read_text(encoding="utf-8")
            lowered = text.lower()
            for marker in (
                "mcp__sonatype-mcp__",
                "call_mcp_tool",
                "# sonatype-mcp",
                "<appDataDir>/mcp/sonatype-mcp/",
                "mcp__sonatype_mcp__",
                "use_tool",
                "search_tool",
                "getLatestComponentVersion",
                "getRecommendedComponentVersions",
            ):
                self.assertIn(marker, text, "Missing %r in %s" % (marker, skill_file))
            self.assertIsNotNone(
                re.search(r"(?<!mcp__)sonatype-mcp__", text),
                "Missing Grok sonatype-mcp__ convention in %s" % skill_file,
            )
            for section_name, start_marker, end_marker in sections:
                self.assertIn(start_marker, text, "Missing %s start marker in %s" % (section_name, skill_file))
                start_idx = text.index(start_marker)
                end_idx = text.find(end_marker, start_idx + len(start_marker))
                self.assertNotEqual(
                    end_idx,
                    -1,
                    "Missing %s end marker %r in %s" % (section_name, end_marker, skill_file),
                )
                section = text[start_idx:end_idx]
                self.assertIn(
                    "getLatestComponentVersion",
                    section,
                    "Missing getLatestComponentVersion in %s of %s" % (section_name, skill_file),
                )
                self.assertIn(
                    "getRecommendedComponentVersions",
                    section,
                    "Missing getRecommendedComponentVersions in %s of %s" % (section_name, skill_file),
                )
                self.assertLess(
                    section.index("getLatestComponentVersion"),
                    section.index("getRecommendedComponentVersions"),
                    "getLatestComponentVersion must precede getRecommendedComponentVersions in %s of %s"
                    % (section_name, skill_file),
                )
            self.assertIn("skip", lowered, "Missing graceful skip guidance in %s" % skill_file)
            self.assertTrue(
                "unavailable" in lowered or "not connected" in lowered,
                "Missing unavailable/not connected handling in %s" % skill_file,
            )

    def test_gradle_plugin_updater_no_legacy_tool_names(self):
        skill_file = REPO_ROOT / "skills" / "gradle-plugin-updater" / "SKILL.md"
        self.assertTrue(skill_file.is_file(), "Missing %s" % skill_file)
        text = skill_file.read_text(encoding="utf-8")
        self.assertNotIn("str_replace", text)
        self.assertNotIn("`view`", text)

    def test_deps_update_cross_agent_discovery(self):
        skill_file = REPO_ROOT / "skills" / "deps-update" / "SKILL.md"
        self.assertTrue(skill_file.is_file(), "Missing %s" % skill_file)
        text = skill_file.read_text(encoding="utf-8")
        for marker in (
            "AGENTS.md",
            "GEMINI.md",
            "CLAUDE.md",
            "build-forge:gradle-plugin-updater",
            "build-forge:google-maven-updater",
            "/build-forge:build",
            "$build-forge:build",
            "sonatype-mcp not connected",
            "libs.versions.toml",
            "com.android.tools.build",
        ):
            self.assertIn(marker, text, "Missing %r in %s" % (marker, skill_file))
        self.assertIsNotNone(
            re.search(r"(?<!build-forge:)gradle-plugin-updater", text),
            "Missing bare gradle-plugin-updater reference in %s" % skill_file,
        )
        self.assertIsNotNone(
            re.search(r"(?<!build-forge:)google-maven-updater", text),
            "Missing bare google-maven-updater reference in %s" % skill_file,
        )

    def test_updater_skills_cover_version_catalogs_and_agp(self):
        gradle_skill = (REPO_ROOT / "skills" / "gradle-plugin-updater" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        maven_skill = (REPO_ROOT / "skills" / "google-maven-updater" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("libs.versions.toml", gradle_skill)
        self.assertIn("com.android.tools.build", gradle_skill)
        self.assertIn("google-maven-updater", gradle_skill)
        self.assertIn("libs.versions.toml", maven_skill)
        self.assertIn("com.android.tools.build", maven_skill)

    def test_docs_reflect_cross_agent_support(self):
        readme_path = REPO_ROOT / "README.md"
        changelog_path = REPO_ROOT / "CHANGELOG.md"

        self.assertTrue(readme_path.is_file(), "Missing README.md")
        self.assertTrue(changelog_path.is_file(), "Missing CHANGELOG.md")

        readme = readme_path.read_text(encoding="utf-8")
        for marker in (
            "agy plugin install",
            "model: haiku",
            'Model: "flash"',
            "python3 -m unittest discover -s tests",
            "call_mcp_tool",
            "~/.agents/skills/",
            "claude-agents/build-runner.md",
            "skills/build/references/build-runner.md",
            "Bash(remote-run:*)",
            '"autoMode"',
            "remote.example.toml",
            "remote-run status",
            "command(remote-run)",
        ):
            self.assertIn(marker, readme, "Missing %r in README.md" % (marker,))

        self.assertNotIn(
            "which Codex lacks, so deps-update skips its build check there",
            readme,
            "Outdated Codex build limitation claim still present in README.md",
        )
        self.assertNotIn(
            "runs on `model: sonnet`",
            readme,
            "Outdated sonnet model claim still present in README.md",
        )
        self.assertIsNone(
            re.search(r"(?<![a-zA-Z0-9_-])agents/build-runner\.md", readme),
            "Stale root agents/build-runner.md reference still present in README.md",
        )
        self.assertNotIn(
            "cannot see host daemons outside",
            readme,
            "README.md must not instruct retrying build-runner ps/jps/jstack after sandbox",
        )
        direct_bypass_marker = "**Run with `BypassSandbox: true` directly**"
        self.assertIn(direct_bypass_marker, readme)
        direct_idx = readme.index(direct_bypass_marker)
        direct_end = readme.find("\n- ", direct_idx)
        direct_bullet = readme[direct_idx:] if direct_end == -1 else readme[direct_idx:direct_end]
        for tool in ("`ps`", "`jps`", "`jstack`"):
            self.assertIn(
                tool,
                direct_bullet,
                "Missing %s in direct BypassSandbox bullet of README.md" % (tool,),
            )
        self.assertIn("build-runner", direct_bullet)
        self.assertNotIn(
            "/usr/lib/jvm/zulu",
            readme,
            "README.md should not assume Ubuntu Azul Zulu JDK paths",
        )
        self.assertNotIn(
            "32-entry",
            readme,
            "README.md allowlist count must stay accurate after tool expansion",
        )
        self.assertIn(
            "%d-entry" % len(EXPECTED_BUILD_RUNNER_TOOLS),
            readme,
            "README.md allowlist count must match EXPECTED_BUILD_RUNNER_TOOLS",
        )
        self.assertIn("libs.versions.toml", readme)

        changelog = changelog_path.read_text(encoding="utf-8")
        self.assertIn(
            "%d entries" % len(EXPECTED_BUILD_RUNNER_TOOLS),
            changelog,
            "CHANGELOG.md allowlist count must match EXPECTED_BUILD_RUNNER_TOOLS",
        )
        version = json.loads(
            (REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )["version"]
        headings = re.findall(r"^##\s+.+$", changelog, re.MULTILINE)
        self.assertTrue(headings, "No release headings found in CHANGELOG.md")
        self.assertTrue(
            headings[0] == "## [Unreleased]" or headings[0].startswith("## [%s]" % version),
            "First release heading in CHANGELOG.md must be '## [Unreleased]' or '## [%s] ...', got %r"
            % (version, headings[0]),
        )

    def test_agy_plugin_validate_strict(self):
        if shutil.which("agy") is None:
            self.skipTest("agy not on PATH")

        result = subprocess.run(
            ["agy", "plugin", "validate", str(REPO_ROOT), "--strict"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            "agy plugin validate --strict failed (rc=%d):\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (result.returncode, result.stdout, result.stderr),
        )

    def test_claude_plugin_validate(self):
        if shutil.which("claude") is None:
            self.skipTest("claude not on PATH")

        result = subprocess.run(
            ["claude", "plugin", "validate", str(REPO_ROOT)],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(
            result.returncode,
            0,
            "claude plugin validate failed (rc=%d):\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (result.returncode, result.stdout, result.stderr),
        )


if __name__ == "__main__":
    unittest.main()
