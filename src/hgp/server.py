"""HGP MCP Server — FastMCP entry point."""

from __future__ import annotations

import atexit
import base64
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, cast

from mcp.server.fastmcp import FastMCP
from mcp.types import Tool as MCPTool
from pydantic import ValidationError

from hgp.cas import CAS
from hgp.dag import compute_chain_hash, get_ancestors, get_descendants
from hgp.db import Database
from hgp.errors import (
    BlobWriteError,
    PayloadTooLargeError,
)
from hgp.hooks.hgp_paths import find_linked_worktree_gitdir, hook_policy_level
from hgp.lease import LeaseManager
from hgp.models import EvidenceRef
from hgp.project import (
    WORKTREE_ID_FILE,
    PathOutsideRootError,
    ProjectRootError,
    canonical_file_path,
    current_branch,
    ensure_worktree_id,
    find_git_root,
    find_project_root,
    find_storage_root,
    read_worktree_id,
)
from hgp.reconciler import Reconciler

_log = logging.getLogger(__name__)

_VALID_OP_TYPES = frozenset({"artifact", "hypothesis", "merge", "invalidation"})
_VALID_STATUSES = frozenset({"PENDING", "COMPLETED", "INVALIDATED", "MISSING_BLOB", "STALE_PENDING"})
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_TTL_SECONDS = 86400
# Limits evidence refs per operation to cap O(N) existence checks inside BEGIN IMMEDIATE.
_MAX_EVIDENCE_REFS = 50
_MAX_QUERY_LIMIT = 1000
_VALID_QUERY_SCOPES = frozenset({"checkout", "repo"})
_MAX_SUBGRAPH_DEPTH = 500

# ── Server initialization ───────────────────────────────────

_MAX_MULTI_REPO_CONTEXTS = 32
_multi_repo_flag: bool = False


def _is_multi_repo() -> bool:
    """Whether multi-repo dynamic routing is active (--multi-repo or HGP_MULTI_REPO=1)."""
    if os.environ.get("HGP_GLOBAL_MODE"):
        return False
    if _multi_repo_flag:
        return True
    return os.environ.get("HGP_MULTI_REPO", "").strip().lower() in ("1", "true", "yes", "on")


class _HGPFastMCP(FastMCP):
    """Hide multi-repo-only parameters from MCP clients in standard single-repo mode."""

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        if _is_multi_repo():
            return tools
        filtered: list[MCPTool] = []
        for tool in tools:
            props = tool.inputSchema.get("properties")
            if isinstance(props, dict) and "project_root" in props:
                typed_props = cast(dict[str, Any], props)
                new_props = {k: v for k, v in typed_props.items() if k != "project_root"}
                new_schema: dict[str, Any] = {**tool.inputSchema, "properties": new_props}
                req = new_schema.get("required")
                if isinstance(req, list):
                    typed_req = cast(list[Any], req)
                    new_schema["required"] = [r for r in typed_req if r != "project_root"]
                tool = tool.model_copy(update={"inputSchema": new_schema})
            filtered.append(tool)
        return filtered


mcp = _HGPFastMCP("hgp")


@dataclass
class HGPContext:
    """Fully-initialized server context: project binding + all components.

    _ctx is None until every component is successfully initialized.
    A failed init leaves _ctx=None so the next call retries cleanly.
    """
    db: Database
    cas: CAS
    lease_mgr: LeaseManager
    reconciler: Reconciler
    project_root: Path | None  # active checkout root; None = global mode
    storage_root: Path | None = None  # shared repository root for .hgp/
    db_identity: os.stat_result | None = None  # detect a moved or replaced live store
    worktree_gitdir: Path | None = None
    worktree_gitdir_identity: os.stat_result | None = None


_ctx: HGPContext | None = None
_contexts: OrderedDict[Path, HGPContext] = OrderedDict()
_context_lock = threading.RLock()


def _existing_history_dir(project_root: Path, storage_root: Path) -> Path:
    """Select the legacy DB for snapshots until the user archives the local store."""
    shared = storage_root / ".hgp"
    if project_root != storage_root:
        local = project_root / ".hgp"
        if (local / "hgp.db").is_file() and local.resolve() != shared.resolve():
            return local
    return shared


class LegacyWorktreeHistoryError(RuntimeError):
    pass


def _is_context_live(ctx: HGPContext) -> bool:
    """Return True if checkout dir, worktree registration, and SQLite store are live."""
    if ctx.storage_root is None or ctx.db_identity is None:
        return True
    if ctx.project_root is not None:
        if not ctx.project_root.is_dir():
            return False
        resolved_project = ctx.project_root.resolve()
        if find_storage_root(resolved_project).resolve() != ctx.storage_root.resolve():
            return False
        current_gitdir = find_linked_worktree_gitdir(resolved_project)
        if current_gitdir != ctx.worktree_gitdir:
            return False
        if current_gitdir is not None:
            if ctx.worktree_gitdir_identity is not None:
                try:
                    current_gitdir_stat = current_gitdir.stat()
                except OSError:
                    return False
                if not os.path.samestat(current_gitdir_stat, ctx.worktree_gitdir_identity):
                    return False
            if read_worktree_id(current_gitdir) != ctx.reconciler.checkout_id:
                return False
    try:
        current = (ctx.storage_root / ".hgp" / "hgp.db").stat()
    except OSError:
        return False
    return os.path.samestat(current, ctx.db_identity)


def _close_all_contexts() -> None:
    """Close all open SQLite handles on server shutdown."""
    global _ctx
    with _context_lock:
        if _ctx is not None:
            try:
                _ctx.db.close()
            except Exception:
                pass
            _ctx = None
        while _contexts:
            _, ctx = _contexts.popitem(last=False)
            try:
                ctx.db.close()
            except Exception:
                pass


atexit.register(_close_all_contexts)


def _build_context(project_root: Path | None, storage_root: Path | None) -> HGPContext:
    """Initialize database, CAS, lease manager, and reconciler for a repository."""
    hgp_dir = (storage_root / ".hgp") if storage_root else (Path.home() / ".hgp")
    if storage_root is not None and project_root is not None:
        existing = _existing_history_dir(project_root, storage_root)
        if existing != hgp_dir:
            raise LegacyWorktreeHistoryError(
                f"Legacy worktree history found at {existing}. Stop older HGP servers, "
                "run 'hgp export <new-directory>' here and verify the snapshot. "
                f"Move {existing} to an archive location before using shared history at {hgp_dir}."
            )
    hgp_content_dir = hgp_dir / ".hgp_content"
    db = Database(hgp_dir / "hgp.db")
    try:
        hgp_dir.mkdir(parents=True, exist_ok=True)
        hgp_content_dir.mkdir(exist_ok=True)
        db.initialize()
        if storage_root is not None:
            # Global mode keeps absolute keys (one DB spans many repositories).
            source_root = (_read_project_meta(hgp_dir) or {}).get("file_path_root")
            migration_root = (
                Path(source_root)
                if isinstance(source_root, str) and Path(source_root).is_absolute()
                else storage_root
            )
            db.relativize_file_paths(
                migration_root,
                backup_path=hgp_dir / f"hgp.db.pre-v6-{time.time_ns()}.bak",
            )
        cas = CAS(hgp_content_dir)
        lease_mgr = LeaseManager(db)
        reconciler = Reconciler(db, cas, hgp_content_dir, project_root=project_root)
        db.expire_leases()
        db.commit()
        db_identity = (hgp_dir / "hgp.db").stat()
        resolved_project = project_root.resolve() if project_root is not None else None
        worktree_gitdir = find_linked_worktree_gitdir(resolved_project) if resolved_project is not None else None
        worktree_gitdir_identity: os.stat_result | None = None
        if worktree_gitdir is not None:
            try:
                worktree_gitdir_identity = worktree_gitdir.stat()
            except OSError:
                worktree_gitdir_identity = None
        startup_report = reconciler.reconcile()
        if startup_report.errors:
            _log.warning("startup reconcile reported errors: %s", startup_report.errors)
    except Exception:
        db.close()
        raise
    return HGPContext(
        db=db, cas=cas, lease_mgr=lease_mgr, reconciler=reconciler,
        project_root=project_root, storage_root=storage_root, db_identity=db_identity,
        worktree_gitdir=worktree_gitdir, worktree_gitdir_identity=worktree_gitdir_identity,
    )


def _get_context(project_root: Path | None = None) -> HGPContext:
    """Return (and lazily create) a server context.

    When ``project_root`` is None (single-repo default), returns the process-wide
    singleton ``_ctx``. When ``project_root`` is given (multi-repo mode), returns
    a cached context from the bounded LRU pool keyed by resolved checkout root.
    """
    global _ctx
    if project_root is None:
        if _ctx is None:
            if os.environ.get("HGP_GLOBAL_MODE"):
                resolved_root = None
                storage_root = None
            else:
                try:
                    resolved_root = find_project_root(Path.cwd())
                    storage_root = find_storage_root(resolved_root)
                except ProjectRootError:
                    resolved_root = Path.cwd()
                    storage_root = resolved_root
                    _log.warning(
                        "No .git repository found from cwd; using cwd-local store %s/.hgp/. "
                        "Run from inside a git repository for repo-local storage, or set "
                        "HGP_PROJECT_ROOT to specify a root explicitly.",
                        resolved_root,
                    )
            _ctx = _build_context(resolved_root, storage_root)
        return _ctx

    key = project_root.resolve()
    with _context_lock:
        if key in _contexts:
            cached = _contexts[key]
            if _is_context_live(cached):
                _contexts.move_to_end(key)
                return cached
            _contexts.pop(key)
            cached.db.close()
        storage_root = find_storage_root(key)
        ctx = _build_context(key, storage_root)
        while len(_contexts) >= _MAX_MULTI_REPO_CONTEXTS:
            _, oldest = _contexts.popitem(last=False)
            oldest.db.close()
        _contexts[key] = ctx
        return ctx


def _check_file_project(file_root: Path, ctx: HGPContext) -> dict[str, Any] | None:
    """Return an error dict if file_root doesn't match the bound project root.

    Returns None when the check passes (global mode, or roots match).
    """
    if ctx.project_root is not None and file_root.resolve() != ctx.project_root.resolve():
        return {
            "error": "CROSS_REPO_OPERATION",
            "message": (
                f"File belongs to project {file_root} but this server is bound to "
                f"{ctx.project_root}. Start a separate HGP server instance for that project."
            ),
        }
    return None


# Reserved metadata key identifying the linked worktree an op was recorded from.
# Absent for ops recorded from the main checkout (or outside any worktree).
_CHECKOUT_META_KEY = "hgp_checkout"


def _linked_checkout_root(ctx: HGPContext) -> Path | None:
    """Return the active checkout root when it is a linked worktree, else None."""
    if not isinstance(ctx.project_root, Path) or not isinstance(ctx.storage_root, Path):
        return None
    root = ctx.project_root.resolve()
    return None if root == ctx.storage_root.resolve() else root


def _with_checkout_meta(metadata: dict[str, Any] | None, ctx: HGPContext) -> dict[str, Any] | None:
    """Tag metadata with the linked worktree (root, branch) the op comes from."""
    root = _linked_checkout_root(ctx)
    if root is None:
        return metadata
    checkout = {"root": str(root), "branch": current_branch(root), "id": ctx.reconciler.checkout_id}
    return {**(metadata or {}), _CHECKOUT_META_KEY: checkout}


def _file_key(canonical: str, root: Path, ctx: HGPContext) -> str:
    """Return the DB identity of a tracked file.

    Repo-relative POSIX path (relative to the checkout ``root`` the file lives
    in), so the same file converges to one history across linked worktrees.
    Global mode keeps absolute paths: one DB spans many repositories there.
    """
    if not isinstance(ctx.project_root, Path):
        return canonical
    return Path(canonical).relative_to(root.resolve()).as_posix()


def _check_history_project(file_root: Path, ctx: HGPContext) -> dict[str, Any] | None:
    """Allow history queries across shared checkouts, but not unrelated repos."""
    if ctx.project_root is None:
        return None  # global mode retains absolute file keys
    storage_root = ctx.storage_root or find_storage_root(ctx.project_root)
    if find_storage_root(file_root).resolve() == storage_root.resolve():
        return None
    return _check_file_project(file_root, ctx)


def _present_ops(ops: list[dict[str, Any]], ctx: HGPContext) -> list[dict[str, Any]]:
    """Show repo-relative file keys as absolute paths in the active checkout."""
    if not isinstance(ctx.project_root, Path):
        return ops
    root = ctx.project_root.resolve()
    out: list[dict[str, Any]] = []
    for op in ops:
        fp = op.get("file_path")
        if isinstance(fp, str) and fp and not os.path.isabs(fp):
            op = {**op, "file_path": str(root / fp)}
        out.append(op)
    return out


def _expected_git_owner(path: Path) -> Path | None:
    """Return the nearest Git checkout root owning ``path``, or None outside Git."""
    try:
        return find_git_root(path)
    except ProjectRootError:
        return None


def _resolve_explicit_project_root(raw_root: str) -> Path:
    """Resolve an explicit ``project_root`` argument to a checkout root."""
    if not raw_root or not raw_root.strip():
        raise ProjectRootError("project_root must not be empty")
    candidate = Path(raw_root).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    resolved = candidate.resolve()
    if not resolved.exists():
        raise ProjectRootError(f"project_root does not exist: {raw_root!r}")
    if resolved.is_dir() and (resolved / ".hgp").is_dir():
        return resolved
    start = resolved if resolved.is_dir() else resolved.parent
    try:
        return find_git_root(start)
    except ProjectRootError:
        if resolved.is_dir():
            return resolved
        raise


def _resolve_default_multi_repo_root() -> tuple[Path | None, dict[str, Any] | None]:
    """Infer a repository root in --multi-repo mode when no explicit argument names one."""
    if env := os.environ.get("HGP_PROJECT_ROOT"):
        p = Path(env).resolve()
        if p.is_dir():
            return p, None
        return None, {
            "error": "PROJECT_ROOT_NOT_FOUND",
            "message": f"HGP_PROJECT_ROOT={env!r} is not a directory",
        }
    cwd = Path.cwd().resolve()
    if (cwd / ".hgp").is_dir():
        return cwd, None
    try:
        return find_git_root(cwd), None
    except ProjectRootError:
        pass
    return None, {
        "error": "PROJECT_ROOT_REQUIRED",
        "message": (
            f"This HGP server is running in --multi-repo mode and no repository root "
            f"could be inferred from cwd ({Path.cwd()}). Pass project_root=\"<path-to-repo>\" explicitly."
        ),
    }


def _resolve_abs_file_root(path_obj: Path) -> Path | None:
    """Resolve multi-repo root for an absolute ``file_path`` when ``project_root`` is omitted.

    Prefers an active default root (``HGP_PROJECT_ROOT`` or initialized ``cwd``) when
    ``path_obj`` resolves inside it under the same Git checkout owner, preventing
    split-brain history for initialized Git subdirectories while still routing external
    absolute paths to their own repository.
    """
    default_root, err = _resolve_default_multi_repo_root()
    if err is None and default_root is not None and (default_root / ".hgp").is_dir():
        try:
            canonical_file_path(path_obj, default_root)
        except PathOutsideRootError:
            pass
        else:
            expected_git = _expected_git_owner(default_root)
            if _expected_git_owner(path_obj.parent) == expected_git:
                return default_root
    parent_git = _expected_git_owner(path_obj.parent)
    if parent_git is not None:
        return parent_git
    return default_root if err is None else None


def _anchor_relative_path(raw_path: str, base_root: Path) -> Path:
    """Resolve a relative path against cwd when inside ``base_root``, else against ``base_root``."""
    p = Path(raw_path)
    if p.is_absolute():
        return p
    try:
        cwd = Path.cwd().resolve()
        cwd.relative_to(base_root.resolve())
        return cwd / p
    except ValueError:
        return base_root / p


