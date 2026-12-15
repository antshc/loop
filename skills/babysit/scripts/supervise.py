"""Keep one explicit pull request, or every layer of its stack bottom-up, under maintenance until GitHub closes it."""

from __future__ import annotations

import argparse
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)/?")
LOGGER = logging.getLogger("babysit.skill")


def bundle_path() -> Path:
    """Find the generated software_factory package next to this script."""
    return Path(__file__).resolve().parent


def load_factory() -> None:
    """Prefer the generated factory modules and require Loop's installed factory helpers."""
    bundled = str(bundle_path())
    if not (bundle_path() / "software_factory").is_dir():
        raise ValueError("Bundled factory code is missing; regenerate the skill")
    if bundled not in sys.path:
        sys.path.insert(0, bundled)
    try:
        import loop.software_factory  # noqa: F401
    except ImportError as exception:
        raise ValueError(
            f"Install a compatible Loop Python package first ({sys.executable}): "
            f"{type(exception).__name__}: {exception}"
        ) from exception


def parse_pr(url: str) -> tuple[str, int]:
    """Return the GitHub repository and number for one exact PR URL."""
    match = PR_URL.fullmatch(url)
    if match is None:
        raise ValueError("Expected https://github.com/owner/repo/pull/number")
    return match[1], int(match[2])


