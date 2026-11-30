"""Tests for `--multi-repo` / `HGP_MULTI_REPO` routing and single-repo zero-impact."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
from collections import OrderedDict
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import hgp.server as server_module
from hgp.server import (
    hgp_acquire_lease,
    hgp_anchor_git,
    hgp_append_file,
    hgp_create_operation,
    hgp_delete_file,
    hgp_edit_file,
    hgp_file_history,
    hgp_get_artifact,
    hgp_get_citing_ops,
    hgp_get_context,
    hgp_get_evidence,
    hgp_move_file,
    hgp_query_operations,
    hgp_query_subgraph,
    hgp_reconcile,
    hgp_release_lease,
    hgp_set_context,
    hgp_set_memory_tier,
    hgp_validate_lease,
    hgp_write_file,
    run,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return res.stdout.strip()


def _init_repo(path: Path, *, opt_in: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-qm", "seed")
    if opt_in:
        (path / ".hgp").mkdir(exist_ok=True)
    return path.resolve()


@pytest.fixture
def isolated_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Reset server singletons/pools and run with a neutral non-git cwd."""
    with server_module._context_lock:
        orig_ctx = server_module._ctx
        orig_contexts = server_module._contexts
        orig_flag = server_module._multi_repo_flag
        server_module._ctx = None
        server_module._contexts = OrderedDict()
        server_module._multi_repo_flag = False
    monkeypatch.delenv("HGP_MULTI_REPO", raising=False)
    monkeypatch.delenv("HGP_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("HGP_GLOBAL_MODE", raising=False)

    neutral = tmp_path / "neutral_cwd"
    neutral.mkdir(exist_ok=True)
    monkeypatch.chdir(neutral)
    try:
        yield neutral
    finally:
        server_module._close_all_contexts()
        with server_module._context_lock:
            server_module._ctx = orig_ctx
            server_module._contexts = orig_contexts
            server_module._multi_repo_flag = orig_flag


@pytest.fixture
def multi_repo(isolated_server: Path) -> Path:
    """Enable --multi-repo mode with a neutral non-git cwd (like Antigravity Desktop cwd=/)."""
    server_module._multi_repo_flag = True
    return isolated_server


# ── Single-repo schema isolation & regression ───────────────────────────────

def test_single_repo_list_tools_hides_project_root(isolated_server: Path) -> None:
    tools = asyncio.run(server_module.mcp.list_tools())
    assert len(tools) == 20
    for tool in tools:
        props = tool.inputSchema.get("properties") or {}
        req = tool.inputSchema.get("required") or []
        assert "project_root" not in props, f"{tool.name} leaked project_root in single-repo schema"
        assert "project_root" not in req


@pytest.mark.parametrize("mode_setup", ["flag", "env-1", "env-true"])
def test_multi_repo_list_tools_exposes_optional_project_root(
    isolated_server: Path, monkeypatch: pytest.MonkeyPatch, mode_setup: str,
) -> None:
    if mode_setup == "flag":
        server_module._multi_repo_flag = True
    elif mode_setup == "env-1":
        monkeypatch.setenv("HGP_MULTI_REPO", "1")
    else:
        monkeypatch.setenv("HGP_MULTI_REPO", "true")

    tools = asyncio.run(server_module.mcp.list_tools())
    assert len(tools) == 20
    for tool in tools:
        props = tool.inputSchema.get("properties") or {}
        req = tool.inputSchema.get("required") or []
        assert "project_root" in props, f"{tool.name} missing project_root in multi-repo mode"
        assert "project_root" not in req


@pytest.mark.parametrize("val", ["0", "false", "no", ""])
def test_multi_repo_env_disabled_keeps_single_repo_schema(
    isolated_server: Path, monkeypatch: pytest.MonkeyPatch, val: str,
) -> None:
    monkeypatch.setenv("HGP_MULTI_REPO", val)
    tools = asyncio.run(server_module.mcp.list_tools())
    for tool in tools:
        assert "project_root" not in (tool.inputSchema.get("properties") or {})


def test_global_mode_overrides_multi_repo(isolated_server: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server_module._multi_repo_flag = True
    monkeypatch.setenv("HGP_GLOBAL_MODE", "1")
    assert not server_module._is_multi_repo()
    tools = asyncio.run(server_module.mcp.list_tools())
    for tool in tools:
        assert "project_root" not in (tool.inputSchema.get("properties") or {})


def test_single_repo_mode_rejects_cross_repo_project_root(
    isolated_server: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")
    repo_b = _init_repo(tmp_path / "repo_b")
    monkeypatch.chdir(repo_a)

    assert "op_id" in hgp_create_operation(op_type="hypothesis", agent_id="a", project_root=str(repo_a))
    sub = repo_a / "sub"
    sub.mkdir()
    assert "operations" in hgp_query_operations(project_root=str(sub))

    res_mut = hgp_create_operation(op_type="hypothesis", agent_id="a", project_root=str(repo_b))
    assert res_mut["error"] == "CROSS_REPO_OPERATION"
    res_read = hgp_query_operations(project_root=str(repo_b))
    assert res_read["error"] == "CROSS_REPO_OPERATION"


# ── Multi-repo file tools routing ───────────────────────────────────────────

def test_file_tools_route_across_repos_without_project_root(multi_repo: Path, tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")
    repo_b = _init_repo(tmp_path / "repo_b")

    w_a = hgp_write_file(str(repo_a / "a.txt"), "alpha", "agy")
    w_b = hgp_write_file(str(repo_b / "b.txt"), "beta", "agy")
    assert w_a["status"] == "COMPLETED"
    assert w_b["status"] == "COMPLETED"

    a_append = hgp_append_file(str(repo_a / "a.txt"), "!", "agy")
    b_edit = hgp_edit_file(str(repo_b / "b.txt"), "beta", "BETA", "agy")
    assert a_append["status"] == "COMPLETED"
    assert b_edit["status"] == "COMPLETED"
    assert (repo_a / "a.txt").read_text() == "alpha!"
    assert (repo_b / "b.txt").read_text() == "BETA"

    hist_a = hgp_file_history(str(repo_a / "a.txt"))
    hist_b = hgp_file_history(str(repo_b / "b.txt"))
    assert len(hist_a["operations"]) == 2
    assert len(hist_b["operations"]) == 2

    mv_b = hgp_move_file(str(repo_b / "b.txt"), str(repo_b / "b_renamed.txt"), "agy")
    assert mv_b["status"] == "COMPLETED"
    assert not (repo_b / "b.txt").exists()
    assert (repo_b / "b_renamed.txt").read_text() == "BETA"

    del_a = hgp_delete_file(str(repo_a / "a.txt"), "agy", previous_op_id=a_append["op_id"])
    assert del_a["status"] == "COMPLETED"
    assert not (repo_a / "a.txt").exists()

    # Neutral cwd was never initialized
    assert not (multi_repo / ".hgp").exists()
    # Operations are isolated per repo DB
    ops_a = {op["op_id"] for op in hgp_query_operations(project_root=str(repo_a))["operations"]}
    ops_b = {op["op_id"] for op in hgp_query_operations(project_root=str(repo_b))["operations"]}
    assert w_a["op_id"] in ops_a and w_a["op_id"] not in ops_b
    assert w_b["op_id"] in ops_b and w_b["op_id"] not in ops_a


def test_file_tools_relative_path_with_explicit_project_root(multi_repo: Path, tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")

    w = hgp_write_file("src/mod.py", "x = 1\n", "agy", project_root=str(repo_a))
    assert w["status"] == "COMPLETED"
    assert (repo_a / "src" / "mod.py").read_text() == "x = 1\n"
    assert not (multi_repo / "src").exists()

    assert hgp_append_file("src/mod.py", "y = 2\n", "agy", project_root=str(repo_a))["status"] == "COMPLETED"
    assert hgp_edit_file("src/mod.py", "x = 1", "x = 10", "agy", project_root=str(repo_a))["status"] == "COMPLETED"
    assert (repo_a / "src" / "mod.py").read_text() == "x = 10\ny = 2\n"

    mv = hgp_move_file("src/mod.py", "src/mod2.py", "agy", project_root=str(repo_a))
    assert mv["status"] == "COMPLETED"
    assert (repo_a / "src" / "mod2.py").exists()

    hist = hgp_file_history("src/mod2.py", project_root=str(repo_a))
    assert len(hist["operations"]) == 1

    d = hgp_delete_file("src/mod2.py", "agy", project_root=str(repo_a))
    assert d["status"] == "COMPLETED"
    assert not (repo_a / "src" / "mod2.py").exists()


def test_relative_file_path_without_project_root_behavior(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Neutral cwd -> PROJECT_ROOT_REQUIRED
    err = hgp_write_file("f.txt", "hi", "agy")
    assert err["error"] == "PROJECT_ROOT_REQUIRED"
    hist_err = hgp_file_history("f.txt")
    assert hist_err["error"] == "PROJECT_ROOT_REQUIRED"

    # Inside repo subdir (agy CLI compatibility) -> resolves relative to cwd
    repo_a = _init_repo(tmp_path / "repo_a")
    sub = repo_a / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    res = hgp_write_file("f.txt", "cli", "agy")
    assert res["status"] == "COMPLETED"
    assert (sub / "f.txt").read_text() == "cli"
    assert server_module._get_context(repo_a).db.get_operation(res["op_id"])["file_path"] == "sub/f.txt"


# ── Opt-in and live store identity ──────────────────────────────────────────

def test_uninitialized_repo_and_mid_session_init(multi_repo: Path, tmp_path: Path) -> None:
    repo_c = _init_repo(tmp_path / "repo_c", opt_in=False)

    assert hgp_write_file(str(repo_c / "f.txt"), "x", "agy")["error"] == "HGP_NOT_INITIALIZED"
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_c))["error"] == (
        "HGP_NOT_INITIALIZED"
    )
    assert not (repo_c / ".hgp").exists()

    # Mid-session init takes effect without restarting server
    (repo_c / ".hgp").mkdir()
    assert hgp_write_file(str(repo_c / "f.txt"), "x", "agy")["status"] == "COMPLETED"


def test_archived_store_evicts_only_that_repo(multi_repo: Path, tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")
    repo_b = _init_repo(tmp_path / "repo_b")

    assert hgp_write_file(str(repo_a / "a.txt"), "1", "agy")["status"] == "COMPLETED"
    assert hgp_write_file(str(repo_b / "b.txt"), "2", "agy")["status"] == "COMPLETED"

    (repo_a / ".hgp").rename(tmp_path / "repo_a_archive")
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_a))["error"] == (
        "HGP_NOT_INITIALIZED"
    )
    # Repo B remains cached and functional
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_b))["status"] == (
        "COMPLETED"
    )

    # Re-initializing repo_a starts clean
    (repo_a / ".hgp").mkdir()
    assert hgp_query_operations(project_root=str(repo_a))["operations"] == []
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_a))["status"] == (
        "COMPLETED"
    )


