"""Stack walking: discovery from any layer, restack after a merge, and aggregate closure."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import stack

SLUG = "owner/repo"
AGGREGATE = f"https://github.com/{SLUG}/pull/9"


def pull(
    number: int,
    head: str,
    base: str,
    state: str = "OPEN",
    draft: bool = True,
    body: str = "",
) -> dict:
    return {
        "number": number,
        "url": f"https://github.com/{SLUG}/pull/{number}",
        "state": state,
        "isDraft": draft,
        "baseRefName": base,
        "headRefName": head,
        "body": body,
    }


class FakeGh:
    def __init__(self, *pulls: dict) -> None:
        self.pulls = {item["number"]: item for item in pulls}
        self.calls: list[tuple[str, ...]] = []

    def json(self, *args: str) -> object:
        self.calls.append(args)
        if args[:2] == ("repo", "view"):
            return {"defaultBranchRef": {"name": "main"}}
        if args[:2] == ("pr", "view"):
            number = int(args[2].rsplit("/", 1)[-1])
            return self.pulls[number]
        if args[:2] == ("pr", "list"):
            flag = "--head" if "--head" in args else "--base"
            key = "headRefName" if flag == "--head" else "baseRefName"
            value = args[args.index(flag) + 1]
            states = (
                ("OPEN",)
                if args[args.index("--state") + 1] == "open"
                else ("OPEN", "MERGED", "CLOSED")
            )
            return [
                item
                for item in self.pulls.values()
                if item[key] == value and item["state"] in states
            ]
        raise AssertionError(args)

    def text(self, *args: str) -> str:
        self.calls.append(args)
        return ""


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    instance = FakeGh()
    monkeypatch.setattr(stack, "gh_json", instance.json)
    monkeypatch.setattr(stack, "gh", instance.text)
    return instance


def marker(url: str = AGGREGATE) -> str:
    return f"Layer\n<!-- implement:aggregate {url} -->"


def test_reads_the_whole_stack_from_a_middle_layer_with_the_aggregate_trunk(
    fake: FakeGh,
) -> None:
    fake.pulls.update(
        {
            1: pull(1, "feat/x-01-a", "release/1", "MERGED", body=marker()),
            2: pull(2, "feat/x-02-b", "feat/x-01-a", body=marker()),
            3: pull(3, "feat/x-03-c", "feat/x-02-b", body=marker()),
            9: pull(9, "feat/x", "release/1"),
        }
    )
    found = stack.read(SLUG, 2)
    assert [layer.number for layer in found.layers] == [1, 2, 3]
    assert found.trunk == "release/1" and found.aggregate == AGGREGATE
    assert found.stacked and found.current is not None and found.current.number == 2


def test_a_lone_pr_without_aggregate_keeps_single_pr_behavior(fake: FakeGh) -> None:
    fake.pulls.update(
        {1: pull(1, "feat/x", "develop"), 7: pull(7, "develop", "main", "MERGED")}
    )
    found = stack.read(SLUG, 1)
    assert not found.stacked and [layer.number for layer in found.layers] == [1]


def test_a_chain_is_walked_only_with_a_known_trunk(fake: FakeGh) -> None:
    fake.pulls.update(
        {
            1: pull(1, "a", "develop", "MERGED"),
            2: pull(2, "b", "a"),
            7: pull(7, "develop", "main", "MERGED"),
        }
    )
    assert not stack.read(SLUG, 2).stacked
    found = stack.read(SLUG, 2, trunk="develop")
    assert [layer.number for layer in found.layers] == [1, 2]
    assert found.current is not None and found.current.number == 2


def test_a_closed_unmerged_layer_blocks_the_layers_above(fake: FakeGh) -> None:
    fake.pulls.update({1: pull(1, "a", "main", "CLOSED"), 2: pull(2, "b", "a")})
    found = stack.read(SLUG, 2, trunk="main")
    assert "closed without merging" in (stack.blocker(found) or "")


def test_a_forked_stack_is_rejected(fake: FakeGh) -> None:
    fake.pulls.update(
        {1: pull(1, "a", "main"), 2: pull(2, "b", "a"), 3: pull(3, "c", "a")}
    )
    with pytest.raises(stack.StackError, match="not linear"):
        stack.read(SLUG, 1, trunk="main")


def test_promote_retargets_and_readies_the_next_layer_after_a_merge(
    fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake.pulls.update(
        {
            1: pull(1, "a", "main", "MERGED", body=marker()),
            2: pull(2, "b", "a", body=marker()),
            9: pull(9, "x", "main"),
        }
    )
    merges: list[str] = []
    monkeypatch.setattr(
        stack,
        "merge_trunk",
        lambda repo, layer, trunk, remote="origin": (
            merges.append(layer.head) or "merged"
        ),
    )
    found = stack.read(SLUG, 2)
    actions = stack.promote(found, found.layers[1], tmp_path)
    assert merges == ["b"] and actions == [
        "trunk merge merged",
        "base -> main",
        "marked ready",
    ]
    assert ("pr", "edit", "2", "--repo", SLUG, "--base", "main") in fake.calls
    assert ("pr", "ready", "2", "--repo", SLUG) in fake.calls


def test_a_layer_github_already_retargeted_is_still_merged_with_the_trunk(
    fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake.pulls.update(
        {1: pull(1, "a", "main", "MERGED"), 2: pull(2, "b", "main", draft=False)}
    )
    monkeypatch.setattr(
        stack, "merge_trunk", lambda repo, layer, trunk, remote="origin": "merged"
    )
    found = stack.read(SLUG, 2, trunk="main")
    assert [layer.number for layer in found.layers] == [2]
    assert stack.promote(found, found.layers[0], tmp_path) == ["trunk merge merged"]


def test_aggregate_closes_only_while_open(fake: FakeGh) -> None:
    fake.pulls.update(
        {1: pull(1, "a", "main", "MERGED", body=marker()), 9: pull(9, "x", "main")}
    )
    found = stack.read(SLUG, 1)
    assert stack.close_aggregate(found)
    assert any(call[:3] == ("pr", "close", AGGREGATE) for call in fake.calls)
    fake.pulls[9]["state"] = "CLOSED"
    assert not stack.close_aggregate(found)


def run(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    run(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    run(tmp_path, "clone", "-q", str(remote), str(work))
    for key, value in (("user.email", "t@example.com"), ("user.name", "t")):
        run(work, "config", key, value)
    (work / "a.txt").write_text("base\n")
    run(work, "add", ".")
    run(work, "commit", "-qm", "base")
    run(work, "push", "-q", "origin", "main")
    run(work, "checkout", "-qb", "layer2")
    (work / "b.txt").write_text("layer\n")
    run(work, "add", ".")
    run(work, "commit", "-qm", "layer")
    run(work, "push", "-q", "origin", "layer2")
    run(work, "checkout", "-q", "main")
    return work


def test_merge_trunk_pushes_a_fast_forward_merge_and_is_idempotent(clone: Path) -> None:
    (clone / "c.txt").write_text("trunk\n")
    run(clone, "add", ".")
    run(clone, "commit", "-qm", "trunk")
    run(clone, "push", "-q", "origin", "main")
    layer = stack.Layer.of(pull(2, "layer2", "main"))
    assert stack.merge_trunk(clone, layer, "main") == "merged"
    run(clone, "fetch", "-q", "origin")
    assert (
        run(clone, "merge-base", "--is-ancestor", "origin/main", "origin/layer2") == ""
    )
    assert stack.merge_trunk(clone, layer, "main") == "current"
    assert run(clone, "worktree", "list").count("\n") == 0


def test_merge_trunk_aborts_a_conflict_without_pushing(clone: Path) -> None:
    run(clone, "checkout", "-q", "main")
    (clone / "b.txt").write_text("trunk\n")
    run(clone, "add", ".")
    run(clone, "commit", "-qm", "conflict")
    run(clone, "push", "-q", "origin", "main")
    before = run(clone, "rev-parse", "origin/layer2")
    layer = stack.Layer.of(pull(2, "layer2", "main"))
    assert stack.merge_trunk(clone, layer, "main") == "conflict"
    run(clone, "fetch", "-q", "origin")
    assert run(clone, "rev-parse", "origin/layer2") == before
