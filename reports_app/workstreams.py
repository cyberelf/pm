"""工作线: long-running lines of work inside a project.

A project has top-level workstreams and, one level down, 子工作线 (sub-
workstreams, `parent_id`); deeper nesting is rejected. Names stay unique per
project so a name always identifies one line. A parent's health rolls up
from its active children, and its activity counts theirs, so classifying
material to the most specific line never makes the parent look stale.

Workstreams follow the project's roles. Materials link to workstreams of
their own project, an account's TODOs link to workstreams of projects it can
upload materials to (one primary plus any related, each marked auto or manual), and weekly
snapshots keep a structured per-line record so the long-range view never has
to parse report Markdown. Health is derived deterministically.
"""

import json
import re
from datetime import date, timedelta

from .members import get_member_or_validation, resolve_owner
from .sharing import project_role, require_role, role_at_least
from .timeutil import current_week_key, get_zone, iso_now, parse_iso, utc_now, week_key_for
from .validation import ValidationError

WORKSTREAM_STATUSES = ("active", "paused", "done")
SNAPSHOT_STATUSES = ("advanced", "steady", "blocked")
LINK_SOURCES = ("auto", "manual")
MATRIX_WEEKS = 8
TIMELINE_FUTURE_MIN = 4
TIMELINE_FUTURE_MAX = 26
TODO_TITLE_LIMIT = 200
NAME_LIMIT = 60
SEED_NAME_LIMIT = 30


# ---------------------------------------------------------------- weeks


def previous_week_key(tz_name, weeks=1, now=None):
    return current_week_key(tz_name, now=(now or utc_now()) - timedelta(days=7 * weeks))


def recent_week_keys(tz_name, count=MATRIX_WEEKS, now=None):
    """Oldest first, ending with the current project week."""
    return [previous_week_key(tz_name, weeks, now) for weeks in range(count - 1, -1, -1)]


def local_today(tz_name):
    return utc_now().astimezone(get_zone(tz_name)).date()


def week_monday(week_key):
    year, week = week_key.split("-W")
    return date.fromisocalendar(int(year), int(week), 1)


def assert_current_week(tz_name, week_key):
    """Past weeks are locked: only the current week takes new snapshots."""
    if week_key != current_week_key(tz_name):
        raise ValidationError("过去的周已锁定，只能记录本周进展")


# ---------------------------------------------------------------- workstreams


def _text(value, limit):
    return str(value or "").strip()[:limit]


def _status(value, default="active"):
    status = str(value or default).strip()
    if status not in WORKSTREAM_STATUSES:
        raise ValidationError("workstream status must be active, paused or done")
    return status


def _target_date(value):
    value = str(value or "").strip()
    if not value:
        return ""
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("workstream target date must be YYYY-MM-DD") from exc
    return value


def tree_order(rows):
    """Top-level workstreams by position, each followed by its children."""
    ids = {row["id"] for row in rows}
    children = {}
    for row in rows:
        if row["parent_id"] in ids:
            children.setdefault(row["parent_id"], []).append(row)
    ordered = []
    for row in rows:
        if row["parent_id"] not in ids:
            ordered.append(row)
            ordered += children.get(row["id"], [])
    return ordered


def list_workstreams(conn, project_id):
    """Workstreams in display order (tree order)."""
    return tree_order(conn.execute(
        "SELECT * FROM workstreams WHERE project_id = ? ORDER BY position, id", (project_id,)
    ).fetchall())


def workstream_paths(rows):
    """{id: "父 / 子"} display paths."""
    names = {row["id"]: row["name"] for row in rows}
    return {
        row["id"]: f"{names[row['parent_id']]} / {row['name']}" if row["parent_id"] in names else row["name"]
        for row in rows
    }


def _parent_id(conn, project_id, value, workstream_id=None):
    """Validate a parent: same project, itself top-level, not the line
    itself, and the line must not have children of its own."""
    if value in (None, "", 0, "0"):
        return None
    try:
        parent_id = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid parent workstream id") from exc
    if parent_id == workstream_id:
        raise ValidationError("a workstream cannot be its own parent")
    parent = conn.execute(
        "SELECT parent_id FROM workstreams WHERE id = ? AND project_id = ?", (parent_id, project_id)
    ).fetchone()
    if not parent:
        raise ValidationError("parent workstream does not belong to this project")
    if parent["parent_id"]:
        raise ValidationError("子工作线下不能再建子工作线（最多两级）")
    if workstream_id and conn.execute("SELECT 1 FROM workstreams WHERE parent_id = ?", (workstream_id,)).fetchone():
        raise ValidationError("这条工作线有子工作线，不能再挂到其他工作线下")
    return parent_id


def get_workstream(conn, project_id, workstream_id):
    row = conn.execute(
        "SELECT * FROM workstreams WHERE id = ? AND project_id = ?", (workstream_id, project_id)
    ).fetchone()
    if not row:
        raise LookupError("workstream not found")
    return row


def resolve_workstream(conn, project_id, ref):
    """A workstream of the project by ID or exact name."""
    ref = str(ref or "").strip()
    if not ref:
        raise ValidationError("workstream is required")
    rows = list_workstreams(conn, project_id)
    row = next((r for r in rows if str(r["id"]) == ref), None) or next((r for r in rows if r["name"] == ref), None)
    if not row:
        raise LookupError(f"workstream not found: {ref} (see `project workstreams list`)")
    return row


