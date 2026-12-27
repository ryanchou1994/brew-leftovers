"""Run python3 tests/test_cleanup_safety.py to catch unsafe advice before users uninstall dependencies."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


TESTS = Path(__file__).resolve().parent
SCRIPT = Path(os.environ.get("BREW_LEFTOVERS_BIN", TESTS.parent / "brew-leftovers"))


class CleanupSafety(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.prefix = self.root / "prefix"
        self.bin = self.root / "bin"
        for directory in (self.home, self.prefix, self.bin, self.root / "files", self.root / "uses"):
            directory.mkdir()

        # SYSTEM_ROOTS does not cover /etc/paths or /etc/paths.d, so redirect both in the disposable copy.
        source = SCRIPT.read_text(encoding="utf-8")
        self.script = self.root / "brew-leftovers"
        self.script.write_text(source.replace("/etc/paths", '"$HOME"/etc/paths'), encoding="utf-8")
        (self.bin / "python3").symlink_to(sys.executable)
        for command in ("crontab", "ps", "git"):
            self.stub(command, "exit 0")
        # Let scans run normally and inject timeout status deterministically without sleeping.
        self.stub("timeout", 'shift; exec "$@"')
        self.stub("brew", 'echo "$*" >> "$MOCK_STATE/calls"\nexec "$MOCK_BIN/brew" "$@"')

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o700)

    def install(self, name: str, file: str = "", uses: str | None = "") -> None:
        with (self.root / "installed").open("a") as installed:
            print(name, file=installed)
        file = file or f"lib/lib{name}.dylib"
        (self.root / "files" / name).write_text(f"{self.prefix}/Cellar/{name}/1.0/{file}\n")
        # The mock fails just this formula's query when its uses file is absent.
        if uses is not None:
            (self.root / "uses" / name).write_text(uses)

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        mock = TESTS / "mockbin"
        env = {
            "HOME": str(self.home), "TMPDIR": str(self.root),
            "PATH": f"{self.bin}:{mock}:/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
            "MOCK_BIN": str(mock), "MOCK_STATE": str(self.root),
            "BREW_LEFTOVERS_BREW": str(self.bin / "brew"),
            "BREW_LEFTOVERS_PREFIX": str(self.prefix),
            "BREW_LEFTOVERS_PROJECT_ROOTS": str(self.home / "Projects"),
            "BREW_LEFTOVERS_SYSTEM_ROOTS": "",
        }
        result = subprocess.run(
            ["/bin/bash", str(self.script), "--json", *args], cwd=self.root, env=env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertFalse((self.root / "executed_tab").exists(), "executed a brew tab suggestion")
        self.assertFalse((self.root / "unexpected").exists(), "unexpected brew operation")
        return result

    def report(self, *args: str) -> dict[str, Any]:
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_dry_run_partitions_suggestions(self) -> None:
        # README: only unused libraries may be removed. Used and optional tools get separate advice.
        # MUTATION-SANITY: including keep in the uninstall list would risk deleting a command.
        self.install("needed", uses="consumer\n")
        self.install("tool", "bin/tool")
        self.install("spare")
        (self.root / "autoremove").write_text("needed\ntool\nspare\n")
        report = self.report()
        calls = (self.root / "calls").read_text().splitlines()
        self.assertEqual([c for c in calls if c.startswith("autoremove")], ["autoremove --dry-run"])
        self.assertEqual(report["mode"], "autoremove-list")
        self.assertEqual({r["name"]: r["verdict"] for r in report["results"]},
                         {"needed": "in-use", "tool": "keep", "spare": "removable"})
        advice = report["suggestions"]
        self.assertEqual(advice["mark_wanted"], "brew tab --installed-on-request needed")
        self.assertEqual(advice["mark_wanted_if_keeping"], "brew tab --installed-on-request tool")
        self.assertEqual(advice["remove_after_confirming"], "HOMEBREW_NO_AUTOREMOVE=1 brew uninstall spare")
        self.assertEqual(advice["reinstall"], "brew install spare")

    def test_project_uses_only_versioned_formula(self) -> None:
        # README: project evidence names the file, never its contents. The two formula names are distinct.
        # MUTATION-SANITY: drop the method-call boundary and the quoted Python command disappears.
        self.install("widget")
        self.install("widget@2")
        script = self.home / "Projects" / "build.py"
        script.parent.mkdir()
        script.write_text('subprocess.run("brew --prefix widget@2".split())  # private-marker\n')
        report = self.report("widget", "widget@2")
        results = {r["name"]: r for r in report["results"]}
        self.assertEqual(results["widget"]["verdict"], "removable")
        self.assertEqual(results["widget@2"]["verdict"], "in-use")
        self.assertIn({"kind": "project-file", "items": [str(script)]}, results["widget@2"]["evidence"])
        self.assertNotIn("private-marker", json.dumps(report))

    def test_partial_timeout_preserves_known_users(self) -> None:
        # README: incomplete scans block removal for every candidate without positive evidence.
        # MUTATION-SANITY: accepting partial lsof output after a timeout would clear the unused library.
        self.install("active", uses="consumer\n")
        self.install("unknown")
        self.stub("lsof", "echo p42; exit 124")
        report = self.report("active", "unknown")
        results = {r["name"]: r for r in report["results"]}
        self.assertEqual(results["active"]["verdict"], "in-use")
        self.assertEqual(results["unknown"]["verdict"], "unverified")
        self.assertTrue(any("lsof" in w for w in results["unknown"]["warnings"]))
        self.assertIsNone(report["suggestions"]["remove_after_confirming"])
        self.assertIsNone(report["suggestions"]["reinstall"])

    def test_failed_brew_query_is_local(self) -> None:
        # README: a failed brew query cannot establish that its formula is unused.
        # MUTATION-SANITY: ignoring a nonzero brew uses status would put both names in the removal command.
        self.install("uncertain", uses=None)
        self.install("checked")
        report = self.report("uncertain", "checked")
        results = {r["name"]: r for r in report["results"]}
        self.assertEqual(results["uncertain"]["verdict"], "unverified")
        self.assertTrue(any("brew uses" in w for w in results["uncertain"]["warnings"]))
        self.assertEqual(results["checked"]["verdict"], "removable")
        self.assertEqual(report["suggestions"]["remove_after_confirming"],
                         "HOMEBREW_NO_AUTOREMOVE=1 brew uninstall checked")

    def test_failed_dry_run_rejects_partial_list(self) -> None:
        # README exit codes: failure to obtain the requested list is a startup error, even with partial output.
        # MUTATION-SANITY: ignoring the dry-run exit status would publish an incomplete report.
        self.install("partial")
        self.stub("brew", 'if [ "$1" = autoremove ]; then echo partial; exit 1; fi\nexec "$MOCK_BIN/brew" "$@"')
        result = self.cli()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("autoremove", result.stderr)


if __name__ == "__main__":
    unittest.main()
