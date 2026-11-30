import json
import pathlib
import shutil
import subprocess
import unittest
from typing import Dict, Tuple

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

EXPECTED_BUILD_RUNNER_TOOLS = [
    "Bash(./gradlew:*)",
    "Bash(mvn:*)",
    "Bash(java:*)",
    "Bash(npm:*)",
    "Bash(npx:*)",
    "Bash(yarn:*)",
    "Bash(pnpm:*)",
    "Bash(bun:*)",
    "Bash(bunx:*)",
    "Bash(node:*)",
    "Bash(go:*)",
    "Bash(golangci-lint:*)",
    "Bash(make:*)",
    "Bash(python:*)",
    "Bash(python3:*)",
    "Bash(pytest:*)",
    "Bash(ruff:*)",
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
        self.assertEqual(claude_manifest.get("version"), "0.3.0")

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

    def test_no_root_agents_dir(self):
        self.assertFalse(
            (REPO_ROOT / "agents").exists(),
            "Root agents/ directory must be removed for Antigravity compatibility",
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
        self.assertEqual(len(parsed_tools), 32)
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
        self.assertIn("schedule", text)

        # Project instruction discovery
        for filename in ("AGENTS.md", "GEMINI.md", "CLAUDE.md"):
            self.assertIn(filename, text)

        # Defensive Zulu JDK check
        self.assertIn("/usr/lib/jvm/zulu", text)
        self.assertIn("/usr/lib/jvm/zulu<VERSION>/bin/java", text)
        self.assertIn("/usr/lib/jvm/zulu<VERSION>/release", text)
        self.assertIn("unlisted shell commands", text)
        self.assertIn("java -version", text)
        self.assertIn("JAVA_HOME", text)

        # Non-destructive contract
        self.assertIn("Non-Destructive Contract", text)
        lowered = text.lower()
        self.assertIn("never edit", lowered)
        self.assertIn("never install", lowered)
        self.assertIn("never manage", lowered)

        # Verbatim recovery phrases and stack flags
        self.assertIn("safe to retry", text)
        self.assertIn("run daemon recovery procedure first", text)
        self.assertIn("--console=plain", text)
        self.assertIn("-B", text)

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

        # Direct-execution fallback when no subagent tool exists
        lowered = text.lower()
        self.assertTrue(
            "without subagents" in lowered or "no subagent" in lowered,
            "skills/build/SKILL.md must document direct execution when no subagent tool exists",
        )

        # Daemon Recovery cross-agent guidance
        self.assertIn("BypassSandbox: true", text)
        self.assertIn("schedule", text)
        self.assertIn("DurationSeconds: 15", text)
        self.assertIn("DurationSeconds: 20", text)
        self.assertIn("600000", text)

        # Harness-agnostic limitation wording
        self.assertNotIn("other Claude sessions", text)
        self.assertIn("other agent sessions", text)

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


if __name__ == "__main__":
    unittest.main()