def pr_state(url: str) -> str:
    """Read the actual GitHub state rather than infer closure from workflow exit codes."""
    result = subprocess.run(
        ["gh", "pr", "view", url, "--json", "state", "--jq", ".state"],
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    state = result.stdout.strip()
    if state not in ("OPEN", "CLOSED", "MERGED"):
        raise ValueError(f"Unknown GitHub PR state: {state!r}")
    return state


def wait_for_pr_state(url: str, stop: threading.Event, interval: float) -> str | None:
    """Wait through temporary GitHub outages without treating unknown state as closure."""
    from software_factory.workflows.pr_babysit.connectivity import github_unavailable

    while not stop.is_set():
        try:
            return pr_state(url)
        except subprocess.CalledProcessError as exception:
            detail = exception.stderr or exception.stdout or str(exception)
            if not github_unavailable(detail):
                raise
        except subprocess.TimeoutExpired as exception:
            detail = str(exception)
        LOGGER.warning(
            "GitHub state read failed; retrying in %ss: %s", interval, detail.strip()
        )
        stop.wait(interval)
    return None


def python_environment() -> dict[str, str]:
    """Put the generated factory first on subprocesses' import path."""
    result = os.environ.copy()
    existing = result.get("PYTHONPATH")
    result["PYTHONPATH"] = os.pathsep.join(
        (str(bundle_path()), existing) if existing else (str(bundle_path()),)
    )
    return result


def mark_ready(ready: Path) -> None:
    """Tell the launcher that startup succeeded."""
    if not ready.exists():
        ready.parent.mkdir(parents=True, exist_ok=True)
        ready.write_text("ready\n", encoding="utf-8")


def read_stack(
    slug: str,
    number: int,
    aggregate: str | None,
    trunk: str | None,
    stop: threading.Event,
    interval: float,
) -> Any:
    """Read the stack chain, waiting through temporary GitHub outages."""
    import stack as stacks

    from software_factory.workflows.pr_babysit.connectivity import github_unavailable

    while not stop.is_set():
        try:
            return stacks.read(slug, number, aggregate, trunk)
        except subprocess.CalledProcessError as exception:
            detail = exception.stderr or exception.stdout or str(exception)
            if not github_unavailable(detail):
                raise
        except subprocess.TimeoutExpired as exception:
            detail = str(exception)
        LOGGER.warning(
            "GitHub stack read failed; retrying in %ss: %s", interval, detail.strip()
        )
        stop.wait(interval)
    return None


def supervise(
    url: str,
    config: Path,
    ready: Path,
    stop: threading.Event,
    aggregate: str | None = None,
    trunk: str | None = None,
) -> int:
    """Babysit a lone PR, or each open layer of its stack bottom-up until every layer merged."""
    load_factory()
    import stack as stacks
    from loop.software_factory.infrastructure.state import process_lock

    from software_factory.workflows.pr_babysit.settings import Settings

    slug, number = parse_pr(url)
    settings = Settings.load(config)
    repository = settings.repository(slug)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    found = read_stack(slug, number, aggregate, trunk, stop, settings.interval)
    if found is None:
        return 130
    if not found.stacked:
        outcome = watch(url, config, ready, stop)
        return 0 if isinstance(outcome, str) else outcome
    lock = (
        settings.state_dir
        / "skill-runs"
        / slug
        / f"stack-{found.layers[0].number}.lock"
    )
    with process_lock(lock):
        mark_ready(ready)
        while not stop.is_set():
            found = read_stack(
                slug,
                found.layers[-1].number,
                found.aggregate,
                found.trunk,
                stop,
                settings.interval,
            )
            if found is None:
                return 130
            reason = stacks.blocker(found)
            if reason:
                LOGGER.error("Stack stopped: %s", reason)
                return 1
            layer = found.current
            if layer is None:
                closed = stacks.close_aggregate(found)
                LOGGER.info(
                    "Every stack layer merged%s",
                    f"; closed aggregate {found.aggregate}" if closed else "",
                )
                return 0
            position = found.layers.index(layer) + 1
            actions = stacks.promote(found, layer, repository.path)
            LOGGER.info(
                "Stack layer %s/%s: %s %s",
                position,
                len(found.layers),
                layer.url,
                ", ".join(actions) or "ready",
            )
            outcome = watch(layer.url, config, ready, stop)
            if isinstance(outcome, int):
                return outcome
            if outcome == "CLOSED":
                LOGGER.error("Stack layer closed without merging: %s", layer.url)
                return 1
        return 130


def watch(url: str, config: Path, ready: Path, stop: threading.Event) -> str | int:
    """Run the existing workflow on one PR until GitHub closes it; returns its final state or an exit code."""
    from loop.software_factory.infrastructure.ledger import Ledger
    from loop.software_factory.infrastructure.state import process_lock

    from software_factory.workflows.pr_babysit.definition import NAME
    from software_factory.workflows.pr_babysit.intake import work_of
    from software_factory.workflows.pr_babysit.settings import Settings

    slug, number = parse_pr(url)
    settings = Settings.load(config)
    work = work_of(settings, slug, number)
    ledger = Ledger(settings.ledger_root)
    lock = settings.state_dir / "skill-runs" / slug / f"{number}.lock"
    with process_lock(lock):
        while not stop.is_set():
            state = wait_for_pr_state(url, stop, settings.interval)
            if state is None:
                return 130
            if state != "OPEN":
                LOGGER.info("PR %s: %s", state.lower(), url)
                return state
            if not ready.exists():
                mark_ready(ready)
                LOGGER.info("Watching %s until closed or merged", url)
            command = [
                sys.executable,
                "-m",
                "software_factory.workflows.pr_babysit",
                "--config",
                str(config),
                "--pr",
                url,
            ]
            child = subprocess.Popen(
                command, cwd=settings.state_dir, env=python_environment()
            )
            while child.poll() is None:
                if stop.wait(0.5):
                    child.terminate()
                    LOGGER.info("Waiting for active PR maintenance to stop")
                    child.wait()
                    return 130
            if stop.is_set():
                return 130
            state = wait_for_pr_state(url, stop, settings.interval)
            if state is None:
                return 130
            if state != "OPEN":
                LOGGER.info("PR %s: %s", state.lower(), url)
                return state
            status = ledger.status(NAME, work.id)
            if status is None or status.status not in ("handed_off", "held", "idle"):
                LOGGER.error(
                    "Babysit exited %s without a waiting PR state", child.returncode
                )
                return child.returncode or 1
            LOGGER.info(
                "PR remains open (%s); checking again in %ss",
                status.status,
                settings.interval,
            )
            stop.wait(settings.interval)
        return 130


def main(argv: list[str] | None = None) -> int:
    """Manage signals and report an unambiguous process exit status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ready", type=Path, required=True)
    parser.add_argument("--aggregate")
    parser.add_argument("--trunk")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        """Signal the supervisor to stop after its active workflow exits."""
        LOGGER.info("Received signal %s", signum)
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        return supervise(
            args.pr,
            args.config.resolve(),
            args.ready.resolve(),
            stop,
            args.aggregate,
            args.trunk,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exception:
        LOGGER.error("Babysit supervisor stopped: %s", exception)
        return 1


if __name__ == "__main__":
    sys.exit(main())