# ── All 14 non-file / hybrid tools ──────────────────────────────────────────

def test_all_non_file_tools_route_by_project_root(multi_repo: Path, tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")
    repo_b = _init_repo(tmp_path / "repo_b")

    payload_b64 = base64.b64encode(b"repo-a-blob").decode()
    op1 = hgp_create_operation(
        op_type="hypothesis", agent_id="agy", payload=payload_b64,
        metadata={"note": "root"}, project_root=str(repo_a),
    )
    op2 = hgp_create_operation(
        op_type="artifact", agent_id="agy", parent_op_ids=[op1["op_id"]],
        evidence_refs=[{"op_id": op1["op_id"], "relation": "supports"}],
        project_root=str(repo_a),
    )
    op_b = hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_b))
    assert op1["status"] == "COMPLETED" and op2["status"] == "COMPLETED" and op_b["status"] == "COMPLETED"

    # Artifact & queries isolated to repo_a
    art = hgp_get_artifact(op1["object_hash"], project_root=str(repo_a))
    assert base64.b64decode(art["content"]) == b"repo-a-blob"
    assert hgp_get_artifact(op1["object_hash"], project_root=str(repo_b))["error"] == "NOT_FOUND"

    q_a = hgp_query_operations(op_id=op1["op_id"], project_root=str(repo_a))["operations"]
    assert len(q_a) == 1
    assert hgp_query_operations(op_id=op1["op_id"], project_root=str(repo_b))["operations"] == []

    # Query operations with file_path only (no project_root)
    hgp_write_file(str(repo_b / "tracked.py"), "pass\n", "agy")
    q_file_b = hgp_query_operations(file_path=str(repo_b / "tracked.py"))["operations"]
    assert len(q_file_b) == 1

    # Subgraph & evidence
    sub = hgp_query_subgraph(op2["op_id"], direction="ancestors", project_root=str(repo_a))
    assert {o["op_id"] for o in sub["operations"]} == {op1["op_id"], op2["op_id"]}
    assert hgp_get_evidence(op2["op_id"], project_root=str(repo_a))["evidence"][0]["cited_op_id"] == op1["op_id"]
    assert hgp_get_citing_ops(op1["op_id"], project_root=str(repo_a))["citing_ops"][0]["citing_op_id"] == op2["op_id"]

    # Leases
    lease = hgp_acquire_lease("agy", op1["op_id"], ttl_seconds=60, project_root=str(repo_a))
    assert hgp_validate_lease(lease["lease_id"], project_root=str(repo_a))["valid"] is True
    assert hgp_release_lease(lease["lease_id"], project_root=str(repo_a))["released"] is True

    # Memory tier & git anchor
    assert hgp_set_memory_tier(op2["op_id"], "short_term", project_root=str(repo_a))["tier"] == "short_term"
    sha = "a" * 40
    assert hgp_anchor_git(op1["op_id"], sha, project_root=str(repo_a))["anchored"] is True

    # Session context & reconcile
    assert hgp_set_context(op1["op_id"], "agy", "conv-a", project_root=str(repo_a))["status"] == "ok"
    assert (repo_a / ".hgp" / "context-conv-a.json").is_file()
    assert not (repo_b / ".hgp" / "context-conv-a.json").exists()
    assert hgp_get_context("conv-a", project_root=str(repo_a))["root_op_id"] == op1["op_id"]
    assert hgp_get_context("conv-a", project_root=str(repo_b))["status"] == "no_context"
    assert "errors" in hgp_reconcile(dry_run=True, project_root=str(repo_a))


