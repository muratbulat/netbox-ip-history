"""
Institutional-data leak checks around gitleaks (see .gitleaks.toml).

    python tools/check_leak_rules.py [--gitleaks BIN] selftest
        Prove every institutional rule still fires on a sample of each kind, and stays quiet on the
        synthetic data the tests use. Samples are assembled at run time, so this file contains none.

    python tools/check_leak_rules.py [--gitleaks BIN] packages dist/*.whl dist/*.tar.gz
        Unpack the built wheel and sdist and scan exactly what would be uploaded to PyPI.

Exit status 0 means clean (or the self-test passed); anything else blocks the release. Findings are
printed redacted: the location and rule, never the matched text.
"""

import argparse
import json
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / ".gitleaks.toml"


def _join(*parts: str) -> str:
    return "".join(parts)


# One sample per rule. Each is built from fragments so no tracked file matches the rules.
POSITIVE = {
    "institutional-identifier": [_join("owner: C", "SB"), _join("db: cb", "sdc-final")],
    "institutional-domain": [_join("host: srv01.agency", ".gov", ".tr"), _join("dc01.ministry", ".local"),
                             _join("fs1.office", ".corp")],
    "institutional-email": [_join("contact: ops", "@", "agency.com", ".tr")],
    "institutional-private-ip": [_join("address: 10", ".77.88.99"), _join("gw 172", ".20.1.1/24"),
                                 _join("192", ".168.200.7")],
}

# Synthetic data as the tests and docs use it: none of it may be flagged.
NEGATIVE = """\
ip: 192.0.2.25/24, 198.51.100.20, 203.0.113.42, 2001:db8:300::42
hosts: prod-app-01.example.com, erp.example.com, backup.example.net, host.invalid
mail: alice.ops@example.com, ops@lab.example, 459024+muratbulat@users.noreply.github.com
tests: 10.0.0.1, 10.1.2.3, 192.168.10.5, 192.168.10.25, 192.168.0.0/16, 192.168.11.7
code: state = threading.local(); netmask 255.255.255.0; NetBox 4.7.6; version 1.3.1
words: discussion, csbx, abcsb, local cache, LAN segment
"""


def run_gitleaks(gitleaks: str, root: Path) -> list[dict]:
    """Scan ``root`` from inside it, so paths read as in the repository (``tests/...``) for the allowlists."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        proc = subprocess.run(  # noqa: S603 - fixed argv; the binary path is a CLI argument from CI
            [gitleaks, "dir", ".", "--config", str(CONFIG), "--no-banner", "--redact",
             "--report-format", "json", "--report-path", str(report), "--exit-code", "0"],
            capture_output=True, text=True, cwd=root,
        )
        if proc.returncode != 0 or not report.exists():
            sys.exit(f"gitleaks failed ({proc.returncode}): {proc.stderr.strip()}")
        return json.loads(report.read_text() or "[]")


def selftest(gitleaks: str) -> int:
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rule, samples in POSITIVE.items():
            for i, sample in enumerate(samples):
                (root / f"{rule}-{i}.txt").write_text(sample + "\n")
        (root / "synthetic.txt").write_text(NEGATIVE)
        findings = run_gitleaks(gitleaks, root)
    hits: dict[str, set[str]] = {}
    for finding in findings:
        hits.setdefault(Path(finding["File"]).name, set()).add(finding["RuleID"])
    for rule, samples in POSITIVE.items():
        for i in range(len(samples)):
            if rule not in hits.get(f"{rule}-{i}.txt", set()):
                failures.append(f"rule {rule} did not fire on sample {i}")
    if quiet := hits.get("synthetic.txt"):
        failures.append(f"synthetic data was flagged by: {', '.join(sorted(quiet))}")
    for failure in failures:
        print(f"::error title=Leak rule self-test::{failure}")
    if not failures:
        print(f"OK: {sum(map(len, POSITIVE.values()))} samples flagged by all {len(POSITIVE)} institutional "
              "rules; synthetic data not flagged")
    return 1 if failures else 0


def _unpack(archive: Path, dest: Path) -> Path:
    """Unpack ``archive`` into ``dest``; return the package root (an sdist's single top-level directory)."""
    if archive.suffix == ".whl":
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dest)  # noqa: S202 - zipfile strips absolute paths and ".." components
        return dest
    if archive.name.endswith(".tar.gz"):
        with tarfile.open(archive) as tf:
            tf.extractall(dest, filter="data")
        entries = list(dest.iterdir())
        return entries[0] if len(entries) == 1 and entries[0].is_dir() else dest
    sys.exit(f"Not a wheel or sdist: {archive}")


def packages(gitleaks: str, archives: list[Path]) -> int:
    total = 0
    for archive in archives:
        with tempfile.TemporaryDirectory() as tmp:
            root = _unpack(archive, Path(tmp))
            findings = run_gitleaks(gitleaks, root)
            for finding in findings:
                path = finding["File"]
                print(f"::error title=Leak in {archive.name}::{path}:{finding['StartLine']} ({finding['RuleID']})")
            total += len(findings)
            print(f"{archive.name}: {len(findings)} finding(s)")
    if total:
        print(f"Refusing to publish: {total} finding(s) in the built packages.")
    return 1 if total else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--gitleaks", default="gitleaks", help="gitleaks binary (default: from PATH)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("selftest")
    pkg = sub.add_parser("packages")
    pkg.add_argument("archives", nargs="+", type=Path)
    args = parser.parse_args()
    if args.command == "selftest":
        return selftest(args.gitleaks)
    return packages(args.gitleaks, args.archives)


if __name__ == "__main__":
    sys.exit(main())
