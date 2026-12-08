"""Tests for the release and validation tooling."""

import json
import tomllib
from pathlib import Path

import pytest

from tools import (
    calculate_version,
    check_release_pull_request,
    update_project_metadata,
    validate,
)


def _write_release_metadata(
    tmp_path: Path,
    version: str,
    name: str = "Karofi",
) -> tuple[Path, Path]:
    """Create manifest and pyproject metadata for a release-gate test.

    Args:
        tmp_path: Temporary directory.
        version: Version to write.
        name: Integration display name.

    Returns:
        Tuple of manifest and pyproject paths.
    """
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({"name": name, "version": version}),
        encoding="utf-8",
    )
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        f'[project]\nname = "karofi"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    return manifest_path, pyproject_path


def test_calculate_version_bumps_patch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Calculate the next stable patch version.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        capsys: Pytest output capture fixture.
    """
    monkeypatch.setenv("IS_PRERELEASE", "false")
    monkeypatch.setenv("BUMP_TYPE", "patch")
    monkeypatch.setenv("LATEST_STABLE", "1.2.3")
    monkeypatch.setenv("CURRENT_ANY", "1.2.3")
    monkeypatch.setenv("ALL_TAGS", "")
    monkeypatch.setenv("TAG_PREFIX", "")

    calculate_version.main()

    assert capsys.readouterr().out == "1.2.4\n"


def test_calculate_version_increments_existing_rc(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Increment the newest release candidate for the target version.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        capsys: Pytest output capture fixture.
    """
    monkeypatch.setenv("IS_PRERELEASE", "true")
    monkeypatch.setenv("BUMP_TYPE", "minor")
    monkeypatch.setenv("LATEST_STABLE", "1.2.3")
    monkeypatch.setenv("CURRENT_ANY", "1.3.0-rc.2")
    monkeypatch.setenv("ALL_TAGS", "1.3.0-rc.1\n1.3.0-rc.2\n")
    monkeypatch.setenv("TAG_PREFIX", "")

    calculate_version.main()

    assert capsys.readouterr().out == "1.3.0-rc.3\n"


def test_calculate_version_rejects_invalid_bump_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject an unsupported bump strategy.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setenv("IS_PRERELEASE", "false")
    monkeypatch.setenv("BUMP_TYPE", "banana")
    monkeypatch.setenv("LATEST_STABLE", "1.2.3")

    with pytest.raises(SystemExit) as exc_info:
        calculate_version.main()

    assert exc_info.value.code == 1