def test_non_file_tool_cwd_fallback_and_required_error(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    err = hgp_create_operation(op_type="hypothesis", agent_id="agy")
    assert err["error"] == "PROJECT_ROOT_REQUIRED"

    repo_a = _init_repo(tmp_path / "repo_a")
    sub = repo_a / "deep"
    sub.mkdir()
    monkeypatch.chdir(sub)
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy")["status"] == "COMPLETED"


def test_explicit_project_root_edge_cases(multi_repo: Path, tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")
    sub = repo_a / "pkg"
    sub.mkdir()
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(sub))["status"] == "COMPLETED"

    for bad in ("", "   ", str(tmp_path / "does_not_exist")):
        assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=bad)["error"] == (
            "PROJECT_ROOT_NOT_FOUND"
        )

    # Non-git directory with direct .hgp works; its uninitialized subdir must NOT inherit ancestor .hgp
    plain = tmp_path / "plain"
    (plain / ".hgp").mkdir(parents=True)
    plain_sub = plain / "sub"
    plain_sub.mkdir()
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(plain))["status"] == "COMPLETED"
    assert hgp_write_file("note.txt", "hi", "agy", project_root=str(plain))["status"] == "COMPLETED"
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(plain_sub))["error"] == (
        "HGP_NOT_INITIALIZED"
    )


# ── Per-repo independent modes ──────────────────────────────────────────────