def _resolve_tool_context(
    mutation: bool,
    project_root: str | None = None,
    file_path: str | None = None,
) -> tuple[HGPContext | None, dict[str, Any] | None]:
    """Validate mode/initialization and return the target HGPContext (or an error dict)."""
    if not _is_multi_repo():
        if (early := _check_mode(mutation=mutation)) is not None:
            return None, early
        ctx = _get_context()
        if project_root is not None and ctx.project_root is not None:
            try:
                explicit = _resolve_explicit_project_root(project_root)
            except ProjectRootError as exc:
                return None, {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}
            err = _check_file_project(explicit, ctx) if mutation else _check_history_project(explicit, ctx)
            if err is not None:
                return None, err
        return ctx, None

    target_root: Path | None
    if project_root is not None:
        try:
            target_root = _resolve_explicit_project_root(project_root)
        except ProjectRootError as exc:
            return None, {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}
    elif file_path is not None and Path(file_path).is_absolute():
        abs_path = Path(file_path)
        target_root = _resolve_abs_file_root(abs_path)
        if target_root is None:
            return None, {
                "error": "PROJECT_ROOT_NOT_FOUND",
                "message": f"No .git directory found above {abs_path.parent}. Pass project_root explicitly.",
            }
    else:
        target_root, err = _resolve_default_multi_repo_root()
        if err is not None:
            return None, err

    assert target_root is not None
    if (early := _check_mode(mutation=mutation, project_root=target_root)) is not None:
        return None, early
    return _get_context(target_root), None


def _resolve_multi_repo_history_key(
    file_path: str,
    ctx: HGPContext,
) -> tuple[str, str] | dict[str, Any]:
    """Validate ownership and return ``(query_path, db_key)`` for multi-repo read tools."""
    if ctx.project_root is None:
        return file_path, file_path
    base = ctx.project_root.resolve()
    anchored = Path(file_path) if Path(file_path).is_absolute() else _anchor_relative_path(file_path, base)
    expected_git = _expected_git_owner(base)
    try:
        query_path = canonical_file_path(anchored, base)
    except PathOutsideRootError:
        target_git = _expected_git_owner(anchored.resolve().parent)
        if target_git is not None:
            if err := _check_history_project(target_git, ctx):
                return err
            try:
                query_path = canonical_file_path(anchored, target_git)
                return query_path, _file_key(query_path, target_git, ctx)
            except PathOutsideRootError:
                pass
        return file_path, file_path
    parent_git = _expected_git_owner(anchored.parent)
    target_git = _expected_git_owner(Path(query_path).parent)
    if parent_git != expected_git or target_git != expected_git:
        owner = target_git if target_git != expected_git else parent_git
        return {
            "error": "CROSS_REPO_OPERATION",
            "message": f"File belongs to project {owner or Path(query_path).parent} but project_root is {base}.",
        }
    return query_path, _file_key(query_path, base, ctx)


def _resolve_file_tool(
    file_path: str,
    mutation: bool,
    project_root: str | None = None,
) -> tuple[tuple[HGPContext, Path, Path, str] | None, dict[str, Any] | None]:
    """Resolve context, checkout root, anchored path, and canonical path for file tools."""
    if not _is_multi_repo():
        if (early := _check_mode(mutation=mutation)) is not None:
            return None, early
        if err := _check_hgp_dir(file_path):
            return None, err
        try:
            root = find_project_root(Path(file_path).parent)
            canonical = canonical_file_path(file_path, root)
        except ProjectRootError as exc:
            return None, {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}
        except PathOutsideRootError as exc:
            return None, {"error": "PATH_OUTSIDE_ROOT", "message": str(exc)}
        ctx = _get_context()
        if err := _check_file_project(root, ctx):
            return None, err
        if project_root is not None and ctx.project_root is not None:
            try:
                explicit = _resolve_explicit_project_root(project_root)
            except ProjectRootError as exc:
                return None, {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}
            if err := _check_file_project(explicit, ctx):
                return None, err
        return (ctx, root, Path(file_path), canonical), None

    explicit_root: Path | None = None
    if project_root is not None:
        try:
            explicit_root = _resolve_explicit_project_root(project_root)
        except ProjectRootError as exc:
            return None, {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}

    is_abs = Path(file_path).is_absolute()
    default_root: Path | None = None
    if is_abs:
        path_obj = Path(file_path)
    elif explicit_root is not None:
        path_obj = _anchor_relative_path(file_path, explicit_root)
    else:
        default_root, err = _resolve_default_multi_repo_root()
        if err is not None:
            return None, err
        assert default_root is not None
        path_obj = _anchor_relative_path(file_path, default_root)

    if err := _check_hgp_dir(str(path_obj)):
        return None, err

    pinned_root = explicit_root if explicit_root is not None else default_root
    if not is_abs:
        assert pinned_root is not None
        try:
            canonical = canonical_file_path(path_obj, pinned_root)
        except PathOutsideRootError as exc:
            return None, {"error": "PATH_OUTSIDE_ROOT", "message": str(exc)}
        expected_git = _expected_git_owner(pinned_root)
        parent_git = _expected_git_owner(path_obj.parent)
        target_git = _expected_git_owner(Path(canonical).parent)
        if parent_git != expected_git or target_git != expected_git:
            owner = target_git if target_git != expected_git else parent_git
            return None, {
                "error": "CROSS_REPO_OPERATION",
                "message": (
                    f"File belongs to project {owner or Path(canonical).parent} "
                    f"but project_root is {pinned_root}."
                ),
            }
        root = pinned_root
    elif explicit_root is not None:
        expected_git = _expected_git_owner(explicit_root)
        parent_git = _expected_git_owner(path_obj.parent)
        target_git = _expected_git_owner(path_obj.resolve().parent)
        if (parent_git is not None and parent_git != expected_git) or (
            target_git is not None and target_git != expected_git
        ):
            owner = target_git if (target_git is not None and target_git != expected_git) else parent_git
            return None, {
                "error": "CROSS_REPO_OPERATION",
                "message": f"File belongs to project {owner} but project_root is {explicit_root}.",
            }
        root = explicit_root
        try:
            canonical = canonical_file_path(path_obj, root)
        except PathOutsideRootError as exc:
            return None, {"error": "PATH_OUTSIDE_ROOT", "message": str(exc)}
    else:
        resolved_root = _resolve_abs_file_root(path_obj)
        if resolved_root is None:
            return None, {
                "error": "PROJECT_ROOT_NOT_FOUND",
                "message": f"No .git directory found above {path_obj.parent}. Pass project_root explicitly.",
            }
        root = resolved_root
        try:
            canonical = canonical_file_path(path_obj, root)
        except PathOutsideRootError as exc:
            return None, {"error": "PATH_OUTSIDE_ROOT", "message": str(exc)}
        expected_git = _expected_git_owner(root)
        target_git = _expected_git_owner(Path(canonical).parent)
        if target_git != expected_git:
            return None, {
                "error": "CROSS_REPO_OPERATION",
                "message": f"File belongs to project {target_git} but resolved root is {root}.",
            }

    if (early := _check_mode(mutation=mutation, project_root=root)) is not None:
        return None, early
    ctx = _get_context(root)
    return (ctx, root, path_obj, canonical), None


# ── MCP Tools ───────────────────────────────────────────────

