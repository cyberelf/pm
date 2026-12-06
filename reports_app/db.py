import json
import os
import secrets
import sqlite3
from pathlib import Path

from . import auth, members
from .config import (
    ADMIN_PASSWORD_ENV_VAR,
    BOOTSTRAP_ADMIN_USERNAME,
    DATA_DIR,
    DB_PATH,
    DEFAULT_TIMEZONE,
    REPORT_PROVIDER,
)
from .timeutil import iso_now


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT 'local-user',
    start_date TEXT NOT NULL,
    end_date TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    report_provider TEXT NOT NULL DEFAULT 'codex',
    system_prompt TEXT NOT NULL DEFAULT '',
    report_template TEXT NOT NULL DEFAULT '',
    manual_background TEXT NOT NULL DEFAULT '',
    manual_objectives TEXT NOT NULL DEFAULT '',
    manual_constraints TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS update_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    weekday INTEGER NOT NULL,
    local_time TEXT NOT NULL,
    timezone TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_checked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS materials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    checksum TEXT NOT NULL,
    extraction_status TEXT NOT NULL,
    extracted_text TEXT NOT NULL DEFAULT '',
    extraction_error TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    summary_status TEXT NOT NULL DEFAULT 'pending',
    summary_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS github_repos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    repo TEXT NOT NULL,
    git_mode TEXT NOT NULL DEFAULT 'github',
    gitlab_server TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    tracked_branches_json TEXT NOT NULL DEFAULT '["main"]',
    fetch_pull_requests INTEGER NOT NULL DEFAULT 0,
    fetch_issues INTEGER NOT NULL DEFAULT 0,
    fetch_milestones INTEGER NOT NULL DEFAULT 0,
    fetch_repo_projects INTEGER NOT NULL DEFAULT 0,
    fetch_org_projects INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    status_message TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT,
    last_activity_at TEXT,
    activity_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_plans (
    project_id INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    objectives TEXT NOT NULL DEFAULT '',
    milestones_json TEXT NOT NULL DEFAULT '[]',
    deliverables_json TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weekly_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    week_key TEXT NOT NULL,
    completed TEXT NOT NULL DEFAULT '',
    in_progress TEXT NOT NULL DEFAULT '',
    blockers TEXT NOT NULL DEFAULT '',
    risks TEXT NOT NULL DEFAULT '',
    next_steps TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, week_key)
);

CREATE TABLE IF NOT EXISTS weekly_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    week_key TEXT NOT NULL,
    content_md TEXT NOT NULL,
    latest_job_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    edited_at TEXT NOT NULL DEFAULT '',
    UNIQUE(project_id, week_key)
);

-- hybrid search index (search_index.py): chunks of weekly report markdown and
-- extracted material text; embedding stays NULL until the lazy indexer embeds
-- the chunk. chunk_hash covers the embedding model, so a model switch
-- invalidates every vector at once and the next search re-embeds incrementally.
CREATE TABLE IF NOT EXISTS search_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    source_type TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    chunk_hash TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    week_key TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    embedding BLOB,
    embedding_model TEXT NOT NULL DEFAULT '',
    embedding_dim INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source_type, source_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS idx_search_chunks_project ON search_chunks(project_id, source_type, source_id);

CREATE TABLE IF NOT EXISTS generation_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    week_key TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL,
    input_snapshot_hash TEXT NOT NULL DEFAULT '',
    input_summary TEXT NOT NULL DEFAULT '',
    output_md TEXT NOT NULL DEFAULT '',
    failure_reason TEXT NOT NULL DEFAULT '',
    queued_at TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS risk_warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    week_key TEXT NOT NULL,
    rule TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    source_ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, week_key, rule, source_ref)
);

CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo',
    position INTEGER NOT NULL DEFAULT 0,
    starred INTEGER NOT NULL DEFAULT 0,
    close_reason TEXT NOT NULL DEFAULT '',
    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    material_id INTEGER REFERENCES materials(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

-- data backup history (backup.py): one row per run, success or failure, so
-- the admin panel can show what the scheduled job actually did
CREATE TABLE IF NOT EXISTS backup_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_type TEXT NOT NULL,
    status TEXT NOT NULL,
    target_dir TEXT NOT NULL DEFAULT '',
    backup_path TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    file_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS voice_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'transcribing',
    transcript TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    fallback INTEGER NOT NULL DEFAULT 0,
    todo_ids_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_auth_codes (
    device_code TEXT PRIMARY KEY,
    user_code TEXT UNIQUE NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, key)
);

CREATE TABLE IF NOT EXISTS project_shares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_accessed_at TEXT NOT NULL DEFAULT '',
    UNIQUE(project_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_project_shares_user ON project_shares(user_id);

CREATE TABLE IF NOT EXISTS assistant_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    week_key TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    proposed_report_md TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL DEFAULT '',
    tool_trace_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assistant_messages_thread ON assistant_messages(project_id, user_id, week_key, id);

-- 工作线 (workstreams.py): long-running lines inside a project, at most two
-- levels (a top-level line and its 子工作线 via parent_id). Materials and the
-- owner's TODOs link to them (one primary plus related); weekly snapshots
-- keep the per-line view across weeks.
CREATE TABLE IF NOT EXISTS workstreams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES workstreams(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    owner_label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    target_date TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, name)
);