def test_independent_modes_across_repos(multi_repo: Path, tmp_path: Path) -> None:
    repo_on = _init_repo(tmp_path / "repo_on")
    repo_adv = _init_repo(tmp_path / "repo_adv")
    repo_off = _init_repo(tmp_path / "repo_off")

    (repo_adv / ".hgp" / "mode").write_text("advisory\n")
    (repo_off / ".hgp" / "mode").write_text("off\n")

    assert hgp_write_file(str(repo_on / "f.txt"), "ok", "agy")["status"] == "COMPLETED"
    assert hgp_write_file(str(repo_adv / "f.txt"), "skip", "agy")["status"] == "HGP_ADVISORY"
    assert hgp_query_operations(project_root=str(repo_adv))["operations"] == []
    assert hgp_write_file(str(repo_off / "f.txt"), "skip", "agy")["status"] == "HGP_DISABLED"
    assert hgp_query_operations(project_root=str(repo_off))["status"] == "HGP_DISABLED"


# ── Linked Git worktrees ────────────────────────────────────────────────────

def test_worktrees_share_storage_with_distinct_checkout_contexts(multi_repo: Path, tmp_path: Path) -> None:
    main = _init_repo(tmp_path / "main")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", str(wt), "-b", "feature")
    wt = wt.resolve()

    op_main = hgp_write_file(str(main / "README.md"), "from main\n", "agy")
    op_wt = hgp_write_file(str(wt / "README.md"), "from wt\n", "agy")
    assert op_main["status"] == "COMPLETED"
    assert op_wt["status"] == "COMPLETED"
    assert not (wt / ".hgp").exists()
    assert set(server_module._contexts.keys()) == {main, wt}

    wt_row = server_module._get_context(wt).db.get_operation(op_wt["op_id"])
    assert wt_row["file_path"] == "README.md"
    assert json.loads(wt_row["metadata"])["hgp_checkout"]["branch"] == "feature"

    hist = hgp_file_history(str(main / "README.md"))
    assert [o["op_id"] for o in hist["operations"]] == [op_wt["op_id"], op_main["op_id"]]

    # Deleted worktree is detected and evicted on next check
    _git(main, "worktree", "remove", "--force", str(wt))
    assert not server_module._is_context_live(server_module._contexts[wt])


# ── Security boundaries ─────────────────────────────────────────────────────

def test_security_boundaries_in_multi_repo_mode(multi_repo: Path, tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")
    repo_b = _init_repo(tmp_path / "repo_b")
    uninit = _init_repo(tmp_path / "uninit", opt_in=False)

    # .hgp/ internal writes always blocked
    assert hgp_write_file(str(uninit / ".hgp" / "mode"), "off", "agy")["error"] == "HGP_INTERNAL_PATH"
    assert hgp_write_file(str(repo_a / ".hgp" / "hook-policy"), "advisory", "agy")["error"] == "HGP_INTERNAL_PATH"

    # Cross-repo move blocked
    src = repo_a / "a.txt"
    hgp_write_file(str(src), "hello", "agy")
    assert hgp_move_file(str(src), str(repo_b / "b.txt"), "agy")["error"] == "PATH_OUTSIDE_ROOT"

    # Move into nested submodule inside repo_a blocked
    submod = _init_repo(repo_a / "submod")
    assert hgp_move_file(str(src), str(submod / "b.txt"), "agy")["error"] == "CROSS_REPO_OPERATION"

    # Mismatched explicit project_root and file_path
    assert hgp_write_file(str(repo_b / "x.txt"), "x", "agy", project_root=str(repo_a))["error"] == (
        "CROSS_REPO_OPERATION"
    )
    assert hgp_query_operations(file_path=str(repo_b / "x.txt"), project_root=str(repo_a))["error"] == (
        "CROSS_REPO_OPERATION"
    )
    assert hgp_file_history(str(repo_b / "x.txt"), project_root=str(repo_a))["error"] == "CROSS_REPO_OPERATION"

    # Path traversal and outside paths
    assert hgp_write_file("../repo_b/x.txt", "x", "agy", project_root=str(repo_a))["error"] == "PATH_OUTSIDE_ROOT"
    assert hgp_write_file("/tmp/outside.txt", "x", "agy", project_root=str(repo_a))["error"] == "PATH_OUTSIDE_ROOT"


# ── LRU eviction & transitional fallback ────────────────────────────────────

def test_lru_context_eviction_closes_oldest_db(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_module, "_MAX_MULTI_REPO_CONTEXTS", 2)
    repo_a = _init_repo(tmp_path / "repo_a")
    repo_b = _init_repo(tmp_path / "repo_b")
    repo_c = _init_repo(tmp_path / "repo_c")

    op_a = hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_a))
    ctx_a = server_module._contexts[repo_a]
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_b))["status"] == "COMPLETED"
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_c))["status"] == "COMPLETED"

    assert list(server_module._contexts.keys()) == [repo_b, repo_c]
    assert ctx_a.db._conn is None  # evicted handle was closed

    # Re-accessing repo_a reopens cleanly and retains persisted history
    queried = hgp_query_operations(op_id=op_a["op_id"], project_root=str(repo_a))["operations"]
    assert len(queried) == 1
    assert list(server_module._contexts.keys()) == [repo_c, repo_a]