@mcp.tool()
def hgp_create_operation(
    op_type: str,
    agent_id: str,
    parent_op_ids: list[str] | None = None,
    invalidates_op_ids: list[str] | None = None,
    payload: str | None = None,
    mime_type: str | None = None,
    lease_id: str | None = None,
    chain_hash: str | None = None,
    subgraph_root_op_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    evidence_refs: list[dict[str, Any]] | None = None,
    verbose: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Create a new operation in the causal history DAG."""
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    if op_type not in _VALID_OP_TYPES:
        return {"error": "INVALID_OP_TYPE", "message": f"op_type must be one of {sorted(_VALID_OP_TYPES)}"}

    # Validate evidence_refs early (before any DB work) to fail fast on bad input
    parsed_refs: list[EvidenceRef] = []
    if evidence_refs:
        if len(evidence_refs) > _MAX_EVIDENCE_REFS:
            return {"error": "TOO_MANY_EVIDENCE_REFS", "message": f"max {_MAX_EVIDENCE_REFS} evidence refs per operation"}  # noqa: E501
        try:
            parsed_refs = [EvidenceRef.model_validate(r) for r in evidence_refs]
        except ValidationError as exc:
            return {"error": "INVALID_EVIDENCE_REF", "message": str(exc)}

    db = ctx.db
    cas = ctx.cas

    # Validate parents exist
    for pid in (parent_op_ids or []):
        if not db.get_operation(pid):
            return {"error": "PARENT_NOT_FOUND", "message": f"Parent operation not found: {pid}"}

    # Validate invalidation targets exist
    for inv_id in (invalidates_op_ids or []):
        if not db.get_operation(inv_id):
            return {"error": "INVALIDATION_TARGET_NOT_FOUND", "message": f"Invalidation target not found: {inv_id}"}

    root_op_id = subgraph_root_op_id or (parent_op_ids[0] if parent_op_ids else None)

    # Phase 1: Pre-flight chain_hash check (advisory)
    if chain_hash and root_op_id:
        current = compute_chain_hash(db, root_op_id)
        if current != chain_hash:
            return {"error": "CHAIN_STALE", "message": f"CHAIN_STALE: expected {chain_hash}, got {current}"}

    # Phase 2: Write blob to CAS (idempotent, outside transaction)
    object_hash: str | None = None
    if payload:
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception:
            return {"error": "INVALID_PAYLOAD", "message": "payload is not valid base64"}
        try:
            object_hash = cas.store(raw)
        except PayloadTooLargeError as exc:
            return {"error": "PAYLOAD_TOO_LARGE", "message": str(exc)}
        except BlobWriteError as exc:
            return {"error": "BLOB_WRITE_ERROR", "message": str(exc)}

    # Phase 3: Atomic DB commit (BEGIN IMMEDIATE)
    op_id = str(uuid.uuid4())
    db.begin_immediate()
    try:
        # Re-validate under write lock (closes TOCTOU)
        if chain_hash and root_op_id:
            current = compute_chain_hash(db, root_op_id)
            if current != chain_hash:
                db.rollback()
                return {  # noqa: E501
                    "error": "CHAIN_STALE",
                    "message": f"CHAIN_STALE (under lock): expected {chain_hash}, got {current}",
                }

        seq = db.next_commit_seq()
        db.insert_operation(
            op_id=op_id,
            op_type=op_type,
            agent_id=agent_id,
            commit_seq=seq,
            chain_hash="sha256:pending",
            object_hash=object_hash,
            metadata=json.dumps(tagged) if (tagged := _with_checkout_meta(metadata, ctx)) else None,
            mime_type=mime_type,
        )

        for pid in (parent_op_ids or []):
            db.insert_edge(op_id, pid, "causal")

        for inv_id in (invalidates_op_ids or []):
            db.insert_edge(op_id, inv_id, "invalidates")
            db.update_operation_status(inv_id, "INVALIDATED")

        if parsed_refs:
            try:
                db.insert_evidence(op_id, parsed_refs)
            except ValueError as exc:
                db.rollback()
                return {"error": "INVALID_EVIDENCE_REF", "message": str(exc)}
            except sqlite3.IntegrityError:
                db.rollback()
                # Do not expose column names from the raw IntegrityError message.
                return {"error": "DUPLICATE_EVIDENCE_REF", "message": "Evidence link already exists"}

        # Compute final chain_hash AFTER all edges are inserted
        new_root = subgraph_root_op_id or op_id
        final_chain_hash = compute_chain_hash(db, new_root)
        db.update_chain_hash(op_id, final_chain_hash)

        if lease_id:
            lease_root_id = db.get_active_lease_root(lease_id)
            db.release_active_lease(lease_id)
            if lease_root_id:
                if db.count_active_leases_for_root(lease_root_id) == 0:
                    db.set_memory_tier(lease_root_id, "long_term")

        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception as rb_exc:
            _log.error("ROLLBACK failed after transaction error: %s", rb_exc)
        raise

    result: dict[str, Any] = {
        "op_id": op_id,
        "status": "COMPLETED",
        "commit_seq": seq,
        "object_hash": object_hash,
        "chain_hash": final_chain_hash,
    }
    if not verbose:
        result.pop("object_hash", None)
        result.pop("chain_hash", None)
    return result


_SUMMARY_FIELDS = {"op_id", "op_type", "status", "commit_seq", "agent_id", "memory_tier"}
_STUB_FIELDS = {"op_id", "op_type", "memory_tier"}


def _project(op: dict[str, Any], tier: str) -> dict[str, Any]:
    if tier == "short_term":
        return {k: v for k, v in op.items() if k != "depth"}
    if tier == "long_term":
        return {k: v for k, v in op.items() if k in _SUMMARY_FIELDS}
    return {k: v for k, v in op.items() if k in _STUB_FIELDS}


def _record_access_with_decay(db: Database, ops: list[dict[str, Any]]) -> None:
    """Best-effort depth-based access recording. Uses CTE depth column.

    Called in autocommit mode (no open transaction). record_access() UPDATEs
    auto-commit per-statement; the db.commit() call here is a documented no-op
    retained for symmetry in case the calling context ever opens a transaction.
    db.rollback() is likewise a no-op in autocommit mode but guards the case
    where an explicit transaction is somehow open.
    """
    DECAY = [1.0, 0.7, 0.4, 0.1]
    try:
        for op in ops:
            depth = int(op.get("depth", 0))
            weight = DECAY[min(depth, len(DECAY) - 1)]
            db.record_access(op["op_id"], weight)
        db.commit()
    except sqlite3.Error as exc:
        _log.debug("access recording skipped (lock contention or transient error): %s", exc)
        try:
            db.rollback()
        except Exception as rb_exc:
            _log.debug("rollback in _record_access_with_decay failed: %s", rb_exc)
    except Exception:
        _log.error("Unexpected error in _record_access_with_decay", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass


@mcp.tool()
def hgp_query_operations(
    op_id: str | None = None,
    agent_id: str | None = None,
    op_type: str | None = None,
    status: str | None = None,
    since_commit_seq: int | None = None,
    include_inactive: bool = False,
    limit: int = 100,
    file_path: str | None = None,
    scope: str = "repo",
    project_root: str | None = None,
) -> dict[str, Any]:
    """Query operations with optional filters.

    By default excludes inactive-tier ops; pass include_inactive=True to include them.
    scope="repo" (default) returns ops from every linked worktree of the repository
    (one shared history); scope="checkout" narrows to ops recorded from the active
    checkout. Ignored when op_id or file_path is given.
    """
    ctx, early = _resolve_tool_context(mutation=False, project_root=project_root, file_path=file_path)
    if early is not None:
        return early
    assert ctx is not None
    if status is not None and status not in _VALID_STATUSES:
        return {"error": "INVALID_STATUS", "message": f"status must be one of {sorted(_VALID_STATUSES)}"}
    if scope not in _VALID_QUERY_SCOPES:
        return {"error": "INVALID_SCOPE", "message": f"scope must be one of {sorted(_VALID_QUERY_SCOPES)}"}
    limit = max(1, min(limit, _MAX_QUERY_LIMIT))

    db = ctx.db
    if op_id:
        op = db.get_operation(op_id)
        if op:
            try:
                db.record_access(op_id)
                db.commit()
            except sqlite3.Error as exc:
                _log.debug("access recording skipped in hgp_query_operations op_id=%r: %s", op_id, exc)
                try:
                    db.rollback()
                except Exception:
                    pass
        return {"operations": _present_ops([op] if op else [], ctx)}
    # Canonicalize file_path filter so it matches stored file keys
    canonical_fp = file_path
    if file_path is not None:
        if not _is_multi_repo():
            try:
                anchored = Path(file_path)
                root = find_project_root(anchored.parent)
                if err := _check_history_project(root, ctx):
                    return err
                canonical_fp = _file_key(canonical_file_path(anchored, root), root, ctx)
            except (ProjectRootError, PathOutsideRootError) as exc:
                _log.debug("hgp_query_operations: file_path canonicalization failed, using raw path: %s", exc)
                # Results may be empty or incomplete if raw path doesn't match stored canonical paths
        else:
            resolved_key = _resolve_multi_repo_history_key(file_path, ctx)
            if isinstance(resolved_key, dict):
                return resolved_key
            _, canonical_fp = resolved_key
    # A file path already pins the checkout; global mode has no checkout to scope to.
    scope_checkout = scope == "checkout" and file_path is None and isinstance(ctx.project_root, Path)
    linked_root = _linked_checkout_root(ctx) if scope_checkout else None
    ops = db.query_operations(
        status=status, agent_id=agent_id, op_type=op_type,
        since_commit_seq=since_commit_seq,
        include_inactive=include_inactive, limit=limit,
        file_path=canonical_fp,
        scope_checkout=scope_checkout,
        checkout_root=str(linked_root) if linked_root else None,
        checkout_id=ctx.reconciler.checkout_id,
    )
    return {"operations": _present_ops(ops, ctx)}


@mcp.tool()
def hgp_file_history(
    file_path: str,
    limit: int = 50,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Return operations recorded for a given file_path, most recent first."""
    limit = max(1, min(limit, _MAX_QUERY_LIMIT))
    if not _is_multi_repo():
        if (early := _check_mode(mutation=False)) is not None:
            return early
        ctx = _get_context()
        if project_root is not None and ctx.project_root is not None:
            try:
                explicit = _resolve_explicit_project_root(project_root)
            except ProjectRootError as exc:
                return {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}
            if err := _check_history_project(explicit, ctx):
                return err
        db = ctx.db
        # Canonicalize query path and map it to the stored (repo-relative) file key, so
        # history recorded from any linked worktree of the repository is returned.
        try:
            root = find_project_root(Path(file_path).parent)
            if err := _check_history_project(root, ctx):
                return err
            query_path = canonical_file_path(file_path, root)
            key = _file_key(query_path, root, ctx)
        except (ProjectRootError, PathOutsideRootError):
            # Fall back to raw path for queries outside a project root (returns empty)
            query_path = key = file_path
        rows = db.get_ops_by_file_path(key, limit=limit)
        ops = [dict(r) for r in rows]
        # Use depth-based decay: most recent op (index 0) gets full weight, older ops decay.
        _record_access_with_decay(db, [dict(op, depth=i) for i, op in enumerate(ops)])
        return {"file_path": query_path, "operations": _present_ops(ops, ctx)}

    target_root: Path | None
    if project_root is not None:
        try:
            target_root = _resolve_explicit_project_root(project_root)
        except ProjectRootError as exc:
            return {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}
    elif Path(file_path).is_absolute():
        abs_path = Path(file_path)
        target_root = _resolve_abs_file_root(abs_path)
        if target_root is None:
            return {
                "error": "PROJECT_ROOT_NOT_FOUND",
                "message": (
                    f"No .git directory found above {abs_path.parent} and no default "
                    "project root could be inferred. Pass project_root explicitly."
                ),
            }
    else:
        target_root, err = _resolve_default_multi_repo_root()
        if err is not None:
            return err

    assert target_root is not None
    if (early := _check_mode(mutation=False, project_root=target_root)) is not None:
        return early
    ctx = _get_context(target_root)
    resolved_key = _resolve_multi_repo_history_key(file_path, ctx)
    if isinstance(resolved_key, dict):
        return resolved_key
    query_path, key = resolved_key

    db = ctx.db
    rows = db.get_ops_by_file_path(key, limit=limit)
    ops = [dict(r) for r in rows]
    _record_access_with_decay(db, [dict(op, depth=i) for i, op in enumerate(ops)])
    return {"file_path": query_path, "operations": _present_ops(ops, ctx)}


@mcp.tool()
def hgp_query_subgraph(
    root_op_id: str,
    direction: str = "ancestors",
    max_depth: int = 50,
    include_invalidated: bool = False,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Traverse the causal subgraph from root_op_id."""
    ctx, early = _resolve_tool_context(mutation=False, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    max_depth = max(1, min(max_depth, _MAX_SUBGRAPH_DEPTH))
    db = ctx.db
    # Use a single deferred transaction so chain_hash and ops come from the same snapshot.
    db.begin_deferred()
    try:
        chain_hash = compute_chain_hash(db, root_op_id)
        if direction == "ancestors":
            ops = get_ancestors(db, root_op_id, max_depth=max_depth)
        else:
            ops = get_descendants(db, root_op_id, max_depth=max_depth)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if not include_invalidated:
        ops = [o for o in ops if o["status"] != "INVALIDATED"]
    projected = [_project(op, op.get("memory_tier", "long_term")) for op in ops]
    _record_access_with_decay(db, ops)
    return {"root_op_id": root_op_id, "chain_hash": chain_hash, "operations": _present_ops(projected, ctx)}


@mcp.tool()
def hgp_acquire_lease(
    agent_id: str,
    subgraph_root_op_id: str,
    ttl_seconds: int = 300,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Acquire a lease on a subgraph for optimistic concurrency."""
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    db = ctx.db
    lease_mgr = ctx.lease_mgr
    lease = lease_mgr.acquire(agent_id, subgraph_root_op_id, min(ttl_seconds, _MAX_TTL_SECONDS))
    response: dict[str, Any] = {
        "lease_id": lease.lease_id,
        "chain_hash": lease.chain_hash,
        "expires_at": lease.expires_at.isoformat(),
    }
    try:
        db.set_memory_tier(subgraph_root_op_id, "short_term")
        db.commit()
    except sqlite3.Error as exc:
        _log.error(
            "hgp_acquire_lease: memory tier update failed for lease %s: %s",
            lease.lease_id, exc,
        )
        response["warning"] = "memory tier could not be updated to short_term"
    return response


@mcp.tool()
def hgp_validate_lease(
    lease_id: str,
    extend: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Validate (PING) a lease token before LLM compute."""
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    return ctx.lease_mgr.validate(lease_id, extend=extend)


@mcp.tool()
def hgp_release_lease(
    lease_id: str,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Release a lease token explicitly."""
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    db = ctx.db
    lease_mgr = ctx.lease_mgr
    root_op_id = db.get_lease_root(lease_id)
    lease_mgr.release(lease_id)
    if root_op_id:
        if db.count_active_leases_for_root(root_op_id) == 0:
            db.set_memory_tier(root_op_id, "long_term")
            db.commit()
    return {"released": True, "lease_id": lease_id}


@mcp.tool()
def hgp_set_memory_tier(
    op_id: str,
    tier: str,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Explicitly set the memory tier of an operation."""
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    valid = {"short_term", "long_term", "inactive"}
    if tier not in valid:
        return {"error": "INVALID_TIER", "valid_tiers": sorted(valid)}
    db = ctx.db
    found = db.set_memory_tier(op_id, tier)
    db.commit()
    if not found:
        return {"error": "OP_NOT_FOUND", "op_id": op_id}
    return {"op_id": op_id, "tier": tier}


@mcp.tool()
def hgp_get_artifact(
    object_hash: str,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Retrieve blob content from CAS by hash."""
    ctx, early = _resolve_tool_context(mutation=False, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    data = ctx.cas.read(object_hash)
    if data is None:
        return {"error": "NOT_FOUND", "object_hash": object_hash}
    return {
        "object_hash": object_hash,
        "size": len(data),
        "content": base64.b64encode(data).decode(),
    }


@mcp.tool()
def hgp_anchor_git(
    op_id: str,
    git_commit_sha: str,
    repository: str | None = None,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Link an HGP operation to a Git commit SHA."""
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    db = ctx.db
    if not _GIT_SHA_RE.fullmatch(git_commit_sha):
        return {"error": "INVALID_SHA", "message": "git_commit_sha must be 40 lowercase hex chars"}
    if not db.get_operation(op_id):
        return {"error": "OP_NOT_FOUND", "message": f"Operation not found: {op_id!r}"}
    try:
        db.insert_git_anchor(op_id, git_commit_sha, repository)
        db.commit()
    except sqlite3.Error as exc:
        _log.error("DB error in hgp_anchor_git op_id=%r: %s", op_id, exc, exc_info=True)
        return {"error": "DB_ERROR", "message": "Internal database error"}
    return {"anchored": True, "op_id": op_id, "git_commit_sha": git_commit_sha}


_CONTEXT_FILE_TTL_SECONDS = 86400  # 24 hours


def _context_file_path(hgp_dir: Path, session_id: str) -> Path:
    return hgp_dir / f"context-{session_id}.json"


def _hgp_dir_from_ctx(ctx: HGPContext) -> Path:
    if isinstance(ctx.storage_root, Path):
        return ctx.storage_root / ".hgp"
    if ctx.project_root is not None:
        return ctx.project_root / ".hgp"
    return Path.home() / ".hgp"


@mcp.tool()
def hgp_set_context(
    root_op_id: str,
    agent_id: str,
    session_id: str,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Store a session root op so SubagentStart hooks can propagate it to subagents.

    Writes .hgp/context-{session_id}.json.  Safe under concurrent sessions —
    each session writes its own file.
    """
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    if not ctx.db.get_operation(root_op_id):
        return {"error": "OP_NOT_FOUND", "message": f"root_op_id not found: {root_op_id!r}"}
    hgp_dir = _hgp_dir_from_ctx(ctx)
    data = {
        "root_op_id": root_op_id,
        "agent_id": agent_id,
        "session_id": session_id,
        "set_at": time.time(),
    }
    path = _context_file_path(hgp_dir, session_id)
    path.write_text(json.dumps(data), encoding="utf-8")
    return {"status": "ok", "root_op_id": root_op_id, "session_id": session_id}


@mcp.tool()
def hgp_get_context(
    session_id: str,
    consume_summaries: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Read the session root op and any pending subagent summaries.

    Returns {root_op_id, agent_id, age_seconds, subagent_summaries} or
    {status: "no_context"}.  When consume_summaries=True (default), summary
    files are deleted after reading so they are not returned twice.
    """
    ctx, early = _resolve_tool_context(mutation=False, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    hgp_dir = _hgp_dir_from_ctx(ctx)
    path = _context_file_path(hgp_dir, session_id)
    if not path.exists():
        return {"status": "no_context"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"error": "READ_ERROR", "message": str(exc)}
    age = time.time() - data.get("set_at", 0)

    summaries: list[dict[str, Any]] = []
    # .hgp/ may be shared by several worktrees/sessions: the glob alone would also
    # match a session id that merely starts with this one ("s1" vs "s1-x").
    own_summary = re.compile(rf"subagent-summary-{re.escape(session_id)}-\d+-[0-9a-f]{{8}}\.json")
    for p in sorted(hgp_dir.glob(f"subagent-summary-{session_id}-*.json")):
        if not own_summary.fullmatch(p.name):
            continue
        try:
            summaries.append(json.loads(p.read_text(encoding="utf-8")))
            if consume_summaries:
                p.unlink(missing_ok=True)
        except (OSError, json.JSONDecodeError):
            pass

    result: dict[str, Any] = {
        "root_op_id": data["root_op_id"],
        "agent_id": data.get("agent_id", ""),
        "session_id": session_id,
        "age_seconds": int(age),
    }
    if summaries:
        result["subagent_summaries"] = summaries
    return result


@mcp.tool()
def hgp_reconcile(
    dry_run: bool = False,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Run crash recovery reconciler; also removes stale session context files (>24 h)."""
    ctx, early = _resolve_tool_context(mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    reconciler = ctx.reconciler
    report = reconciler.reconcile(dry_run=dry_run)

    # Clean up stale context-{session_id}.json files
    hgp_dir = _hgp_dir_from_ctx(ctx)
    now = time.time()
    removed: list[str] = []
    for p in hgp_dir.glob("context-*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            age = now - data.get("set_at", 0)
            if age > _CONTEXT_FILE_TTL_SECONDS:
                if not dry_run:
                    p.unlink(missing_ok=True)
                removed.append(p.name)
        except (OSError, json.JSONDecodeError):
            pass

    # Clean up stale subagent-summary-*.json files (same TTL)
    for p in hgp_dir.glob("subagent-summary-*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            age = now - data.get("completed_at", 0)
            if age > _CONTEXT_FILE_TTL_SECONDS:
                if not dry_run:
                    p.unlink(missing_ok=True)
                removed.append(p.name)
        except (OSError, json.JSONDecodeError):
            pass

    result = report.model_dump()
    if removed:
        result["stale_context_files_removed"] = removed
    return result


@mcp.tool()
def hgp_get_evidence(
    op_id: str,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Return all operations that op_id cited as evidence."""
    ctx, early = _resolve_tool_context(mutation=False, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    db = ctx.db
    try:
        if not db.get_operation(op_id):
            return {"error": "OP_NOT_FOUND", "message": f"Operation not found: {op_id!r}"}
        return {"op_id": op_id, "evidence": db.get_evidence(op_id)}
    except sqlite3.Error as exc:
        _log.error("DB error in hgp_get_evidence op_id=%r: %s", op_id, exc, exc_info=True)
        return {"error": "DB_ERROR", "message": "Internal database error"}


@mcp.tool()
def hgp_get_citing_ops(
    op_id: str,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Return all operations that cited op_id as evidence (reverse direction)."""
    ctx, early = _resolve_tool_context(mutation=False, project_root=project_root)
    if early is not None:
        return early
    assert ctx is not None
    db = ctx.db
    try:
        if not db.get_operation(op_id):
            return {"error": "OP_NOT_FOUND", "message": f"Operation not found: {op_id!r}"}
        return {"op_id": op_id, "citing_ops": db.get_citing_ops(op_id)}
    except sqlite3.Error as exc:
        _log.error("DB error in hgp_get_citing_ops op_id=%r: %s", op_id, exc, exc_info=True)
        return {"error": "DB_ERROR", "message": "Internal database error"}


def _record_file_op(
    file_path: str,
    content_bytes: bytes,
    agent_id: str,
    reason: str,
    parent_op_ids: list[str] | None,
    evidence_refs: list[dict[str, Any]] | None,
    initial_status: str = "PENDING",
    ctx: HGPContext | None = None,
) -> dict[str, Any]:
    """Store content in CAS and insert an artifact operation. Returns {op_id}.

    When initial_status='PENDING' the caller is responsible for calling
    db.finalize_operation(op_id) after the filesystem side effect succeeds.
    """
    parsed_refs: list[EvidenceRef] = []
    if evidence_refs:
        if len(evidence_refs) > _MAX_EVIDENCE_REFS:
            return {"error": "TOO_MANY_EVIDENCE_REFS", "message": f"max {_MAX_EVIDENCE_REFS} evidence refs per operation"}  # noqa: E501
        try:
            parsed_refs = [EvidenceRef.model_validate(r) for r in evidence_refs]
        except ValidationError as exc:
            return {"error": "INVALID_EVIDENCE_REF", "message": str(exc)}

    ctx = ctx if ctx is not None else _get_context()
    db = ctx.db
    cas = ctx.cas

    try:
        object_hash = cas.store(content_bytes)
    except PayloadTooLargeError as exc:
        return {"error": "PAYLOAD_TOO_LARGE", "message": str(exc)}
    except BlobWriteError as exc:
        return {"error": "BLOB_WRITE_ERROR", "message": str(exc)}
    op_id = str(uuid.uuid4())
    metadata = json.dumps(_with_checkout_meta({"reason": reason}, ctx))

    db.begin_immediate()
    try:
        seq = db.next_commit_seq()
        db.insert_operation(
            op_id=op_id,
            op_type="artifact",
            agent_id=agent_id,
            commit_seq=seq,
            chain_hash="sha256:pending",
            object_hash=object_hash,
            metadata=metadata,
            file_path=file_path,
            status=initial_status,
        )
        for pid in (parent_op_ids or []):
            db.insert_edge(op_id, pid, "causal")
        if parsed_refs:
            try:
                db.insert_evidence(op_id, parsed_refs)
            except ValueError as exc:
                db.rollback()
                return {"error": "INVALID_EVIDENCE_REF", "message": str(exc)}
            except sqlite3.IntegrityError:
                db.rollback()
                return {"error": "DUPLICATE_EVIDENCE_REF", "message": "Evidence link already exists"}
        final_hash = compute_chain_hash(db, op_id)
        db.update_chain_hash(op_id, final_hash)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception as rb_exc:
            _log.error("_record_file_op: ROLLBACK failed op_id=%s: %s", op_id, rb_exc)
        raise

    return {
        "op_id": op_id,
        "status": initial_status,
        "commit_seq": seq,
        "object_hash": object_hash,
        "chain_hash": final_hash,
    }


@mcp.tool()
def hgp_write_file(
    file_path: str,
    content: str,
    agent_id: str,
    reason: str | None = None,
    parent_op_ids: list[str] | None = None,
    evidence_refs: list[dict[str, Any]] | None = None,
    verbose: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Write (create or overwrite) a file and record it as an artifact operation."""
    resolved, early = _resolve_file_tool(file_path, mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert resolved is not None
    ctx, root, path, canonical = resolved

    path.parent.mkdir(parents=True, exist_ok=True)
    effective_reason = reason or f"CREATE {canonical}"
    result = _record_file_op(
        file_path=_file_key(canonical, root, ctx),
        content_bytes=content.encode("utf-8"),
        agent_id=agent_id,
        reason=effective_reason,
        parent_op_ids=parent_op_ids,
        evidence_refs=evidence_refs,
        initial_status="PENDING",
        ctx=ctx,
    )
    if "error" in result:
        return result
    try:
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        _log.warning(
            "hgp_write_file filesystem write failed op_id=%s path=%r; "
            "PENDING op will be triaged by reconciler: %s",
            result["op_id"], str(path), exc,
        )
        return {"error": "FILESYSTEM_ERROR", "message": str(exc), "op_id": result["op_id"]}
    try:
        ctx.db.finalize_operation(result["op_id"])
    except Exception as exc:
        return {"error": "DB_FINALIZE_ERROR", "message": str(exc), "op_id": result["op_id"]}
    result["status"] = "COMPLETED"
    if not verbose:
        result.pop("object_hash", None)
        result.pop("chain_hash", None)
    return result


@mcp.tool()
def hgp_append_file(
    file_path: str,
    content: str,
    agent_id: str,
    reason: str | None = None,
    parent_op_ids: list[str] | None = None,
    evidence_refs: list[dict[str, Any]] | None = None,
    verbose: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Append content to a file (creates it if absent) and record as artifact."""
    resolved, early = _resolve_file_tool(file_path, mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert resolved is not None
    ctx, root, path, canonical = resolved

    # Compute post-append content in memory (no filesystem side effect yet)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    combined = existing + content
    effective_reason = reason or f"APPEND {canonical}"
    result = _record_file_op(
        file_path=_file_key(canonical, root, ctx),
        content_bytes=combined.encode("utf-8"),
        agent_id=agent_id,
        reason=effective_reason,
        parent_op_ids=parent_op_ids,
        evidence_refs=evidence_refs,
        initial_status="PENDING",
        ctx=ctx,
    )
    if "error" in result:
        return result
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(content)
    except OSError as exc:
        _log.warning(
            "hgp_append_file filesystem write failed op_id=%s path=%r; "
            "PENDING op will be triaged by reconciler: %s",
            result["op_id"], str(path), exc,
        )
        return {"error": "FILESYSTEM_ERROR", "message": str(exc), "op_id": result["op_id"]}
    try:
        ctx.db.finalize_operation(result["op_id"])
    except Exception as exc:
        return {"error": "DB_FINALIZE_ERROR", "message": str(exc), "op_id": result["op_id"]}
    result["status"] = "COMPLETED"
    if not verbose:
        result.pop("object_hash", None)
        result.pop("chain_hash", None)
    return result


@mcp.tool()
def hgp_edit_file(
    file_path: str,
    old_string: str,
    new_string: str,
    agent_id: str,
    reason: str | None = None,
    parent_op_ids: list[str] | None = None,
    evidence_refs: list[dict[str, Any]] | None = None,
    verbose: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Replace the first (and only) occurrence of old_string with new_string."""
    resolved, early = _resolve_file_tool(file_path, mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert resolved is not None
    ctx, root, path, canonical = resolved

    if not path.exists():
        return {"error": "FILE_NOT_FOUND", "message": f"{file_path} does not exist"}

    original = path.read_text(encoding="utf-8")
    count = original.count(old_string)
    if count == 0:
        return {"error": "STRING_NOT_FOUND", "message": "old_string not found in file"}
    if count > 1:
        return {"error": "AMBIGUOUS_MATCH", "message": f"old_string found {count} times; must be unique"}

    updated = original.replace(old_string, new_string, 1)
    effective_reason = reason or f"MODIFY {canonical}"
    result = _record_file_op(
        file_path=_file_key(canonical, root, ctx),
        content_bytes=updated.encode("utf-8"),
        agent_id=agent_id,
        reason=effective_reason,
        parent_op_ids=parent_op_ids,
        evidence_refs=evidence_refs,
        initial_status="PENDING",
        ctx=ctx,
    )
    if "error" in result:
        return result
    try:
        path.write_text(updated, encoding="utf-8")
    except OSError as exc:
        _log.warning(
            "hgp_edit_file filesystem write failed op_id=%s path=%r; "
            "PENDING op will be triaged by reconciler: %s",
            result["op_id"], str(path), exc,
        )
        return {"error": "FILESYSTEM_ERROR", "message": str(exc), "op_id": result["op_id"]}
    try:
        ctx.db.finalize_operation(result["op_id"])
    except Exception as exc:
        return {"error": "DB_FINALIZE_ERROR", "message": str(exc), "op_id": result["op_id"]}
    result["status"] = "COMPLETED"
    if not verbose:
        result.pop("object_hash", None)
        result.pop("chain_hash", None)
    return result


@mcp.tool()
def hgp_delete_file(
    file_path: str,
    agent_id: str,
    previous_op_id: str | None = None,
    reason: str | None = None,
    verbose: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Delete a file and record an invalidation operation."""
    resolved, early = _resolve_file_tool(file_path, mutation=True, project_root=project_root)
    if early is not None:
        return early
    assert resolved is not None
    ctx, root, path, canonical = resolved

    if path.is_symlink():
        return {"error": "SYMLINK_NOT_SUPPORTED", "message": f"{file_path} is a symlink; HGP does not track symlinks"}
    if not path.exists():
        return {"error": "FILE_NOT_FOUND", "message": f"{file_path} does not exist"}

    db = ctx.db

    # Preflight: validate previous_op_id before any filesystem side effect
    if previous_op_id and not db.get_operation(previous_op_id):
        return {"error": "INVALID_PARENT_OP_ID", "message": f"previous_op_id not found: {previous_op_id}"}

    op_id = str(uuid.uuid4())
    effective_reason = reason or f"DELETE {canonical}"
    metadata = json.dumps(_with_checkout_meta({"reason": effective_reason}, ctx))

    db.begin_immediate()
    try:
        seq = db.next_commit_seq()
        db.insert_operation(
            op_id=op_id, op_type="invalidation", agent_id=agent_id,
            commit_seq=seq, chain_hash="sha256:pending",
            metadata=metadata, file_path=_file_key(canonical, root, ctx),
            status="PENDING",
        )
        if previous_op_id:
            # Edge records intent; status update deferred until after unlink() succeeds.
            db.insert_edge(op_id, previous_op_id, "invalidates")
        final_hash = compute_chain_hash(db, op_id)
        db.update_chain_hash(op_id, final_hash)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception as rb_exc:
            _log.error("ROLLBACK failed after transaction error: %s", rb_exc)
        raise

    try:
        path.unlink()
    except OSError as exc:
        return {"error": "FILESYSTEM_ERROR", "message": str(exc), "op_id": op_id}

    # Filesystem unlink succeeded — finalize all DB state in one atomic transaction.
    db.begin_immediate()
    try:
        if previous_op_id:
            db.update_operation_status(previous_op_id, "INVALIDATED")
        db.finalize_operation(op_id)
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rb_exc:
            _log.error("hgp_delete_file: ROLLBACK failed after finalize error op_id=%s: %s", op_id, rb_exc)
        return {"error": "DB_FINALIZE_ERROR", "message": str(exc), "op_id": op_id}
    result: dict[str, Any] = {
        "op_id": op_id,
        "status": "COMPLETED",
        "commit_seq": seq,
        "chain_hash": final_hash,
    }
    if not verbose:
        result.pop("chain_hash", None)
    return result


@mcp.tool()
def hgp_move_file(
    old_path: str,
    new_path: str,
    agent_id: str,
    previous_op_id: str | None = None,
    reason: str | None = None,
    evidence_refs: list[dict[str, Any]] | None = None,
    verbose: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Move/rename a file: invalidates old path op, creates new artifact op."""
    if not _is_multi_repo():
        if (early := _check_mode(mutation=True)) is not None:
            return early
        if err := _check_hgp_dir(old_path) or _check_hgp_dir(new_path):
            return err
        try:
            root = find_project_root(Path(old_path).parent)
            canonical_old = canonical_file_path(old_path, root)
            canonical_new = canonical_file_path(new_path, root)
        except ProjectRootError as e:
            return {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(e)}
        except PathOutsideRootError as e:
            return {"error": "PATH_OUTSIDE_ROOT", "message": str(e)}
        ctx = _get_context()
        if err := _check_file_project(root, ctx):
            return err
        if project_root is not None and ctx.project_root is not None:
            try:
                explicit = _resolve_explicit_project_root(project_root)
            except ProjectRootError as exc:
                return {"error": "PROJECT_ROOT_NOT_FOUND", "message": str(exc)}
            if err := _check_file_project(explicit, ctx):
                return err
        src = Path(old_path)
        dst = Path(new_path)
    else:
        if err := _check_hgp_dir(old_path) or _check_hgp_dir(new_path):
            return err
        resolved, early = _resolve_file_tool(old_path, mutation=True, project_root=project_root)
        if early is not None:
            return early
        assert resolved is not None
        ctx, root, src, canonical_old = resolved
        dst = Path(new_path) if Path(new_path).is_absolute() else _anchor_relative_path(new_path, root)
        if err := _check_hgp_dir(str(dst)):
            return err
        try:
            canonical_new = canonical_file_path(dst, root)
        except PathOutsideRootError as exc:
            return {"error": "PATH_OUTSIDE_ROOT", "message": str(exc)}
        expected_git = _expected_git_owner(root)
        new_parent_git = _expected_git_owner(dst.parent)
        new_target_git = _expected_git_owner(Path(canonical_new).parent)
        if new_parent_git != expected_git or new_target_git != expected_git:
            owner = new_target_git if new_target_git != expected_git else new_parent_git
            return {
                "error": "CROSS_REPO_OPERATION",
                "message": (
                    f"Destination belongs to project {owner or Path(canonical_new).parent} "
                    f"but source belongs to {root}."
                ),
            }

    if src.is_symlink():
        return {"error": "SYMLINK_NOT_SUPPORTED", "message": f"{old_path} is a symlink; HGP does not track symlinks"}
    if not src.exists():
        return {"error": "FILE_NOT_FOUND", "message": f"{old_path} does not exist"}

    effective_reason = reason or f"MOVE {canonical_old} → {canonical_new}"

    # Validate evidence_refs BEFORE any filesystem operation.
    parsed_refs: list[EvidenceRef] = []
    if evidence_refs:
        if len(evidence_refs) > _MAX_EVIDENCE_REFS:
            return {"error": "TOO_MANY_EVIDENCE_REFS", "message": f"max {_MAX_EVIDENCE_REFS} evidence refs per operation"}  # noqa: E501
        try:
            parsed_refs = [EvidenceRef.model_validate(r) for r in evidence_refs]
        except ValidationError as exc:
            return {"error": "INVALID_EVIDENCE_REF", "message": str(exc)}

    db = ctx.db
    cas = ctx.cas

    # Preflight: validate previous_op_id before any filesystem side effect
    if previous_op_id and not db.get_operation(previous_op_id):
        return {"error": "INVALID_PARENT_OP_ID", "message": f"previous_op_id not found: {previous_op_id}"}

    # Auto-resolve previous_op_id from DB if not supplied by caller
    resolved_previous_op_id = previous_op_id
    if resolved_previous_op_id is None:
        linked_root = _linked_checkout_root(ctx)
        latest = db.get_ops_by_file_path(
            _file_key(canonical_old, root, ctx), limit=1,
            scope_checkout=ctx.project_root is not None,
            checkout_root=str(linked_root) if linked_root else None,
            checkout_id=ctx.reconciler.checkout_id,
        )
        if latest:
            resolved_previous_op_id = dict(latest[0])["op_id"]

    dst.parent.mkdir(parents=True, exist_ok=True)
    content_bytes = src.read_bytes()
    try:
        object_hash = cas.store(content_bytes)
    except PayloadTooLargeError as exc:
        return {"error": "PAYLOAD_TOO_LARGE", "message": str(exc)}
    except BlobWriteError as exc:
        return {"error": "BLOB_WRITE_ERROR", "message": str(exc)}

    db.begin_immediate()
    try:
        # Insert invalidation op for old_path so hgp_file_history(old_path) records the move.
        inv_op_id = str(uuid.uuid4())
        inv_metadata = json.dumps(
            _with_checkout_meta({"reason": f"MOVE {canonical_old} → {canonical_new}"}, ctx)
        )
        db.insert_operation(
            op_id=inv_op_id, op_type="invalidation", agent_id=agent_id,
            commit_seq=db.next_commit_seq(), chain_hash="sha256:pending",
            metadata=inv_metadata, file_path=_file_key(canonical_old, root, ctx),
            status="PENDING",
        )
        if resolved_previous_op_id:
            # Edge records intent; status update deferred until after rename() succeeds.
            db.insert_edge(inv_op_id, resolved_previous_op_id, "invalidates")
        inv_hash = compute_chain_hash(db, inv_op_id)
        db.update_chain_hash(inv_op_id, inv_hash)

        # Insert artifact op for new_path, causally linked to the invalidation op.
        op_id = str(uuid.uuid4())
        metadata = json.dumps(_with_checkout_meta({"reason": effective_reason}, ctx))
        seq = db.next_commit_seq()
        db.insert_operation(
            op_id=op_id, op_type="artifact", agent_id=agent_id,
            commit_seq=seq, chain_hash="sha256:pending",
            object_hash=object_hash, metadata=metadata, file_path=_file_key(canonical_new, root, ctx),
            status="PENDING",
        )
        db.insert_edge(op_id, inv_op_id, "causal")
        if parsed_refs:
            try:
                db.insert_evidence(op_id, parsed_refs)
            except ValueError as exc:
                db.rollback()
                return {"error": "INVALID_EVIDENCE_REF", "message": str(exc)}
            except sqlite3.IntegrityError:
                db.rollback()
                return {"error": "DUPLICATE_EVIDENCE_REF", "message": "Evidence link already exists"}
        final_hash = compute_chain_hash(db, op_id)
        db.update_chain_hash(op_id, final_hash)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception as rb_exc:
            _log.error("ROLLBACK failed after transaction error: %s", rb_exc)
        raise

    # Filesystem rename happens AFTER DB commit; finalize both ops only on success.
    try:
        src.rename(dst)
    except OSError as exc:
        return {"error": "FILESYSTEM_ERROR", "message": str(exc), "op_id": op_id}

    # Rename succeeded — finalize all DB state in one atomic transaction.
    db.begin_immediate()
    try:
        if resolved_previous_op_id:
            db.update_operation_status(resolved_previous_op_id, "INVALIDATED")
        db.finalize_operation(inv_op_id)
        db.finalize_operation(op_id)
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rb_exc:
            _log.error("hgp_move_file: ROLLBACK failed after finalize error op_id=%s: %s", op_id, rb_exc)
        return {"error": "DB_FINALIZE_ERROR", "message": str(exc), "op_id": op_id}
    result = {
        "invalidation_op_id": inv_op_id,
        "op_id": op_id,
        "status": "COMPLETED",
        "commit_seq": seq,
        "object_hash": object_hash,
        "chain_hash": final_hash,
    }
    if not verbose:
        result.pop("object_hash", None)
        result.pop("chain_hash", None)
    return result


_VALID_MODES = {"on", "advisory", "off"}

_MODE_USAGE = (
    "usage: hgp mode [on|advisory|off]\n"
    "\n"
    "  (no args)   show current mode (default: on)\n"
    "  on          normal operation — all tools record to HGP\n"
    "  advisory    mutation tools return HGP_ADVISORY instead of recording\n"
    "  off         all tools return HGP_DISABLED\n"
)


def _read_mode(project_root: Path | None = None) -> str:
    """Return current HGP mode: 'on', 'advisory', or 'off'. Default: 'on'.

    Reads <storage_root>/.hgp/mode. Returns 'on' if absent or no project root.
    """
    if project_root is not None:
        if os.environ.get("HGP_GLOBAL_MODE"):
            return "on"
        try:
            storage_root = find_storage_root(project_root.resolve())
            mode_file = storage_root / ".hgp" / "mode"
            if mode_file.exists():
                val = mode_file.read_text().strip()
                return val if val in _VALID_MODES else "on"
        except Exception:
            pass
        return "on"

    try:
        ctx = _get_context()
        if ctx.project_root is None:
            return "on"
        hgp_root = ctx.storage_root if isinstance(ctx.storage_root, Path) else ctx.project_root
        mode_file = hgp_root / ".hgp" / "mode"
        if mode_file.exists():
            val = mode_file.read_text().strip()
            return val if val in _VALID_MODES else "on"
    except LegacyWorktreeHistoryError:
        raise
    except Exception:
        pass
    return "on"


def _check_initialized_for(project_root: Path) -> dict[str, Any] | None:
    """Return HGP_NOT_INITIALIZED unless HGP is enabled for ``project_root``."""
    key = project_root.resolve()
    with _context_lock:
        if key in _contexts:
            cached = _contexts[key]
            if _is_context_live(cached):
                return None
            _contexts.pop(key)
            cached.db.close()
    if os.environ.get("HGP_GLOBAL_MODE"):
        return None
    storage_root = find_storage_root(key)
    if (storage_root / ".hgp").is_dir() or (key / ".hgp").is_dir():
        return None
    return {
        "error": "HGP_NOT_INITIALIZED",
        "message": f"HGP is not enabled for {storage_root}. Run `hgp init` to enable it.",
    }


def _check_initialized() -> dict[str, Any] | None:
    """Return HGP_NOT_INITIALIZED unless HGP is enabled for the current checkout.

    HGP is opt-in: it is enabled when the storage `.hgp/` exists (created by
    `hgp init`). A bound repository context is valid only while its database
    is still at the bound path. Global mode always passes. A negative result is not cached, so `hgp init`
    takes effect on the next call.
    """
    global _ctx
    if _ctx is not None:
        if _is_context_live(_ctx):
            return None
        _ctx.db.close()
        _ctx = None
    if os.environ.get("HGP_GLOBAL_MODE"):
        return None
    try:
        root = find_project_root(Path.cwd())
    except ProjectRootError:
        root = Path.cwd()
    storage_root = find_storage_root(root)
    # A checkout-local legacy .hgp/ (a linked worktree's store from before storage
    # was shared) also counts, so upgrading does not strand that worktree.
    if (storage_root / ".hgp").is_dir() or (root / ".hgp").is_dir():
        return None
    return {
        "error": "HGP_NOT_INITIALIZED",
        "message": f"HGP is not enabled for {storage_root}. Run `hgp init` to enable it.",
    }


def _check_mode(mutation: bool = True, project_root: Path | None = None) -> dict[str, Any] | None:
    """Return an early-exit response if the current mode disables this call.

    mutation=True  → advisory mode blocks (HGP_ADVISORY), off mode blocks (HGP_DISABLED)
    mutation=False → advisory mode passes through, off mode blocks (HGP_DISABLED)

    Returns None if the call should proceed normally.
    """
    if project_root is None:
        if (not_initialized := _check_initialized()) is not None:
            return not_initialized
        mode = _read_mode()
    else:
        if (not_initialized := _check_initialized_for(project_root)) is not None:
            return not_initialized
        mode = _read_mode(project_root)
    if mode == "off":
        return {"status": "HGP_DISABLED", "message": "HGP is disabled. Run `hgp mode on` to resume."}
    if mode == "advisory" and mutation:
        return {"status": "HGP_ADVISORY", "message": "HGP is in advisory mode. Recording skipped."}
    if mutation:
        return _check_worktree_id(project_root)
    return None


def _check_worktree_id(project_root: Path | None = None) -> dict[str, Any] | None:
    """Refuse mutations in a linked worktree that has no HGP worktree ID.

    Without an ID its records would belong to no checkout (a reused path cannot
    prove ownership), so checkout history, pending recovery and move predecessors
    would silently miss them. Assignment is retried first: the cause may be fixed.
    """
    ctx = _get_context() if project_root is None else _get_context(project_root)
    linked = _linked_checkout_root(ctx)
    if linked is None or ctx.reconciler.checkout_id is not None:
        return None
    gitdir = find_linked_worktree_gitdir(linked)
    if gitdir is not None and (assigned := ensure_worktree_id(gitdir)) is not None:
        ctx.reconciler.checkout_id = assigned
        return None
    where = gitdir if gitdir is not None else linked
    return {
        "error": "WORKTREE_ID_UNAVAILABLE",
        "message": (
            f"HGP cannot assign an ID to this worktree in {where}, so its records would belong "
            f"to no checkout. Make {where} writable, or remove a damaged {where / WORKTREE_ID_FILE}, "
            "then retry. Read-only HGP tools still work."
        ),
    }


def _check_hgp_dir(file_path: str) -> dict[str, Any] | None:
    """Return an error if file_path is inside the .hgp/ internal directory.

    Agents must not write directly into .hgp/ — that directory is reserved for
    HGP internals (database, content store, mode file, etc.).
    """
    candidates: list[tuple[str, ...]] = [Path(os.path.normpath(file_path)).parts]
    try:
        candidates.append(Path(file_path).resolve().parts)
    except Exception:
        pass
    if any(part.casefold() == ".hgp" for parts in candidates for part in parts):
        return {
            "error": "HGP_INTERNAL_PATH",
            "message": (
                f"Writing to the .hgp/ directory is not allowed: {file_path}. "
                "The .hgp/ directory is reserved for HGP internals."
            ),
        }
    return None


def _mode(args: list[str]) -> None:
    """Read or set the HGP mode (on / advisory / off)."""
    import sys

    if len(args) > 1 or (args and args[0] not in _VALID_MODES):
        print(f"hgp mode: invalid argument: {' '.join(args)}", file=sys.stderr)
        print(_MODE_USAGE, file=sys.stderr)
        sys.exit(1)

    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp mode: no git repository found from current directory.\n"
            "Run this command from inside a git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    storage_root = find_storage_root(project_root)
    mode_file = storage_root / ".hgp" / "mode"

    if not args:
        if mode_file.exists():
            print(mode_file.read_text().strip())
        else:
            print("on")
        return

    new_mode = args[0]
    mode_file.parent.mkdir(parents=True, exist_ok=True)
    mode_file.write_text(new_mode)
    print(f"HGP mode set to: {new_mode}")


_INSTALL_HOOKS_USAGE = (
    "usage: hgp install-hooks [--claude] [--gemini]\n"
    "\n"
    "  (no flags)   install both Claude Code and Gemini CLI hooks\n"
    "  --claude     install Claude Code hooks only\n"
    "  --gemini     install Gemini CLI hooks only\n"
)

_VALID_INSTALL_FLAGS = {"--claude", "--gemini"}

_INSTALL_USAGE = (
    "usage: hgp install [--claude] [--gemini] [--codex] [--agy] [--local]\n"
    "\n"
    "  (no flags)   install for Claude Code, Gemini CLI, and Codex (global scope),\n"
    "               plus Antigravity CLI when `agy` is on PATH\n"
    "  --claude     Claude Code only\n"
    "  --gemini     Gemini CLI only\n"
    "  --codex      Codex only\n"
    "  --agy        Antigravity CLI (agy) only; global scope only\n"
    "  --local      project-local scope (default: global/user scope)\n"
)

_VALID_INSTALL_ARGS = {"--claude", "--gemini", "--codex", "--agy", "--local"}

_HGP_INSTRUCTIONS_BLOCK = """\
<!-- hgp-instructions-start -->
## HGP — History Graph Protocol

HGP is connected as an MCP server. Use HGP tools to record every significant
action and decision.

**Use HGP file tools instead of native file tools:**

| Native tool | HGP equivalent |
|-------------|----------------|
| Write / write_file | `hgp_write_file` |
| Edit / replace | `hgp_edit_file` |
| Bash append | `hgp_append_file` |

Record `hypothesis` operations for decisions, `artifact` for outputs,
`invalidation` when superseding prior work.

If an HGP tool returns `HGP_NOT_INITIALIZED`, HGP is not enabled for this
repository: skip HGP for the session, use native tools, and do not run
`hgp init` unless the user asks.

## Session Context (Subagent Support)

To propagate HGP context to spawned subagents, register a session root op at
the start of each session:

```
root = hgp_create_operation(op_type="hypothesis", agent_id="claude-code",
                            metadata={"description": "session root"})
hgp_set_context(root_op_id=root["op_id"], agent_id="claude-code",
                session_id="<session_id from SubagentStart/SubagentStop hook event>")
```

SubagentStart hooks will then inject the root op_id into every spawned
subagent's context automatically. Subagents should use
`parent_op_ids=[root_op_id]` for all `hgp_*` calls.

Antigravity (agy) has no SubagentStart event: use the conversation id from the
`[HGP] This conversation's id is ...` start-of-session message as `session_id`.
When HGP runs with `--multi-repo`, also pass the `project_root` path shown in
that message to non-file HGP tools (`hgp_create_operation`, `hgp_set_context`,
`hgp_query_operations`, etc.). A hook then puts both the root op and
`project_root` in front of every `invoke_subagent` prompt.
<!-- hgp-instructions-end -->"""


def _backup_modified_hook(src: Path, dest: Path) -> Path | None:
    """Back up an existing hook file that differs from the bundled one.

    Installing overwrites hook files in place; a locally customised hook (or
    one from an older HGP release) is kept as ``<name>.bak-<timestamp>``.
    Returns the backup path, or None when nothing needed saving.
    """
    import shutil
    import sys

    try:
        if not dest.is_file() or dest.read_bytes() == src.read_bytes():
            return None
        stamp = time.strftime("%Y%m%d%H%M%S")
        backup = dest.with_name(f"{dest.name}.bak-{stamp}")
        n = 1
        while backup.exists():
            backup = dest.with_name(f"{dest.name}.bak-{stamp}-{n}")
            n += 1
        shutil.copy2(dest, backup)
    except OSError as exc:
        print(f"  ! could not back up {dest}: {exc}", file=sys.stderr)
        return None
    print(f"  ! {dest} differed from the bundled hook; previous copy saved to {backup}", file=sys.stderr)
    if len(_hook_backups(dest.parent).get(dest.name, [])) > _HOOK_BACKUP_HINT_THRESHOLD:
        print(
            f"  ! {dest.parent} holds several backups of {dest.name}; "
            "run `hgp hook-backups --prune` to clean up",
            file=sys.stderr,
        )
    return backup


_HOOK_BACKUP_RE = re.compile(r"(?P<base>[A-Za-z0-9_]+\.py)\.bak-\d{14}(?:-\d+)?")
_HOOK_BACKUP_HINT_THRESHOLD = 3
_HOOK_CLIENT_DIRS = (".claude", ".gemini", ".codex")
_AGY_HOOKS_SUBDIR = Path(".gemini") / "config" / "hooks"  # agy: global only, beside its hooks.json


def _client_hook_dirs(base: Path) -> list[Path]:
    """Hook directories `hgp install` writes to under ``base`` (home or a project root)."""
    return [*(base / client / "hooks" for client in _HOOK_CLIENT_DIRS), base / _AGY_HOOKS_SUBDIR]


_HOOK_BACKUPS_USAGE = (
    "usage: hgp hook-backups [--local] [--prune [--keep N] [--dry-run]]\n"
    "\n"
    "  (no flags)   list hook backups (<hook>.py.bak-<timestamp>) made by hgp install\n"
    "  --local      project-local hook dirs (default: ~/.claude, ~/.gemini, ~/.codex)\n"
    "  --prune      delete older backups, keeping the newest N per hook file\n"
    "  --keep N     backups to keep per hook file with --prune (default: 1; 0 = all)\n"
    "  --dry-run    with --prune: show what would be deleted\n"
)


def _bundled_hook_names() -> set[str]:
    """File names hgp install writes into hook dirs (backups of others are left alone)."""
    import importlib.resources

    names = {"hgp_paths.py"}
    for pkg in ("claude", "gemini", "codex", "agy"):
        for item in importlib.resources.files(f"hgp.hooks.{pkg}").iterdir():
            if item.name.endswith(".py") and not item.name.startswith("__"):
                names.add(item.name)
    return names


def _hook_backups(hooks_dir: Path) -> dict[str, list[Path]]:
    """Return {hook file name: backups oldest→newest} for backups of bundled hooks."""
    if not hooks_dir.is_dir():
        return {}
    bundled = _bundled_hook_names()
    found: dict[str, list[Path]] = {}
    for p in hooks_dir.iterdir():
        m = _HOOK_BACKUP_RE.fullmatch(p.name)
        if m and m["base"] in bundled and p.is_file():
            found.setdefault(m["base"], []).append(p)

    def order(p: Path) -> tuple[str, int]:
        stamp, _, n = p.name.rpartition(".bak-")[2].partition("-")
        return stamp, int(n or 0)

    return {base: sorted(paths, key=order) for base, paths in sorted(found.items())}


def _hook_backups_cmd(args: list[str]) -> None:
    """List or prune hook backups created by `hgp install`."""
    import sys

    local = "--local" in args
    prune = "--prune" in args
    dry_run = "--dry-run" in args
    remaining = [a for a in args if a not in ("--local", "--prune", "--dry-run")]
    keep = 1
    if "--keep" in remaining:
        idx = remaining.index("--keep")
        try:
            keep = int(remaining[idx + 1])
            if keep < 0:
                raise ValueError
        except (IndexError, ValueError):
            print("hgp hook-backups: --keep requires a non-negative integer.", file=sys.stderr)
            sys.exit(1)
        remaining = remaining[:idx] + remaining[idx + 2:]
    if remaining or ((dry_run or "--keep" in args) and not prune):
        print(_HOOK_BACKUPS_USAGE, file=sys.stderr)
        sys.exit(1)

    if local:
        try:
            base_dir = find_project_root(Path.cwd())
        except ProjectRootError:
            print("hgp hook-backups --local: no git repository found from current directory.", file=sys.stderr)
            sys.exit(1)
    else:
        base_dir = Path.home()

    total = removed = 0
    for hooks_dir in _client_hook_dirs(base_dir):
        for paths in _hook_backups(hooks_dir).values():
            total += len(paths)
            doomed = paths[: max(len(paths) - keep, 0)] if prune else []
            for p in paths:
                mark = ("would delete" if dry_run else "deleted") if p in doomed else "kept"
                print(f"{p}  [{mark}]" if prune else str(p))
            for p in doomed:
                if not dry_run:
                    try:
                        p.unlink()
                    except OSError as exc:
                        print(f"hgp hook-backups: could not delete {p}: {exc}", file=sys.stderr)
                        continue
                removed += 1
    if total == 0:
        print("No hook backups found.")
    elif prune:
        verb = "Would delete" if dry_run else "Deleted"
        print(f"{verb} {removed} of {total} hook backup(s).")


def _install_hooks_files(pkg: str, dest_dir: Path) -> list[str]:
    """Copy hook .py files from hgp.hooks.<pkg> package to dest_dir.

    Returns list of installed file paths (relative to dest_dir parent if possible).
    """
    import importlib.resources
    import shutil

    dest_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    pkg_ref = importlib.resources.files(f"hgp.hooks.{pkg}")
    # hgp_paths.py is shared by all clients' hooks and loaded from beside them.
    shared = importlib.resources.files("hgp.hooks") / "hgp_paths.py"
    for item in [*pkg_ref.iterdir(), shared]:
        if item.name.endswith(".py") and not item.name.startswith("__"):
            dest = dest_dir / item.name
            with importlib.resources.as_file(item) as src:
                _backup_modified_hook(src, dest)
                if dest.exists():
                    dest.unlink()
                shutil.copy2(src, dest)
            installed.append(str(dest))
    return installed


def _without_hgp_hooks(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return hook entries with HGP's own hooks removed.

    Only the ``*_hgp.py`` hooks are dropped: a user hook grouped with one in the
    same entry (same matcher) is kept, and an entry left empty is removed.
    """
    kept: list[dict[str, Any]] = []
    for entry in entries:
        hooks = entry.get("hooks", [])
        others = [h for h in hooks if "_hgp.py" not in h.get("command", "")]
        if len(others) == len(hooks):
            kept.append(entry)
        elif others:
            kept.append({**entry, "hooks": others})
    return kept


def _update_hooks_settings(client: str, settings_path: Path, hooks_dir: Path, scope: str) -> None:
    """Merge HGP hook entries into a client settings.json file.

    scope: "global" → absolute paths in hook commands
           "local"  → relative paths (relative to project root, i.e. .claude/hooks/...)
    """
    import sys

    hook_specs: dict[str, list[dict[str, Any]]] = {}
    if client == "claude":
        def _cmd(name: str) -> str:
            p = hooks_dir / name
            return f"python3 {p}" if scope == "global" else f"python3 .claude/hooks/{name}"

        # Claude Code hooks: PreBash/PostBash were removed; Bash lifecycle is now
        # handled via PreToolUse/PostToolUse with matcher="Bash".
        hook_specs = {
            "PreToolUse": [
                {"matcher": "", "hooks": [{"type": "command", "command": _cmd("pre_tool_use_hgp.py")}]},
                {"matcher": "Bash", "hooks": [{"type": "command", "command": _cmd("pre_bash_hgp.py")}]},
            ],
            "PostToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": _cmd("post_bash_hgp.py")}]},
            ],
            "SubagentStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": _cmd("subagent_start_hgp.py")}]},
            ],
            "SubagentStop": [
                {"matcher": "", "hooks": [{"type": "command", "command": _cmd("subagent_stop_hgp.py")}]},
            ],
        }
    elif client == "gemini":
        def _gcmd(name: str) -> str:
            p = hooks_dir / name
            return f"python3 {p}" if scope == "global" else f"python3 .gemini/hooks/{name}"

        hook_specs = {
            "BeforeTool": [{"matcher": "", "hooks": [
                {"type": "command", "command": _gcmd("pre_tool_use_hgp.py")},
                {"type": "command", "command": _gcmd("pre_bash_hgp.py")},
            ]}],
            "AfterTool": [{"matcher": "", "hooks": [
                {"type": "command", "command": _gcmd("post_tool_use_hgp.py")},
                {"type": "command", "command": _gcmd("post_bash_hgp.py")},
            ]}],
        }
    elif client == "codex":
        def _xdcmd(name: str) -> str:
            p = hooks_dir / name
            return f"python3 {p}" if scope == "global" else f"python3 .codex/hooks/{name}"

        # Codex hooks.json format: list of hook entries per event name.
        # PreToolUse/PostToolUse currently fire for Bash only; apply_patch support
        # is a known Codex bug (github.com/openai/codex/issues/16732).
        hook_specs = {
            "PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": _xdcmd("pre_tool_use_hgp.py")}]}],
            "PostToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": _xdcmd("post_tool_use_hgp.py")}]}],
        }

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text())
        except json.JSONDecodeError as exc:
            print(f"  ✗ failed to parse {settings_path}: {exc}", file=sys.stderr)
            return

    existing_hooks = existing.get("hooks", {})

    # Remove HGP entries from deprecated event names (Claude Code removed PreBash/PostBash).
    # Warn if non-HGP custom entries remain — those are dead config that the user must migrate.
    _deprecated_event_map = {"PreBash": "PreToolUse", "PostBash": "PostToolUse"}
    if client == "claude":
        for deprecated, replacement in _deprecated_event_map.items():
            if deprecated in existing_hooks:
                cleaned = _without_hgp_hooks(existing_hooks[deprecated])
                if cleaned:
                    existing_hooks[deprecated] = cleaned
                    custom_cmds = [
                        h.get("command", "")
                        for e in cleaned
                        for h in e.get("hooks", [])
                        if h.get("command")
                    ]
                    cmds_str = ", ".join(custom_cmds) if custom_cmds else f"{len(cleaned)} entry/entries"
                    print(
                        f"  ⚠ deprecated Claude hook event \"{deprecated}\" has {len(cleaned)} custom "
                        f"entry/entries that Claude Code no longer fires — migrate manually to {replacement}:\n"
                        f"    {cmds_str}",
                        file=sys.stderr,
                    )
                else:
                    del existing_hooks[deprecated]

    if client == "gemini":
        # BeforeShell/AfterShell were never valid Gemini CLI event names; remove any
        # stale HGP entries that may have been written by earlier versions of hgp install.
        for invalid in ("BeforeShell", "AfterShell"):
            if invalid not in existing_hooks:
                continue
            cleaned = _without_hgp_hooks(existing_hooks[invalid])
            if cleaned:
                existing_hooks[invalid] = cleaned
            else:
                del existing_hooks[invalid]

    for event, hgp_entries in hook_specs.items():
        # Preserve non-HGP entries; replace HGP entries in place.
        non_hgp = _without_hgp_hooks(existing_hooks.get(event, []))
        existing_hooks[event] = non_hgp + hgp_entries
    existing["hooks"] = existing_hooks
    settings_path.write_text(json.dumps(existing, indent=2) + "\n")


