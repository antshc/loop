"""Launch one detached PR or PR-stack babysitter from the generated skill bundle."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from supervise import load_factory, parse_pr, pr_state, python_environment


def config_path(explicit: Path | None) -> Path:
    """Use a supplied config, an environment override or the caller's local config."""
    chosen = explicit or (
        Path(os.environ["LOOP_BABYSIT_CONFIG"])
        if "LOOP_BABYSIT_CONFIG" in os.environ
        else Path.cwd() / ".loop" / "pr-babysit.json"
    )
    path = chosen.resolve()
    if not path.is_file():
        raise ValueError(f"Missing babysit config: {path}; pass --config PATH")
    return path


def _detached() -> dict[str, Any]:
    """Detach the supervisor from the caller's session or console."""
    if sys.platform == "win32":
        return {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        }
    return {"start_new_session": True}


def run_id() -> str:
    """Local start time and a random suffix keep run directories distinct."""
    return f"{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"


def describe_stack(url: str, aggregate: str | None, trunk: str | None) -> str | None:
    """Name the stack layers bottom-up, or None for a lone PR."""
    import stack as stacks

    slug, number = parse_pr(url)
    found = stacks.read(slug, number, aggregate, trunk)
    reason = stacks.blocker(found)
    if reason:
        raise ValueError(reason)
    if not found.stacked:
        return None
    layers = " -> ".join(
        f"#{layer.number} {layer.state.lower()}" for layer in found.layers
    )
    tail = f"; aggregate {found.aggregate}" if found.aggregate else ""
    return f"{found.trunk} <- {layers}{tail}"


def launch(
    url: str, config: Path, aggregate: str | None = None, trunk: str | None = None
) -> tuple[int, Path]:
    """Start a new process and confirm that it holds the PR's monitor lock."""
    load_factory()
    from software_factory.workflows.pr_babysit.settings import Settings

    slug, number = parse_pr(url)
    settings = Settings.load(config)
    repository = settings.repository(slug)
    if not repository.path.is_dir():
        raise ValueError(
            f"Configured repository checkout is missing: {repository.path}"
        )
    if pr_state(url) != "OPEN":
        raise ValueError(f"PR is already closed or merged: {url}")
    described = describe_stack(url, aggregate, trunk)
    if described:
        print(f"Stack: {described}")
    from aspire import ensure_dashboard

    dashboard = ensure_dashboard(
        settings.otel_endpoint, settings.state_dir, settings.aspire_dashboard_port
    )
    if dashboard:
        print(f"Aspire dashboard started: {dashboard}")
    root = settings.state_dir / "skill-runs" / slug / str(number) / run_id()
    root.mkdir(parents=True, exist_ok=False)
    log = root / "babysit.log"
    ready = root / "ready"
    command = [
        sys.executable,
        str(Path(__file__).resolve().with_name("supervise.py")),
        "--pr",
        url,
        "--config",
        str(config),
        "--ready",
        str(ready),
        *(("--aggregate", aggregate) if aggregate else ()),
        *(("--trunk", trunk) if trunk else ()),
    ]
    with log.open("ab") as output:
        process = subprocess.Popen(
            command,
            cwd=settings.state_dir,
            env=python_environment(),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            **_detached(),
        )
    (root / "pid").write_text(f"{process.pid}\n", encoding="utf-8")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ValueError(f"Babysit exited during startup; read {log}")
        if ready.exists():
            return process.pid, log
        time.sleep(0.1)
    if process.poll() is not None:
        raise ValueError(f"Babysit exited during startup; read {log}")
    raise ValueError(f"Babysit startup not confirmed; process {process.pid}, log {log}")


def main(argv: list[str] | None = None) -> int:
    """Validate the PR and start its background monitor."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", help="https://github.com/owner/repo/pull/123")
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--aggregate",
        help="aggregate PR URL to close after every stack layer merges; default: its implement marker",
    )
    parser.add_argument(
        "--trunk",
        help="stack trunk branch when no aggregate PR exists; enables stack mode for a manual gh stack",
    )
    args = parser.parse_args(argv)
    try:
        pid, log = launch(args.pr, config_path(args.config), args.aggregate, args.trunk)
    except (OSError, ValueError, subprocess.SubprocessError) as exception:
        print(f"Could not start babysit: {exception}", file=sys.stderr)
        return 1
    print(f"Babysit started: PID {pid}\nLog: {log}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
