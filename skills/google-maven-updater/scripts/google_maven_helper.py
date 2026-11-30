#!/usr/bin/env python3
"""
Google Maven Repository Helper

Fetches artifact information from Google's Maven Repository
(https://maven.google.com) using their XML index files.

API Structure:
- master-index.xml: List of all groups
- {group-path}/group-index.xml: Artifacts and versions in a group

Usage:
    python3 google_maven_helper.py groups                    # List all groups
    python3 google_maven_helper.py search <term>             # Search groups
    python3 google_maven_helper.py artifacts <group>         # List artifacts in group
    python3 google_maven_helper.py versions <group> <artifact>  # Get versions
    python3 google_maven_helper.py latest <group> <artifact>    # Get latest stable version
"""

import http.client
import sys
import json
import re
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET

BASE_URL = "https://dl.google.com/dl/android/maven2"


class MavenNotFoundError(Exception):
    """Raised when a Maven index resource returns HTTP 404."""


class MavenFetchError(Exception):
    """Raised when fetching or parsing Maven metadata fails."""

    def __init__(self, message: str, error_type: str):
        super().__init__(message)
        self.error_type = error_type


def fetch_xml(url: str, expected_root: str) -> ET.Element:
    """Fetch and parse XML from URL."""
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            root = ET.fromstring(response.read())
    except urllib.error.HTTPError as e:
        try:
            code = e.code
            reason = e.reason
        finally:
            e.close()
        if code == 404:
            raise MavenNotFoundError(f"Resource not found (HTTP 404): {url}") from e
        raise MavenFetchError(f"HTTP error {code}: {reason}", "http") from e
    except urllib.error.URLError as e:
        raise MavenFetchError(f"Network error: {e.reason}", "network") from e
    except http.client.InvalidURL as e:
        raise MavenFetchError(f"Invalid URL: {e}", "unexpected") from e
    except (TimeoutError, OSError, http.client.HTTPException) as e:
        raise MavenFetchError(f"Network error: {e}", "network") from e
    except (ET.ParseError, LookupError) as e:
        raise MavenFetchError(f"XML parse error: {e}", "parse") from e
    except Exception as e:
        raise MavenFetchError(f"Unexpected error: {e}", "unexpected") from e

    if root.tag != expected_root:
        raise MavenFetchError(
            f"Unexpected XML root <{root.tag}> from {url} (expected <{expected_root}>)",
            "parse",
        )
    return root


def get_all_groups() -> dict:
    """Get all available groups from master-index.xml."""
    try:
        root = fetch_xml(f"{BASE_URL}/master-index.xml", "metadata")
    except MavenNotFoundError as e:
        return {
            "success": False,
            "error": str(e),
            "error_type": "not_found",
        }
    except MavenFetchError as e:
        return {
            "success": False,
            "error": str(e),
            "error_type": e.error_type,
        }

    groups = []
    for child in root:
        # Tag name is the group with '.' replaced by nothing in XML
        # But the actual format is the tag text or attribute
        group_name = child.tag.replace("/", ".")
        groups.append(group_name)

    sorted_groups = sorted(groups)
    return {
        "success": True,
        "total": len(sorted_groups),
        "groups": sorted_groups,
    }


def search_groups(term: str) -> dict:
    """Search groups by term (case-insensitive)."""
    result = get_all_groups()
    if not result.get("success"):
        return result

    term_lower = term.lower()
    matches = [g for g in result["groups"] if term_lower in g.lower()]
    return {
        "success": True,
        "term": term,
        "total": len(matches),
        "groups": matches,
    }


def get_group_artifacts(group: str) -> dict:
    """Get all artifacts and their versions in a group."""
    # Convert group to path: androidx.core -> androidx/core
    group_path = urllib.parse.quote(group.replace(".", "/"), safe="/")
    url = f"{BASE_URL}/{group_path}/group-index.xml"

    try:
        root = fetch_xml(url, group)
    except MavenNotFoundError:
        return {
            "success": False,
            "error": f"Group not found: {group}",
            "error_type": "not_found",
        }
    except MavenFetchError as e:
        return {
            "success": False,
            "error": str(e),
            "error_type": e.error_type,
        }

    artifacts = {}
    for child in root:
        artifact_name = child.tag
        versions_str = child.get("versions", "")
        versions = [v.strip() for v in versions_str.split(",") if v.strip()]
        artifacts[artifact_name] = versions

    return {
        "success": True,
        "group": group,
        "artifacts": artifacts
    }