def test_transitional_hgp_project_root_fallback(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a = _init_repo(tmp_path / "repo_a")
    repo_b = _init_repo(tmp_path / "repo_b")
    monkeypatch.setenv("HGP_PROJECT_ROOT", str(repo_a))

    # Explicit file_path / project_root routes to repo_b (not hijacked by HGP_PROJECT_ROOT)
    wb = hgp_write_file(str(repo_b / "b.txt"), "beta", "agy")
    cb = hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_b))
    assert wb["status"] == "COMPLETED" and cb["status"] == "COMPLETED"
    assert server_module._get_context(repo_b).db.get_operation(wb["op_id"]) is not None
    assert server_module._get_context(repo_a).db.get_operation(wb["op_id"]) is None

    # Omitting project_root falls back to HGP_PROJECT_ROOT (repo_a)
    ca = hgp_create_operation(op_type="hypothesis", agent_id="agy")
    assert ca["status"] == "COMPLETED"
    assert server_module._get_context(repo_a).db.get_operation(ca["op_id"]) is not None


# ── CLI flag parsing ────────────────────────────────────────────────────────

def test_cli_run_multi_repo_flag_and_unknown_arg(
    isolated_server: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    with patch("sys.argv", ["hgp", "--multi-repo"]), patch.object(server_module.mcp, "run") as mock_run:
        run()
    assert server_module._multi_repo_flag is True
    mock_run.assert_called_once()

    with patch("sys.argv", ["hgp", "--unknown"]), patch.object(server_module.mcp, "run") as mock_run_bad:
        with pytest.raises(SystemExit) as exc:
            run()
    assert exc.value.code == 1
    assert "unknown argument" in capsys.readouterr().err
    mock_run_bad.assert_not_called()


# ── Audit regression fixes ──────────────────────────────────────────────────

def test_worktree_path_reuse_after_move_rebuilds_context(multi_repo: Path, tmp_path: Path) -> None:
    main = _init_repo(tmp_path / "main")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", str(wt), "-b", "branch-old")
    wt = wt.resolve()

    old_op = hgp_write_file(str(wt / "f.txt"), "old", "agy")
    assert old_op["status"] == "COMPLETED"
    old_ctx = server_module._contexts[wt]
    old_id = old_ctx.reconciler.checkout_id
    assert old_id is not None

    moved = tmp_path / "moved_wt"
    _git(main, "worktree", "move", str(wt), str(moved))
    _git(main, "worktree", "add", "-q", str(wt), "-b", "branch-new")
    assert not server_module._is_context_live(old_ctx)

    new_op = hgp_write_file(str(wt / "f.txt"), "new", "agy")
    assert new_op["status"] == "COMPLETED"
    new_ctx = server_module._contexts[wt]
    assert new_ctx is not old_ctx
    assert old_ctx.db._conn is None
    assert new_ctx.reconciler.checkout_id is not None
    assert new_ctx.reconciler.checkout_id != old_id
    meta = json.loads(new_ctx.db.get_operation(new_op["op_id"])["metadata"])["hgp_checkout"]
    assert meta["branch"] == "branch-new"
    assert meta["id"] == new_ctx.reconciler.checkout_id


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permissions")
def test_worktree_path_reuse_with_unwritable_gitdir_refuses_mutation(
    multi_repo: Path, tmp_path: Path,
) -> None:
    main = _init_repo(tmp_path / "main")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", str(wt), "-b", "first")
    wt = wt.resolve()

    assert hgp_write_file(str(wt / "f.txt"), "first", "agy")["status"] == "COMPLETED"
    old_ctx = server_module._contexts[wt]

    _git(main, "worktree", "remove", "--force", str(wt))
    _git(main, "worktree", "add", "-q", str(wt), "-b", "replacement")
    repl_gitdir = server_module.find_linked_worktree_gitdir(wt)
    assert repl_gitdir is not None
    assert not server_module._is_context_live(old_ctx)

    mode = repl_gitdir.stat().st_mode
    repl_gitdir.chmod(0o555)
    try:
        err = hgp_write_file(str(wt / "g.txt"), "blocked", "agy")
        assert err["error"] == "WORKTREE_ID_UNAVAILABLE"
        assert not (wt / "g.txt").exists()
    finally:
        repl_gitdir.chmod(mode)


def test_worktree_path_reused_by_different_repo_evicts_old_context(
    multi_repo: Path, tmp_path: Path,
) -> None:
    main_a = _init_repo(tmp_path / "main_a")
    wt = tmp_path / "shared_path"
    _git(main_a, "worktree", "add", "-q", str(wt), "-b", "feat")
    wt = wt.resolve()

    op_a = hgp_write_file(str(wt / "a.txt"), "repo-a", "agy")
    assert op_a["status"] == "COMPLETED"

    _git(main_a, "worktree", "remove", "--force", str(wt))
    _init_repo(wt, opt_in=False)
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(wt))["error"] == (
        "HGP_NOT_INITIALIZED"
    )

    (wt / ".hgp").mkdir()
    op_b = hgp_write_file(str(wt / "b.txt"), "repo-b", "agy")
    assert op_b["status"] == "COMPLETED"
    assert server_module._get_context(wt).db.get_operation(op_b["op_id"]) is not None
    assert server_module._get_context(main_a).db.get_operation(op_b["op_id"]) is None


