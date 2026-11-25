"""Tests for `--multi-repo` / `HGP_MULTI_REPO` routing and single-repo zero-impact."""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
from collections.abc import Iterator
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
    orig_ctx = server_module._ctx
    orig_flag = server_module._multi_repo_flag
    server_module._close_all_contexts()
    server_module._multi_repo_flag = False
    monkeypatch.delenv("HGP_MULTI_REPO", raising=False)
    monkeypatch.delenv("HGP_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("HGP_GLOBAL_MODE", raising=False)

    neutral = tmp_path / "neutral_cwd"
    neutral.mkdir(exist_ok=True)
    monkeypatch.chdir(neutral)
    yield neutral

    server_module._close_all_contexts()
    server_module._ctx = orig_ctx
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
