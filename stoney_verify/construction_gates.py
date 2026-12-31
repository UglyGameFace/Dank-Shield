from __future__ import annotations

"""Construction gates for Dank Shield panels (menu spec §4.6 B1–B5, Slice 2).

Slice 1 made every press *answer*. This module makes the failure classes
behind silent presses hard to reintroduce:

- **B1 — born-dead impossible.** In discord.py 2.7.1 a ``View`` built with
  no running event loop gets ``__stopped = None`` and its
  ``_dispatch_item`` returns ``None`` for every press: no callback, no
  error, no log (PR #990 root cause; reproduced in
  ``tests/test_construction_gates_slice2.py``). The static gate therefore
  forbids View construction at import time (module top level or class
  body) outright, and forbids *new* synchronous functions that both
  construct a View and call ``add_view`` in their own body — persistent
  panels must be built inside async code (the on_ready deferral pattern
  PR #990 established). The sync registrars that already exist are
  allow-listed below, each with its measured async-only callers; the
  gate is a ratchet, not a rewrite.
- **B2 — one owner per custom_id.** Two live persistent views claiming
  the same ``(component_type, custom_id)`` silently overwrite each other
  in discord.py's ViewStore. ``boot_self_test`` detects that on the real
  registered views at startup and reports blockers loudly. Statically,
  literal custom_ids defined in more than one file are ratcheted against
  the reviewed legacy inventory below (mostly startup-guard replacement
  classes and compat shims that intentionally reuse an id — see the
  report); a *new* multi-file custom_id fails the gate.
- **B3 — house picker or nothing.** Raw ``discord.ui`` select types may
  only be constructed inside the house picker module
  (``stoney_verify/ui/picker.py``). The two measured exceptions outside
  it are allow-listed with reasons; any new raw-select site fails.
- **B4/B5 — restart survival + stale panels.** ``boot_self_test`` runs
  from the component runtime's ready listener and is exposed through
  ``interaction_guard.component_runtime_status`` for the future Check
  screen. Stale same-app panels are answered by the Slice 1 press
  tracker, which now picks the ``panel_expired`` wording when the
  ViewStore has no owner for the pressed custom_id.

Everything here is dependency-light (stdlib AST only) and constructs no
views at import time.
"""

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

_PACKAGE_ROOT = Path(__file__).resolve().parent

RAW_SELECT_TYPES = frozenset(
    {"Select", "ChannelSelect", "RoleSelect", "UserSelect", "MentionableSelect"}
)

HOUSE_PICKER_MODULE = "ui/picker.py"

# ---------------------------------------------------------------------------
# B1 allow-list — sync functions that directly construct a View AND call
# add_view in their own body. Each entry was measured on 2026-12-26 to be
# called ONLY from async contexts (a running loop), which is what makes
# the construction safe. A new entry needs the same proof in review.
# ---------------------------------------------------------------------------

SYNC_REGISTRAR_ALLOWLIST: dict[tuple[str, str], str] = {
    ("community_lfg_public_panel.py", "start_public_board_worker"): (
        "called only from async app._start_workers_once; self-guards via asyncio.create_task"
    ),
    ("community_prison.py", "register_release_view"): (
        "called only from async imprison/worker flows with a live message"
    ),
    ("security_depth_runtime.py", "register_quarantine_view"): (
        "called only from the async security-depth worker tick, re-binding a live modlog message"
    ),
    ("somewhere_420_role_headsup.py", "install_optout_view"): (
        "called from start_somewhere_420_worker, invoked inside async app._start_workers_once"
    ),
    ("spam_guard.py", "register_spam_guard_persistent_views"): (
        "called only from the module's async on_ready listener"
    ),
    ("ticket_panel_runtime.py", "bind_public_ticket_panel_message"): (
        "called only from async panel reconcilers binding a live message"
    ),
    ("ticket_panel_runtime.py", "_register_persistent_view_on_ready"): (
        "called only by the async on_ready reconciler despite the sync signature"
    ),
    ("commands_ext/public_members_group.py", "_register_member_notice_dm_view"): (
        "called only from the module's async on_ready handler (documented in situ)"
    ),
    ("verification_new/basic_verify.py", "_register_persistent_view_on_ready"): (
        "called only by the async on_ready reconciler despite the sync signature"
    ),
    ("verification_new/basic_verify.py", "_bind_basic_verify_panel_message"): (
        "called only from async panel reconcilers binding a live message"
    ),
}

# ---------------------------------------------------------------------------
# B3 allow-list — raw discord.ui select constructions outside the house
# picker module, measured on 2026-12-26. Everything else is a violation.
# ---------------------------------------------------------------------------