_AGY_HOOK_MATCHER = (
    "write_to_file|replace_file_content|multi_replace_file_content|write_file|edit_file|run_command|invoke_subagent"
)


def _update_agy_hooks_json(path: Path, hooks_dir: Path) -> str:
    """Set HGP's named hook in agy's ``hooks.json``, leaving every other named hook alone.

    agy's ``hooks.json`` maps hook names to event configs and merges them, so only the
    top-level ``"hgp"`` key is written (replacing a stale one in place): PreToolUse (file tools,
    the shell and invoke_subagent), PostToolUse (the shell), PostInvocation and SessionStart.
    Returns "written", "updated" or "already_current". Raises ValueError, without touching the
    file, when it exists but is not a JSON object.
    """
    import shlex

    def command(script: str, timeout: int) -> dict[str, Any]:
        return {"type": "command", "command": f"python3 {shlex.quote(str(hooks_dir / script))}", "timeout": timeout}

    # PreToolUse and PostToolUse are grouped by matcher; PostInvocation and SessionStart are flat lists.
    spec: dict[str, Any] = {
        "PreToolUse": [{"matcher": _AGY_HOOK_MATCHER, "hooks": [command("pre_tool_use_hgp.py", 10)]}],
        "PostToolUse": [{"matcher": "run_command", "hooks": [command("post_tool_use_hgp.py", 15)]}],
        "PostInvocation": [command("post_invocation_hgp.py", 10)],
        "SessionStart": [command("session_start_hgp.py", 10)],
    }
    existing: dict[str, Any] = {}
    existed = path.exists()
    if existed:
        text = path.read_text(encoding="utf-8")
        if text.strip():
            try:
                loaded: object = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"cannot parse {path}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ValueError(f"cannot update {path}: expected a JSON object of named hooks")
            existing = cast(dict[str, Any], loaded)
    if existing.get("hgp") == spec:
        return "already_current"
    existing["hgp"] = spec
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return "updated" if existed else "written"