@pytest.mark.parametrize("nested_mode", ["uninit", "off"])
def test_symlink_into_nested_repo_blocked_across_all_file_tools(
    multi_repo: Path, tmp_path: Path, nested_mode: str,
) -> None:
    outer = _init_repo(tmp_path / "outer")
    nested = _init_repo(outer / "nested", opt_in=(nested_mode == "off"))
    if nested_mode == "off":
        (nested / ".hgp" / "mode").write_text("off\n", encoding="utf-8")

    target = nested / "secret.txt"
    target.write_text("original", encoding="utf-8")
    link = outer / "escape.txt"
    link.symlink_to(target)

    for proj_arg in (None, str(outer)):
        assert hgp_write_file(str(link), "pwn", "agy", project_root=proj_arg)["error"] == "CROSS_REPO_OPERATION"
        assert hgp_append_file(str(link), "pwn", "agy", project_root=proj_arg)["error"] == "CROSS_REPO_OPERATION"
        assert (
            hgp_edit_file(str(link), "original", "pwn", "agy", project_root=proj_arg)["error"]
            == "CROSS_REPO_OPERATION"
        )
        assert hgp_file_history(str(link), project_root=proj_arg)["error"] == "CROSS_REPO_OPERATION"
        assert hgp_query_operations(file_path=str(link), project_root=proj_arg)["error"] == "CROSS_REPO_OPERATION"

    src = outer / "src.txt"
    assert hgp_write_file(str(src), "keep", "agy")["status"] == "COMPLETED"
    dst_link = outer / "dst_link.txt"
    dst_link.symlink_to(nested / "moved_target.txt")
    assert hgp_move_file(str(src), str(dst_link), "agy")["error"] == "CROSS_REPO_OPERATION"

    dir_link = outer / "dir_link"
    dir_link.symlink_to(nested)
    assert hgp_move_file(str(src), str(dir_link / "moved2.txt"), "agy")["error"] == "CROSS_REPO_OPERATION"
    assert src.read_text(encoding="utf-8") == "keep"

    assert target.read_text(encoding="utf-8") == "original"
    if nested_mode == "uninit":
        assert not (nested / ".hgp").exists()
    else:
        assert not (nested / ".hgp" / "hgp.db").exists()

    # Benign intra-repo symlink remains permitted
    real_in_outer = outer / "real.txt"
    real_in_outer.write_text("hello", encoding="utf-8")
    intra_link = outer / "alias.txt"
    intra_link.symlink_to(real_in_outer)
    assert hgp_edit_file(str(intra_link), "hello", "world", "agy")["status"] == "COMPLETED"
    assert real_in_outer.read_text(encoding="utf-8") == "world"


def test_off_and_advisory_modes_have_no_startup_side_effects(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_off = _init_repo(tmp_path / "repo_off")
    (repo_off / ".hgp" / "mode").write_text("off\n", encoding="utf-8")

    # Cold off repo: must not create hgp.db or cache context
    assert hgp_query_operations(project_root=str(repo_off))["status"] == "HGP_DISABLED"
    assert hgp_write_file(str(repo_off / "a.txt"), "x", "agy")["status"] == "HGP_DISABLED"
    assert not (repo_off / ".hgp" / "hgp.db").exists()
    assert repo_off not in server_module._contexts

    # Cold advisory repo mutation: must not create hgp.db or cache context
    repo_adv = _init_repo(tmp_path / "repo_adv")
    (repo_adv / ".hgp" / "mode").write_text("advisory\n", encoding="utf-8")
    assert hgp_write_file(str(repo_adv / "a.txt"), "x", "agy")["status"] == "HGP_ADVISORY"
    assert not (repo_adv / ".hgp" / "hgp.db").exists()
    assert repo_adv not in server_module._contexts

    # Warm off repo after LRU eviction: must not expire leases or reconcile pending ops
    repo_warm = _init_repo(tmp_path / "repo_warm")
    op_root = hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo_warm))
    lease = hgp_acquire_lease("agy", op_root["op_id"], ttl_seconds=60, project_root=str(repo_warm))
    (repo_warm / "pending.txt").write_text("content", encoding="utf-8")
    op_pend = hgp_write_file(str(repo_warm / "pending.txt"), "content", "agy")
    ctx_warm = server_module._contexts[repo_warm]
    past = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    ctx_warm.db.execute("UPDATE leases SET expires_at = ? WHERE lease_id = ?", (past, lease["lease_id"]))
    ctx_warm.db.execute(
        "UPDATE operations SET status = 'PENDING', created_at = ? WHERE op_id = ?",
        (old_ts, op_pend["op_id"]),
    )
    ctx_warm.db.commit()

    monkeypatch.setattr(server_module, "_MAX_MULTI_REPO_CONTEXTS", 1)
    other = _init_repo(tmp_path / "other")
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(other))["status"] == "COMPLETED"
    assert repo_warm not in server_module._contexts

    (repo_warm / ".hgp" / "mode").write_text("off\n", encoding="utf-8")
    assert hgp_query_operations(project_root=str(repo_warm))["status"] == "HGP_DISABLED"
    assert hgp_write_file(str(repo_warm / "b.txt"), "y", "agy")["status"] == "HGP_DISABLED"
    assert repo_warm not in server_module._contexts

    # Verify DB state was completely untouched while mode was off
    (repo_warm / ".hgp" / "mode").write_text("on\n", encoding="utf-8")
    from hgp.db import Database

    db = Database(repo_warm / ".hgp" / "hgp.db")
    db.initialize()
    try:
        lease_row = db.execute("SELECT status FROM leases WHERE lease_id = ?", (lease["lease_id"],)).fetchone()
        assert lease_row["status"] == "ACTIVE"
        assert db.get_operation(op_pend["op_id"])["status"] == "PENDING"
    finally:
        db.close()


