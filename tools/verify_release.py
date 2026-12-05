#!/usr/bin/env python3
"""
Release-gate verification used by CI (and runnable locally before tagging).

Two independent checks, run separately so a failure clearly states which
release requirement was violated:

  verify_release.py versions [--tag vX.Y.Z]
      pyproject.toml [project.version], netbox_ip_history.__version__ and the
      latest CHANGELOG.md entry must all agree.
      With --tag, the tag (vX.Y.Z) must also match.

  verify_release.py package <path-to-wheel-or-sdist> [...]
      Each archive is compared with `git ls-files`: the wheel must contain exactly the
      tracked package files (modules, every migration, templates, static files, locale) plus dist-info
      metadata and the licence; the sdist must contain every tracked package and test file
      plus README, CHANGELOG, LICENSE, MANIFEST.in, pyproject.toml and PKG-INFO. Tracked
      package files without a packaging rule (e.g. a new static/ directory) fail the check.

Exit status is non-zero on any mismatch; CI treats that as a release gate
failure. This script ships only in the source tree (see pyproject.toml
`tool.setuptools.packages.find` excludes `tools*`) and is never installed.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read_pyproject_version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("FAIL: could not find [project].version in pyproject.toml")
    return m.group(1)


def _read_init_fallback_version() -> str:
    text = (ROOT / "netbox_ip_history" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'(?m)^\s*__version__\s*=\s*"([^"]+)"\s*$', text)
    if not m:
        raise SystemExit("FAIL: could not find __version__ in netbox_ip_history/__init__.py")
    return m.group(1)


def _read_latest_changelog_version() -> str:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(r"(?m)^## \[(\d+\.\d+\.\d+)\]", text)
    if not m:
        raise SystemExit("FAIL: could not find a '## [X.Y.Z]' entry in CHANGELOG.md")
    return m.group(1)


def check_versions(tag: str | None) -> int:
    pyproject_v = _read_pyproject_version()
    init_v = _read_init_fallback_version()
    changelog_v = _read_latest_changelog_version()

    problems = []
    if pyproject_v != init_v:
        problems.append(
            f"pyproject.toml version ({pyproject_v}) != netbox_ip_history.__version__ ({init_v})"
        )
    if pyproject_v != changelog_v:
        problems.append(
            f"pyproject.toml version ({pyproject_v}) != latest CHANGELOG.md entry ([{changelog_v}])"
        )
    if tag is not None:
        tag_v = tag[1:] if tag.startswith("v") else tag
        if tag_v != pyproject_v:
            problems.append(f"git tag ({tag}) != pyproject.toml version ({pyproject_v})")

    if problems:
        print("FAIL: version metadata is inconsistent:")
        for p in problems:
            print(f"  - {p}")
        return 1

    print(f"OK: version {pyproject_v} is consistent across pyproject.toml, __init__.py, and CHANGELOG.md"
          + (f", and matches tag {tag}" if tag else ""))
    return 0


PACKAGE = "netbox_ip_history"
# Tracked files under the package that setuptools ships as modules or package data
# (pyproject.toml [tool.setuptools.package-data]). Anything else tracked in the package is a
# packaging decision nobody has made yet, so it fails the gate instead of silently shipping
# (or not shipping).
_PACKAGE_SUFFIXES = (".py", ".html", ".mo", ".po")
_SDIST_TOP_LEVEL = ("README.md", "CHANGELOG.md", "LICENSE", "MANIFEST.in", "pyproject.toml", "PKG-INFO")


def _git_tracked(prefix: str) -> list[str]:
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "ls-files", "-z", "--", prefix],  # noqa: S607
            cwd=ROOT, check=True, capture_output=True, text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"FAIL: cannot list git-tracked files (run from a git checkout): {exc}") from exc
    names = sorted(name for name in out.split("\0") if name and "__pycache__" not in name)
    if not names:
        raise SystemExit(f"FAIL: git tracks no files under {prefix!r}; refusing to verify against an empty manifest")
    return names


def expected_wheel_files() -> tuple[set[str], list[str]]:
    """Exact set of package files the wheel must contain, plus tracked files with no packaging rule."""
    expected, unclassified = set(), []
    for name in _git_tracked(PACKAGE + "/"):
        # pyproject.toml packages everything under static/ ("static/**/*").
        packaged = name.endswith(_PACKAGE_SUFFIXES) or name.startswith(f"{PACKAGE}/static/")
        (expected.add if packaged else unclassified.append)(name)
    return expected, unclassified


def expected_sdist_files() -> set[str]:
    """Files the sdist must contain: the whole tracked package, tests and the top-level metadata files."""
    names = set(_git_tracked(PACKAGE + "/")) | set(_git_tracked("tests/"))
    return names | {n for n in _SDIST_TOP_LEVEL if n == "PKG-INFO" or (ROOT / n).exists()}


def _archive_names(path: Path) -> list[str]:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as zf:
            return zf.namelist()
    if path.name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(path, "r:gz") as tf:
            return tf.getnames()
    raise SystemExit(f"FAIL: unrecognized archive type: {path}")


def _check_wheel(names: list[str]) -> list[str]:
    problems = []
    expected, unclassified = expected_wheel_files()
    problems += [f"tracked file has no packaging rule (add package-data?): {n}" for n in unclassified]
    present = {n for n in names if n.startswith(PACKAGE + "/") and "__pycache__" not in n}
    problems += [f"missing from wheel: {n}" for n in sorted(expected - present)]
    problems += [f"unexpected in wheel (not git-tracked): {n}" for n in sorted(present - expected)]
    strays = sorted({n for n in names if not n.startswith(PACKAGE + "/") and ".dist-info/" not in n})
    problems += [f"unexpected top-level wheel entry: {n}" for n in strays]
    dist_info = [n for n in names if ".dist-info/" in n]
    for required in ("METADATA", "RECORD", "WHEEL"):
        if not any(n.endswith("/" + required) for n in dist_info):
            problems.append(f"missing dist-info/{required}")
    if not any("/licenses/" in n and n.endswith("LICENSE") for n in dist_info):
        problems.append("missing dist-info/licenses/LICENSE")
    return problems


def _check_sdist(names: list[str]) -> list[str]:
    # Missing-files-only by design: sdists legitimately gain generated files (PKG-INFO, *.egg-info,
    # setup.cfg). The wheel check is the exact one.
    # Strip the "<name>-<version>/" root directory.
    stripped = {n.split("/", 1)[1] for n in names if "/" in n}
    return [f"missing from sdist: {n}" for n in sorted(expected_sdist_files() - stripped)]


def check_package(paths: list[str]) -> int:
    overall_ok = True
    for raw in paths:
        path = Path(raw)
        if not path.exists():
            print(f"FAIL: {path} does not exist")
            overall_ok = False
            continue

        names = _archive_names(path)
        problems = _check_wheel(names) if path.suffix == ".whl" else _check_sdist(names)
        if problems:
            print(f"FAIL: {path.name} does not match the git-tracked manifest:")
            for problem in problems:
                print(f"  - {problem}")
            overall_ok = False
        else:
            print(f"OK: {path.name} matches the git-tracked manifest ({len(names)} entries total)")

    return 0 if overall_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_versions = sub.add_parser("versions", help="Check version consistency across the repo")
    p_versions.add_argument("--tag", default=None, help="Git tag (e.g. v1.0.0) to also validate against")

    p_package = sub.add_parser("package", help="Check built wheel/sdist contents")
    p_package.add_argument("paths", nargs="+", help="Path(s) to .whl / .tar.gz files")

    args = parser.parse_args()

    if args.command == "versions":
        return check_versions(args.tag)
    if args.command == "package":
        return check_package(args.paths)
    return 1


if __name__ == "__main__":
    sys.exit(main())