def _inject_instructions(md_path: Path) -> str:
    """Append or update the HGP instructions block in a markdown file.

    Returns "injected", "updated", or "already_current".
    """
    START = "<!-- hgp-instructions-start -->"
    END = "<!-- hgp-instructions-end -->"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    content = md_path.read_text() if md_path.exists() else ""
    # Replace the last block whose end marker follows its start marker. A stray end
    # marker above it, or a start marker with no end, must not swallow or repeat text.
    start = content.rfind(START)
    end = content.find(END, start + len(START)) if start != -1 else -1
    if end != -1:
        before = content[:start]
        after = content[end + len(END):]
        new_content = before + _HGP_INSTRUCTIONS_BLOCK + after
        if new_content == content:
            return "already_current"
        md_path.write_text(new_content)
        return "updated"
    # append
    sep = "\n\n" if content and not content.endswith("\n\n") else ""
    md_path.write_text(content + sep + _HGP_INSTRUCTIONS_BLOCK + "\n")
    return "injected"


def _toml_set_key(toml_path: Path, section: str, key: str, value: str) -> str:
    """Ensure `key = value` exists inside `[section]` of a TOML file.

    Creates the file / section if absent. Returns "written", "updated", or
    "already_current".
    """
    toml_path.parent.mkdir(parents=True, exist_ok=True)
    text = toml_path.read_text() if toml_path.exists() else ""
    lines = text.splitlines(keepends=True)

    # Locate existing section
    section_header = f"[{section}]"
    try:
        start_idx = next(i for i, line in enumerate(lines) if line.strip() == section_header)
    except StopIteration:
        start_idx = None

    entry_line = f"{key} = {value}\n"

    if start_idx is None:
        # Append new section + key
        sep = "\n" if text and not text.endswith("\n") else ""
        toml_path.write_text(text + sep + f"\n{section_header}\n{entry_line}")
        return "written"

    # Find end of section
    end_idx = len(lines)
    for i in range(start_idx + 1, len(lines)):
        if lines[i].startswith("[") and not lines[i].startswith("[["):
            end_idx = i
            break

    section_lines = lines[start_idx + 1:end_idx]
    # Check if key already present with correct value
    for i, line in enumerate(section_lines):
        if line.split("=")[0].strip() == key:
            if line.strip() == f"{key} = {value}".strip():
                return "already_current"
            # Update existing key
            section_lines[i] = entry_line
            new_text = "".join(lines[:start_idx + 1]) + "".join(section_lines) + "".join(lines[end_idx:])
            toml_path.write_text(new_text)
            return "updated"

    # Key absent — insert at end of section
    insert_at = end_idx
    new_text = "".join(lines[:insert_at]) + entry_line + "".join(lines[insert_at:])
    toml_path.write_text(new_text)
    return "updated"