RAW_SELECT_ALLOWLIST: dict[tuple[str, str], str] = {
    ("commands_ext/member_role_browser_actions.py", "build_duration_select"): (
        "modal-internal select: a house View cannot live inside a Modal "
        "(picker census D-class exception, documented in situ)"
    ),
    ("embed_studio_ui.py", "StudioReviewView"): (
        "disabled preview placeholder select in the private post preview; "
        "never interactive, renders the member-facing dropdown shape only"
    ),
}

# ---------------------------------------------------------------------------
# B2 reviewed inventory — literal custom_ids defined in more than one
# file, measured on 2026-12-26. Categories: startup-guard replacement
# classes that intentionally claim the original panel's id, compat shims
# that split one view into per-button classes with the same ids, the
# recovery-centre duplicate, and verify buttons duplicated in
# transcripts.py where verify_ui.VerifyView is the registered owner.
# A multi-file custom_id NOT in this set is a new collision risk and
# fails the gate until reviewed onto this list with a reason.
#
# Added 2026-12-31 (hardening audit F6): ``dank_permission_repair:target``.
# One logical "target" slot in the Fix Access flow, rendered three ways
# that never coexist on one message and are never persistent-registered:
# the core channel select (permission_repair_core._TargetChannelSelect,
# defined by attribute assignment), the UI browser button
# (permission_repair_ui._TargetBrowserButton), and the shared resource
# browser's picker select (permission_repair_ui.TargetChannelPickerView).
# The canonical UI view (permission_repair_ui.TargetPermissionRepairView,
# bound over the core class in permission_repair.py) removes the core
# select before adding its button, and the picker replaces the repair
# view on the same message via edit_message — so at most one owner of
# this id is live per message at any time.
# ---------------------------------------------------------------------------

REVIEWED_MULTI_FILE_CUSTOM_IDS = frozenset(
    {
        "dank:embed_studio:delete_post:v1",
        "dank:embed_studio:repost:v1",
        "dank_permission_repair:target",
        "dank_setup_custom:close",
        "dank_setup_custom:continue_quick",
        "dank_setup_custom:home",
        "dank_setup_custom:plans",
        "dank_setup_custom:preset:open:v1",
        "dank_setup_font:apply_preview",
        "dank_setup_font:back_to_fonts",
        "dank_setup_font:done_back",
        "dank_setup_font:preview_renames",
        "dank_setup_font:undo_last",
        "stoney_recovery:rebuild_menu",
        "stoney_recovery:reset_config",
        "stoney_recovery:reset_menu",
        "stoney_recovery:restore",
        "sv:ticket:close",
        "sv:ticket:delete_open",
        "sv:verify:get",
        "sv:verify:raw",
        "sv:verify:regen",
        "sv:verify:vc",
        "ticket_create",
    }
)


@dataclass(frozen=True)
class GateViolation:
    rule: str  # import_time_view | sync_registrar | raw_select | multi_file_custom_id
    file: str  # path relative to the package root
    line: int = 0
    name: str = ""
    detail: str = ""

    def __str__(self) -> str:  # pragma: no cover - display helper
        return f"{self.rule} {self.file}:{self.line} {self.name} {self.detail}".strip()


@dataclass
class PackageScan:
    import_time_views: list[GateViolation] = field(default_factory=list)
    sync_registrars: list[GateViolation] = field(default_factory=list)
    raw_selects: list[GateViolation] = field(default_factory=list)
    multi_file_custom_ids: list[GateViolation] = field(default_factory=list)
    # Measured inventories (allowed/reviewed), kept for reporting.
    sync_registrars_allowed: list[GateViolation] = field(default_factory=list)
    raw_selects_allowed: list[GateViolation] = field(default_factory=list)
    multi_file_custom_ids_reviewed: dict[str, list[str]] = field(default_factory=dict)

    @property
    def violations(self) -> list[GateViolation]:
        return [
            *self.import_time_views,
            *self.sync_registrars,
            *self.raw_selects,
            *self.multi_file_custom_ids,
        ]

    @property
    def ok(self) -> bool:
        return not self.violations


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _attribute_assigned_custom_id(node: ast.AST) -> str | None:
    """Literal value of an attribute-assignment custom_id definition.

    Catches ``self.foo.custom_id = "..."`` / ``button.custom_id = "..."``
    (plain and annotated assignment) — definitions the keyword-argument
    scan alone misses (hardening audit F6: the core Fix Access target
    select was invisible to the gate for exactly this reason).
    """

    if isinstance(node, ast.Assign):
        targets: list[ast.expr] = list(node.targets)
        value = node.value
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
        value = node.value
    else:
        return None
    if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
        return None
    for target in targets:
        for part in ast.walk(target):
            if isinstance(part, ast.Attribute) and part.attr == "custom_id":
                return value.value
    return None


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _pruned_walk(node: ast.AST) -> Iterable[ast.AST]:
    """Walk ``node`` without descending into nested defs/classes/lambdas."""

    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        for child in ast.iter_child_nodes(current):
            if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                continue
            stack.append(child)


