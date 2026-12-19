"""scripts/release.py (next version from Conventional Commits) and the tooling pins."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import release  # noqa: E402


def _c(subject: str, body: str = "", sha: str = "a" * 64) -> tuple[str, str, str]:
    return sha, subject, body


@pytest.mark.parametrize(
    ("subject", "body", "kind"),
    [
        ("feat: add a thing", "", ("feat", "", False)),
        ("fix(visits): name doctors", "", ("fix", "visits", False)),
        ("feat!: drop the env var", "", ("feat", "", True)),
        ("refactor(sync)!: new state", "", ("refactor", "sync", True)),
        ("chore: x", "BREAKING CHANGE: the file moved", ("chore", "", True)),
        ("docs: x", "BREAKING-CHANGE: also this", ("docs", "", True)),
    ],
)
def test_parse(subject: str, body: str, kind: tuple[str, str, bool]) -> None:
    commit = release.parse("s", subject, body)
    assert commit is not None
    assert (commit.type, commit.scope, commit.breaking) == kind


@pytest.mark.parametrize(
    "subject", ["Merge pull request #1", "feat:no space", "Feat: caps", "fix: "]
)
def test_non_conventional_subjects_are_skipped(subject: str) -> None:
    assert release.parse("s", subject, "") is None


@pytest.mark.parametrize(
    ("version", "level", "expected"),
    [
        ((0, 9, 0), release.PATCH, (0, 9, 1)),
        ((0, 9, 3), release.MINOR, (0, 10, 0)),
        ((0, 9, 3), release.MAJOR, (0, 10, 0)),  # 0.x: breaking bumps the minor
        ((1, 2, 3), release.MAJOR, (2, 0, 0)),
        ((1, 2, 3), release.NONE, (1, 2, 3)),
    ],
)
def test_bump(version: tuple, level: int, expected: tuple) -> None:
    assert release.bump(version, level) == expected


def test_plan_takes_the_largest_bump_and_writes_grouped_notes() -> None:
    history = [
        _c("fix(visits): one doctor per name", sha="1" * 64),
        _c("feat: a doctors file", sha="2" * 64),
        _c("perf: fewer calls", sha="3" * 64),
        _c("revert: undo x", sha="4" * 64),
        _c("docs: readme"),
        _c("Merge branch 'x'"),
    ]
    result = release.plan("v1.4.2", history)
    assert (result.previous, result.version) == ("v1.4.2", "1.5.0")
    assert result.notes.splitlines() == [
        "## 1.5.0",
        "",
        "### Features",
        "",
        f"- a doctors file ({'2' * 12})",
        "",
        "### Fixes",
        "",
        f"- **visits:** one doctor per name ({'1' * 12})",
        f"- undo x ({'4' * 12})",
        "",
        "### Performance",
        "",
        f"- fewer calls ({'3' * 12})",
        "",
        "Also 2 other changes (docs, CI, tests, chores).",
    ]


def test_breaking_changes_get_their_own_section() -> None:
    result = release.plan("v1.0.0", [_c("feat!: new config"), _c("chore: tidy")])
    assert result.version == "2.0.0"
    assert "### Breaking changes" in result.notes
    assert "### Features" not in result.notes
    assert "Also 1 other change (docs" in result.notes


def test_nothing_releasable_is_no_release() -> None:
    result = release.plan("v1.0.0", [_c("docs: x"), _c("ci: y")])
    assert result.version is None and result.notes == ""


def test_an_override_must_move_forward() -> None:
    assert release.plan(None, [_c("chore: init")], "0.9.0").version == "0.9.0"
    assert release.plan(None, [_c("feat: init")]).version == "0.1.0"
    with pytest.raises(ValueError, match=r"not later than v1\.0\.0"):
        release.plan("v1.0.0", [], "1.0.0")
    with pytest.raises(ValueError, match="not a version"):
        release.plan(None, [], "one")


# ---- against a real repository ---------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_main_reads_the_repository_and_writes_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "chore: init")
    monkeypatch.chdir(repo)
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    notes = tmp_path / "notes.md"

    # No tag, nothing releasable.
    assert release.main(["next", "--github-output", "--notes", str(notes)]) == 0
    assert output.read_text() == "version=\nrelease=false\n"
    # The first release, by hand.
    assert release.main(["next", "--version", "0.9.0", "--notes", str(notes)]) == 0
    assert capsys.readouterr().out.strip().endswith("0.9.0")
    _git(repo, "tag", "v0.9.0")

    _git(repo, "commit", "-q", "--allow-empty", "-m", "fix(sync): retry", "-m", "details")
    output.write_text("")
    assert release.main(["next", "--github-output", "--notes", str(notes)]) == 0
    assert output.read_text() == "version=0.9.1\nrelease=true\n"
    assert "- **sync:** retry" in notes.read_text()
    assert release.main(["next", "--version", "0.9.0"]) == 2


# ---- tooling pins ----------------------------------------------------------------


def test_the_image_builds_with_the_tools_mise_pins() -> None:
    """mise.toml is the one place Python and uv are pinned; the Dockerfile's defaults
    must say the same (the image task passes them, but a plain `docker build` uses these)."""
    tools = tomllib.loads((ROOT / "mise.toml").read_text())["tools"]
    dockerfile = (ROOT / "Dockerfile").read_text()
    args = dict(re.findall(r"^ARG (\w+)=(\S+)$", dockerfile, re.MULTILINE))
    assert args["PYTHON_VERSION"] == tools["python"]
    assert args["UV_VERSION"] == tools["uv"]