def _assert_unique_name(conn, project_id, name, exclude_id=None):
    row = conn.execute(
        "SELECT id FROM workstreams WHERE project_id = ? AND name = ? AND id != ?",
        (project_id, name, exclude_id or 0),
    ).fetchone()
    if row:
        raise ValidationError(f"workstream name already exists: {name}")


def create_workstream(conn, project_id, payload):
    name = _text(payload.get("name"), NAME_LIMIT)
    if not name:
        raise ValidationError("workstream name is required")
    _assert_unique_name(conn, project_id, name)
    now = iso_now()
    position = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM workstreams WHERE project_id = ?", (project_id,)
    ).fetchone()[0]
    owner_member_id, owner_label = resolve_owner(conn, project_id, payload)
    parent_id = _parent_id(conn, project_id, payload.get("parent_id"))
    status = _status(payload.get("status"))
    cur = conn.execute(
        """
        INSERT INTO workstreams (project_id, parent_id, name, goal, owner_member_id, owner_label, status, target_date, position, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            project_id,
            parent_id,
            name,
            _text(payload.get("goal"), 2000),
            owner_member_id,
            owner_label,
            status,
            _target_date(payload.get("target_date")),
            position,
            now,
            now,
        ),
    )
    if status != "done" and parent_id:
        _reopen_parent(conn, parent_id, now)
    return cur.lastrowid


def _reopen_parent(conn, parent_id, now):
    """An open sub-workstream never sits under a closed parent."""
    conn.execute("UPDATE workstreams SET status = 'active', updated_at = ? WHERE id = ? AND status = 'done'", (now, parent_id))


def update_workstream(conn, project_id, workstream_id, payload):
    row = get_workstream(conn, project_id, workstream_id)
    name = _text(payload.get("name", row["name"]), NAME_LIMIT)
    if not name:
        raise ValidationError("workstream name is required")
    _assert_unique_name(conn, project_id, name, workstream_id)
    owner_member_id, owner_label = resolve_owner(conn, project_id, payload, (row["owner_member_id"], row["owner_label"]))
    values = (
        name,
        _text(payload.get("goal", row["goal"]), 2000),
        owner_member_id,
        owner_label,
        _status(payload.get("status", row["status"])),
        _target_date(payload.get("target_date", row["target_date"])),
        _parent_id(conn, project_id, payload["parent_id"], workstream_id) if "parent_id" in payload else row["parent_id"],
    )
    if values == (row["name"], row["goal"], row["owner_member_id"], row["owner_label"], row["status"], row["target_date"], row["parent_id"]):
        return
    now = iso_now()
    conn.execute(
        "UPDATE workstreams SET name = ?, goal = ?, owner_member_id = ?, owner_label = ?, status = ?, target_date = ?, parent_id = ?, updated_at = ? WHERE id = ?",
        (*values, now, workstream_id),
    )
    if values[4] == "done" and row["status"] != "done":
        # closing a parent closes its sub-workstreams too
        conn.execute(
            "UPDATE workstreams SET status = 'done', updated_at = ? WHERE parent_id = ? AND status != 'done'",
            (now, workstream_id),
        )
    elif values[4] != "done" and values[6] and (row["status"] == "done" or values[6] != row["parent_id"]):
        _reopen_parent(conn, values[6], now)
    if values[6] != row["parent_id"]:
        # a line that changes level goes last among its new siblings
        conn.execute(
            "UPDATE workstreams SET position = (SELECT COALESCE(MAX(position), -1) + 1 FROM workstreams WHERE project_id = ?) WHERE id = ?",
            (project_id, workstream_id),
        )


def delete_workstream(conn, project_id, workstream_id):
    """Children become top-level lines; nothing of theirs is removed."""
    get_workstream(conn, project_id, workstream_id)
    conn.execute("UPDATE workstreams SET parent_id = NULL WHERE parent_id = ?", (workstream_id,))
    conn.execute("DELETE FROM workstreams WHERE id = ?", (workstream_id,))
    # milestones keep their place in the plan but lose the dangling link
    plan = conn.execute("SELECT milestones_json FROM project_plans WHERE project_id = ?", (project_id,)).fetchone()
    if plan:
        milestones = json.loads(plan["milestones_json"] or "[]")
        changed = False
        for item in milestones:
            if isinstance(item, dict) and str(item.get("workstream_id") or "") == str(workstream_id):
                item.pop("workstream_id", None)
                changed = True
        if changed:
            conn.execute(
                "UPDATE project_plans SET milestones_json = ? WHERE project_id = ?",
                (json.dumps(milestones), project_id),
            )


def reorder_workstreams(conn, project_id, ids):
    if not isinstance(ids, list):
        raise ValidationError("workstream order must be a list of ids")
    existing = {row["id"] for row in list_workstreams(conn, project_id)}
    try:
        order = [int(item) for item in ids]
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid workstream id") from exc
    if set(order) != existing or len(order) != len(existing):
        raise ValidationError("workstream order must list every workstream of the project once")
    for index, workstream_id in enumerate(order):
        conn.execute("UPDATE workstreams SET position = ? WHERE id = ?", (index, workstream_id))


_LIST_MARKER = re.compile(r"^[ \t\u3000]*(?:\d+\.\d+[.、)）]?|\d+[.、)）]|[（(]\d+[)）]|[-*•·])\s*")
_SUB_MARKER = re.compile(r"^(?:[ \t\u3000]+|\d+\.\d+)")


def parse_objective_lines(text):
    """(name, goal, is_sub) per numbered or bulleted objective line; the name
    is the first clause, the goal the whole line. An indented line or a
    `1.1`-style number under a top-level line marks a 子工作线."""
    result = []
    for line in (text or "").splitlines():
        if not _LIST_MARKER.match(line):
            continue
        goal = _LIST_MARKER.sub("", line, count=1).strip()
        if not goal:
            continue
        name = re.split(r"[，,：:；;。]", goal, maxsplit=1)[0].strip()[:SEED_NAME_LIMIT] or goal[:SEED_NAME_LIMIT]
        is_sub = bool(result) and bool(_SUB_MARKER.match(line))
        result.append((name, goal, is_sub))
    return result


def seed_from_objectives(conn, project_id):
    plan = conn.execute("SELECT objectives FROM project_plans WHERE project_id = ?", (project_id,)).fetchone()
    lines = parse_objective_lines(plan["objectives"] if plan else "")
    if not lines:
        raise ValidationError("项目目标里没有编号或列表行，无法生成工作线")
    rows = list_workstreams(conn, project_id)
    existing = {row["name"]: row for row in rows}
    created, parent = [], None
    for name, goal, is_sub in lines:
        row = existing.get(name)
        if not is_sub:
            parent = row["id"] if row and not row["parent_id"] else None
            if row:
                continue
        elif row:
            continue
        workstream_id = create_workstream(conn, project_id, {
            "name": name, "goal": goal, "parent_id": parent if is_sub else None,
        })
        existing[name] = {"id": workstream_id, "parent_id": parent if is_sub else None}
        if not is_sub:
            parent = workstream_id
        created.append(workstream_id)
    return created


# ---------------------------------------------------------------- links


def _link_ids(primary, related):
    def as_id(value):
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError("invalid workstream id") from exc

    primary_id = as_id(primary) if primary not in (None, "", 0, "0") else None
    related_ids = []
    for value in related or []:
        workstream_id = as_id(value)
        if workstream_id != primary_id and workstream_id not in related_ids:
            related_ids.append(workstream_id)
    if primary_id is None and related_ids:
        raise ValidationError("related workstreams need a primary workstream")
    return primary_id, related_ids


def set_material_links(conn, project_id, material_id, primary=None, related=(), source="manual"):
    """Replace a material's links. Every workstream must belong to the
    material's project."""
    if not conn.execute("SELECT 1 FROM materials WHERE id = ? AND project_id = ?", (material_id, project_id)).fetchone():
        raise LookupError("material not found")
    primary_id, related_ids = _link_ids(primary, related)
    for workstream_id in ([primary_id] if primary_id else []) + related_ids:
        if not conn.execute("SELECT 1 FROM workstreams WHERE id = ? AND project_id = ?", (workstream_id, project_id)).fetchone():
            raise ValidationError("workstream does not belong to this project")
    conn.execute("DELETE FROM material_workstreams WHERE material_id = ?", (material_id,))
    now = iso_now()
    for workstream_id in ([primary_id] if primary_id else []) + related_ids:
        conn.execute(
            "INSERT INTO material_workstreams (material_id, workstream_id, is_primary, source, created_at) VALUES (?, ?, ?, ?, ?)",
            (material_id, workstream_id, int(workstream_id == primary_id), source, now),
        )


def material_has_manual_links(conn, material_id):
    return bool(conn.execute(
        "SELECT 1 FROM material_workstreams WHERE material_id = ? AND source = 'manual'", (material_id,)
    ).fetchone())


def auto_link_material(conn, project_id, material_id, workstream_id):
    """Agent suggestion: applied only to an unassigned material and only to an
    active workstream of its project; unknown ids are ignored."""
    try:
        workstream_id = int(workstream_id)
    except (TypeError, ValueError):
        return False
    if conn.execute("SELECT 1 FROM material_workstreams WHERE material_id = ?", (material_id,)).fetchone():
        return False
    if not conn.execute(
        "SELECT 1 FROM workstreams WHERE id = ? AND project_id = ? AND status = 'active'", (workstream_id, project_id)
    ).fetchone():
        return False
    set_material_links(conn, project_id, material_id, workstream_id, (), source="auto")
    return True


def set_todo_links(conn, user_id, todo_id, primary=None, related=()):
    """Replace a TODO's links; the TODO must be the caller's and every
    workstream must sit in a project the caller can upload materials to."""
    if not conn.execute("SELECT 1 FROM todos WHERE id = ? AND user_id = ?", (todo_id, user_id)).fetchone():
        raise ValidationError("TODO not found")
    primary_id, related_ids = _link_ids(primary, related)
    for workstream_id in ([primary_id] if primary_id else []) + related_ids:
        row = conn.execute("SELECT project_id FROM workstreams WHERE id = ?", (workstream_id,)).fetchone()
        role = project_role(conn, row["project_id"], user_id) if row else None
        if role is None:
            raise ValidationError("workstream not found")
        require_role(role, "upload")
    conn.execute("DELETE FROM todo_workstreams WHERE todo_id = ?", (todo_id,))
    now = iso_now()
    for workstream_id in ([primary_id] if primary_id else []) + related_ids:
        conn.execute(
            "INSERT INTO todo_workstreams (todo_id, workstream_id, is_primary, source, created_at) VALUES (?, ?, ?, 'manual', ?)",
            (todo_id, workstream_id, int(workstream_id == primary_id), now),
        )


def copy_todo_links_to_material(conn, todo_id, project_id, material_id):
    links = conn.execute(
        """
        SELECT tw.workstream_id, tw.is_primary FROM todo_workstreams tw
        JOIN workstreams w ON w.id = tw.workstream_id
        WHERE tw.todo_id = ? AND w.project_id = ?
        ORDER BY tw.is_primary DESC
        """,
        (todo_id, project_id),
    ).fetchall()
    if not links:
        return
    primary = next((r["workstream_id"] for r in links if r["is_primary"]), links[0]["workstream_id"])
    related = [r["workstream_id"] for r in links if r["workstream_id"] != primary]
    set_material_links(conn, project_id, material_id, primary, related, source="manual")


def material_links_map(conn, project_id):
    """{material_id: {"primary": id|None, "related": [ids], "source": ...}}"""
    result = {}
    for row in conn.execute(
        """
        SELECT mw.material_id, mw.workstream_id, mw.is_primary, mw.source
        FROM material_workstreams mw JOIN materials m ON m.id = mw.material_id
        WHERE m.project_id = ? ORDER BY mw.is_primary DESC, mw.workstream_id
        """,
        (project_id,),
    ):
        entry = result.setdefault(row["material_id"], {"primary": None, "related": [], "source": row["source"]})
        if row["is_primary"]:
            entry["primary"] = row["workstream_id"]
        else:
            entry["related"].append(row["workstream_id"])
    return result


def todo_links_map(conn, user_id):
    """{todo_id: {"primary": {...}|None, "related": [{...}]}} with workstream
    and project names, limited to workstreams the account can still read."""
    result = {}
    for row in conn.execute(
        """
        SELECT tw.todo_id, tw.workstream_id, tw.is_primary, w.name, w.project_id, p.name AS project_name,
               pw.name AS parent_name
        FROM todo_workstreams tw
        JOIN todos t ON t.id = tw.todo_id
        JOIN workstreams w ON w.id = tw.workstream_id
        JOIN projects p ON p.id = w.project_id
        LEFT JOIN workstreams pw ON pw.id = w.parent_id
        WHERE t.user_id = ?
        ORDER BY tw.is_primary DESC, tw.workstream_id
        """,
        (user_id,),
    ):
        if project_role(conn, row["project_id"], user_id) is None:
            continue
        item = {
            "id": row["workstream_id"], "name": row["name"], "project_id": row["project_id"],
            "project_name": row["project_name"],
            "path": f"{row['parent_name']} / {row['name']}" if row["parent_name"] else row["name"],
        }
        entry = result.setdefault(row["todo_id"], {"primary": None, "related": []})
        if row["is_primary"]:
            entry["primary"] = item
        else:
            entry["related"].append(item)
    return result


def todo_workstream_options(conn, user_id):
    """Workstreams the account may link its TODOs to, grouped by project."""
    from .sharing import ACCESSIBLE_PROJECTS_SQL

    groups = []
    for project in conn.execute(
        f"SELECT id, name FROM projects WHERE id IN {ACCESSIBLE_PROJECTS_SQL} ORDER BY name",
        (user_id, user_id),
    ).fetchall():
        role = project_role(conn, project["id"], user_id)
        if not role_at_least(role, "upload"):
            continue
        rows = list_workstreams(conn, project["id"])
        paths = workstream_paths(rows)
        items = [
            {"id": row["id"], "name": row["name"], "path": paths[row["id"]], "parent_id": row["parent_id"], "status": row["status"]}
            for row in rows
            if row["status"] != "done"
        ]
        if items:
            groups.append({"project_id": project["id"], "project_name": project["name"], "workstreams": items})
    return groups


# ---------------------------------------------------------------- snapshots


def upsert_snapshot(conn, workstream_id, week_key, status, summary, next_step="", source="generated", overwrite_manual=False):
    status = status if status in SNAPSHOT_STATUSES else "steady"
    existing = conn.execute(
        "SELECT source FROM workstream_weekly WHERE workstream_id = ? AND week_key = ?", (workstream_id, week_key)
    ).fetchone()
    if existing and existing["source"] == "manual" and not overwrite_manual:
        return False
    now = iso_now()
    conn.execute(
        """
        INSERT INTO workstream_weekly (workstream_id, week_key, status, summary, next_step, source, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(workstream_id, week_key) DO UPDATE SET status = excluded.status, summary = excluded.summary,
            next_step = excluded.next_step, source = excluded.source, updated_at = excluded.updated_at
        """,
        (workstream_id, week_key, status, _text(summary, 300), _text(next_step, 300), source, now, now),
    )
    return True


def save_manual_snapshot(conn, project_id, workstream_id, payload):
    get_workstream(conn, project_id, workstream_id)
    tz_name = conn.execute("SELECT timezone FROM projects WHERE id = ?", (project_id,)).fetchone()["timezone"]
    week_key = str(payload.get("week_key") or "").strip() or current_week_key(tz_name)
    if not re.fullmatch(r"\d{4}-W\d{2}", week_key):
        raise ValidationError("week_key must look like 2026-W47")
    assert_current_week(tz_name, week_key)
    status = str(payload.get("status") or "steady")
    if status not in SNAPSHOT_STATUSES:
        raise ValidationError("snapshot status must be advanced, steady or blocked")
    summary = _text(payload.get("summary"), 300)
    if not summary:
        raise ValidationError("snapshot summary is required")
    upsert_snapshot(conn, workstream_id, week_key, status, summary, payload.get("next_step"), source="manual", overwrite_manual=True)


def week_materials_by_workstream(conn, project_id, tz_name, week_key, per_workstream=15):
    """{workstream_id: [{"id", "filename", "summary", "primary"}]} for
    materials created in the week, primary links first."""
    result = {}
    for row in conn.execute(
        """
        SELECT m.id, m.filename, substr(m.summary, 1, 300) AS summary,
            substr(m.extracted_text, 1, 300) AS extracted_text, m.source_type, m.created_at, mw.workstream_id, mw.is_primary
        FROM material_workstreams mw JOIN materials m ON m.id = mw.material_id
        WHERE m.project_id = ? ORDER BY mw.is_primary DESC, m.id DESC
        """,
        (project_id,),
    ):
        created = parse_iso(row["created_at"])
        if not created or week_key_for(created, tz_name) != week_key:
            continue
        items = result.setdefault(row["workstream_id"], [])
        if len(items) < per_workstream:
            summary = row["summary"] or (row["extracted_text"] if row["source_type"] == "manual" else "")
            items.append({"id": row["id"], "filename": row["filename"], "summary": summary or "", "primary": bool(row["is_primary"])})
    return result


# ---------------------------------------------------------------- 工作线 TODO
#
# Follow-ups of a workstream are ordinary TODOs linked to it. TODOs stay
# private to their account: a viewer sees their own, the project owner also
# sees the members' (read-only). AI 整理 creates its follow-ups as TODOs of
# the workstream's 负责人 account (or the project owner) and may close only
# its own ones nobody has edited (todos.source = 'auto'). A TODO can be
# assigned to a 项目组成员 (todos.assignee_member_id): a member whose account
# can open the project gets the TODO on their own board, anyone else (a
# free-text member) is recorded as the assignee on the assigner's board.

AGENT_CLOSE_REASON = "AI 整理：本周证据显示已完成"


def normalize_title(title):
    return re.sub(r"[\s，,。.;；:：!！?？、\"'“”‘’（）()]+", "", str(title or "")).lower()


def workstream_todo_user(conn, workstream_id):
    """Whose board an agent follow-up lands on: the 负责人's account when it
    can still open the project, else the project owner."""
    row = conn.execute(
        """
        SELECT w.project_id, p.user_id AS owner_id, m.user_id AS member_user_id
        FROM workstreams w JOIN projects p ON p.id = w.project_id
        LEFT JOIN project_members m ON m.id = w.owner_member_id
        WHERE w.id = ?
        """,
        (workstream_id,),
    ).fetchone()
    if not row:
        return None
    member = row["member_user_id"]
    if member and project_role(conn, row["project_id"], member) is not None:
        return member
    return row["owner_id"]


def link_agent_todo(conn, user_id, workstream_id, title, description="", status="todo", now=None):
    now = now or iso_now()
    owner = conn.execute("SELECT owner_member_id FROM workstreams WHERE id = ?", (workstream_id,)).fetchone()
    cur = conn.execute(
        """
        INSERT INTO todos (title, description, status, user_id, source, assignee_member_id, created_at, updated_at, position)
        VALUES (?, ?, ?, ?, 'auto', ?, ?, ?, (SELECT COALESCE(MIN(position), 0) - 1 FROM todos WHERE user_id = ? AND status = ?))
        """,
        (title, description, status, user_id, owner["owner_member_id"] if owner else None, now, now, user_id, status),
    )
    conn.execute(
        "INSERT INTO todo_workstreams (todo_id, workstream_id, is_primary, source, created_at) VALUES (?, ?, 1, 'auto', ?)",
        (cur.lastrowid, workstream_id, now),
    )
    return cur.lastrowid


def add_agent_todos(conn, workstream_id, titles, limit=3):
    """New follow-ups the agent found in this week's evidence; a title that
    matches any TODO linked to the workstream (open or closed) is skipped."""
    seen = {
        normalize_title(r["title"])
        for r in conn.execute(
            "SELECT t.title FROM todo_workstreams tw JOIN todos t ON t.id = tw.todo_id WHERE tw.workstream_id = ?",
            (workstream_id,),
        )
    }
    user_id = workstream_todo_user(conn, workstream_id)
    added, now = 0, iso_now()
    if not user_id:
        return 0
    for title in titles or []:
        title = _text(title, TODO_TITLE_LIMIT)
        key = normalize_title(title)
        if not key or key in seen or added >= limit:
            continue
        link_agent_todo(conn, user_id, workstream_id, title, now=now)
        seen.add(key)
        added += 1
    return added


def close_agent_todos(conn, workstream_id, todo_ids):
    """The agent may close only its own open TODOs that nobody edited."""
    ids = [i for i in todo_ids or [] if isinstance(i, int)]
    if not ids:
        return 0
    rows = conn.execute(
        f"""
        SELECT t.id, t.user_id FROM todos t JOIN todo_workstreams tw ON tw.todo_id = t.id
        WHERE tw.workstream_id = ? AND t.source = 'auto' AND t.status IN ('todo', 'doing')
          AND t.id IN ({",".join("?" for _ in ids)})
        """,
        (workstream_id, *ids),
    ).fetchall()
    now = iso_now()
    for row in rows:
        conn.execute(
            """
            UPDATE todos SET status = 'closed', close_reason = ?, closed_at = ?, updated_at = ?,
                position = (SELECT COALESCE(MIN(position), 0) - 1 FROM todos WHERE user_id = ? AND status = 'closed')
            WHERE id = ?
            """,
            (AGENT_CLOSE_REASON, now, now, row["user_id"], row["id"]),
        )
    return len(rows)


def _member_board(conn, project_id, member):
    """The account a member's TODOs live on, or None for a free-text member
    or an account that is disabled or cannot open the project."""
    if not member or not member["user_id"]:
        return None
    user = conn.execute("SELECT enabled FROM users WHERE id = ?", (member["user_id"],)).fetchone()
    if not user or not user["enabled"] or project_role(conn, project_id, member["user_id"]) is None:
        return None
    return member["user_id"]


def assign_workstream_todo(conn, project_id, workstream_id, todo_id, member_id, actor_id):
    """Assign an open TODO linked to the workstream to a project member
    (empty clears it). The TODO's own account or the project owner may
    assign. It moves to the member's board when the member's account can
    open the project, else to the assigner's board with the member recorded
    as assignee. Not a content edit: an AI TODO stays the agent's."""
    get_workstream(conn, project_id, workstream_id)
    row = conn.execute(
        """
        SELECT t.* FROM todos t JOIN todo_workstreams tw ON tw.todo_id = t.id
        WHERE t.id = ? AND tw.workstream_id = ?
        """,
        (todo_id, workstream_id),
    ).fetchone()
    owner = conn.execute("SELECT user_id FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row or (row["user_id"] != actor_id and owner["user_id"] != actor_id):
        raise ValidationError("TODO not found")
    if row["status"] == "closed":
        raise ValidationError("已关闭的 TODO 不能再分配")
    member = None
    if member_id not in (None, "", 0, "0"):
        member = get_member_or_validation(conn, project_id, member_id)
    target = _member_board(conn, project_id, member) or actor_id
    assignee = member["id"] if member else None
    if assignee == row["assignee_member_id"] and target == row["user_id"]:
        return target
    position = row["position"]
    if target != row["user_id"]:
        position = conn.execute(
            "SELECT COALESCE(MIN(position), 0) - 1 FROM todos WHERE user_id = ? AND status = ?",
            (target, row["status"]),
        ).fetchone()[0]
    conn.execute(
        "UPDATE todos SET assignee_member_id = ?, user_id = ?, position = ?, updated_at = ? WHERE id = ?",
        (assignee, target, position, iso_now(), row["id"]),
    )
    return target


def open_todos_for_prompt(conn, workstream_id, limit=20):
    return [
        {"id": r["id"], "title": r["title"]}
        for r in conn.execute(
            """
            SELECT t.id, t.title FROM todo_workstreams tw JOIN todos t ON t.id = tw.todo_id
            WHERE tw.workstream_id = ? AND t.status IN ('todo', 'doing') ORDER BY t.id LIMIT ?
            """,
            (workstream_id, limit),
        )
    ]


def _todo_scope(conn, project_id, viewer_id):
    """SQL filter and params for the TODOs a viewer may see in a project: all
    of them for the project owner (or no viewer), else only their own."""
    if viewer_id is None:
        return "", ()
    owner = conn.execute("SELECT user_id FROM projects WHERE id = ?", (project_id,)).fetchone()
    if owner and owner["user_id"] == viewer_id:
        return "", ()
    return " AND t.user_id = ?", (viewer_id,)


def _todo_counts(conn, project_id, viewer_id):
    scope, params = _todo_scope(conn, project_id, viewer_id)
    counts = {}
    for r in conn.execute(
        f"""
        SELECT tw.workstream_id, t.status FROM todo_workstreams tw
        JOIN todos t ON t.id = tw.todo_id JOIN workstreams w ON w.id = tw.workstream_id
        WHERE w.project_id = ?{scope}
        """,
        (project_id, *params),
    ):
        c = counts.setdefault(r["workstream_id"], {"open": 0, "done": 0})
        c["done" if r["status"] == "closed" else "open"] += 1
    return counts


def workstream_todos(conn, project_id, workstream_id, viewer_id, closed_limit=20):
    """Open TODOs linked to the workstream, then the most recently closed."""
    scope, params = _todo_scope(conn, project_id, viewer_id)
    sql = f"""
        SELECT t.id, t.title, t.description, t.status, t.source, t.starred, t.user_id, t.updated_at, t.closed_at, t.close_reason,
               tw.is_primary, u.username,
               COALESCE(am.id, bm.id) AS assignee_member_id, COALESCE(am.name, bm.name, u.username) AS assignee_name
        FROM todo_workstreams tw JOIN todos t ON t.id = tw.todo_id LEFT JOIN users u ON u.id = t.user_id
        LEFT JOIN project_members am ON am.id = t.assignee_member_id AND am.project_id = ?
        LEFT JOIN project_members bm ON bm.user_id = t.user_id AND bm.project_id = ?
        WHERE tw.workstream_id = ?{scope} AND {{status}}
    """
    head = (project_id, project_id, workstream_id, *params)
    open_rows = conn.execute(
        sql.format(status="t.status != 'closed'") + " ORDER BY t.status = 'todo', t.starred DESC, t.position, t.id DESC",
        head,
    ).fetchall()
    closed_rows = conn.execute(
        sql.format(status="t.status = 'closed'") + " ORDER BY t.closed_at DESC, t.id DESC LIMIT ?",
        (*head, closed_limit),
    ).fetchall()
    return [
        {**dict(r), "is_primary": bool(r["is_primary"]), "mine": r["user_id"] == viewer_id}
        for r in [*open_rows, *closed_rows]
    ]


# ---------------------------------------------------------------- health


def _plan_milestones(conn, project_id):
    from .plans import load_plan

    return load_plan(conn, project_id)["milestones"]


def _children(rows):
    result = {}
    for row in rows:
        if row["parent_id"]:
            result.setdefault(row["parent_id"], []).append(row["id"])
    return result


def workstream_conditions(conn, project_id, tz_name):
    """Per workstream: overdue / stale flags with reasons, from deterministic
    rules over dates, milestones and linked material and PR / issue
    activity."""
    today = local_today(tz_name).isoformat()
    window = {current_week_key(tz_name), previous_week_key(tz_name)}
    previous = previous_week_key(tz_name)
    milestones = _plan_milestones(conn, project_id)
    recent = {}
    for row in conn.execute(
        """
        SELECT mw.workstream_id, m.created_at FROM material_workstreams mw
        JOIN materials m ON m.id = mw.material_id WHERE m.project_id = ?
        """,
        (project_id,),
    ):
        created = parse_iso(row["created_at"])
        if created and week_key_for(created, tz_name) in window:
            recent[row["workstream_id"]] = recent.get(row["workstream_id"], 0) + 1
    from .workstream_git import activity_counts

    for workstream_id, weeks in activity_counts(conn, project_id).items():
        recent[workstream_id] = recent.get(workstream_id, 0) + sum(n for week, n in weeks.items() if week in window)
    rows = list_workstreams(conn, project_id)
    children = _children(rows)
    result = {}
    for row in rows:
        overdue, stale = [], False
        if row["status"] == "active":
            if row["target_date"] and row["target_date"] < today:
                overdue.append(f"目标日期 {row['target_date']} 已过")
            for item in milestones:
                if (
                    str(item.get("workstream_id") or "") == str(row["id"])
                    and item.get("target_date") and item["target_date"] < today
                    and item.get("status") != "complete"
                ):
                    overdue.append(f"里程碑「{item.get('title', '')}」逾期（{item['target_date']}）")
            created = parse_iso(row["created_at"])
            older = bool(created and week_key_for(created, tz_name) < previous)
            activity = recent.get(row["id"], 0) + sum(recent.get(child, 0) for child in children.get(row["id"], []))
            stale = older and not activity
        result[row["id"]] = {
            "overdue": overdue,
            "stale": stale,
            "recent_materials": recent.get(row["id"], 0),
        }
    return result


def health_of(row, condition):
    if row["status"] == "done":
        return "complete"
    if row["status"] == "paused":
        return "paused"
    if condition["overdue"]:
        return "blocked"
    if condition["stale"]:
        return "at risk"
    return "on track"


HEALTH_RANK = {"on track": 0, "at risk": 1, "blocked": 2}


def roll_up(items):
    """An active parent takes the worst health of itself and its active
    children; `child_alerts` names the children that pulled it down."""
    by_id = {item["id"]: item for item in items}
    for item in items:
        kids = [by_id[i] for i in item["children"] if i in by_id]
        item["child_alerts"] = []
        if item["status"] != "active":
            continue
        for kid in kids:
            if kid["status"] == "active" and HEALTH_RANK.get(kid["health"], 0) > 0:
                item["child_alerts"].append(f"子工作线「{kid['name']}」{'受阻' if kid['health'] == 'blocked' else '有风险'}")
                if HEALTH_RANK[kid["health"]] > HEALTH_RANK.get(item["health"], 0):
                    item["health"] = kid["health"]
    return items


# ---------------------------------------------------------------- payloads


def _item(row, condition, paths=None, children=None, todos=None):
    todo = (todos or {}).get(row["id"], {"open": 0, "done": 0})
    return {
        "id": row["id"],
        "name": row["name"],
        "parent_id": row["parent_id"],
        "path": (paths or {}).get(row["id"], row["name"]),
        "children": (children or {}).get(row["id"], []),
        "goal": row["goal"],
        "owner_member_id": row["owner_member_id"],
        "owner_label": row["owner_label"],
        "status": row["status"],
        "target_date": row["target_date"],
        "position": row["position"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "health": health_of(row, condition),
        "own_health": health_of(row, condition),
        "overdue_reasons": condition["overdue"],
        "recent_materials": condition["recent_materials"],
        "todos_open": todo["open"],
        "todos_done": todo["done"],
    }


def workstream_overview(conn, project_id, tz_name, weeks=MATRIX_WEEKS, viewer_id=None):
    """The matrix payload: workstreams with health, per-week snapshot cells
    and current-week linked material counts, plus the unassigned count.
    TODO counts cover what the viewer may see (all of them without one)."""
    rows = list_workstreams(conn, project_id)
    week_keys = recent_week_keys(tz_name, weeks)
    current = week_keys[-1]
    conditions = workstream_conditions(conn, project_id, tz_name)
    snapshots = {}
    if rows:
        for snap in conn.execute(
            f"""
            SELECT workstream_id, week_key, status, summary, next_step, source, updated_at
            FROM workstream_weekly
            WHERE workstream_id IN ({",".join("?" for _ in rows)}) AND week_key >= ?
            """,
            (*[r["id"] for r in rows], week_keys[0]),
        ):
            snapshots.setdefault(snap["workstream_id"], {})[snap["week_key"]] = dict(snap)
    counts, totals, last_at = {}, {}, {}
    for row in conn.execute(
        """
        SELECT mw.workstream_id, m.created_at FROM material_workstreams mw
        JOIN materials m ON m.id = mw.material_id WHERE m.project_id = ?
        """,
        (project_id,),
    ):
        totals[row["workstream_id"]] = totals.get(row["workstream_id"], 0) + 1
        created = parse_iso(row["created_at"])
        if created:
            week = week_key_for(created, tz_name)
            counts.setdefault(row["workstream_id"], {})
            counts[row["workstream_id"]][week] = counts[row["workstream_id"]].get(week, 0) + 1
            if row["created_at"] > last_at.get(row["workstream_id"], ""):
                last_at[row["workstream_id"]] = row["created_at"]
    from .workstream_git import activity_counts, unassigned_week_items

    git = activity_counts(conn, project_id)
    milestones = _plan_milestones(conn, project_id)
    paths, children = workstream_paths(rows), _children(rows)
    todos = _todo_counts(conn, project_id, viewer_id)
    items = []
    for row in rows:
        item = _item(row, conditions[row["id"]], paths, children, todos)
        item["material_total"] = totals.get(row["id"], 0)
        item["git_week"] = git.get(row["id"], {}).get(current, 0)
        item["last_material_at"] = last_at.get(row["id"], "")
        item["milestones"] = [m for m in milestones if str(m.get("workstream_id") or "") == str(row["id"])]
        item["cells"] = [
            {
                "week_key": week,
                "snapshot": snapshots.get(row["id"], {}).get(week),
                "materials": counts.get(row["id"], {}).get(week, 0),
                "git": git.get(row["id"], {}).get(week, 0),
            }
            for week in week_keys
        ]
        items.append(item)
    roll_up(items)
    unassigned = conn.execute(
        """
        SELECT COUNT(*) FROM materials m WHERE m.project_id = ?
        AND NOT EXISTS (SELECT 1 FROM material_workstreams mw WHERE mw.material_id = m.id)
        """,
        (project_id,),
    ).fetchone()[0]
    organized = conn.execute(
        "SELECT MAX(completed_at) FROM generation_jobs WHERE project_id = ? AND trigger_type = 'workstreams' AND status = 'success'",
        (project_id,),
    ).fetchone()[0]
    return {
        "weeks": week_keys,
        "current_week": current,
        "today": local_today(tz_name).isoformat(),
        "timeline": timeline_weeks(week_keys, items, local_today(tz_name)),
        "workstreams": items,
        "unassigned_materials": unassigned,
        "unassigned_git": unassigned_week_items(conn, project_id, current),
        "organized_at": organized or "",
    }


def timeline_weeks(week_keys, items, today):
    """Weeks for the progress view: the matrix weeks plus enough future weeks
    to reach the latest target or milestone date (4 to 26 ahead)."""
    dates = []
    for item in items:
        dates.append(item["target_date"])
        dates += [m.get("target_date") for m in item["milestones"]]
    horizon = max([d for d in dates if d] or [""])
    first = week_monday(week_keys[0])
    current = week_monday(week_keys[-1])
    future = TIMELINE_FUTURE_MIN
    if horizon:
        try:
            future = (date.fromisoformat(horizon) - current).days // 7 + 1
        except ValueError:
            pass
    future = max(TIMELINE_FUTURE_MIN, min(TIMELINE_FUTURE_MAX, future))
    weeks = []
    for offset in range(len(week_keys) + future):
        monday = first + timedelta(days=7 * offset)
        year, week, _ = monday.isocalendar()
        weeks.append({"week_key": f"{year}-W{week:02d}", "start": monday.isoformat()})
    return weeks


def workstream_detail(conn, project_id, workstream_id, tz_name, user_id, material_limit=200):
    row = get_workstream(conn, project_id, workstream_id)
    rows = list_workstreams(conn, project_id)
    conditions = workstream_conditions(conn, project_id, tz_name)
    paths, children = workstream_paths(rows), _children(rows)
    family = [r for r in rows if r["id"] == row["id"] or r["parent_id"] == row["id"]]
    todos = _todo_counts(conn, project_id, user_id)
    members = roll_up([_item(r, conditions[r["id"]], paths, children, todos) for r in family])
    item = next(m for m in members if m["id"] == row["id"])
    item["child_items"] = [
        {k: m[k] for k in ("id", "name", "status", "health", "owner_label", "target_date", "todos_open")}
        for m in members if m["id"] != row["id"]
    ]
    item["parent"] = {"id": row["parent_id"], "name": paths[row["parent_id"]]} if row["parent_id"] in paths else None
    item["milestones"] = [m for m in _plan_milestones(conn, project_id) if str(m.get("workstream_id") or "") == str(row["id"])]
    item["snapshots"] = [
        dict(r)
        for r in conn.execute(
            "SELECT week_key, status, summary, next_step, source, updated_at FROM workstream_weekly WHERE workstream_id = ? ORDER BY week_key DESC",
            (workstream_id,),
        )
    ]
    item["materials"] = [
        {
            **dict(r),
            "is_primary": bool(r["is_primary"]),
            "week_key": week_key_for(parse_iso(r["created_at"]), tz_name) if parse_iso(r["created_at"]) else "",
        }
        for r in conn.execute(
            """
            SELECT m.id, m.filename, m.source_type, m.summary, m.extraction_status, m.created_at, mw.is_primary,
                   mw.source AS link_source
            FROM material_workstreams mw JOIN materials m ON m.id = mw.material_id
            WHERE mw.workstream_id = ? ORDER BY m.id DESC LIMIT ?
            """,
            (workstream_id, material_limit),
        )
    ]
    from .workstream_git import workstream_git_items

    item["git_items"] = workstream_git_items(conn, workstream_id)
    item["current_week"] = current_week_key(tz_name)
    item["todos"] = workstream_todos(conn, project_id, workstream_id, user_id)
    return item


def workstreams_for_prompt(conn, project_id, include_inactive=False):
    """Active lines for agent prompts; a 子工作线 names its parent."""
    rows = list_workstreams(conn, project_id)
    names = {row["id"]: row["name"] for row in rows}
    result = []
    for row in rows:
        if not (include_inactive or row["status"] == "active"):
            continue
        entry = {"id": row["id"], "name": row["name"], "goal": row["goal"][:300]}
        if row["parent_id"] in names:
            entry["parent"] = names[row["parent_id"]]
        result.append(entry)
    return result