def parse_version(version: str) -> tuple:
    """Parse version string for sorting. Returns tuple for comparison."""
    # Handle versions like: 1.15.0, 1.0.0-alpha01, 2026.01.00, 1.0.0-rc01

    # Check for pre-release suffixes
    pre_release_order = {
        "dev": 0,
        "alpha": 1,
        "beta": 2,
        "rc": 3,
        "": 4,  # stable
    }

    # Extract base version and pre-release
    match = re.match(r'^([\d.]+)(?:[-.]?(dev|alpha|beta|rc)(\d*))?$', version, re.IGNORECASE)
    if not match:
        # Fallback: treat as string
        return (0, version, 0, 4, 0)

    base = match.group(1)
    pre_type = (match.group(2) or "").lower()
    pre_num = int(match.group(3)) if match.group(3) else 0

    # Parse base version numbers
    parts = [int(p) for p in base.split(".")]
    # Pad to ensure consistent comparison
    while len(parts) < 4:
        parts.append(0)

    pre_order = pre_release_order.get(pre_type, 4)

    return (1, tuple(parts), pre_order, pre_num)


def filter_stable_versions(versions: list[str]) -> list[str]:
    """Filter to only stable versions (no alpha, beta, rc, dev)."""
    pre_release_pattern = re.compile(r'(alpha|beta|rc|dev)', re.IGNORECASE)
    return [v for v in versions if not pre_release_pattern.search(v)]


def _fetch_artifact_versions(group: str, artifact: str) -> tuple:
    """Resolve raw version list for an artifact or return an error dict."""
    result = get_group_artifacts(group)
    if not result.get("success"):
        return None, result

    artifacts = result.get("artifacts", {})
    if artifact not in artifacts:
        return None, {
            "success": False,
            "error": f"Artifact not found: {artifact}",
            "error_type": "not_found",
            "available_artifacts": list(artifacts.keys())
        }

    return artifacts[artifact], None


def get_latest_version(group: str, artifact: str, stable_only: bool = True) -> dict:
    """Get the latest version of an artifact."""
    raw_versions, error = _fetch_artifact_versions(group, artifact)
    if error is not None:
        return error

    versions = raw_versions
    if stable_only:
        stable_versions = filter_stable_versions(versions)
        if stable_versions:
            versions = stable_versions

    if not versions:
        return {
            "success": False,
            "error": "No versions found",
            "error_type": "not_found"
        }

    # Sort versions and get latest
    sorted_versions = sorted(versions, key=parse_version, reverse=True)

    return {
        "success": True,
        "group": group,
        "artifact": artifact,
        "latest_version": sorted_versions[0],
        "recent_versions": sorted_versions[:10],
        "total_versions": len(raw_versions),
        "stable_only": stable_only
    }


def get_artifact_versions(group: str, artifact: str) -> dict:
    """Get all versions of an artifact."""
    versions, error = _fetch_artifact_versions(group, artifact)
    if error is not None:
        return error

    sorted_versions = sorted(versions, key=parse_version, reverse=True)
    stable_versions = filter_stable_versions(sorted_versions)

    return {
        "success": True,
        "group": group,
        "artifact": artifact,
        "latest_stable": stable_versions[0] if stable_versions else None,
        "latest_any": sorted_versions[0] if sorted_versions else None,
        "stable_versions": stable_versions[:10],
        "all_versions": sorted_versions[:20],
        "total_versions": len(versions)
    }


def main():
    if len(sys.argv) < 2:
        print(json.dumps({
            "success": False,
            "error_type": "usage",
            "error": "No command provided",
            "usage": {
                "groups": "List all available groups",
                "search <term>": "Search groups by name",
                "artifacts <group>": "List artifacts in a group",
                "versions <group> <artifact>": "Get all versions of artifact",
                "latest <group> <artifact>": "Get latest stable version"
            }
        }, indent=2))
        sys.exit(1)

    command = sys.argv[1].lower()

    if command == "groups":
        result = get_all_groups()

    elif command == "search":
        if len(sys.argv) < 3:
            print(json.dumps({"success": False, "error_type": "usage", "error": "Search term required"}, indent=2))
            sys.exit(1)
        term = sys.argv[2]
        result = search_groups(term)

    elif command == "artifacts":
        if len(sys.argv) < 3:
            print(json.dumps({"success": False, "error_type": "usage", "error": "Group name required"}, indent=2))
            sys.exit(1)
        group = sys.argv[2]
        result = get_group_artifacts(group)

    elif command == "versions":
        if len(sys.argv) < 4:
            print(json.dumps({"success": False, "error_type": "usage", "error": "Group and artifact required"}, indent=2))
            sys.exit(1)
        group = sys.argv[2]
        artifact = sys.argv[3]
        result = get_artifact_versions(group, artifact)

    elif command == "latest":
        if len(sys.argv) < 4:
            print(json.dumps({"success": False, "error_type": "usage", "error": "Group and artifact required"}, indent=2))
            sys.exit(1)
        group = sys.argv[2]
        artifact = sys.argv[3]
        # Check for --include-prerelease flag
        stable_only = "--include-prerelease" not in sys.argv
        result = get_latest_version(group, artifact, stable_only)

    else:
        print(json.dumps({
            "success": False,
            "error_type": "usage",
            "error": f"Unknown command: {command}"
        }, indent=2))
        sys.exit(1)

    print(json.dumps(result, indent=2))
    if not result.get("success"):
        sys.exit(1)


if __name__ == "__main__":
    main()