def _edit_codex_toml(toml_path: Path, python: str) -> str:
    """Write or update [mcp_servers.hgp] and enable hooks in a Codex config.toml.

    Returns "written", "updated", or "already_current".
    """
    SECTION = "[mcp_servers.hgp]"
    new_lines = [
        SECTION,
        f'command = "{python}"',
        'args = ["-m", "hgp.server"]',
    ]
    new_block = "\n".join(new_lines)

    toml_path.parent.mkdir(parents=True, exist_ok=True)
    if not toml_path.exists():
        toml_path.write_text(new_block + "\n")
        mcp_result = "written"
    else:
        text = toml_path.read_text()
        if SECTION not in text:
            sep = "\n\n" if text and not text.endswith("\n\n") else ""
            toml_path.write_text(text + sep + new_block + "\n")
            mcp_result = "written"
        else:
            # replace the existing section up to the next section header
            lines = text.splitlines(keepends=True)
            start_idx = next(i for i, line in enumerate(lines) if line.strip() == SECTION)
            end_idx = len(lines)
            for i in range(start_idx + 1, len(lines)):
                if lines[i].startswith("[") and not lines[i].startswith("[["):
                    end_idx = i
                    break
            original_block = "".join(lines[start_idx:end_idx]).rstrip()
            if original_block == new_block:
                mcp_result = "already_current"
            else:
                new_text = "".join(lines[:start_idx]) + new_block + "\n" + "".join(lines[end_idx:])
                toml_path.write_text(new_text)
                mcp_result = "updated"

    # Enable Codex lifecycle hooks (experimental feature, off by default)
    hooks_result = _toml_set_key(toml_path, "features", "codex_hooks", "true")

    if mcp_result == "already_current" and hooks_result == "already_current":
        return "already_current"
    return "written" if mcp_result == "written" else "updated"


def _install_mcp(client: str, scope: str, python: str) -> tuple[bool, str]:
    """Register HGP as an MCP server via the client CLI.

    Returns (success, message).
    """
    import shutil
    import subprocess

    if client == "claude":
        cli = shutil.which("claude")
        if not cli:
            return False, "claude CLI not found — skipping MCP registration"
        mcp_scope = "user" if scope == "global" else "local"
        cmd = [cli, "mcp", "add", f"--scope={mcp_scope}", "hgp", "--", python, "-m", "hgp.server"]
    elif client == "gemini":
        cli = shutil.which("gemini")
        if not cli:
            return False, "gemini CLI not found — skipping MCP registration"
        mcp_scope = "user" if scope == "global" else "project"
        cmd = [cli, "mcp", "add", f"--scope={mcp_scope}", "hgp", python, "-m", "hgp.server"]
    elif client == "codex":
        cli = shutil.which("codex")
        if not cli:
            return False, "codex CLI not found — skipping global MCP registration"
        cmd = [cli, "mcp", "add", "hgp", "--", python, "-m", "hgp.server"]
    elif client == "agy":
        if scope != "global":
            return False, "agy MCP registration is global only"
        cli = shutil.which("agy")
        if not cli:
            return False, "agy CLI not found — skipping MCP registration"
        cmd = [cli, "mcp", "add", "hgp", "--", python, "-m", "hgp.server", "--multi-repo"]  # adds or updates
    else:
        return False, f"unknown client: {client}"

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0:
        return True, "registered"
    stderr = result.stderr.strip()
    # many CLI tools print "already exists" or similar on re-registration
    if "already" in stderr.lower() or "exists" in stderr.lower():
        return True, "already registered"
    return False, f"CLI error: {stderr or result.stdout.strip()}"


def _install(args: list[str]) -> None:
    """Unified installer: MCP registration, hooks, and agent instructions."""
    import sys

    unknown = [a for a in args if a not in _VALID_INSTALL_ARGS]
    if unknown:
        print(f"hgp install: unknown flag(s): {' '.join(unknown)}", file=sys.stderr)
        print(_INSTALL_USAGE, file=sys.stderr)
        sys.exit(1)

    import shutil

    scope = "local" if "--local" in args else "global"
    explicit = any(a in args for a in ("--claude", "--gemini", "--codex", "--agy"))
    do_claude = not explicit or "--claude" in args
    do_gemini = not explicit or "--gemini" in args
    do_codex = not explicit or "--codex" in args
    # agy is installed on request, or by a plain `hgp install` when it is on PATH
    do_agy = "--agy" in args or (not explicit and shutil.which("agy") is not None)

    python = sys.executable

    # resolve project root for local scope
    project_root: Path | None = None
    if scope == "local" or do_codex:
        try:
            project_root = find_project_root(Path.cwd())
        except ProjectRootError:
            if scope == "local":
                print(
                    "hgp install --local: no git repository found from current directory.\n"
                    "Run this command from inside a git repository.",
                    file=sys.stderr,
                )
                sys.exit(1)

    def _step(label: str, fn: "Callable[[], Any]") -> None:
        try:
            result = fn()
            if isinstance(result, tuple):
                ok_val: Any = result[0]  # type: ignore[misc]
                msg_val: Any = result[1]  # type: ignore[misc]
                status = "✓" if ok_val else "✗"
                print(f"  {status} {label}: {msg_val}")
            else:
                print(f"  ✓ {label}: {result}")
        except Exception as exc:
            print(f"  ✗ {label}: {exc}", file=sys.stderr)

    if do_claude:
        print("Claude Code:")
        _step("MCP", lambda: _install_mcp("claude", scope, python))
        if scope == "global":
            hooks_dir = Path.home() / ".claude" / "hooks"
            settings_path = Path.home() / ".claude" / "settings.json"
            md_path = Path.home() / ".claude" / "CLAUDE.md"
        else:
            assert project_root is not None
            hooks_dir = project_root / ".claude" / "hooks"
            settings_path = project_root / ".claude" / "settings.json"
            md_path = project_root / "CLAUDE.md"
        _step("hooks files", lambda d=hooks_dir: f"installed {len(_install_hooks_files('claude', d))} file(s) → {d}")
        _step("hooks settings", lambda: (_update_hooks_settings("claude", settings_path, hooks_dir, scope), "updated")[1])  # noqa: E501
        _step("instructions", lambda p=md_path: _inject_instructions(p))

    if do_gemini:
        print("Gemini CLI:")
        _step("MCP", lambda: _install_mcp("gemini", scope, python))
        if scope == "global":
            hooks_dir = Path.home() / ".gemini" / "hooks"
            settings_path = Path.home() / ".gemini" / "settings.json"
            md_path = Path.home() / ".gemini" / "GEMINI.md"
        else:
            assert project_root is not None
            hooks_dir = project_root / ".gemini" / "hooks"
            settings_path = project_root / ".gemini" / "settings.json"
            md_path = project_root / "GEMINI.md"
        _step("hooks files", lambda d=hooks_dir: f"installed {len(_install_hooks_files('gemini', d))} file(s) → {d}")
        _step("hooks settings", lambda: (_update_hooks_settings("gemini", settings_path, hooks_dir, scope), "updated")[1])  # noqa: E501
        _step("instructions", lambda p=md_path: _inject_instructions(p))

    if do_codex:
        print("Codex:")
        if scope == "global":
            _step("MCP", lambda: _install_mcp("codex", scope, python))
            global_toml = Path.home() / ".codex" / "config.toml"
            _step("hooks feature flag", lambda p=global_toml: _toml_set_key(p, "features", "codex_hooks", "true"))
            hooks_dir = Path.home() / ".codex" / "hooks"
            hooks_json = Path.home() / ".codex" / "hooks.json"
            md_path = Path.home() / ".codex" / "AGENTS.md"
        else:
            assert project_root is not None
            toml_path = project_root / ".codex" / "config.toml"
            _step("MCP (config.toml)", lambda p=toml_path: _edit_codex_toml(p, python))
            hooks_dir = project_root / ".codex" / "hooks"
            hooks_json = project_root / ".codex" / "hooks.json"
            md_path = project_root / "AGENTS.md"
        _step("hooks files", lambda d=hooks_dir: f"installed {len(_install_hooks_files('codex', d))} file(s) → {d}")
        _step("hooks settings", lambda: (_update_hooks_settings("codex", hooks_json, hooks_dir, scope), "updated")[1])  # noqa: E501
        _step("instructions", lambda p=md_path: _inject_instructions(p))

    if do_agy:
        print("Antigravity CLI (agy):")
        if scope == "local":
            print("  - not supported with --local yet (agy hooks are installed globally only); skipping")
        else:
            agy_config = Path.home() / ".gemini" / "config"
            hooks_dir = Path.home() / _AGY_HOOKS_SUBDIR
            md_path = Path.home() / ".gemini" / "GEMINI.md"
            _step("MCP", lambda: _install_mcp("agy", scope, python))
            _step("hooks files", lambda d=hooks_dir: f"installed {len(_install_hooks_files('agy', d))} file(s) → {d}")
            _step("hooks.json", lambda: _update_agy_hooks_json(agy_config / "hooks.json", hooks_dir))
            _step("instructions", lambda p=md_path: _inject_instructions(p))