def _own_body_calls(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names: list[str] = []
    for stmt in fn.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in _pruned_walk(stmt):
            if isinstance(node, ast.Call):
                names.append(_call_name(node))
    return names


def scan_package(root: Path | None = None) -> PackageScan:
    """Run every static construction gate over the package tree.

    ``root`` defaults to this package (``stoney_verify/``). Tests point it
    at synthetic trees to prove each gate fires, and at the real tree to
    prove the ratchets hold.
    """

    base = Path(root) if root is not None else _PACKAGE_ROOT
    trees: dict[Path, ast.Module] = {}
    for path in sorted(base.rglob("*.py")):
        try:
            trees[path] = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue

    def rel(path: Path) -> str:
        try:
            return str(path.relative_to(base))
        except Exception:
            return str(path)

    # Pass 1: every View subclass name in the package.
    view_classes: set[str] = set()
    for tree in trees.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for base_expr in node.bases:
                    name = _base_name(base_expr)
                    if name == "View" or name.endswith("View"):
                        view_classes.add(node.name)

    scan = PackageScan()
    custom_id_files: dict[str, set[str]] = {}

    for path, tree in trees.items():
        file_rel = rel(path)
        is_picker_module = file_rel == HOUSE_PICKER_MODULE

        # B1a: import-time constructions — module top level (descending
        # into module-level If/Try/With but never into a def/class), plus
        # class-body statements, which also execute at import.
        scopes: list[ast.AST] = list(tree.body)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                scopes.extend(node.body)
        for stmt in scopes:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for node in _pruned_walk(stmt):
                if isinstance(node, ast.Call) and _call_name(node) in view_classes:
                    scan.import_time_views.append(
                        GateViolation(
                            "import_time_view",
                            file_rel,
                            int(getattr(node, "lineno", 0) or 0),
                            _call_name(node),
                            "View constructed at import time (no running loop)",
                        )
                    )

        for node in ast.walk(tree):
            # B1b: sync direct registrars.
            if isinstance(node, ast.FunctionDef):
                calls = _own_body_calls(node)
                constructs = sorted({c for c in calls if c in view_classes})
                if constructs and "add_view" in calls:
                    entry = GateViolation(
                        "sync_registrar",
                        file_rel,
                        int(getattr(node, "lineno", 0) or 0),
                        node.name,
                        "sync function constructs "
                        + ", ".join(constructs)
                        + " and calls add_view in its own body",
                    )
                    if (file_rel, node.name) in SYNC_REGISTRAR_ALLOWLIST:
                        scan.sync_registrars_allowed.append(entry)
                    else:
                        scan.sync_registrars.append(entry)

            # B3: raw select roots (subclass or direct construction).
            if not is_picker_module:
                if isinstance(node, ast.ClassDef):
                    for base_expr in node.bases:
                        if _base_name(base_expr) in RAW_SELECT_TYPES:
                            entry = GateViolation(
                                "raw_select",
                                file_rel,
                                int(getattr(node, "lineno", 0) or 0),
                                node.name,
                                f"class subclasses raw {_base_name(base_expr)}",
                            )
                            if (file_rel, node.name) in RAW_SELECT_ALLOWLIST:
                                scan.raw_selects_allowed.append(entry)
                            else:
                                scan.raw_selects.append(entry)
                if isinstance(node, ast.Call) and _call_name(node) in RAW_SELECT_TYPES:
                    entry = GateViolation(
                        "raw_select",
                        file_rel,
                        int(getattr(node, "lineno", 0) or 0),
                        _enclosing_scope_name(tree, node),
                        f"constructs raw {_call_name(node)}",
                    )
                    if (file_rel, entry.name) in RAW_SELECT_ALLOWLIST or (
                        file_rel,
                        _enclosing_class_name(tree, node),
                    ) in RAW_SELECT_ALLOWLIST:
                        scan.raw_selects_allowed.append(entry)
                    else:
                        scan.raw_selects.append(entry)

            # B2 (static side): literal custom_id definitions per file.
            # Both definition shapes count: the keyword argument
            # (``Button(custom_id="...")`` / ``@ui.button(custom_id=...)``)
            # and attribute assignment (``item.custom_id = "..."``).
            if isinstance(node, ast.keyword) and node.arg == "custom_id":
                value = node.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    custom_id_files.setdefault(value.value, set()).add(file_rel)
            attribute_custom_id = _attribute_assigned_custom_id(node)
            if attribute_custom_id is not None:
                custom_id_files.setdefault(attribute_custom_id, set()).add(file_rel)

    for custom_id, files in sorted(custom_id_files.items()):
        if len(files) <= 1:
            continue
        if custom_id in REVIEWED_MULTI_FILE_CUSTOM_IDS:
            scan.multi_file_custom_ids_reviewed[custom_id] = sorted(files)
        else:
            scan.multi_file_custom_ids.append(
                GateViolation(
                    "multi_file_custom_id",
                    ", ".join(sorted(files)),
                    0,
                    custom_id,
                    "literal custom_id defined in more than one file; "
                    "review for a live registration collision or add to the reviewed inventory",
                )
            )

    return scan


def _enclosing_scope_name(tree: ast.Module, target: ast.AST) -> str:
    """Name of the innermost function directly enclosing ``target``."""

    best = ""
    best_line = -1
    tline = int(getattr(target, "lineno", 0) or 0)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            line = int(getattr(node, "lineno", 0) or 0)
            end = int(getattr(node, "end_lineno", 0) or 0)
            if line <= tline <= end and line > best_line:
                best = node.name
                best_line = line
    return best


def _enclosing_class_name(tree: ast.Module, target: ast.AST) -> str:
    best = ""
    best_line = -1
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            line = int(getattr(node, "lineno", 0) or 0)
            end = int(getattr(node, "end_lineno", 0) or 0)
            tline = int(getattr(target, "lineno", 0) or 0)
            if line <= tline <= end and line >= best_line:
                best = node.name
                best_line = line
    return best


# ---------------------------------------------------------------------------
# B2/B4 runtime side — duplicate detection + boot self-test
# ---------------------------------------------------------------------------


def find_custom_id_duplicates(views: Iterable[Any]) -> list[dict[str, Any]]:
    """Return (component_type, custom_id) keys claimed by >1 live view.

    Operates on the views' children exactly as discord.py's ViewStore
    keys them. A key claimed twice means one registration silently
    shadows the other — the B2 blocker.
    """

    owners: dict[tuple[Any, str], list[str]] = {}
    for view in views or []:
        if view is None:
            continue
        view_name = type(view).__name__
        try:
            children = list(getattr(view, "children", None) or [])
        except Exception:
            children = []
        for child in children:
            custom_id = getattr(child, "custom_id", None)
            if not custom_id:
                continue
            ctype = getattr(child, "type", None)
            ctype_value = getattr(ctype, "value", ctype)
            owners.setdefault((ctype_value, str(custom_id)), []).append(view_name)
    duplicates = []
    for (ctype_value, custom_id), names in sorted(
        owners.items(), key=lambda item: str(item[0][1])
    ):
        distinct = sorted(set(names))
        if len(names) > 1 and len(distinct) > 1:
            duplicates.append(
                {
                    "component_type": ctype_value,
                    "custom_id": custom_id,
                    "view_types": distinct,
                    "registrations": len(names),
                }
            )
    return duplicates


def boot_self_test(bot: Any) -> dict[str, Any]:
    """B4 restart-survival self-test over the bot's persistent views.

    Report-only: never mutates Discord state. Returns a plain dict the
    component runtime stores and ``component_runtime_status`` exposes
    for the future Check screen.
    """

    try:
        raw_views = getattr(bot, "persistent_views", None)
        if callable(raw_views):  # method-shaped doubles
            raw_views = raw_views()
        views = list(raw_views or [])
    except Exception:
        views = []
    duplicates = find_custom_id_duplicates(views)
    blockers = [
        "duplicate custom_id "
        f"{dup['custom_id']!r} claimed by {', '.join(dup['view_types'])}"
        for dup in duplicates
    ]
    names = sorted({type(view).__name__ for view in views if view is not None})
    return {
        "ok": not blockers,
        "persistent_view_count": len(views),
        "persistent_view_types": ",".join(names[:24]),
        "duplicate_custom_ids": duplicates,
        "blockers": blockers,
    }


__all__ = [
    "HOUSE_PICKER_MODULE",
    "RAW_SELECT_ALLOWLIST",
    "RAW_SELECT_TYPES",
    "REVIEWED_MULTI_FILE_CUSTOM_IDS",
    "SYNC_REGISTRAR_ALLOWLIST",
    "GateViolation",
    "PackageScan",
    "boot_self_test",
    "find_custom_id_duplicates",
    "scan_package",
]