-- 项目组成员 (members.py): an account (user_id) or a free-text name;
-- workstreams.owner_member_id points here (added by migrate_schema).
CREATE TABLE IF NOT EXISTS project_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, name)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_project_members_user ON project_members(project_id, user_id) WHERE user_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS material_workstreams (
    material_id INTEGER NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
    workstream_id INTEGER NOT NULL REFERENCES workstreams(id) ON DELETE CASCADE,
    is_primary INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    PRIMARY KEY (material_id, workstream_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_material_workstreams_primary ON material_workstreams(material_id) WHERE is_primary = 1;
CREATE INDEX IF NOT EXISTS idx_material_workstreams_ws ON material_workstreams(workstream_id);

CREATE TABLE IF NOT EXISTS todo_workstreams (
    todo_id INTEGER NOT NULL REFERENCES todos(id) ON DELETE CASCADE,
    workstream_id INTEGER NOT NULL REFERENCES workstreams(id) ON DELETE CASCADE,
    is_primary INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    PRIMARY KEY (todo_id, workstream_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_todo_workstreams_primary ON todo_workstreams(todo_id) WHERE is_primary = 1;
CREATE INDEX IF NOT EXISTS idx_todo_workstreams_ws ON todo_workstreams(workstream_id);

CREATE TABLE IF NOT EXISTS workstream_weekly (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workstream_id INTEGER NOT NULL REFERENCES workstreams(id) ON DELETE CASCADE,
    week_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'steady',
    summary TEXT NOT NULL DEFAULT '',
    next_step TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'generated',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(workstream_id, week_key)
);

-- PR / issue activity synced from connected repositories (workstream_git.py):
-- one row per item and project week it was updated in, linked to one
-- workstream by the repository default, the agent or a person.
CREATE TABLE IF NOT EXISTS workstream_git_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    repo_id INTEGER NOT NULL REFERENCES github_repos(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    number INTEGER NOT NULL,
    week_key TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    merged INTEGER NOT NULL DEFAULT 0,
    draft INTEGER NOT NULL DEFAULT 0,
    author TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    workstream_id INTEGER REFERENCES workstreams(id) ON DELETE SET NULL,
    link_source TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL,
    UNIQUE(repo_id, kind, number, week_key)
);

CREATE INDEX IF NOT EXISTS idx_workstream_git_items_project ON workstream_git_items(project_id, week_key);
CREATE INDEX IF NOT EXISTS idx_workstream_git_items_ws ON workstream_git_items(workstream_id);

CREATE TABLE IF NOT EXISTS workstream_agent_checkpoints (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    step TEXT NOT NULL,
    item_key TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    PRIMARY KEY (project_id, step, item_key)
);
"""


def connect(path: Path = DB_PATH):
    # writers wait out a concurrent short transaction instead of failing
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row and row["value"] else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def init_db(path: Path = DB_PATH):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        migrate_schema(conn)
    return path


def migrate_schema(conn):
    schedule_columns = {row["name"] for row in conn.execute("PRAGMA table_info(update_schedules)")}
    if "enabled" not in schedule_columns:
        conn.execute("ALTER TABLE update_schedules ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    material_columns = {row["name"] for row in conn.execute("PRAGMA table_info(materials)")}
    if "archive_root" not in material_columns:
        conn.execute("ALTER TABLE materials ADD COLUMN archive_root TEXT NOT NULL DEFAULT ''")
    if "source_type" not in material_columns:
        conn.execute("ALTER TABLE materials ADD COLUMN source_type TEXT NOT NULL DEFAULT 'upload'")
    if "summary" not in material_columns:
        conn.execute("ALTER TABLE materials ADD COLUMN summary TEXT NOT NULL DEFAULT ''")
    if "summary_status" not in material_columns:
        conn.execute("ALTER TABLE materials ADD COLUMN summary_status TEXT NOT NULL DEFAULT 'pending'")
    if "summary_error" not in material_columns:
        conn.execute("ALTER TABLE materials ADD COLUMN summary_error TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        UPDATE materials
        SET summary = filename || '：待生成或补充摘要'
        WHERE source_type = 'upload' AND summary = ''
        """
    )
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(github_repos)")}
    if "notes" not in columns:
        conn.execute("ALTER TABLE github_repos ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
    if "enabled" not in columns:
        conn.execute("ALTER TABLE github_repos ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    if "tracked_branches_json" not in columns:
        conn.execute("ALTER TABLE github_repos ADD COLUMN tracked_branches_json TEXT NOT NULL DEFAULT '[\"main\"]'")
    if "git_mode" not in columns:
        conn.execute("ALTER TABLE github_repos ADD COLUMN git_mode TEXT NOT NULL DEFAULT 'github'")
    if "gitlab_server" not in columns:
        conn.execute("ALTER TABLE github_repos ADD COLUMN gitlab_server TEXT NOT NULL DEFAULT ''")
    # per-repo fetch switches for PR/MR, issues, milestones, and (GitHub only)
    # repository / organization projects; default off so existing repos keep
    # their behavior
    for flag in ("fetch_pull_requests", "fetch_issues", "fetch_milestones", "fetch_repo_projects", "fetch_org_projects"):
        if flag not in columns:
            conn.execute(f"ALTER TABLE github_repos ADD COLUMN {flag} INTEGER NOT NULL DEFAULT 0")
    job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(generation_jobs)")}
    if "queued_at" not in job_columns:
        conn.execute("ALTER TABLE generation_jobs ADD COLUMN queued_at TEXT")
    workstream_columns = {row["name"] for row in conn.execute("PRAGMA table_info(workstreams)")}
    if "parent_id" not in workstream_columns:
        conn.execute("ALTER TABLE workstreams ADD COLUMN parent_id INTEGER REFERENCES workstreams(id) ON DELETE SET NULL")
    if "owner_member_id" not in workstream_columns:
        conn.execute("ALTER TABLE workstreams ADD COLUMN owner_member_id INTEGER REFERENCES project_members(id) ON DELETE SET NULL")
    if "workstream_id" not in columns:
        # default workstream for the repository's PR / issue activity
        conn.execute("ALTER TABLE github_repos ADD COLUMN workstream_id INTEGER REFERENCES workstreams(id) ON DELETE SET NULL")
    from .plans import ensure_milestone_ids

    ensure_milestone_ids(conn)
    report_columns = {row["name"] for row in conn.execute("PRAGMA table_info(weekly_reports)")}
    if "supplement_json" not in report_columns:
        conn.execute("ALTER TABLE weekly_reports ADD COLUMN supplement_json TEXT NOT NULL DEFAULT ''")
    if "edited_at" not in report_columns:
        conn.execute("ALTER TABLE weekly_reports ADD COLUMN edited_at TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        DELETE FROM github_repos
        WHERE id NOT IN (
            SELECT MIN(id) FROM github_repos GROUP BY project_id, git_mode, repo
        )
        """
    )
    conn.execute("DROP INDEX IF EXISTS idx_github_repos_project_repo")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_github_repos_project_mode_repo ON github_repos(project_id, git_mode, gitlab_server, repo)"
    )
    # the per-repo GitLab server address is gone; 全局设置 → Git 集成 holds the
    # only GitLab URL, so legacy values would silently point repos elsewhere
    conn.execute("UPDATE github_repos SET gitlab_server = '' WHERE gitlab_server != ''")
    table_columns = {
        "projects": {row["name"] for row in conn.execute("PRAGMA table_info(projects)")},
        "todos": {row["name"] for row in conn.execute("PRAGMA table_info(todos)")},
        "voice_jobs": {row["name"] for row in conn.execute("PRAGMA table_info(voice_jobs)")},
    }
    for table, columns in table_columns.items():
        if "user_id" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER REFERENCES users(id)")
    admin = ensure_bootstrap_admin(conn)
    admin_id = admin["id"]
    for table in table_columns:
        conn.execute(f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL", (admin_id,))
    if "position" not in table_columns["todos"]:
        # 看板拖拽需要显式位次；存量数据全为 0，靠 updated_at 兜底保持原有顺序
        conn.execute("ALTER TABLE todos ADD COLUMN position INTEGER NOT NULL DEFAULT 0")
    if "starred" not in table_columns["todos"]:
        conn.execute("ALTER TABLE todos ADD COLUMN starred INTEGER NOT NULL DEFAULT 0")
    if "source" not in table_columns["todos"]:
        # 'auto' marks an AI 整理 follow-up nobody has edited; only those may be closed by the agent
        conn.execute("ALTER TABLE todos ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
    if "assignee_member_id" not in table_columns["todos"]:
        # 工作线 TODO assigned to a 项目组成员; an account member also owns the board row (user_id)
        conn.execute(
            "ALTER TABLE todos ADD COLUMN assignee_member_id INTEGER REFERENCES project_members(id) ON DELETE SET NULL"
        )
    share_columns = {row["name"] for row in conn.execute("PRAGMA table_info(project_shares)")}
    if "last_accessed_at" not in share_columns:
        conn.execute("ALTER TABLE project_shares ADD COLUMN last_accessed_at TEXT NOT NULL DEFAULT ''")
    assistant_columns = {row["name"] for row in conn.execute("PRAGMA table_info(assistant_messages)")}
    if "tool_trace_json" not in assistant_columns:
        conn.execute("ALTER TABLE assistant_messages ADD COLUMN tool_trace_json TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "UPDATE projects SET owner = ? WHERE owner = ?",
        (admin["username"], "local-user"),
    )
    # free-text workstream owners become 项目组成员 (needs users bootstrapped)
    members.migrate_workstream_owners(conn)
    _migrate_workstream_items(conn)
    # the Codex/Claude CLI providers are gone; every project now generates
    # through the internal agent
    conn.execute("UPDATE projects SET report_provider = ? WHERE report_provider != ?", (REPORT_PROVIDER, REPORT_PROVIDER))


def ensure_bootstrap_admin(conn):
    """Guarantee at least one enabled admin exists so a fresh database (or one
    whose only admin was removed) can always be signed into. The initial
    password comes from REPORTS_ADMIN_PASSWORD or the built-in default."""
    row = conn.execute(
        "SELECT * FROM users WHERE username = ? ORDER BY id LIMIT 1",
        (BOOTSTRAP_ADMIN_USERNAME,),
    ).fetchone()
    if row:
        if not row["is_admin"] or not row["enabled"]:
            conn.execute(
                "UPDATE users SET is_admin = 1, enabled = 1, updated_at = ? WHERE id = ?",
                (iso_now(), row["id"]),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        return row
    if conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]:
        row = conn.execute("SELECT * FROM users WHERE is_admin = 1 AND enabled = 1 ORDER BY id LIMIT 1").fetchone()
        if row:
            return row
    password = os.environ.get(ADMIN_PASSWORD_ENV_VAR) or ""
    generated = not password
    if generated:
        # Never ship a guessable default: when the operator did not choose a
        # password, mint a random one and print it once (on managed installs
        # it also lands in the service log).
        password = secrets.token_urlsafe(12)
    user_id = auth.create_user(conn, BOOTSTRAP_ADMIN_USERNAME, password, is_admin=True)
    if generated:
        print(
            f"bootstrap admin created: username={BOOTSTRAP_ADMIN_USERNAME} "
            f"password={password} (random one-time password; set "
            f"{ADMIN_PASSWORD_ENV_VAR} or change it after first login)",
            flush=True,
        )
    else:
        print(
            f"bootstrap admin created: username={BOOTSTRAP_ADMIN_USERNAME} "
            f"(password from {ADMIN_PASSWORD_ENV_VAR}; change it after first login)",
            flush=True,
        )
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def get_user_setting(conn, user_id, key, default=""):
    if not user_id:
        return default
    row = conn.execute(
        "SELECT value FROM user_settings WHERE user_id = ? AND key = ?",
        (user_id, key),
    ).fetchone()
    if row and row["value"]:
        return row["value"]
    return default


def set_user_setting(conn, user_id, key, value):
    conn.execute(
        """
        INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?)
        ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value
        """,
        (user_id, key, str(value)),
    )


def get_effective_user_setting(conn, user_id, key, default=""):
    """User setting first, then the pre-multiuser global value in app_settings
    (legacy ui_theme/ui_mode keep working after the upgrade)."""
    value = get_user_setting(conn, user_id, key, "")
    if value:
        return value
    return get_setting(conn, key, default)


def row_to_dict(row):
    if row is None:
        return None
    result = dict(row)
    for key in ("milestones_json", "deliverables_json", "snapshot_json"):
        if key in result:
            result[key[:-5] if key.endswith("_json") else key] = json.loads(result.pop(key) or "[]")
    return result


def create_project(conn, data, user=None):
    if user is None:
        user = ensure_bootstrap_admin(conn)
    now = iso_now()
    cur = conn.execute(
        """
        INSERT INTO projects
        (name, description, owner, user_id, start_date, end_date, status, timezone, report_provider,
         report_template, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            data["name"].strip(),
            data.get("description", "").strip(),
            user["username"],
            user["id"],
            data["start_date"],
            data.get("end_date") or None,
            data.get("status") or "active",
            data.get("timezone") or DEFAULT_TIMEZONE,
            data.get("report_provider") or REPORT_PROVIDER,
            data.get("report_template") or "",
            now,
            now,
        ),
    )
    project_id = cur.lastrowid
    conn.execute(
        "INSERT INTO project_plans (project_id, objectives, milestones_json, deliverables_json, version, updated_at) VALUES (?, '', '[]', '[]', 1, ?)",
        (project_id, now),
    )
    return project_id


def _migrate_workstream_items(conn):
    """待跟踪项 became workstream-linked TODOs: each open item turns into a TODO
    of the workstream's 负责人 account (or the project owner); done items are
    dropped with the old table."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'workstream_items'").fetchone():
        return
    from .workstreams import link_agent_todo, workstream_todo_user

    for item in conn.execute("SELECT * FROM workstream_items WHERE status = 'open' ORDER BY id").fetchall():
        user_id = workstream_todo_user(conn, item["workstream_id"])
        if not user_id:
            continue
        notes = [f"截止 {item['due_date']}" if item["due_date"] else "", f"负责人 {item['owner_label']}" if item["owner_label"] else ""]
        todo_id = link_agent_todo(conn, user_id, item["workstream_id"], item["title"], " · ".join(n for n in notes if n), now=item["created_at"])
        if item["source"] != "auto":
            conn.execute("UPDATE todos SET source = 'manual' WHERE id = ?", (todo_id,))
    conn.execute("DROP TABLE workstream_items")