def test_explicit_initialized_git_subdir_and_boundaries(multi_repo: Path, tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", opt_in=False)
    sub = repo / "sub"
    (sub / ".hgp").mkdir(parents=True)
    sub = sub.resolve()

    op = hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(sub))
    assert op["status"] == "COMPLETED"
    assert (sub / ".hgp" / "hgp.db").is_file()
    assert not (repo / ".hgp").exists()

    assert hgp_write_file("rel.txt", "rel", "agy", project_root=str(sub))["status"] == "COMPLETED"
    assert hgp_write_file(str(sub / "abs.txt"), "abs", "agy", project_root=str(sub))["status"] == "COMPLETED"
    assert len(hgp_file_history("rel.txt", project_root=str(sub))["operations"]) == 1
    assert len(hgp_query_operations(file_path=str(sub / "abs.txt"), project_root=str(sub))["operations"]) == 1
    assert hgp_move_file("rel.txt", "rel2.txt", "agy", project_root=str(sub))["status"] == "COMPLETED"

    # Outside sub (in enclosing repo): blocked
    assert hgp_write_file("../outer.txt", "x", "agy", project_root=str(sub))["error"] == "PATH_OUTSIDE_ROOT"
    assert hgp_write_file(str(repo / "README.md"), "x", "agy", project_root=str(sub))["error"] == "PATH_OUTSIDE_ROOT"
    assert hgp_file_history(str(repo / "README.md"), project_root=str(sub))["error"] == "CROSS_REPO_OPERATION"

    # Nested git repo inside sub: blocked
    nested = _init_repo(sub / "nested")
    assert hgp_write_file("nested/n.txt", "n", "agy", project_root=str(sub))["error"] == "CROSS_REPO_OPERATION"
    assert hgp_write_file(str(nested / "n.txt"), "n", "agy", project_root=str(sub))["error"] == "CROSS_REPO_OPERATION"

    # Even when enclosing repo also has .hgp/, explicit project_root=sub stays isolated to sub
    (repo / ".hgp").mkdir()
    sub_only = hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(sub))
    assert server_module._get_context(sub).db.get_operation(sub_only["op_id"]) is not None
    assert server_module._get_context(repo).db.get_operation(sub_only["op_id"]) is None


def test_non_git_cwd_relative_file_tools_without_project_root(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = tmp_path / "plain"
    (plain / ".hgp").mkdir(parents=True)
    plain = plain.resolve()
    monkeypatch.chdir(plain)

    w = hgp_write_file("note.txt", "v1", "agy")
    assert w["status"] == "COMPLETED"
    assert hgp_edit_file("note.txt", "v1", "v2", "agy")["status"] == "COMPLETED"
    assert (plain / "note.txt").read_text(encoding="utf-8") == "v2"
    assert len(hgp_file_history("note.txt")["operations"]) == 2
    assert len(hgp_query_operations(file_path="note.txt")["operations"]) == 2
    assert server_module._get_context(plain).db.get_operation(w["op_id"])["file_path"] == "note.txt"


@pytest.fixture
def preexisting_server_state(tmp_path: Path) -> Iterator[None]:
    repo_single = _init_repo(tmp_path / "pre_single")
    repo_pool = _init_repo(tmp_path / "pre_pool")
    with server_module._context_lock:
        orig_ctx = server_module._ctx
        orig_contexts = server_module._contexts
        pre_ctx = server_module._build_context(repo_single, repo_single)
        pre_pool = server_module._build_context(repo_pool, repo_pool)
        server_module._ctx = pre_ctx
        server_module._contexts = OrderedDict({repo_pool: pre_pool})
    try:
        yield
        # Verified after isolated_server tears down (LIFO fixture teardown order)
        assert server_module._ctx is pre_ctx
        assert pre_ctx.db._conn is not None
        assert repo_pool in server_module._contexts
        assert server_module._contexts[repo_pool] is pre_pool
        assert pre_pool.db._conn is not None
    finally:
        with server_module._context_lock:
            try:
                if server_module._ctx is not None:
                    server_module._ctx.db.close()
            finally:
                for ctx in server_module._contexts.values():
                    ctx.db.close()
                server_module._ctx = orig_ctx
                server_module._contexts = orig_contexts


def test_isolated_server_preserves_preexisting_state(
    preexisting_server_state: None, isolated_server: Path, tmp_path: Path,
) -> None:
    server_module._multi_repo_flag = True
    temp_repo = _init_repo(tmp_path / "temp_repo")
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(temp_repo))["status"] == (
        "COMPLETED"
    )
    assert list(server_module._contexts.keys()) == [temp_repo]