def _install_hooks(args: list[str]) -> None:
    """Install HGP hook files into .claude/hooks/ and/or .gemini/hooks/."""
    import importlib.resources
    import shutil
    import sys

    unknown = [a for a in args if a not in _VALID_INSTALL_FLAGS]
    if unknown:
        print(f"hgp install-hooks: unknown flag(s): {' '.join(unknown)}", file=sys.stderr)
        print(_INSTALL_HOOKS_USAGE, file=sys.stderr)
        sys.exit(1)

    do_claude = not args or "--claude" in args
    do_gemini = not args or "--gemini" in args

    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp install-hooks: no git repository found from current directory.\n"
            "Run this command from inside a git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    installed: list[str] = []

    def _copy_hooks(pkg: str, dest_dir: Path) -> None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        pkg_ref = importlib.resources.files(f"hgp.hooks.{pkg}")
        shared = importlib.resources.files("hgp.hooks") / "hgp_paths.py"
        for item in [*pkg_ref.iterdir(), shared]:
            if item.name.endswith(".py") and not item.name.startswith("__"):
                dest = dest_dir / item.name
                with importlib.resources.as_file(item) as src:
                    _backup_modified_hook(src, dest)
                    shutil.copy2(src, dest)
                installed.append(str(dest.relative_to(project_root)))

    if do_claude:
        _copy_hooks("claude", project_root / ".claude" / "hooks")
    if do_gemini:
        _copy_hooks("gemini", project_root / ".gemini" / "hooks")

    if installed:
        print("Installed HGP hooks:")
        for p in installed:
            print(f"  {p}")
    else:
        print("No hooks installed.", file=sys.stderr)


_VALID_HOOK_POLICIES = {"advisory", "block", "strict"}

_HOOK_POLICY_USAGE = (
    "usage: hgp hook-policy [advisory|block|strict]\n"
    "\n"
    "  (no args)   show current policy\n"
    "  advisory    warn only — native file tools allowed (default)\n"
    "  block       block native file tools (Write/Edit/write_file/replace); shell work is left alone\n"
    "  strict      block native file tools and mutating shell commands (Codex: block already does)\n"
)

# Stored in .hgp/hook-policy as {"block_mode": bool, "block_shell": bool}.
_HOOK_POLICY_FLAGS = {
    "advisory": (False, False),
    "block": (True, False),
    "strict": (True, True),
}


def _installed_policy_hooks(project_root: Path) -> list[Path]:
    """Find policy consumers across all checkouts sharing this repository's store."""
    storage_root = find_storage_root(project_root)
    roots = {project_root.resolve(), storage_root.resolve(), Path.home()}
    worktrees_dir = storage_root / ".git" / "worktrees"
    if worktrees_dir.is_dir():
        for admin in worktrees_dir.iterdir():
            try:
                pointer = Path((admin / "gitdir").read_text(encoding="utf-8").strip())
                if not pointer.is_absolute():
                    pointer = admin / pointer
                checkout = pointer.resolve().parent
                if find_storage_root(checkout).resolve() == storage_root.resolve():
                    roots.add(checkout)
            except (OSError, UnicodeError, RuntimeError):
                continue  # stale/pruned worktree registration
    return [
        hooks_dir / "pre_tool_use_hgp.py"
        for base in sorted(roots)
        for hooks_dir in _client_hook_dirs(base)
    ]


def _reads_json_policy(hook_source: str) -> bool:
    """Whether an installed hook reads the JSON hook-policy format (the level reader or the old parser)."""
    return "hook_policy_level" in hook_source or "parse_hook_policy" in hook_source


def _hook_policy(args: list[str]) -> None:
    """Read or set the persistent hook enforcement policy."""
    import sys

    if len(args) > 1 or (args and args[0] not in _VALID_HOOK_POLICIES):
        print(f"hgp hook-policy: invalid argument: {' '.join(args)}", file=sys.stderr)
        print(_HOOK_POLICY_USAGE, file=sys.stderr)
        sys.exit(1)

    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp hook-policy: no git repository found from current directory.\n"
            "Run this command from inside a git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    policy_file = find_storage_root(project_root) / ".hgp" / "hook-policy"

    existing = policy_file.read_text() if policy_file.exists() else ""
    if not args:
        # read current policy (JSON or legacy plain text); unrecognised content is advisory
        print(hook_policy_level(existing) or "advisory")
        return

    new_policy = args[0]
    # JSON schema {"block_mode": bool, "block_shell": bool}; keep any other keys already present.
    data: dict[str, Any] = {}
    if existing.strip().startswith("{"):
        try:
            loaded: object = json.loads(existing)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            data = dict(cast(dict[str, Any], loaded))
    data["block_mode"], data["block_shell"] = _HOOK_POLICY_FLAGS[new_policy]
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    # Installed hooks from before the JSON format compare the file to "block" and
    # would read JSON as advisory (fail-open). While any are installed, keep the
    # legacy plain-text format, which every hook version understands.
    json_unaware = [
        p for p in _installed_policy_hooks(project_root)
        if p.is_file() and not _reads_json_policy(p.read_text(errors="replace"))
    ]
    if json_unaware:
        # Those hooks know only the text `block`: strict can only be written to them as block.
        policy_file.write_text(("block" if new_policy == "strict" else new_policy) + "\n")
        print(
            "Warning: these installed hook(s) do not read the JSON hook-policy format,\n"
            "so the policy was written in the legacy plain-text format instead:\n"
            + "".join(f"  {p}\n" for p in json_unaware)
            + "Run `hgp install` (add --local for project hooks) to update them.",
            file=sys.stderr,
        )
        if new_policy == "strict":
            print(
                "Warning: `strict` was stored as `block` for those hooks, which block native file\n"
                "tools only. `strict` needs hooks reinstalled with `hgp install`.",
                file=sys.stderr,
            )
    else:
        policy_file.write_text(json.dumps(data) + "\n")
    print(f"Hook policy set to: {new_policy}")

    # warn if installed hooks predate hook-policy support (policy enforcement broken)
    _hook_clients = [
        (project_root / ".claude" / "hooks" / "pre_tool_use_hgp.py", "--claude"),
        (project_root / ".gemini" / "hooks" / "pre_tool_use_hgp.py", "--gemini"),
        (project_root / ".codex" / "hooks" / "pre_tool_use_hgp.py", "--codex"),
    ]
    stale_policy: list[tuple[str, str]] = []
    for hook_path, flag in _hook_clients:
        if hook_path.exists() and not re.search(
                r"^def\s+_resolve_block_mode\s*\(",
                hook_path.read_text(),
                re.MULTILINE,
            ):
            stale_policy.append((str(hook_path.relative_to(project_root)), flag))
    if stale_policy:
        lines = "".join(f"  {p}  →  hgp install {flag} --local\n" for p, flag in stale_policy)
        print(
            "\nWarning: the following installed hook(s) predate hook-policy support\n"
            "and will not honor the advisory/block policy until reinstalled:\n"
            + lines
            + "Run the indicated command to update each hook.",
            file=sys.stderr,
        )
    # warn if post_tool_use_hgp.py is missing (agent-context advisory degraded, not policy)
    # only emit the "policy still works" sentence when the pre hook is current;
    # if the pre hook is stale, the stale-policy warning above already covers the
    # combined state and the "still works" claim would be contradictory.
    post_tool_use = project_root / ".gemini" / "hooks" / "post_tool_use_hgp.py"
    gemini_pre = project_root / ".gemini" / "hooks" / "pre_tool_use_hgp.py"
    gemini_pre_stale = any(
        ".gemini" in p for p, _ in stale_policy
    )
    if gemini_pre.exists() and not post_tool_use.exists():
        if gemini_pre_stale:
            # stale pre hook already diagnosed; just note the post hook is also absent
            print(
                "\nWarning: .gemini/hooks/post_tool_use_hgp.py is also missing.\n"
                "Run `hgp install-hooks --gemini` to install all current hooks.",
                file=sys.stderr,
            )
        else:
            print(
                "\nWarning: .gemini/hooks/post_tool_use_hgp.py is missing.\n"
                "Advisory/block policy enforcement still works, but the agent will not\n"
                "receive in-context warnings after native file tool use.\n"
                "Run `hgp install-hooks --gemini` to add it.",
                file=sys.stderr,
            )


# ── Backup / Restore / Export / Import ───────────────────────────────────────

# Files that represent history data (backed up).
_BACKUP_HISTORY_FILES = frozenset({"hgp.db", ".hgp_content", "project-meta"})
# Files that represent operational/machine-local state (excluded from backup).
_BACKUP_OPERATIONAL_FILES = frozenset({"mode", "hook-policy"})

_BACKUP_USAGE = """\
Usage:
  hgp backup                          back up .hgp/ to ~/.hgp/projects/<id>/
  hgp restore [--project-id <id>] [--force] [--shared]
                                       restore from local backup
  hgp export <dest>                   export history snapshot to <dest>/
  hgp import <source> [--force] [--shared]
                                       import a history snapshot

  Inside a linked git worktree, .hgp/ is shared with the main repository;
  restore/import there require --shared to confirm.
"""


def _get_projects_dir() -> Path:
    """Return global HGP projects backup directory.

    Overridable via HGP_PROJECTS_DIR env var for test isolation.
    """
    env = os.environ.get("HGP_PROJECTS_DIR")
    return Path(env) if env else Path.home() / ".hgp" / "projects"


def _sqlite_backup(src_db: Path, dst_db: Path) -> None:
    """WAL-safe SQLite hot-backup: src_db → dst_db.

    Uses sqlite3.Connection.backup() which holds an internal shared-cache lock
    and produces a consistent snapshot regardless of WAL/SHM state.
    """
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(src_db)) as src, sqlite3.connect(str(dst_db)) as dst:
        src.backup(dst)


def _read_project_meta(hgp_dir: Path) -> dict[str, Any] | None:
    """Read project-meta JSON from hgp_dir. Returns None if absent or invalid."""
    meta_file = hgp_dir / "project-meta"
    if not meta_file.exists():
        return None
    try:
        data: object = json.loads(meta_file.read_text())
        return cast(dict[str, Any], data) if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


def _write_project_meta(hgp_dir: Path, project_root: Path) -> dict[str, Any]:
    """Return existing project-meta or create a new one.

    Preserves existing project_id. Refreshes git_remote and hgp_version.
    """
    try:
        from importlib.metadata import version as _pkg_version
        hgp_version: str = _pkg_version("history-graph-protocol")
    except Exception:
        hgp_version = "unknown"

    meta_file = hgp_dir / "project-meta"
    existing = _read_project_meta(hgp_dir)
    project_id: str = (existing or {}).get("project_id") or str(uuid.uuid4())

    git_remote: str | None = None
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=project_root, capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            git_remote = result.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        pass

    repo_name: str = (
        git_remote.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        if git_remote else project_root.name
    )

    meta: dict[str, Any] = {
        "project_id": project_id,
        "git_remote": git_remote,
        "repo_name": repo_name,
        "hgp_version": hgp_version,
    }
    hgp_dir.mkdir(parents=True, exist_ok=True)
    meta_file.write_text(json.dumps(meta, indent=2))
    return meta


def _get_git_remote(repo_root: Path) -> str | None:
    """Return git remote 'origin' URL for repo_root, or None."""
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_root, capture_output=True, text=True, timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _check_compatibility(
    source_meta: dict[str, Any] | None,
    current_root: Path,
) -> Literal["compatible", "mismatch", "unverifiable"]:
    """Compare source snapshot metadata against the current repo.

    Returns:
        "compatible"   — git remote URLs match; safe to proceed automatically.
        "mismatch"     — remote URLs differ; require --force.
        "unverifiable" — one or both sides lack a remote URL, or source has no
                         project-meta; require --force.
    """
    if source_meta is None:
        return "unverifiable"
    src_remote: str | None = source_meta.get("git_remote")
    if not src_remote:
        return "unverifiable"
    cur_remote = _get_git_remote(current_root)
    if not cur_remote:
        return "unverifiable"
    return "compatible" if src_remote == cur_remote else "mismatch"


def _copy_history_to(hgp_dir: Path, dest_dir: Path, *, file_path_root: Path | None = None) -> None:
    """Copy history data (hgp.db via SQLite API, .hgp_content/, project-meta) to dest_dir.

    Operational files (mode, hook-policy) are excluded.
    dest_dir must not exist yet (caller responsibility).
    """
    dest_dir.mkdir(parents=True, exist_ok=True)

    src_db = hgp_dir / "hgp.db"
    if src_db.exists():
        _sqlite_backup(src_db, dest_dir / "hgp.db")

    src_content = hgp_dir / ".hgp_content"
    if src_content.exists():
        shutil.copytree(src_content, dest_dir / ".hgp_content")

    src_meta = hgp_dir / "project-meta"
    if file_path_root is None:
        if src_meta.exists():
            shutil.copy2(src_meta, dest_dir / "project-meta")
    else:
        # Keep the source of any pre-v6 absolute paths, including on re-export.
        # The source DB and project metadata remain usable in their original checkout.
        meta = _read_project_meta(hgp_dir) or {}
        meta.setdefault("file_path_root", str(file_path_root.resolve()))
        (dest_dir / "project-meta").write_text(json.dumps(meta, indent=2), encoding="utf-8")


def _restore_snapshot(source_dir: Path, repo_root: Path) -> None:
    """Atomically replace repo_root/.hgp/ with history data from source_dir.

    Pattern:
        1. Populate .hgp_restore_tmp/ (same filesystem → rename is atomic)
        2. Rename existing .hgp/ → .hgp_old/
        3. Rename .hgp_restore_tmp/ → .hgp/
        4. Remove .hgp_old/

    Operational files in the current .hgp/ (mode, hook-policy) are preserved:
    they are copied from the existing .hgp/ into the new one after the rename.
    """
    hgp_dir = repo_root / ".hgp"
    tmp_dir = repo_root / ".hgp_restore_tmp"
    old_dir = repo_root / ".hgp_old"

    # Clean up any leftover temp dirs from a previous failed attempt.
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    if old_dir.exists():
        shutil.rmtree(old_dir)

    # Preserve operational files from existing .hgp/ before swapping.
    preserved: dict[str, str] = {}
    if hgp_dir.exists():
        for name in _BACKUP_OPERATIONAL_FILES:
            f = hgp_dir / name
            if f.exists():
                preserved[name] = f.read_text()

    # Build the new .hgp/ content in tmp_dir.
    _copy_history_to(source_dir, tmp_dir)

    # Write back preserved operational files into tmp_dir.
    for name, content in preserved.items():
        (tmp_dir / name).write_text(content)

    # Atomic swap: existing → old, tmp → .hgp, remove old.
    if hgp_dir.exists():
        hgp_dir.rename(old_dir)
    try:
        tmp_dir.rename(hgp_dir)
    except Exception:
        # Roll back: restore the original .hgp/ if rename failed.
        if old_dir.exists():
            old_dir.rename(hgp_dir)
        raise
    if old_dir.exists():
        shutil.rmtree(old_dir)


