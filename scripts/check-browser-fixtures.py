#!/usr/bin/env python3
"""Compile selected WASM fixtures together, then run their browser suites."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess

from ci_scope import BROWSERS


def main():
    root = Path(__file__).resolve().parent.parent
    suites = json.loads(os.environ["BROWSER_SUITES"])
    if not isinstance(suites, list) or any(suite not in BROWSERS for suite in suites):
        raise ValueError("unknown browser suite selection")
    if len(set(suites)) != len(suites):
        raise ValueError("duplicate browser suite selection")
    if not suites:
        return
    command = ["cargo", "build", "--locked", "--target", "wasm32-unknown-unknown"]
    self_hosted = os.environ.get("RUNNER_ENVIRONMENT") == "self-hosted"
    # Each Wasm linker can start a thread per CPU. Limit simultaneous links
    # on large shared machines without restricting where they run.
    if self_hosted and len(suites) > 3:
        command.append("--jobs=3")
    for suite in suites:
        command.extend(["--example", suite.replace("-", "_")])
    subprocess.run(command, cwd=root, check=True)
    environment = dict(os.environ, IDLE_FIXTURES_BUILT="1")

    def run_suite(suite):
        subprocess.run(["bash", f"scripts/build-{suite}.sh"], cwd=root, env=environment, check=True)
        subprocess.run(["npm", "run", f"test:{suite}:browser"], cwd=root, env=environment, check=True)

    # Every suite has a separate output directory and binds an ephemeral port.
    # Keep Chrome's process and thread use within the self-hosted runner budget.
    if self_hosted and len(suites) > 1:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run_suite, suites))
    else:
        for suite in suites:
            run_suite(suite)


if __name__ == "__main__":
    main()
