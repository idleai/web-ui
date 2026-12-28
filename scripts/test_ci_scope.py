import importlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_scope import BROWSERS, select


class ScopeTests(unittest.TestCase):
    def test_docs_retain_only_the_main_checks(self):
        plan = select(["README.md"])
        self.assertFalse(plan["windows_dependencies"])
        self.assertFalse(plan["native_bindings"])
        self.assertFalse(plan["consumers"])
        self.assertEqual(plan["browser"], [])

    def test_shared_dependency_changes_require_all_checks(self):
        plan = select(["Cargo.lock"])
        self.assertTrue(plan["windows_dependencies"])
        self.assertTrue(plan["native_bindings"])
        self.assertTrue(plan["consumers"])
        self.assertEqual(plan["browser"], list(BROWSERS))

    def test_dependency_script_changes_keep_windows_validation(self):
        self.assertTrue(select(["scripts/release_dependencies.py"])["windows_dependencies"])

    def test_native_ffi_changes_select_native_checks(self):
        plan = select(["crates/app-core-bindings/src/ffi.rs"])
        self.assertTrue(plan["native_bindings"])
        self.assertFalse(plan["consumers"])

    def test_core_payload_changes_check_native_types_and_consumer(self):
        plan = select(["crates/app-core/src/history/model.rs"])
        self.assertTrue(plan["consumers"])
        self.assertTrue(plan["native_bindings"])

    def test_shared_web_components_run_all_browser_suites(self):
        self.assertEqual(select(["crates/web-ui/src/lib.rs"])["browser"], list(BROWSERS))

    def test_shared_geometry_runs_browser_suites(self):
        self.assertEqual(select(["crates/history-geometry/src/lib.rs"])["browser"], list(BROWSERS))

    def test_fixture_change_selects_one_browser_suite(self):
        self.assertEqual(select(["crates/web-ui/examples/sessions.rs"])["browser"], ["sessions"])

    def test_css_selects_every_fixture_that_copies_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for suite in ("history", "navigation"):
                (root / f"scripts/build-{suite}.sh").write_text("cp crates/web-ui/assets/history.css out/\n")
            plan = select(["crates/web-ui/assets/history.css"], root=root)
            self.assertEqual(plan["browser"], ["history", "navigation"])

    def test_release_and_integration_runs_are_full(self):
        self.assertEqual(select([], full=True)["browser"], list(BROWSERS))

    def test_pr_runs_one_relevant_browser_fixture_and_release_runs_all(self):
        self.assertEqual(select(["Cargo.lock"], quick=True)["browser"], ["history"])
        self.assertEqual(select(["tests/sessions.browser.mjs"], quick=True)["browser"], ["sessions"])
        self.assertEqual(select([], quick=True, full=True)["browser"], list(BROWSERS))


class BrowserFixtureTests(unittest.TestCase):
    fixtures = importlib.import_module("check-browser-fixtures")

    def run_fixtures(self, suites, runner="self-hosted"):
        env = {"BROWSER_SUITES": json.dumps(suites), "RUNNER_ENVIRONMENT": runner}
        with patch.dict(os.environ, env):
            self.fixtures.main()

    @patch("subprocess.run")
    def test_invalid_or_empty_selection_starts_no_processes(self, run):
        self.run_fixtures([])
        for suites in (["history", "history"], ["unknown"], "history"):
            with self.assertRaises(ValueError):
                self.run_fixtures(suites)
        run.assert_not_called()

    @patch("subprocess.run")
    def test_hosted_fixtures_stay_sequential(self, run):
        self.run_fixtures(["history", "sessions"], "github-hosted")
        self.assertEqual([call.args[0][0] for call in run.call_args_list],
                         ["cargo", "bash", "npm", "bash", "npm"])

    @patch("subprocess.run")
    def test_self_hosted_builds_once_and_runs_both_suites(self, run):
        start = threading.Barrier(2, timeout=5)

        def command(args, **kwargs):
            self.assertTrue(kwargs["check"])
            if args[0] == "bash":
                start.wait()

        run.side_effect = command
        self.run_fixtures(["history-details", "sessions"])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][-4:], ["--example", "history_details", "--example", "sessions"])
        self.assertCountEqual(commands[1:], [
            ["bash", "scripts/build-history-details.sh"], ["npm", "run", "test:history-details:browser"],
            ["bash", "scripts/build-sessions.sh"], ["npm", "run", "test:sessions:browser"],
        ])

    @patch("subprocess.run")
    def test_bound_concurrent_wasm_links_only_for_large_self_hosted_builds(self, run):
        for runner, suites, limited in (("self-hosted", BROWSERS, True),
                                        ("github-hosted", BROWSERS, False),
                                        ("self-hosted", BROWSERS[:1], False)):
            with self.subTest(runner=runner, suites=suites):
                run.reset_mock()
                self.run_fixtures(suites, runner)
                commands = [call.args[0] for call in run.call_args_list]
                self.assertEqual("--jobs=3" in commands[0], limited)
                self.assertEqual(commands[0].count("--example"), len(suites))
                self.assertCountEqual([cmd[-1] for cmd in commands if cmd[0] == "npm"],
                                      [f"test:{suite}:browser" for suite in suites])

    @patch("subprocess.run")
    def test_browser_failure_fails_the_job(self, run):
        def command(args, **kwargs):
            if args[-1] == "test:sessions:browser":
                raise subprocess.CalledProcessError(1, args)

        run.side_effect = command
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_fixtures(["history", "sessions"])


class CheckScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("lint.sh", "check.sh"):
            (scripts / name).write_text(Path(__file__).with_name(name).read_text())
        (scripts / "released-dependencies.sh").write_text("true\n")
        for command in ("cargo", "cargo-deny", "python3"):
            stub = self.root / command
            stub.write_text('#!/bin/bash\ncmd="${0##*/} $*"\necho "$cmd" >> commands\n[[ $cmd != "$FAIL_ON" ]]\n')
            stub.chmod(0o755)

    def check(self, *args, fail_on="", status=0):
        log = self.root / "commands"
        log.write_text("")
        env = dict(os.environ, PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}", FAIL_ON=fail_on)
        run = subprocess.run(["bash", "scripts/check.sh", *args], cwd=self.root, env=env,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, status, run.stdout + run.stderr)
        return log.read_text().splitlines()

    def test_split_checks_cover_the_full_suite_once(self):
        native = self.check("--native")
        wasm = self.check("--wasm")
        self.assertCountEqual(self.check(), native + wasm)
        self.assertIn("cargo test --workspace --all-features --locked", native)
        self.assertIn("cargo build --workspace --locked", native)
        self.assertFalse(any("wasm32" in command for command in native))
        self.assertEqual(wasm, [
            "cargo clippy --workspace --lib --all-features --locked --target wasm32-unknown-unknown -- -D warnings",
            "cargo build --workspace --locked --target wasm32-unknown-unknown",
        ])

    def test_reject_unknown_or_combined_modes(self):
        self.assertEqual(self.check("--unknown", status=2), [])
        self.assertEqual(self.check("--native", "--wasm", status=2), [])

    def test_failure_of_either_target_is_fatal(self):
        self.check("--native", fail_on="cargo build --workspace --locked", status=1)
        for command in self.check("--wasm"):
            self.check("--wasm", fail_on=command, status=1)


if __name__ == "__main__":
    unittest.main()