def _validate_snapshot_source(source: Path, cmd: str) -> None:
    """Exit with a user-facing error if source is not a valid HGP snapshot.

    Called before any destructive swap so the existing .hgp/ is never touched
    when the source is obviously wrong (a plain file, empty directory, etc.).
    """
    import sys

    if not source.is_dir():
        print(
            f"hgp {cmd}: source is not a directory: {source}",
            file=sys.stderr,
        )
        sys.exit(1)
    if not (source / "hgp.db").exists():
        print(
            f"hgp {cmd}: source does not look like an HGP snapshot "
            f"(hgp.db not found in {source})",
            file=sys.stderr,
        )
        sys.exit(1)


def _require_shared_ack(cmd: str, shared_ok: bool, project_root: Path, storage_root: Path) -> None:
    """Exit unless the user confirmed replacing history shared by all worktrees.

    Only applies inside a linked worktree, where .hgp/ lives in the main repo.
    """
    import sys

    if shared_ok or storage_root.resolve() == project_root.resolve():
        return
    print(
        f"hgp {cmd}: {project_root} is a linked git worktree.\n"
        f"Its HGP history is shared with the main repository at {storage_root / '.hgp'}.\n"
        f"'hgp {cmd}' would replace history for every worktree of this repository.\n"
        "Re-run with --shared to confirm.",
        file=sys.stderr,
    )
    sys.exit(1)


def _remove_dest(path: Path) -> None:
    """Remove path whether it is a directory, regular file, or symlink."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _discover_backup(repo_root: Path) -> list[tuple[str, Path]]:
    """Scan ~/.hgp/projects/ for backups whose git_remote matches this repo.

    Returns list of (project_id, backup_dir) tuples.

    If the current repo has no origin remote, auto-discovery is disabled to
    prevent accidentally restoring an unrelated backup. The caller must supply
    --project-id explicitly in that case.
    """
    cur_remote = _get_git_remote(repo_root)
    if not cur_remote:
        return []
    projects_dir = _get_projects_dir()
    if not projects_dir.exists():
        return []
    matches: list[tuple[str, Path]] = []
    for entry in sorted(projects_dir.iterdir()):
        if not entry.is_dir():
            continue
        meta = _read_project_meta(entry)
        if meta is None:
            continue
        project_id = meta.get("project_id", entry.name)
        if meta.get("git_remote") == cur_remote:
            matches.append((project_id, entry))
    return matches


def _hgp_backup(args: list[str]) -> None:
    """Back up .hgp/ history data to ~/.hgp/projects/<project_id>/."""
    import sys

    force = "--force" in args
    extra = [a for a in args if a != "--force"]
    if extra:
        print(f"hgp backup: unexpected arguments: {' '.join(extra)}", file=sys.stderr)
        print(_BACKUP_USAGE, file=sys.stderr)
        sys.exit(1)

    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp backup: no git repository found from current directory.\n"
            "Run this command from inside a git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    storage_root = find_storage_root(project_root)
    hgp_dir = _existing_history_dir(project_root, storage_root)
    if hgp_dir != storage_root / ".hgp":
        print(f"hgp backup: using legacy worktree history at {hgp_dir}", file=sys.stderr)
    if not hgp_dir.exists():
        print("hgp backup: no .hgp/ directory found. Nothing to back up.", file=sys.stderr)
        sys.exit(1)

    meta = _write_project_meta(hgp_dir, project_root)
    project_id: str = meta["project_id"]

    dest = _get_projects_dir() / project_id
    if dest.exists():
        if not force:
            print(
                f"hgp backup: backup already exists at {dest}\n"
                "Use --force to overwrite.",
                file=sys.stderr,
            )
            sys.exit(1)
        _remove_dest(dest)

    _copy_history_to(hgp_dir, dest, file_path_root=hgp_dir.parent)
    repo_name = meta.get("repo_name", project_root.name)
    print(f"Backed up '{repo_name}' → {dest}")


def _hgp_restore(args: list[str]) -> None:
    """Restore .hgp/ from a local backup in ~/.hgp/projects/."""
    import sys

    force = "--force" in args
    shared_ok = "--shared" in args
    remaining = [a for a in args if a not in ("--force", "--shared")]

    project_id: str | None = None
    if "--project-id" in remaining:
        idx = remaining.index("--project-id")
        if idx + 1 >= len(remaining):
            print("hgp restore: --project-id requires a value.", file=sys.stderr)
            sys.exit(1)
        project_id = remaining[idx + 1]
        remaining = remaining[:idx] + remaining[idx + 2:]

    if remaining:
        print(f"hgp restore: unexpected arguments: {' '.join(remaining)}", file=sys.stderr)
        print(_BACKUP_USAGE, file=sys.stderr)
        sys.exit(1)

    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp restore: no git repository found from current directory.\n"
            "Run this command from inside a git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    storage_root = find_storage_root(project_root)
    _require_shared_ack("restore", shared_ok, project_root, storage_root)
    hgp_dir = storage_root / ".hgp"

    # Determine backup_dir
    if project_id:
        backup_dir = _get_projects_dir() / project_id
        if not backup_dir.exists():
            print(f"hgp restore: no backup found for project-id '{project_id}'.", file=sys.stderr)
            sys.exit(1)
    else:
        # Try reading project_id from existing .hgp/project-meta
        existing_meta = _read_project_meta(hgp_dir) if hgp_dir.exists() else None
        local_id: str | None = (existing_meta or {}).get("project_id")
        if local_id:
            candidate = _get_projects_dir() / local_id
            backup_dir = candidate if candidate.exists() else None  # type: ignore[assignment]
        else:
            backup_dir = None  # type: ignore[assignment]

        if backup_dir is None:
            # Auto-discover by git remote
            candidates = _discover_backup(project_root)
            if not candidates:
                print(
                    "hgp restore: no backup found for this repository.\n"
                    "Run `hgp backup` first.",
                    file=sys.stderr,
                )
                sys.exit(1)
            if len(candidates) > 1:
                lines = "\n".join(f"  {pid}  ({d})" for pid, d in candidates)
                print(
                    "hgp restore: multiple backups found. Specify one with --project-id:\n"
                    + lines,
                    file=sys.stderr,
                )
                sys.exit(1)
            backup_dir = candidates[0][1]

    _validate_snapshot_source(backup_dir, "restore")

    # "already exists" guard first — protecting existing data takes priority.
    if hgp_dir.exists() and not force:
        print(
            f"hgp restore: .hgp/ already exists at {hgp_dir}\n"
            "Use --force to overwrite.",
            file=sys.stderr,
        )
        sys.exit(1)

    source_meta = _read_project_meta(backup_dir)
    compat = _check_compatibility(source_meta, project_root)
    if compat != "compatible" and not force:
        if compat == "mismatch":
            src_remote = (source_meta or {}).get("git_remote", "unknown")
            cur_remote = _get_git_remote(project_root) or "none"
            print(
                f"hgp restore: git remote mismatch.\n"
                f"  backup remote : {src_remote}\n"
                f"  current remote: {cur_remote}\n"
                "Use --force to restore anyway.",
                file=sys.stderr,
            )
        else:
            print(
                "hgp restore: cannot verify compatibility (missing git remote or project-meta).\n"
                "Use --force to restore anyway.",
                file=sys.stderr,
            )
        sys.exit(1)

    _restore_snapshot(backup_dir, storage_root)
    repo_name = (source_meta or {}).get("repo_name", project_root.name)
    print(f"Restored '{repo_name}' from {backup_dir}")


def _hgp_export(args: list[str]) -> None:
    """Export .hgp/ history snapshot to a specified directory."""
    import sys

    force = "--force" in args
    remaining = [a for a in args if a != "--force"]
    if len(remaining) != 1:
        print("hgp export: requires exactly one destination path.", file=sys.stderr)
        print(_BACKUP_USAGE, file=sys.stderr)
        sys.exit(1)

    dest = Path(remaining[0]).expanduser()

    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp export: no git repository found from current directory.\n"
            "Run this command from inside a git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    storage_root = find_storage_root(project_root)
    hgp_dir = _existing_history_dir(project_root, storage_root)
    if hgp_dir != storage_root / ".hgp":
        print(f"hgp export: using legacy worktree history at {hgp_dir}", file=sys.stderr)
    if not hgp_dir.exists():
        print("hgp export: no .hgp/ directory found. Nothing to export.", file=sys.stderr)
        sys.exit(1)

    meta = _write_project_meta(hgp_dir, project_root)

    if dest.exists():
        if not force:
            print(
                f"hgp export: destination already exists: {dest}\n"
                "Use --force to overwrite.",
                file=sys.stderr,
            )
            sys.exit(1)
        _remove_dest(dest)

    _copy_history_to(hgp_dir, dest, file_path_root=hgp_dir.parent)
    repo_name = meta.get("repo_name", project_root.name)
    print(f"Exported '{repo_name}' → {dest}")


def _hgp_import(args: list[str]) -> None:
    """Import a history snapshot into the current repo's .hgp/."""
    import sys

    force = "--force" in args
    shared_ok = "--shared" in args
    remaining = [a for a in args if a not in ("--force", "--shared")]
    if len(remaining) != 1:
        print("hgp import: requires exactly one source path.", file=sys.stderr)
        print(_BACKUP_USAGE, file=sys.stderr)
        sys.exit(1)

    source = Path(remaining[0]).expanduser()
    if not source.exists():
        print(f"hgp import: source path does not exist: {source}", file=sys.stderr)
        sys.exit(1)
    _validate_snapshot_source(source, "import")

    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp import: no git repository found from current directory.\n"
            "Run this command from inside a git repository.",
            file=sys.stderr,
        )
        sys.exit(1)
    _require_shared_ack("import", shared_ok, project_root, find_storage_root(project_root))

    source_meta = _read_project_meta(source)
    compat = _check_compatibility(source_meta, project_root)
    if compat != "compatible" and not force:
        if compat == "mismatch":
            src_remote = (source_meta or {}).get("git_remote", "unknown")
            cur_remote = _get_git_remote(project_root) or "none"
            print(
                f"hgp import: git remote mismatch.\n"
                f"  source remote : {src_remote}\n"
                f"  current remote: {cur_remote}\n"
                "Use --force to import anyway.",
                file=sys.stderr,
            )
        else:
            print(
                "hgp import: cannot verify compatibility (missing git remote or project-meta).\n"
                "Use --force to import anyway.",
                file=sys.stderr,
            )
        sys.exit(1)

    storage_root = find_storage_root(project_root)
    hgp_dir = storage_root / ".hgp"
    if hgp_dir.exists() and not force:
        print(
            f"hgp import: .hgp/ already exists at {hgp_dir}\n"
            "Use --force to overwrite.",
            file=sys.stderr,
        )
        sys.exit(1)

    _restore_snapshot(source, storage_root)
    repo_name = (source_meta or {}).get("repo_name", project_root.name)
    print(f"Imported '{repo_name}' from {source}")


_INIT_USAGE = (
    "usage: hgp init\n"
    "\n"
    "  Enable HGP for the current git repository: create its .hgp/ store\n"
    "  (the main repository's, when run inside a linked worktree) and keep\n"
    "  .hgp/ out of git via .git/info/exclude unless it is already ignored.\n"
)


def _init(args: list[str]) -> None:
    """`hgp init`: the only command whose purpose is to create a repository's .hgp/."""
    import sys

    if args:
        print(_INIT_USAGE, file=sys.stderr, end="")
        sys.exit(1)
    try:
        project_root = find_project_root(Path.cwd())
    except ProjectRootError:
        print(
            "hgp init: no git repository found from current directory.\n"
            "Run it inside a git repository, or set HGP_PROJECT_ROOT to enable HGP outside git.",
            file=sys.stderr,
        )
        sys.exit(1)

    storage_root = find_storage_root(project_root)
    hgp_dir = storage_root / ".hgp"
    existed = hgp_dir.is_dir()
    # HGP_PROJECT_ROOT may explicitly select a subdirectory of a Git checkout.
    if any((parent / ".git").exists() for parent in (storage_root, *storage_root.parents)):
        git = ["git", "-C", str(storage_root)]

        def ignored() -> bool:
            return subprocess.run(
                [*git, "check-ignore", "-q", ".hgp/"], capture_output=True,
            ).returncode == 0 and subprocess.run(
                [*git, "check-ignore", "-q", ".hgp/hgp.db"], capture_output=True,
            ).returncode == 0

        try:
            tracked = subprocess.run(
                [*git, "ls-files", "-z", "--", ".hgp"], capture_output=True, check=True,
            ).stdout
            if tracked:
                sys.exit("hgp init: .hgp contains tracked paths; review and untrack them before enabling HGP.")
            if not ignored():
                common = subprocess.run(
                    [*git, "rev-parse", "--git-common-dir"], capture_output=True, text=True, check=True,
                ).stdout.strip()
                exclude = storage_root / common / "info" / "exclude"
                exclude.parent.mkdir(parents=True, exist_ok=True)
                existing = exclude.read_bytes() if exclude.exists() else b""
                if b".hgp/" not in existing.splitlines():
                    with exclude.open("ab") as stream:
                        if existing and not existing.endswith(b"\n"):
                            stream.write(b"\n")
                        stream.write(b".hgp/\n")
                if not ignored():
                    sys.exit("hgp init: Git still includes .hgp/. Add /.hgp/ after conflicting "
                             "rules in the repository .gitignore, then rerun hgp init.")
        except (OSError, subprocess.CalledProcessError) as exc:
            sys.exit(f"hgp init: could not verify Git exclusion: {exc}")

    hgp_dir.mkdir(parents=True, exist_ok=True)
    print(f"HGP {'already enabled' if existed else 'enabled'}: {hgp_dir}")


def run() -> None:
    """Entry point for `hgp` console script.

    Usage:
        hgp                          # start MCP server (stdio)
        hgp --multi-repo             # start MCP server in multi-repository routing mode
        hgp init                     # enable HGP for this repository (creates .hgp/)
        hgp install                  # register MCP + install hooks + inject instructions
        hgp install --claude         # Claude Code only
        hgp install --gemini         # Gemini CLI only
        hgp install --codex          # Codex only
        hgp install --agy            # Antigravity CLI only (global)
        hgp install --local          # project-local scope
        hgp install-hooks            # (deprecated) install hook files only
        hgp hook-policy              # show current hook enforcement policy
        hgp hook-policy advisory     # warn only (default)
        hgp hook-policy block        # block native file tools (shell work is left alone)
        hgp hook-policy strict       # block native file tools and mutating shell commands
        hgp hook-backups [--prune]   # list / prune hook backups left by install
        hgp backup                   # back up .hgp/ to ~/.hgp/projects/<id>/
        hgp restore                  # restore .hgp/ from local backup
        hgp export <dest>            # export history snapshot to <dest>/
        hgp import <source>          # import a history snapshot
    """
    import sys

    args = sys.argv[1:]
    if args and args[0] == "init":
        _init(args[1:])
    elif args and args[0] == "install":
        _install(args[1:])
    elif args and args[0] == "mode":
        _mode(args[1:])
    elif args and args[0] == "install-hooks":
        print(
            "Warning: `hgp install-hooks` is deprecated. Use `hgp install` instead.",
            file=sys.stderr,
        )
        _install_hooks(args[1:])
    elif args and args[0] == "hook-policy":
        _hook_policy(args[1:])
    elif args and args[0] == "hook-backups":
        _hook_backups_cmd(args[1:])
    elif args and args[0] == "backup":
        _hgp_backup(args[1:])
    elif args and args[0] == "restore":
        _hgp_restore(args[1:])
    elif args and args[0] == "export":
        _hgp_export(args[1:])
    elif args and args[0] == "import":
        _hgp_import(args[1:])
    else:
        global _multi_repo_flag
        unknown = [a for a in args if a != "--multi-repo"]
        if unknown:
            print(f"hgp: unknown argument(s): {' '.join(unknown)}", file=sys.stderr)
            print(run.__doc__ or "", file=sys.stderr)
            sys.exit(1)
        if "--multi-repo" in args:
            _multi_repo_flag = True
        if _is_multi_repo() and os.environ.get("HGP_PROJECT_ROOT"):
            _log.warning(
                "HGP_PROJECT_ROOT is set alongside multi-repo mode; explicit file_path "
                "and project_root arguments take precedence and HGP_PROJECT_ROOT is used "
                "only as a fallback when neither is provided."
            )
        mcp.run()


if __name__ == "__main__":
    run()