def test_calculate_version_release_tags_are_unprefixed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep release candidates unprefixed even when a v-prefixed tag exists.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        capsys: Pytest output capture fixture.
    """
    monkeypatch.setenv("TAG_PREFIX", "")
    monkeypatch.setenv("IS_PRERELEASE", "true")
    monkeypatch.setenv("BUMP_TYPE", "minor")
    monkeypatch.setenv("LATEST_STABLE", "1.2.3")
    monkeypatch.setenv("CURRENT_ANY", "1.3.0-rc.1")
    monkeypatch.setenv("ALL_TAGS", "v1.3.0-rc.1\n1.3.0-rc.2\n")

    calculate_version.main()

    assert capsys.readouterr().out == "1.3.0-rc.3\n"


def test_release_gate_publishes_matching_release_pr(tmp_path: Path) -> None:
    """Publish when the label, branch, and metadata versions all match.

    Args:
        tmp_path: Temporary directory.
    """
    manifest_path, pyproject_path = _write_release_metadata(tmp_path, "1.2.3")

    result = check_release_pull_request._evaluate_release_gate(
        branch="release/1.2.3",
        labels={"release"},
        manifest_path=manifest_path,
        pyproject_path=pyproject_path,
    )

    assert result.should_publish is True
    assert result.version == "1.2.3"
    assert result.tag == "1.2.3"
    assert result.prerelease is False
    assert result.integration_name == "Karofi"


def test_release_gate_marks_prerelease(tmp_path: Path) -> None:
    """Mark release candidates as prereleases.

    Args:
        tmp_path: Temporary directory.
    """
    manifest_path, pyproject_path = _write_release_metadata(tmp_path, "1.3.0-rc.1")

    result = check_release_pull_request._evaluate_release_gate(
        branch="release/1.3.0-rc.1",
        labels={"release"},
        manifest_path=manifest_path,
        pyproject_path=pyproject_path,
    )

    assert result.should_publish is True
    assert result.prerelease is True


def test_release_gate_skips_mismatched_metadata(tmp_path: Path) -> None:
    """Skip publishing when the metadata versions disagree.

    Args:
        tmp_path: Temporary directory.
    """
    manifest_path, pyproject_path = _write_release_metadata(tmp_path, "1.2.3")
    pyproject_path.write_text(
        '[project]\nname = "karofi"\nversion = "1.2.4"\n',
        encoding="utf-8",
    )

    result = check_release_pull_request._evaluate_release_gate(
        branch="release/1.2.3",
        labels={"release"},
        manifest_path=manifest_path,
        pyproject_path=pyproject_path,
    )

    assert result.should_publish is False


def test_release_gate_skips_missing_label(tmp_path: Path) -> None:
    """Skip publishing when the release label is absent.

    Args:
        tmp_path: Temporary directory.
    """
    manifest_path, pyproject_path = _write_release_metadata(tmp_path, "1.2.3")

    result = check_release_pull_request._evaluate_release_gate(
        branch="release/1.2.3",
        labels=set(),
        manifest_path=manifest_path,
        pyproject_path=pyproject_path,
    )

    assert result.should_publish is False


def test_release_gate_formats_github_outputs() -> None:
    """Format release gate outputs for GitHub Actions."""
    result = check_release_pull_request.ReleaseGateResult(
        should_publish=True,
        message="ok",
        version="1.2.3",
        tag="1.2.3",
        prerelease=False,
        integration_name="Karofi",
    )

    assert check_release_pull_request._format_github_outputs(result) == (
        "should_publish=true\nversion=1.2.3\ntag=1.2.3\nprerelease=false\nintegration_name=Karofi\n"
    )


def test_release_gate_reads_pull_request_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parse release PR inputs and reject malformed label JSON.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setenv("RELEASE_PR_HEAD_REF", "release/1.2.3")
    monkeypatch.setenv("RELEASE_PR_LABELS_JSON", '["release", "bug"]')
    assert check_release_pull_request._read_pull_request_inputs() == (
        "release/1.2.3",
        {"release", "bug"},
    )

    monkeypatch.setenv("RELEASE_PR_LABELS_JSON", "{}")
    with pytest.raises(ValueError, match="JSON array"):
        check_release_pull_request._read_pull_request_inputs()


def test_update_project_metadata_updates_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Update manifest and pyproject versions from NEW_VERSION.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.chdir(tmp_path)
    manifest_dir = tmp_path / "custom_components" / "karofi"
    manifest_dir.mkdir(parents=True)
    manifest_path = manifest_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps({"name": "Karofi", "version": "1.0.0"}),
        encoding="utf-8",
    )
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        '[project]\nname = "karofi"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("NEW_VERSION", "2.0.0")

    update_project_metadata.main()

    assert json.loads(manifest_path.read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert (
        tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"]["version"] == "2.0.0"
    )


def test_update_project_metadata_rejects_dynamic_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse to update a pyproject with a dynamic version.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.chdir(tmp_path)
    manifest_dir = tmp_path / "custom_components" / "karofi"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"name": "Karofi", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "karofi"\ndynamic = ["version"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("NEW_VERSION", "2.0.0")

    with pytest.raises(SystemExit) as exc_info:
        update_project_metadata.main()

    assert exc_info.value.code == 1


def test_validate_path_and_package_helpers() -> None:
    """Validate path sanitization and dependency-name parsing helpers."""
    assert validate._validate_path_entry("/usr/bin") == "/usr/bin"
    assert validate._validate_path_entry("relative/bin") == ""
    assert validate._validate_path_entry("/usr/../bin") == ""
    assert validate._validate_path_entry("/usr/bin\n") == ""

    assert validate.normalize_package_name("Home_Assistant[test]>=1") == "home-assistant"
    assert validate._parse_package_name_from_req("bleak==0.22.3") == "bleak"
    assert validate.versions_differ("1.0", "1.0.0") is False
    assert validate.versions_differ("1.0", "1.0.1") is True


def test_validate_exact_homeassistant_requirement() -> None:
    """Accept exactly one pinned Home Assistant requirement."""
    assert (
        validate.exact_homeassistant_requirement(
            ["homeassistant==2026.10.0"],
            "test metadata",
        )
        == "2026.10.0"
    )

    with pytest.raises(ValueError, match="exact version"):
        validate.exact_homeassistant_requirement(
            ["homeassistant>=2026.10.0"],
            "test metadata",
        )
