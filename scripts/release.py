"""The next release, from the Conventional Commits on main since the last tag.

PRs are squash-merged with their (Conventional Commit) title as the commit
subject, so main's history reads ``feat: ...``, ``fix(visits): ...``, and so on.

    python scripts/release.py next [--version X.Y.Z] [--github-output]

prints the next version and writes the release notes to ``release-notes.md`` in the
working directory (a fixed name: the workflow reads it from there).
With ``--github-output`` it also sets ``version`` and ``release`` (true / false)
for the workflow. ``--version`` overrides the computed version (a first release,
or a deliberate jump); it must be later than the last tag.

Bumps (SemVer; while the major version is 0, a breaking change bumps the minor):
  ``!`` after the type, or a ``BREAKING CHANGE:`` footer   major
  ``feat``                                                  minor
  ``fix``, ``perf``, ``revert``                             patch
  anything else (docs, chore, ci, test, refactor, ...)     no release
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SUBJECT = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]+)\))?(?P<bang>!)?: (?P<desc>\S.*)$")
VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
BREAKING_FOOTER = re.compile(r"^BREAKING[ -]CHANGE: ", re.MULTILINE)

NOTES = Path("release-notes.md")

NONE, PATCH, MINOR, MAJOR = range(4)
_BUMPS = {"feat": MINOR, "fix": PATCH, "perf": PATCH, "revert": PATCH}
_SECTIONS = (
    ("Breaking changes", lambda c: c.breaking),
    ("Features", lambda c: c.type == "feat" and not c.breaking),
    ("Fixes", lambda c: c.type in ("fix", "revert") and not c.breaking),
    ("Performance", lambda c: c.type == "perf" and not c.breaking),
)


@dataclass(frozen=True)
class Commit:
    sha: str
    type: str
    scope: str
    description: str
    breaking: bool

    @property
    def bump(self) -> int:
        return MAJOR if self.breaking else _BUMPS.get(self.type, NONE)

    def line(self) -> str:
        scope = f"**{self.scope}:** " if self.scope else ""
        return f"- {scope}{self.description} ({self.sha[:12]})"


def parse(sha: str, subject: str, body: str) -> Commit | None:
    """A Conventional Commit, or None for a message that is not one."""
    match = SUBJECT.match(subject.strip())
    if not match:
        return None
    return Commit(
        sha=sha,
        type=match["type"],
        scope=match["scope"] or "",
        description=match["desc"].strip(),
        breaking=bool(match["bang"]) or bool(BREAKING_FOOTER.search(body)),
    )


def parse_version(text: str) -> tuple[int, int, int]:
    match = VERSION.match(text.strip())
    if not match:
        raise ValueError(f"not a version: {text!r} (expected X.Y.Z)")
    major, minor, patch = (int(g) for g in match.groups())
    return major, minor, patch


def bump(version: tuple[int, int, int], level: int) -> tuple[int, int, int]:
    major, minor, patch = version
    if level == MAJOR and major == 0:
        level = MINOR  # 0.x: breaking changes move the minor
    if level == MAJOR:
        return major + 1, 0, 0
    if level == MINOR:
        return major, minor + 1, 0
    if level == PATCH:
        return major, minor, patch + 1
    return version


def notes(version: str, commits: list[Commit], skipped: int) -> str:
    out = [f"## {version}", ""]
    for title, wanted in _SECTIONS:
        lines = [c.line() for c in commits if wanted(c)]
        if lines:
            out += [f"### {title}", "", *lines, ""]
    others = sum(1 for c in commits if c.bump == NONE) + skipped
    if others:
        out += [
            f"Also {others} other change{'s' if others != 1 else ''} (docs, CI, tests, chores).",
            "",
        ]
    return "\n".join(out)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def last_tag() -> str | None:
    try:
        return _git("describe", "--tags", "--abbrev=0", "--match", "v[0-9]*").strip() or None
    except subprocess.CalledProcessError:
        return None


def commits_since(tag: str | None) -> list[tuple[str, str, str]]:
    span = f"{tag}..HEAD" if tag else "HEAD"
    raw = _git("log", "--format=%H%x1f%s%x1f%b%x1e", span)
    out = []
    for record in raw.split("\x1e"):
        if record.strip():
            sha, subject, body = [*record.strip("\n").split("\x1f"), "", ""][:3]
            out.append((sha, subject, body))
    return out


@dataclass(frozen=True)
class Plan:
    previous: str | None
    version: str | None  # None: nothing to release
    notes: str


def plan(tag: str | None, history: list[tuple[str, str, str]], override: str | None = None) -> Plan:
    parsed = [parse(*c) for c in history]
    commits = [c for c in parsed if c is not None]
    skipped = len(parsed) - len(commits)
    base = parse_version(tag) if tag else (0, 0, 0)
    if override:
        wanted = parse_version(override)
        if wanted <= base:
            raise ValueError(f"--version {override} is not later than {tag}")
        version: tuple[int, int, int] | None = wanted
    else:
        level = max((c.bump for c in commits), default=NONE)
        version = bump(base, level) if level != NONE else None
    if version is None:
        return Plan(tag, None, "")
    text = ".".join(str(n) for n in version)
    return Plan(tag, text, notes(text, commits, skipped))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="release")
    sub = parser.add_subparsers(dest="command", required=True)
    nxt = sub.add_parser("next", help="print the next version, write release-notes.md")
    nxt.add_argument("--version", help="release this version instead of the computed one")
    nxt.add_argument("--github-output", action="store_true")
    args = parser.parse_args(argv)

    tag = last_tag()
    try:
        result = plan(tag, commits_since(tag), args.version or None)
    except ValueError as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 2
    if result.version:
        NOTES.write_text(result.notes)
        print(result.version)
    else:
        print(f"release: no feat, fix, perf or breaking change since {tag}", file=sys.stderr)
    if args.github_output:
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write(f"version={result.version or ''}\n")
            out.write(f"release={'true' if result.version else 'false'}\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