def test_case_insensitive_hgp_dir_blocked(
    isolated_server: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_module._multi_repo_flag = True
    repo = _init_repo(tmp_path / "repo")
    (repo / ".hgp" / "mode").write_text("on\n", encoding="utf-8")
    src = repo / "src.txt"
    src.write_text("keep", encoding="utf-8")
    alias = repo / "link_to_hgp"
    alias.symlink_to(repo / ".HGP" / "mode")

    assert hgp_write_file(str(repo / ".HGP" / "mode"), "off", "agy")["error"] == "HGP_INTERNAL_PATH"
    assert hgp_write_file(".Hgp/evil.txt", "x", "agy", project_root=str(repo))["error"] == "HGP_INTERNAL_PATH"
    assert hgp_append_file(str(repo / ".HGP" / "mode"), "x", "agy")["error"] == "HGP_INTERNAL_PATH"
    assert hgp_edit_file(str(repo / ".HGP" / "mode"), "on", "off", "agy")["error"] == "HGP_INTERNAL_PATH"
    assert hgp_delete_file(str(repo / ".HGP" / "mode"), "agy")["error"] == "HGP_INTERNAL_PATH"
    assert hgp_move_file(str(src), str(repo / ".HGP" / "moved.txt"), "agy")["error"] == "HGP_INTERNAL_PATH"
    assert hgp_write_file(str(alias), "off", "agy")["error"] == "HGP_INTERNAL_PATH"

    # Single-repo mode also blocks mixed-case .HGP paths
    server_module._multi_repo_flag = False
    monkeypatch.chdir(repo)
    assert hgp_write_file(str(repo / ".HGP" / "mode"), "off", "agy")["error"] == "HGP_INTERNAL_PATH"
    server_module._multi_repo_flag = True

    assert (repo / ".hgp" / "mode").read_text(encoding="utf-8") == "on\n"
    assert not (repo / ".hgp" / "evil.txt").exists()
    assert src.read_text(encoding="utf-8") == "keep"

    # Benign dot-prefixed dir merely starting with .hgp remains allowed
    assert hgp_write_file(str(repo / ".hgp_notes" / "a.txt"), "ok", "agy")["status"] == "COMPLETED"


def test_omitted_project_root_abs_file_prefers_active_initialized_subdir(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_repo(tmp_path / "repo", opt_in=False)
    sub = repo / "sub"
    (sub / ".hgp").mkdir(parents=True)
    sub = sub.resolve()
    other = _init_repo(tmp_path / "other")

    # Case A: repo uninitialized, cwd=sub -> absolute & relative paths both hit sub/.hgp
    monkeypatch.chdir(sub)
    w_abs = hgp_write_file(str(sub / "a.txt"), "one", "agy")
    w_rel = hgp_write_file("b.txt", "two", "agy")
    assert w_abs["status"] == "COMPLETED" and w_rel["status"] == "COMPLETED"
    assert len(hgp_file_history(str(sub / "a.txt"))["operations"]) == 1
    assert len(hgp_file_history("a.txt")["operations"]) == 1
    assert len(hgp_query_operations(file_path=str(sub / "b.txt"))["operations"]) == 1
    assert not (repo / ".hgp").exists()

    # Case B: both repo/.hgp and repo/sub/.hgp exist, HGP_PROJECT_ROOT=sub -> no split-brain
    (repo / ".hgp").mkdir()
    monkeypatch.setenv("HGP_PROJECT_ROOT", str(sub))
    w_env_abs = hgp_write_file(str(sub / "shared.txt"), "three", "agy")
    assert w_env_abs["status"] == "COMPLETED"
    assert [o["op_id"] for o in hgp_file_history("shared.txt")["operations"]] == [w_env_abs["op_id"]]
    assert [o["op_id"] for o in hgp_file_history(str(sub / "shared.txt"))["operations"]] == [w_env_abs["op_id"]]
    assert [o["op_id"] for o in hgp_query_operations(file_path=str(sub / "shared.txt"))["operations"]] == [
        w_env_abs["op_id"]
    ]
    assert server_module._get_context(repo).db.get_operation(w_env_abs["op_id"]) is None

    # External repo and nested repo inside sub still isolate correctly
    w_ext = hgp_write_file(str(other / "x.txt"), "ext", "agy")
    assert w_ext["status"] == "COMPLETED"
    assert server_module._get_context(other).db.get_operation(w_ext["op_id"]) is not None
    assert server_module._get_context(sub).db.get_operation(w_ext["op_id"]) is None

    nested = _init_repo(sub / "nested", opt_in=False)
    (nested / "secret.txt").write_text("s", encoding="utf-8")
    assert hgp_write_file(str(nested / "secret.txt"), "pwn", "agy")["error"] == "HGP_NOT_INITIALIZED"
    esc = sub / "esc.txt"
    esc.symlink_to(nested / "secret.txt")
    assert hgp_write_file(str(esc), "pwn", "agy")["error"] == "CROSS_REPO_OPERATION"


def test_abs_file_outside_git_from_neutral_cwd_consistent_error(multi_repo: Path, tmp_path: Path) -> None:
    outside = str(tmp_path / "outside.txt")
    assert hgp_write_file(outside, "x", "agy")["error"] == "PROJECT_ROOT_NOT_FOUND"
    assert hgp_file_history(outside)["error"] == "PROJECT_ROOT_NOT_FOUND"
    assert hgp_query_operations(file_path=outside)["error"] == "PROJECT_ROOT_NOT_FOUND"


def test_is_context_live_returns_false_on_db_oserror(
    multi_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    assert hgp_create_operation(op_type="hypothesis", agent_id="agy", project_root=str(repo))["status"] == "COMPLETED"
    ctx = server_module._contexts[repo]
    db_file = repo / ".hgp" / "hgp.db"
    orig_stat = Path.stat

    def failing_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == db_file:
            raise PermissionError("simulated unreadable db")
        return orig_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", failing_stat)
    assert not server_module._is_context_live(ctx)
