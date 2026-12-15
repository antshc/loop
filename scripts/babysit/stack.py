"""Walk a stack of pull requests bottom-up: one open layer at a time, restacked onto the trunk after each merge."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("babysit.stack")
FIELDS = "number,url,state,isDraft,baseRefName,headRefName,body"
AGGREGATE = re.compile(
    r"^<!-- implement:aggregate (https://github\.com/\S+/pull/\d+) -->$", re.MULTILINE
)
PR_NUMBER = re.compile(r"/pull/(\d+)/?$")


class StackError(ValueError):
    """The stack cannot be babysat safely; stop and report."""


@dataclass(frozen=True)
class Layer:
    number: int
    url: str
    state: str
    draft: bool
    base: str
    head: str
    body: str

    @classmethod
    def of(cls, data: dict[str, Any]) -> Layer:
        return cls(
            data["number"],
            data["url"],
            data["state"],
            bool(data["isDraft"]),
            data["baseRefName"],
            data["headRefName"],
            data.get("body") or "",
        )


@dataclass(frozen=True)
class Stack:
    slug: str
    trunk: str
    layers: tuple[Layer, ...]
    aggregate: str | None

    @property
    def stacked(self) -> bool:
        """A lone PR without an aggregate keeps single-PR behavior."""
        return len(self.layers) > 1 or self.aggregate is not None

    @property
    def current(self) -> Layer | None:
        return next((layer for layer in self.layers if layer.state == "OPEN"), None)


def gh(*args: str) -> str:
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=45, check=True
    )
    return result.stdout


def gh_json(*args: str) -> Any:
    return json.loads(gh(*args) or "null")


def git(repository: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repository), *args],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def view(slug: str, number: int) -> Layer:
    return Layer.of(
        gh_json("pr", "view", str(number), "--repo", slug, "--json", FIELDS)
    )


def _listing(slug: str, *filters: str) -> list[Layer]:
    return [
        Layer.of(item)
        for item in gh_json("pr", "list", "--repo", slug, *filters, "--json", FIELDS)
    ]


def _below(slug: str, layer: Layer) -> Layer | None:
    """The layer whose head this one targets; a closed one counts only without a live one, so `blocker` sees it."""
    every = _listing(slug, "--head", layer.base, "--state", "all")
    found = [item for item in every if item.state in ("OPEN", "MERGED")] or every
    if len(found) > 1:
        raise StackError(
            f"{len(found)} PRs use head {layer.base}; resolve the stack manually"
        )
    return found[0] if found else None


def _above(slug: str, layer: Layer) -> Layer | None:
    found = _listing(slug, "--base", layer.head, "--state", "open")
    if len(found) > 1:
        raise StackError(
            f"{len(found)} open PRs target {layer.head}; the stack is not linear"
        )
    return found[0] if found else None


def aggregate_of(layers: list[Layer], explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for layer in layers:
        match = AGGREGATE.search(layer.body)
        if match:
            return match[1]
    return None


def trunk_of(slug: str, aggregate: str | None) -> str | None:
    """The aggregate PR targets the trunk."""
    match = PR_NUMBER.search(aggregate or "")
    return view(slug, int(match[1])).base if match else None


def read(
    slug: str, number: int, aggregate: str | None = None, trunk: str | None = None
) -> Stack:
    """Walk base/head links down to the trunk and up to the open top.

    The trunk comes from the caller, else the aggregate PR's base. Without one, base/head links alone cannot tell a
    merged layer from an unrelated PR, so the PR keeps single-PR behavior.
    """
    start = view(slug, number)
    aggregate = aggregate_of([start], aggregate)
    trunk = trunk or trunk_of(slug, aggregate)
    if trunk is None:
        return Stack(slug, start.base, (start,), None)
    chain, seen = [start], {start.number}
    while chain[0].base != trunk and (below := _below(slug, chain[0])) is not None:
        if below.number in seen:
            raise StackError(f"stack cycle at PR #{below.number}")
        chain.insert(0, below)
        seen.add(below.number)
    while (above := _above(slug, chain[-1])) is not None:
        if above.number in seen:
            raise StackError(f"stack cycle at PR #{above.number}")
        chain.append(above)
        seen.add(above.number)
    if chain[0].base != trunk and chain[0].state == "OPEN":
        raise StackError(
            f"stack bottom PR #{chain[0].number} targets {chain[0].base}, not {trunk}"
        )
    return Stack(slug, trunk, tuple(chain), aggregate_of(chain, aggregate))


def blocker(stack: Stack) -> str | None:
    """A closed, unmerged layer below or at the first open layer orphans the layers above it."""
    for layer in stack.layers:
        if layer.state == "OPEN":
            return None
        if layer.state == "CLOSED":
            return f"stack layer {layer.url} was closed without merging"
    return None


def merge_trunk(
    repository: Path, layer: Layer, trunk: str, remote: str = "origin"
) -> str:
    """Merge the trunk into a layer in a detached scratch worktree and push without force.

    Returns `current`, `merged`, or `conflict`; a conflict is left to the PR's conflict repair once it targets the trunk.
    """
    fetched = git(
        repository,
        "fetch",
        "--no-tags",
        remote,
        *(
            f"+refs/heads/{name}:refs/remotes/{remote}/{name}"
            for name in (trunk, layer.head)
        ),
    )
    if fetched.returncode:
        raise StackError(f"fetch failed: {fetched.stderr.strip()}")
    with tempfile.TemporaryDirectory(prefix="babysit-restack-") as scratch:
        path = Path(scratch) / "layer"
        added = git(
            repository,
            "worktree",
            "add",
            "--detach",
            str(path),
            f"{remote}/{layer.head}",
        )
        if added.returncode:
            raise StackError(f"worktree add failed: {added.stderr.strip()}")
        try:
            if (
                git(
                    path, "merge-base", "--is-ancestor", f"{remote}/{trunk}", "HEAD"
                ).returncode
                == 0
            ):
                return "current"
            merged = git(path, "merge", "--no-edit", f"{remote}/{trunk}")
            if merged.returncode:
                git(path, "merge", "--abort")
                return "conflict"
            pushed = git(path, "push", remote, f"HEAD:refs/heads/{layer.head}")
            if pushed.returncode:
                raise StackError(
                    f"push of {layer.head} failed: {pushed.stderr.strip()}"
                )
            return "merged"
        finally:
            git(repository, "worktree", "remove", str(path))


def promote(
    stack: Stack, layer: Layer, repository: Path, remote: str = "origin"
) -> list[str]:
    """Make the first open layer a reviewable PR on the trunk; returns the actions taken."""
    # A squash-merged layer below leaves its old commits in this branch, even after GitHub retargets it and the merged
    # layer drops out of the chain; merging the trunk removes them and is a no-op when the layer is already current.
    actions = [f"trunk merge {merge_trunk(repository, layer, stack.trunk, remote)}"]
    if layer.base != stack.trunk:
        gh("pr", "edit", str(layer.number), "--repo", stack.slug, "--base", stack.trunk)
        actions.append(f"base -> {stack.trunk}")
    if layer.draft:
        gh("pr", "ready", str(layer.number), "--repo", stack.slug)
        actions.append("marked ready")
    return actions


def close_aggregate(stack: Stack) -> bool:
    """Close the aggregate draft once every layer merged; it is a review aid, never the merge path."""
    if not stack.aggregate:
        return False
    if gh_json("pr", "view", stack.aggregate, "--json", "state")["state"] != "OPEN":
        return False
    merged = ", ".join(f"#{layer.number}" for layer in stack.layers)
    gh(
        "pr",
        "close",
        stack.aggregate,
        "--comment",
        f"Every stack layer merged ({merged}); closing the aggregate PR.",
    )
    return True
