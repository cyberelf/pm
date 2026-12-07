import base64
import gzip
import json
import os
import ssl
import sys
import threading
import time
import traceback
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, quote

from . import auth
from . import device_auth
from .operations import http_invoke, manifest as operations_manifest
from .assistant import assistant_thread, clear_assistant_thread, find_run, mark_proposal_applied, proposal_for_apply, start_run
from .cold_storage import cold_storage_config, evaluate_cold_storage, material_file_path, storage_lock, validate_cold_target
from .config import (
    APP_VERSION,
    ASR_ENDPOINT_SETTING,
    ASR_LANGUAGE_SETTING,
    ASR_MODEL_SETTING,
    DB_PATH,
    DEFAULT_ASR_ENDPOINT,
    DEFAULT_ASR_LANGUAGE,
    DEFAULT_ASR_MODEL,
    DEFAULT_LLM_BASE_URLS,
    DEFAULT_LLM_PROVIDER,
    LLM_API_KEY_ENV_VARS,
    LLM_API_KEY_SETTING,
    LLM_BASE_URL_SETTING,
    LLM_EMBEDDING_BASE_URL_SETTING,
    LLM_EMBEDDING_MODEL_SETTING,
    LLM_VISION_BASE_URL_SETTING,
    LLM_VISION_MODEL_SETTING,
    LLM_MODEL_SETTING,
    LLM_PROVIDER_SETTING,
    QUEUE_CAPACITY_SETTING,
    QUEUE_PARALLELISM_SETTING,
    REPORT_PROVIDER,
    STATIC_DIR,
    SUPPORTED_HTML_EXTENSIONS,
    SUPPORTED_IMAGE_TYPES,
    UI_MODE_SETTING,
    UI_THEME_SETTING,
    UPLOAD_DIR,
)
from .db import (
    connect,
    create_project,
    get_effective_user_setting,
    get_setting,
    get_user_setting,
    init_db,
    row_to_dict,
    set_setting,
    set_user_setting,
)
from .config import (
    GITHUB_ENABLED_SETTING,
    GITHUB_TOKEN_SETTING,
    GITHUB_TOKENS_SETTING,
    GITLAB_ENABLED_SETTING,
    GITLAB_SKIP_VERIFY_SETTING,
    GITLAB_TOKEN_SETTING,
    GITLAB_URL_SETTING,
)
from .backup import backup_config, backup_state, evaluate_backup, run_backup, verify_target_writable
from .config import (
    BACKUP_ENABLED_SETTING,
    BACKUP_INTERVAL_HOURS_SETTING,
    BACKUP_KEEP_SETTING,
    BACKUP_SCHEDULE_TIME_SETTING,
    BACKUP_SCHEDULE_TYPE_SETTING,
    BACKUP_TARGET_DIR_SETTING,
    DEFAULT_BACKUP_INTERVAL_HOURS,
    DEFAULT_BACKUP_KEEP,
    DEFAULT_BACKUP_SCHEDULE_TIME,
    DEFAULT_BACKUP_SCHEDULE_TYPE,
)
from .git_sources import (
    check_repo,
    fetch_org_projects,
    git_auth_for_user,
    list_branches,
    load_github_tokens,
    refresh_repo,
)
from .github import token_kind as github_token_kind
from .markdown import render_markdown
from .materials import (
    add_uploaded_materials,
    decode_document_bytes,
    delete_material,
    material_is_editable,
    material_is_unlocked,
    remove_material_file,
    store_manual_material,
    update_manual_material,
    update_material_summary,
)
from .pdf_export import pdf_filename, report_pdf_bytes
from .workstream_git import set_item_link as set_git_item_link, set_repo_workstream
from .plans import create_milestone, delete_milestone, load_plan, save_plan, save_plan_payload, update_milestone
from .reports import changed_since_last_success, fail_stale_generation_jobs, generate_report, repo_extras_context
from .task_queue import enqueue_template_generation, enqueue_workstream_job
from .risks import evaluate_risks, progress_status
from .search_index import search
from .members import add_member, list_members, member_candidates, remove_member, update_member
from .sharing import (
    ACCESSIBLE_PROJECTS_SQL,
    project_role,
    remove_share,
    require_role,
    set_share,
    share_candidates,
    share_rows,
    touch_share_access,
)
from .task_queue import (
    QueueFullError,
    enqueue_report_generation,
    enqueue_voice_job,
    queue_capacity,
    queue_parallelism,
    task_queue_state,
)
from .timeutil import current_week_key, iso_now, week_bounds
from .timeutil import get_zone, parse_iso
from .todos import close_todo, create_todo, delete_todo, reorder_todos, todo_rows, toggle_todo_star, update_todo
from .workstreams import (
    assign_workstream_todo,
    create_workstream,
    delete_workstream,
    get_workstream,
    material_links_map,
    reorder_workstreams,
    save_manual_snapshot,
    seed_from_objectives,
    set_material_links,
    set_todo_links,
    todo_workstream_options,
    update_workstream,
    workstream_detail,
    workstream_overview,
)
from .asr import normalize_asr_endpoint
from .voice_todos import (
    cancel_voice_job,
    fail_stale_voice_jobs,
    get_active_voice_job,
    get_voice_job,
)
from .validation import (
    ValidationError,
    require_project_name,
    validate_llm_base_url,
    validate_llm_provider,
    validate_provider,
    validate_branches,
    validate_git_mode,
    validate_gitlab_server,
    validate_repo,
    validate_schedule_item,
    validate_project_status,
    validate_queue_capacity,
    validate_queue_parallelism,
    validate_timezone,
    validate_ui_mode,
    validate_ui_theme,
    validate_backup_interval_hours,
    validate_backup_keep,
    validate_backup_schedule_time,
    validate_backup_schedule_type,
    validate_backup_target_dir,
)


PUBLIC_API_ROUTES = {
    ("GET", "/api/auth/state"),
    # operation manifest: metadata only, lets the CLI build --help before login
    ("GET", "/api/ops"),
    ("POST", "/api/auth/login"),
    # the OAuth-style device flow for CLI clients: start and poll run
    # without a session (the poll handshake itself is the credential);
    # approve/deny below require a signed-in browser session
    ("POST", "/api/device/auth/start"),
    ("POST", "/api/device/auth/poll"),
}

# Hard ceiling for API request bodies. It must stay comfortably above the
# base64-encoded form of the largest voice recording accepted by asr.py
# (25 MB raw ≈ 34 MB encoded inside a JSON wrapper).
MAX_BODY_BYTES = 64 * 1024 * 1024


class PayloadTooLarge(Exception):
    """Request body exceeds MAX_BODY_BYTES; raised before the body is read."""


class LoginRateLimiter:
    """Sliding-window limiter for password login failures, tracked per client
    IP and per username. Deliberately in-process: the deployment is a single
    process, and the counters must also bound the PBKDF2 cost each attempt
    imposes on the server, not just online guessing."""

    def __init__(self, max_per_ip=10, max_per_username=5, window_seconds=60):
        self.max_per_ip = max_per_ip
        self.max_per_username = max_per_username
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._failures = {}  # ("ip"|"user", value) -> monotonic timestamps

    def _prune(self, key, now):
        window = [t for t in self._failures.get(key, []) if now - t < self.window_seconds]
        if window:
            self._failures[key] = window
        else:
            self._failures.pop(key, None)
        return window

    def blocked(self, ip, username):
        """True once either counter reached its limit inside the window."""
        now = time.monotonic()
        with self._lock:
            ip_failures = self._prune(("ip", ip), now)
            user_failures = self._prune(("user", username), now)
        return len(ip_failures) >= self.max_per_ip or len(user_failures) >= self.max_per_username

    def record_failure(self, ip, username):
        now = time.monotonic()
        with self._lock:
            self._failures.setdefault(("ip", ip), []).append(now)
            self._failures.setdefault(("user", username), []).append(now)


ADMIN_ONLY_SETTING_KEYS = {
    "cold_storage_enabled",
    "cold_storage_target_dir",
    "asr_endpoint",
    "asr_model",
    "asr_language",
    "llm_provider",
    "llm_base_url",
    "llm_model",
    "llm_api_key",
    "llm_embedding_model",
    "llm_embedding_base_url",
    "llm_vision_model",
    "llm_vision_base_url",
    "queue_capacity",
    "queue_parallelism",
    "github_enabled",
    "gitlab_enabled",
    "backup_enabled",
    "backup_target_dir",
    "backup_schedule_type",
    "backup_schedule_time",
    "backup_interval_hours",
    "backup_keep",
}


def update_user(conn, actor, target_id, payload):
    target = conn.execute("SELECT * FROM users WHERE id = ?", (target_id,)).fetchone()
    if not target:
        raise ValidationError("user not found")
    now = iso_now()
    updates = {}
    if "password" in payload and payload.get("password"):
        auth.validate_new_password(payload.get("password"))
        updates["password_hash"] = auth.hash_password(payload.get("password"))
    if "is_admin" in payload:
        updates["is_admin"] = 1 if payload.get("is_admin") else 0
    if "enabled" in payload:
        updates["enabled"] = 1 if payload.get("enabled") else 0
    if not updates:
        return auth.user_public(target)
    if target_id == actor["id"] and (updates.get("is_admin") == 0 or updates.get("enabled") == 0):
        raise ValidationError("you cannot demote or disable your own account")
    becomes_weaker = updates.get("is_admin") == 0 or updates.get("enabled") == 0
    if target["is_admin"] and target["enabled"] and becomes_weaker:
        remaining = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE is_admin = 1 AND enabled = 1 AND id != ?",
            (target_id,),
        ).fetchone()["n"]
        if not remaining:
            raise ValidationError("the last enabled administrator cannot be demoted or disabled")
    assignments = ", ".join(f"{name} = ?" for name in updates)
    conn.execute(
        f"UPDATE users SET {assignments}, updated_at = ? WHERE id = ?",
        (*updates.values(), now, target_id),
    )
    if updates.get("enabled") == 0:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_id,))
    return auth.user_public(conn.execute("SELECT * FROM users WHERE id = ?", (target_id,)).fetchone())


def delete_user(conn, actor, target_id):
    target = conn.execute("SELECT * FROM users WHERE id = ?", (target_id,)).fetchone()
    if not target:
        raise ValidationError("user not found")
    if target_id == actor["id"]:
        raise ValidationError("you cannot delete your own account")
    if target["is_admin"] and target["enabled"]:
        remaining = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE is_admin = 1 AND enabled = 1 AND id != ?",
            (target_id,),
        ).fetchone()["n"]
        if not remaining:
            raise ValidationError("the last enabled administrator cannot be deleted")
    for table in ("projects", "todos", "voice_jobs"):
        count = conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = ?", (target_id,)).fetchone()["n"]
        if count:
            raise ValidationError(
                f"this user still owns {count} record(s) in {table}; reassign or remove their data first"
            )
    conn.execute("DELETE FROM users WHERE id = ?", (target_id,))


def llm_state(conn):
    """LLM provider settings as exposed to the frontend; the API key
    itself never leaves the server, only whether one is configured."""
    provider = get_setting(conn, LLM_PROVIDER_SETTING, DEFAULT_LLM_PROVIDER)
    if provider not in DEFAULT_LLM_BASE_URLS:
        provider = DEFAULT_LLM_PROVIDER
    return {
        "llm_provider": provider,
        "llm_base_url": get_setting(conn, LLM_BASE_URL_SETTING, "") or DEFAULT_LLM_BASE_URLS[provider],
        "llm_model": get_setting(conn, LLM_MODEL_SETTING, ""),
        "llm_embedding_model": get_setting(conn, LLM_EMBEDDING_MODEL_SETTING, ""),
        "llm_embedding_base_url": get_setting(conn, LLM_EMBEDDING_BASE_URL_SETTING, ""),
        "llm_vision_model": get_setting(conn, LLM_VISION_MODEL_SETTING, ""),
        "llm_vision_base_url": get_setting(conn, LLM_VISION_BASE_URL_SETTING, ""),
        "llm_api_key_set": bool(get_setting(conn, LLM_API_KEY_SETTING, "")) or bool(os.environ.get(LLM_API_KEY_ENV_VARS[provider], "")),
    }


def settings_state(conn, user):
    """Settings visible to the current user. Appearance and per-user git
    credentials are scoped to the account; LLM, ASR, queue, and integration
    switch configuration is administrative and only included for admins."""
    is_admin = bool(user and user["is_admin"])
    user_id = user["id"] if user else None
    state = {
        "ui_theme": get_effective_user_setting(conn, user_id, UI_THEME_SETTING, ""),
        "ui_mode": get_effective_user_setting(conn, user_id, UI_MODE_SETTING, ""),
        "github_enabled": get_setting(conn, GITHUB_ENABLED_SETTING, "1") != "0",
        "gitlab_enabled": get_setting(conn, GITLAB_ENABLED_SETTING, "1") != "0",
        "github_token_set": bool(load_github_tokens(conn, user_id)),
        "github_tokens": [
            {
                "label": entry["label"],
                "owner": entry["owner"],
                "hint": f"····{entry['token'][-4:]}" if entry["token"] else "",
                "kind": github_token_kind(entry["token"]),
            }
            for entry in load_github_tokens(conn, user_id)
        ],
        "gitlab_token_set": bool(get_user_setting(conn, user_id, GITLAB_TOKEN_SETTING)),
        "gitlab_url": get_user_setting(conn, user_id, GITLAB_URL_SETTING),
        "gitlab_skip_verify": get_user_setting(conn, user_id, GITLAB_SKIP_VERIFY_SETTING) == "1",
    }
    if is_admin:
        state.update(
            {
                "asr_endpoint": get_setting(conn, ASR_ENDPOINT_SETTING, DEFAULT_ASR_ENDPOINT),
                "asr_model": get_setting(conn, ASR_MODEL_SETTING, DEFAULT_ASR_MODEL),
                "asr_language": get_setting(conn, ASR_LANGUAGE_SETTING, DEFAULT_ASR_LANGUAGE),
                "queue_capacity": queue_capacity(conn),
                "queue_parallelism": queue_parallelism(conn),
            }
        )
        state.update(backup_config(conn))
        state.update(cold_storage_config(conn))
        state.update(llm_state(conn))
    return state


def require_admin(user):
    if not user or not user["is_admin"]:
        raise PermissionError("administrator access required")


def run(host="127.0.0.1", port=8000, db_path=DB_PATH, tls_port=None, tls_cert=None, tls_key=None):
    # Database, uploads, and logs stay private to the service account; new
    # files are created 0600/0700 regardless of the invoking umask.
    os.umask(0o077)
    init_db(db_path)
    fail_stale_voice_jobs(db_path)
    fail_stale_generation_jobs(db_path)
    stop = threading.Event()
    scheduler = threading.Thread(target=scheduler_loop, args=(stop, db_path), daemon=True)
    scheduler.start()
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.db_path = db_path
    tls_server = build_tls_server(host, tls_port, db_path, tls_cert, tls_key)
    if tls_server:
        threading.Thread(target=tls_server.serve_forever, daemon=True).start()
    try:
        print(f"zreport workspace running at http://{host}:{port}")
        if tls_server:
            print(f"zreport workspace running at https://{host}:{tls_server.server_port} (self-signed TLS)")
        httpd.serve_forever()
    finally:
        stop.set()
        if tls_server:
            tls_server.shutdown()
            tls_server.server_close()


class ThreadingHTTPSServer(ThreadingHTTPServer):
    def __init__(self, server_address, handler_class, context):
        self.context = context
        super().__init__(server_address, handler_class)

    def process_request_thread(self, request, client_address):
        # Handshake in the worker so an idle client cannot hold up accept().
        request_timeout = request.gettimeout()
        try:
            request.settimeout(5)
            request = self.context.wrap_socket(request, server_side=True)
            request.settimeout(request_timeout)
        except OSError:
            self.close_request(request)
            return
        super().process_request_thread(request, client_address)


def build_tls_server(host, tls_port, db_path, tls_cert, tls_key):
    """Builds an HTTPS listener used by devices that need microphone access
    (browsers only expose getUserMedia on secure origins)."""
    if tls_port is None or not (tls_cert and tls_key):
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tls_cert, tls_key)
    httpd = ThreadingHTTPSServer((host, int(tls_port)), Handler, context)
    httpd.db_path = db_path
    return httpd


def scheduler_loop(stop, db_path):
    while not stop.wait(60):
        try:
            with connect(db_path) as conn:
                for row in conn.execute("SELECT id FROM projects WHERE status = 'active'"):
                    evaluate_schedules(conn, row["id"])
                conn.commit()
                evaluate_cold_storage(conn)
                evaluate_backup(conn, db_path)
                conn.commit()
        except Exception:
            print(f"scheduler loop error: {traceback.format_exc()}", file=sys.stderr, flush=True)


def evaluate_schedules(conn, project_id):
    project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if project["status"] != "active":
        return
    week_key = current_week_key(project["timezone"])
    due = False
    for schedule in conn.execute("SELECT * FROM update_schedules WHERE project_id = ?", (project_id,)):
        if not schedule["enabled"]:
            continue
        if schedule_due(schedule):
            due = True
            conn.execute("UPDATE update_schedules SET last_checked_at = ? WHERE id = ?", (iso_now(), schedule["id"]))
            print(f"scheduled trigger fired: project={project_id} schedule={schedule['id']} week={week_key}", flush=True)
    if due:
        if changed_since_last_success(conn, project_id, week_key):
            generate_report(conn, project_id, "scheduled", force=False)
        else:
            record_skipped_run(conn, project_id, week_key, project["report_provider"])
            print(f"scheduled update skipped, no source changes since last success: project={project_id} week={week_key}", flush=True)
    evaluate_risks(conn, project_id)


def record_skipped_run(conn, project_id, week_key, provider):
    now = iso_now()
    reason = "scheduled trigger fired but no input changed since last successful report"
    conn.execute(
        """
        INSERT INTO generation_jobs
        (project_id, week_key, trigger_type, provider, status, input_summary, failure_reason, started_at, completed_at)
        VALUES (?, ?, 'scheduled', ?, 'skipped', ?, ?, ?, ?)
        """,
        (project_id, week_key, provider, reason, reason, now, now),
    )


def schedule_due(schedule, now=None):
    zone = get_zone(schedule["timezone"])
    local_now = (now or datetime.now(zone)).astimezone(zone)
    if local_now.isoweekday() != int(schedule["weekday"]):
        return False
    hour, minute = [int(part) for part in schedule["local_time"].split(":", 1)]
    due_at = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local_now < due_at:
        return False
    last = parse_iso(schedule["last_checked_at"])
    if not last:
        return True
    return last.astimezone(zone) < due_at


class Handler(BaseHTTPRequestHandler):
    server_version = "ZReport/1.0"
    protocol_version = "HTTP/1.1"
    # Socket inactivity timeout: a connection that stalls mid-request (or
    # between keep-alive requests) is closed instead of pinning its thread,
    # so slow clients cannot accumulate threads forever.
    timeout = 30

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/"):
                self.handle_api("GET", parsed.path, parse_qs(parsed.query))
            else:
                self.serve_static(parsed.path)
        except PermissionError as exc:
            self.error(HTTPStatus.FORBIDDEN, str(exc))
        except LookupError as exc:
            self.error(HTTPStatus.NOT_FOUND, str(exc))
        except ValidationError as exc:
            self.error(HTTPStatus.BAD_REQUEST, str(exc))
        except PayloadTooLarge as exc:
            self.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
        except Exception as exc:
            self.log_failure(exc)
            self.error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal server error")

    def log_failure(self, exc):
        print(
            f"request failed: {self.command} {self.path}: {exc}\n{traceback.format_exc()}",
            file=sys.stderr,
            flush=True,
        )

    def do_POST(self):
        self.handle_write("POST")

    def do_PUT(self):
        self.handle_write("PUT")

    def do_DELETE(self):
        self.handle_write("DELETE")

    def wants_gzip(self):
        accept = self.headers.get("Accept-Encoding") or ""
        return "gzip" in (part.strip().lower() for part in accept.split(","))

    def _send_bytes(self, data, content_type, status=HTTPStatus.OK, extra_headers=None):
        # The service answers on a VPN interface (utun, MTU 1420) where bulk
        # transfers dominate request time; compress text payloads on the way
        # out when the client accepts it.
        if (
            len(data) > 1024
            and content_type.split(";")[0].strip() in {"application/json", "application/javascript", "text/css", "text/html"}
            and self.wants_gzip()
        ):
            data = gzip.compress(data, 6)
            gzipped = True
        else:
            gzipped = False
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "keep-alive")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in extra_headers or []:
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            # a truncated keep-alive response would poison the next request
            # parsed from this connection; close it instead
            self.close_connection = True

    def handle_write(self, method):
        try:
            # Drain the body for every write request, even for handlers that
            # never look at it (e.g. cancel). An unread body would otherwise
            # stick to the keep-alive connection and be parsed as the next
            # request line, surfacing as 501 Unsupported method ('{}POST').
            self.read_body_bytes()
            parsed = urlparse(self.path)
            self.handle_api(method, parsed.path, parse_qs(parsed.query))
        except QueueFullError as exc:
            self.error(HTTPStatus.CONFLICT, str(exc))
        except PermissionError as exc:
            self.error(HTTPStatus.FORBIDDEN, str(exc))
        except LookupError as exc:
            self.error(HTTPStatus.NOT_FOUND, str(exc))
        except ValidationError as exc:
            self.error(HTTPStatus.BAD_REQUEST, str(exc))
        except PayloadTooLarge as exc:
            self.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
        except Exception as exc:
            self.log_failure(exc)
            self.error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal server error")

    def read_body_bytes(self):
        if (self.headers.get("Transfer-Encoding") or "").strip():
            # A chunked body would never be drained and would be parsed as
            # the next request on this keep-alive connection.
            self.close_connection = True
            raise ValidationError("chunked transfer encoding is not supported; send Content-Length")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            # The body is refused unread, so the connection cannot be reused.
            self.close_connection = True
            raise PayloadTooLarge(f"request body exceeds {MAX_BODY_BYTES} bytes")
        self._raw_body = self.rfile.read(length) if length > 0 else b""

    def body_json(self):
        raw = getattr(self, "_raw_body", b"")
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def current_user(self, conn):
        bearer = auth.token_from_bearer_header(self.headers.get("Authorization") or "")
        if bearer:
            return auth.user_for_session(conn, bearer)
        header = self.headers.get("Cookie") or ""
        return auth.user_for_session(conn, auth.token_from_cookie_header(header))

    def handle_api(self, method, path, query):
        parts = [p for p in path.split("/") if p]
        with connect(self.server.db_path) as conn:
            user = self.current_user(conn)
            if (method, path) == ("GET", "/api/auth/state"):
                self.json({"authenticated": bool(user), "current_user": auth.user_public(user), "version": APP_VERSION})
                return
            if (method, path) not in PUBLIC_API_ROUTES and user is None:
                self.error(HTTPStatus.UNAUTHORIZED, "authentication required")
                return
            user_id = user["id"] if user else None
            is_admin = bool(user and user["is_admin"])
            if path == "/api/cold-storage/run" and method == "POST":
                require_admin(user)
                self.json(evaluate_cold_storage(conn, force=True))
                return
            if path == "/api/auth/login" and method == "POST":
                payload = self.body_json()
                ip = self.client_address[0]
                username = (payload.get("username") or "").strip().lower()
                limiter = getattr(self.server, "login_limiter", None)
                if limiter is None:
                    limiter = self.server.login_limiter = LoginRateLimiter()
                if limiter.blocked(ip, username):
                    print(f"login rate-limited: ip={ip} username={username!r}", flush=True)
                    self.error(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        "too many failed logins; try again in a minute",
                        extra_headers=[("Retry-After", "60")],
                    )
                    return
                try:
                    row = auth.authenticate(conn, payload.get("username"), payload.get("password"))
                except ValidationError:
                    limiter.record_failure(ip, username)
                    print(f"login failed: ip={ip} username={username!r}", flush=True)
                    raise
                token = auth.create_session(conn, row["id"])
                # Mark the cookie Secure on the TLS listener so the browser
                # never re-sends that session over the plain-HTTP port.
                secure = isinstance(self.request, ssl.SSLSocket)
                conn.commit()
                self.json(
                    {"current_user": auth.user_public(row)},
                    extra_headers=[("Set-Cookie", auth.session_cookie_header(token, secure=secure))],
                )
                return
            if path == "/api/auth/logout" and method == "POST":
                # browsers log out through the cookie, CLI clients through
                # their Bearer token; both end up deleting the same session
                token = auth.token_from_bearer_header(self.headers.get("Authorization") or "") or auth.token_from_cookie_header(
                    self.headers.get("Cookie") or ""
                )
                auth.delete_session(conn, token)
                conn.commit()
                secure = isinstance(self.request, ssl.SSLSocket)
                self.json({"ok": True}, extra_headers=[("Set-Cookie", auth.clear_cookie_header(secure=secure))])
                return
            if path == "/api/auth/password" and method == "PUT":
                payload = self.body_json()
                auth.change_password(conn, user_id, payload.get("old_password"), payload.get("new_password"))
                conn.commit()
                self.json({"ok": True})
                return
            if path == "/api/device/auth/start" and method == "POST":
                payload = device_auth.start_device_auth(conn)
                conn.commit()
                self.json(payload)
                return
            if path == "/api/device/auth/poll" and method == "POST":
                result = device_auth.poll_device_auth(conn, self.body_json().get("device_code"))
                conn.commit()
                self.json(result)
                return
            if path == "/api/device/auth/approve" and method == "POST":
                payload = self.body_json()
                device_auth.approve_device_auth(conn, payload.get("user_code"), user_id)
                conn.commit()
                self.json({"ok": True})
                return
            if path == "/api/device/auth/deny" and method == "POST":
                device_auth.deny_device_auth(conn, self.body_json().get("user_code"))
                conn.commit()
                self.json({"ok": True})
                return
            if path == "/api/users" and method == "GET":
                require_admin(user)
                rows = conn.execute("SELECT * FROM users ORDER BY username").fetchall()
                self.json({"users": [auth.user_public(row) for row in rows]})
                return
            if path == "/api/users" and method == "POST":
                require_admin(user)
                payload = self.body_json()
                new_id = auth.create_user(
                    conn,
                    payload.get("username"),
                    payload.get("password"),
                    is_admin=bool(payload.get("is_admin")),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM users WHERE id = ?", (new_id,)).fetchone()
                self.json({"user": auth.user_public(row)}, HTTPStatus.CREATED)
                return
            if len(parts) == 3 and parts[:2] == ["api", "users"] and parts[2].isdigit() and method == "PUT":
                require_admin(user)
                payload = self.body_json()
                updated = update_user(conn, user, int(parts[2]), payload)
                conn.commit()
                self.json({"user": updated})
                return
            if len(parts) == 3 and parts[:2] == ["api", "users"] and parts[2].isdigit() and method == "DELETE":
                require_admin(user)
                delete_user(conn, user, int(parts[2]))
                conn.commit()
                self.json({"ok": True})
                return
            if path == "/api/state" and method == "GET":
                projects = []
                # owned projects plus projects shared with this account; the
                # share row carries the collaborator role, owned rows are "owner"
                for row in conn.execute(
                    """
                    SELECT p.*,
                           CASE WHEN ps.user_id IS NULL THEN 'owner' ELSE ps.role END AS role,
                           CASE WHEN ps.user_id IS NULL THEN '' ELSE u.username END AS shared_by
                    FROM projects p
                    JOIN users u ON u.id = p.user_id
                    LEFT JOIN project_shares ps ON ps.project_id = p.id AND ps.user_id = ?
                    WHERE p.user_id = ? OR ps.user_id = ?
                    ORDER BY p.updated_at DESC
                    """,
                    (user_id, user_id, user_id),
                ):
                    project = dict(row)
                    project["progress_status"] = progress_status(conn, project["id"])
                    edited = conn.execute(
                        "SELECT edited_at FROM weekly_reports WHERE project_id = ? AND week_key = ?",
                        (project["id"], current_week_key(project["timezone"])),
                    ).fetchone()
                    project["report_edited"] = bool(edited and edited["edited_at"])
                    projects.append(project)
                self.json(
                    {
                        "projects": projects,
                        "current_user": auth.user_public(user),
                        "version": APP_VERSION,
                        **settings_state(conn, user),
                    }
                )
                return
            if path == "/api/projects" and method == "POST":
                payload = self.body_json()
                require_project_name(payload)
                validate_timezone(payload.get("timezone") or "Asia/Shanghai")
                validate_provider(payload.get("report_provider") or REPORT_PROVIDER)
                validate_project_status(payload.get("status") or "active")
                project_id = create_project(conn, payload, user)
                conn.commit()
                self.json({"id": project_id}, HTTPStatus.CREATED)
                return
            if path == "/api/ops" and method == "GET":
                self.json(operations_manifest())
                return
            if len(parts) == 3 and parts[:2] == ["api", "ops"] and method == "POST":
                # one registry behind the CLI, this API and the assistant's tools
                try:
                    self.json(http_invoke(conn, user_id, parts[2], self.body_json()))
                except LookupError as exc:
                    self.error(HTTPStatus.NOT_FOUND, str(exc).strip("'\""))
                return
            if path == "/api/todos" and method == "GET":
                self.json({"todos": todo_rows(conn, user_id), "workstream_options": todo_workstream_options(conn, user_id)})
                return
            if len(parts) == 4 and parts[:2] == ["api", "todos"] and parts[3] == "workstreams" and method == "PUT":
                payload = self.body_json()
                set_todo_links(conn, user_id, int(parts[2]), payload.get("primary"), payload.get("related") or [])
                conn.commit()
                self.json({"todos": todo_rows(conn, user_id)})
                return
            if path == "/api/todos" and method == "POST":
                payload = self.body_json()
                todo_id = create_todo(conn, payload, user_id)
                if payload.get("workstream_id"):
                    # created from a workstream's TODO list: link it there in the same transaction
                    set_todo_links(conn, user_id, todo_id, payload["workstream_id"])
                    if payload.get("assignee_member_id"):
                        workstream = conn.execute(
                            "SELECT project_id FROM workstreams WHERE id = ?", (int(payload["workstream_id"]),)
                        ).fetchone()
                        assign_workstream_todo(
                            conn, workstream["project_id"], int(payload["workstream_id"]), todo_id,
                            payload["assignee_member_id"], user_id,
                        )
                conn.commit()
                self.json({"id": todo_id, "todos": todo_rows(conn, user_id)}, HTTPStatus.CREATED)
                return
            if path == "/api/todos/voice" and method == "POST":
                payload = self.body_json()
                job_id = enqueue_voice_job(
                    conn,
                    self.server.db_path,
                    payload,
                    normalize_asr_endpoint(get_setting(conn, ASR_ENDPOINT_SETTING, DEFAULT_ASR_ENDPOINT)),
                    get_setting(conn, ASR_MODEL_SETTING, DEFAULT_ASR_MODEL) or DEFAULT_ASR_MODEL,
                    get_setting(conn, ASR_LANGUAGE_SETTING, DEFAULT_ASR_LANGUAGE) or DEFAULT_ASR_LANGUAGE,
                    user_id,
                )
                conn.commit()
                self.json({"id": job_id, "status": "queued"}, HTTPStatus.ACCEPTED)
                return
            if path == "/api/task-queue" and method == "GET":
                self.json(task_queue_state(conn, None if is_admin else user_id, is_admin=is_admin))
                return
            # 数据备份：配置查看与手动触发都只对管理员开放
            if path == "/api/backup" and method == "GET":
                require_admin(user)
                self.json(backup_state(conn))
                return
            if path == "/api/backup/run" and method == "POST":
                require_admin(user)
                run = run_backup(conn, self.server.db_path, trigger="manual")
                conn.commit()
                self.json({"run": run})
                return
            if path == "/api/voice-jobs/active" and method == "GET":
                self.json({"job": get_active_voice_job(conn, user_id)})
                return
            if len(parts) == 4 and parts[:2] == ["api", "voice-jobs"] and parts[2].isdigit() and parts[3] == "cancel" and method == "POST":
                job_id = cancel_voice_job(conn, int(parts[2]), user_id)
                conn.commit()
                print(f"voice job {job_id}: cancel requested", flush=True)
                self.json({"id": job_id, "status": "cancelled"})
                return
            if len(parts) == 3 and parts[:2] == ["api", "voice-jobs"] and parts[2].isdigit() and method == "GET":
                job = get_voice_job(conn, int(parts[2]), user_id)
                self.json(job)
                return
            if path == "/api/settings" and method == "PUT":
                # Partial update: only the keys present in the payload are
                # touched, so the appearance, git, and administrative panels
                # never reset each other's values. Appearance preferences are
                # per user; the rest of the keys are administrative.
                payload = self.body_json()
                if "ui_theme" in payload:
                    set_user_setting(conn, user_id, UI_THEME_SETTING, validate_ui_theme(payload.get("ui_theme")))
                if "ui_mode" in payload:
                    set_user_setting(conn, user_id, UI_MODE_SETTING, validate_ui_mode(payload.get("ui_mode")))
                # Per-user git credentials: a non-empty value stores the token,
                # an empty value clears it; the token itself never leaves the
                # server afterwards, only *_token_set flags.
                if GITHUB_TOKENS_SETTING in payload:
                    stored = load_github_tokens(conn, user_id)
                    merged = []
                    for index, entry in enumerate((payload.get(GITHUB_TOKENS_SETTING) or [])[:8]):
                        if not isinstance(entry, dict):
                            continue
                        token = (entry.get("token") or "").strip()
                        if not token and index < len(stored) and stored[index]["owner"] == (entry.get("owner") or "").strip().lower():
                            token = stored[index]["token"]
                        if not token:
                            continue
                        merged.append(
                            {
                                "label": (entry.get("label") or "").strip()[:64],
                                "owner": (entry.get("owner") or "").strip().lstrip("@").lower()[:64],
                                "token": token[:255],
                            }
                        )
                    set_user_setting(conn, user_id, GITHUB_TOKENS_SETTING, json.dumps(merged, ensure_ascii=False))
                    # once the list exists it replaces the legacy single token
                    set_user_setting(conn, user_id, GITHUB_TOKEN_SETTING, "")
                for token_key in (GITHUB_TOKEN_SETTING, GITLAB_TOKEN_SETTING):
                    if token_key in payload:
                        set_user_setting(conn, user_id, token_key, (payload.get(token_key) or "").strip())
                if GITLAB_URL_SETTING in payload:
                    set_user_setting(
                        conn,
                        user_id,
                        GITLAB_URL_SETTING,
                        validate_gitlab_server(payload.get(GITLAB_URL_SETTING)),
                    )
                if GITLAB_SKIP_VERIFY_SETTING in payload:
                    set_user_setting(
                        conn,
                        user_id,
                        GITLAB_SKIP_VERIFY_SETTING,
                        "1" if payload.get(GITLAB_SKIP_VERIFY_SETTING) else "0",
                    )
                if any(key in payload for key in ADMIN_ONLY_SETTING_KEYS):
                    require_admin(user)
                if GITHUB_ENABLED_SETTING in payload:
                    set_setting(conn, GITHUB_ENABLED_SETTING, "1" if payload.get(GITHUB_ENABLED_SETTING) else "0")
                if GITLAB_ENABLED_SETTING in payload:
                    set_setting(conn, GITLAB_ENABLED_SETTING, "1" if payload.get(GITLAB_ENABLED_SETTING) else "0")
                if "asr_endpoint" in payload:
                    set_setting(conn, ASR_ENDPOINT_SETTING, normalize_asr_endpoint(payload.get("asr_endpoint") or DEFAULT_ASR_ENDPOINT))
                if "asr_model" in payload:
                    set_setting(conn, ASR_MODEL_SETTING, (payload.get("asr_model") or "").strip() or DEFAULT_ASR_MODEL)
                if "asr_language" in payload:
                    set_setting(conn, ASR_LANGUAGE_SETTING, (payload.get("asr_language") or "").strip() or DEFAULT_ASR_LANGUAGE)
                llm_provider = get_setting(conn, LLM_PROVIDER_SETTING, DEFAULT_LLM_PROVIDER)
                if "llm_provider" in payload:
                    llm_provider = validate_llm_provider(payload.get("llm_provider") or DEFAULT_LLM_PROVIDER)
                    set_setting(conn, LLM_PROVIDER_SETTING, llm_provider)
                if "llm_base_url" in payload:
                    llm_base_url = (payload.get("llm_base_url") or "").strip()
                    set_setting(conn, LLM_BASE_URL_SETTING, validate_llm_base_url(llm_base_url) if llm_base_url else DEFAULT_LLM_BASE_URLS[llm_provider])
                if "llm_model" in payload:
                    set_setting(conn, LLM_MODEL_SETTING, (payload.get("llm_model") or "").strip())
                if "llm_embedding_model" in payload:
                    set_setting(conn, LLM_EMBEDDING_MODEL_SETTING, (payload.get("llm_embedding_model") or "").strip())
                if "llm_vision_model" in payload:
                    set_setting(conn, LLM_VISION_MODEL_SETTING, (payload.get("llm_vision_model") or "").strip())
                if "llm_vision_base_url" in payload:
                    llm_vision_base_url = (payload.get("llm_vision_base_url") or "").strip()
                    set_setting(conn, LLM_VISION_BASE_URL_SETTING, validate_llm_base_url(llm_vision_base_url) if llm_vision_base_url else "")
                if "llm_embedding_base_url" in payload:
                    llm_embedding_base_url = (payload.get("llm_embedding_base_url") or "").strip()
                    set_setting(conn, LLM_EMBEDDING_BASE_URL_SETTING, validate_llm_base_url(llm_embedding_base_url) if llm_embedding_base_url else "")
                # Empty llm_api_key means "keep the stored key" so the
                # frontend never has to echo the secret back.
                api_key = (payload.get("llm_api_key") or "").strip()
                if api_key:
                    set_setting(conn, LLM_API_KEY_SETTING, api_key)
                if "queue_capacity" in payload:
                    set_setting(conn, QUEUE_CAPACITY_SETTING, str(validate_queue_capacity(payload.get("queue_capacity"))))
                if "queue_parallelism" in payload:
                    set_setting(conn, QUEUE_PARALLELISM_SETTING, str(validate_queue_parallelism(payload.get("queue_parallelism"))))
                # 数据备份配置：目标目录先探测可写性再落库（macOS 对后台服务
                # 访问网络卷/外接磁盘有隐私保护，保存时立刻暴露而不是等定时
                # 任务失败），启用开关最后判断，避免同一次保存里"先勾启用、
                # 后填目录"被旧值误拒。空值回退默认，与 ASR 设置的行为一致。
                if "backup_target_dir" in payload:
                    target_dir = validate_backup_target_dir(payload.get("backup_target_dir"))
                    if target_dir:
                        verify_target_writable(target_dir)
                    set_setting(conn, BACKUP_TARGET_DIR_SETTING, target_dir)
                if "backup_schedule_type" in payload:
                    schedule_type = (payload.get("backup_schedule_type") or "").strip() or DEFAULT_BACKUP_SCHEDULE_TYPE
                    set_setting(conn, BACKUP_SCHEDULE_TYPE_SETTING, validate_backup_schedule_type(schedule_type))
                if "backup_schedule_time" in payload:
                    schedule_time = (payload.get("backup_schedule_time") or "").strip() or DEFAULT_BACKUP_SCHEDULE_TIME
                    set_setting(conn, BACKUP_SCHEDULE_TIME_SETTING, validate_backup_schedule_time(schedule_time))
                if "backup_interval_hours" in payload:
                    raw = str(payload.get("backup_interval_hours") or "").strip()
                    set_setting(
                        conn,
                        BACKUP_INTERVAL_HOURS_SETTING,
                        str(validate_backup_interval_hours(raw)) if raw else str(DEFAULT_BACKUP_INTERVAL_HOURS),
                    )
                if "backup_keep" in payload:
                    raw = str(payload.get("backup_keep") or "").strip()
                    set_setting(conn, BACKUP_KEEP_SETTING, str(validate_backup_keep(raw)) if raw else str(DEFAULT_BACKUP_KEEP))
                if "backup_enabled" in payload:
                    enabled = bool(payload.get("backup_enabled"))
                    if enabled and not get_setting(conn, BACKUP_TARGET_DIR_SETTING):
                        raise ValidationError("启用定时备份前先填写备份目标目录")
                    set_setting(conn, BACKUP_ENABLED_SETTING, "1" if enabled else "0")
                if "cold_storage_target_dir" in payload:
                    target = validate_cold_target(payload.get("cold_storage_target_dir"), get_setting(conn, BACKUP_TARGET_DIR_SETTING))
                    if target:
                        verify_target_writable(target)
                    set_setting(conn, "cold_storage_target_dir", target)
                # Validate both directions: changing full-backup settings must
                # not let retention pruning reach the cold-storage originals.
                cold_target = get_setting(conn, "cold_storage_target_dir")
                if cold_target:
                    validate_cold_target(cold_target, get_setting(conn, BACKUP_TARGET_DIR_SETTING))
                if "backup_target_dir" in payload:
                    for archived in conn.execute("SELECT DISTINCT archive_root FROM materials WHERE archive_root != ''"):
                        validate_cold_target(archived["archive_root"], get_setting(conn, BACKUP_TARGET_DIR_SETTING))
                if "cold_storage_enabled" in payload:
                    set_setting(conn, "cold_storage_enabled", "1" if payload["cold_storage_enabled"] else "0")
                if get_setting(conn, "cold_storage_enabled") == "1" and not cold_target:
                    raise ValidationError("启用冷存储前先填写目标目录")
                conn.commit()
                self.json(settings_state(conn, user))
                return
            if len(parts) == 3 and parts[:2] == ["api", "todos"] and method == "PUT":
                update_todo(conn, int(parts[2]), self.body_json(), user_id)
                conn.commit()
                self.json({"todos": todo_rows(conn, user_id)})
                return
            if len(parts) == 4 and parts[:2] == ["api", "todos"] and parts[3] == "close" and method == "POST":
                material_id = close_todo(conn, int(parts[2]), self.body_json(), user_id)
                conn.commit()
                self.json({"material_id": material_id, "todos": todo_rows(conn, user_id)})
                return
            if len(parts) == 4 and parts[:2] == ["api", "todos"] and parts[3] == "star" and method == "POST":
                starred = toggle_todo_star(conn, int(parts[2]), user_id)
                conn.commit()
                self.json({"starred": starred, "todos": todo_rows(conn, user_id)})
                return
            if len(parts) == 3 and parts[:2] == ["api", "todos"] and method == "DELETE":
                delete_todo(conn, int(parts[2]), user_id)
                conn.commit()
                self.json({"todos": todo_rows(conn, user_id)})
                return
            if path == "/api/todos/reorder" and method == "POST":
                reorder_todos(conn, self.body_json(), user_id)
                conn.commit()
                self.json({"todos": todo_rows(conn, user_id)})
                return
            if path == "/api/search" and method == "GET":
                # hybrid keyword + vector search over the caller's weekly
                # reports and materials; indexing happens lazily in-request
                q = (query.get("q", [""])[0] or "").strip()
                if not q:
                    self.error(HTTPStatus.BAD_REQUEST, "query parameter q is required")
                    return
                raw_limit = query.get("limit", ["10"])[0]
                limit = max(1, min(int(raw_limit), 50)) if raw_limit.isdigit() else 10
                type_filter = query.get("type", [""])[0]
                if type_filter not in ("", "report", "material"):
                    self.error(HTTPStatus.BAD_REQUEST, "type filter must be report or material")
                    return
                raw_project = query.get("project_id", [""])[0]
                project_filter = int(raw_project) if raw_project.isdigit() else None
                result = search(conn, user_id, q, limit=limit, source_type=type_filter or None, project_id=project_filter)
                conn.commit()
                self.json(result)
                return
            if len(parts) == 3 and parts[:2] == ["api", "materials"] and parts[2].isdigit() and method == "GET":
                # id-addressed material lookup for CLI `material show`; the
                # ownership/share join keeps per-user isolation
                material_id = int(parts[2])
                owner = conn.execute(
                    f"""
                    SELECT m.project_id FROM materials m JOIN projects p ON p.id = m.project_id
                    WHERE m.id = ? AND p.id IN {ACCESSIBLE_PROJECTS_SQL}
                    """,
                    (material_id, user_id, user_id),
                ).fetchone()
                material = material_detail(conn, owner["project_id"], material_id) if owner else None
                if not material:
                    self.error(HTTPStatus.NOT_FOUND, "material not found")
                    return
                self.json(material)
                return
            if len(parts) == 3 and parts[:2] == ["api", "reports"] and parts[2].isdigit() and method == "GET":
                # id-addressed weekly report lookup for CLI `report show`
                report_id = int(parts[2])
                row = conn.execute(
                    f"""
                    SELECT wr.id, wr.project_id, wr.week_key, wr.content_md, p.name AS project_name
                    FROM weekly_reports wr JOIN projects p ON p.id = wr.project_id
                    WHERE wr.id = ? AND p.id IN {ACCESSIBLE_PROJECTS_SQL}
                    """,
                    (report_id, user_id, user_id),
                ).fetchone()
                if not row:
                    self.error(HTTPStatus.NOT_FOUND, "weekly report not found")
                    return
                self.json(
                    {
                        "id": row["id"],
                        "project_id": row["project_id"],
                        "project_name": row["project_name"],
                        "week_key": row["week_key"],
                        "content_md": row["content_md"],
                        "content_html": render_markdown(row["content_md"]),
                    }
                )
                return
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects" and parts[2].isdigit():
                project_id = int(parts[2])
                # Collaborator roles: unknown or unshared projects answer 404
                # like before (existence masking), insufficient roles answer
                # 403 through require_role below.
                role = project_role(conn, project_id, user_id)
                if role is None:
                    self.error(HTTPStatus.NOT_FOUND, "project not found")
                    return
                if role != "owner":
                    touch_share_access(conn, project_id, user_id)
                if len(parts) == 4 and parts[3] == "workspace" and method == "GET":
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 5 and parts[3] == "materials" and method == "GET":
                    material = material_detail(conn, project_id, int(parts[4]))
                    if not material:
                        self.error(HTTPStatus.NOT_FOUND, "material not found")
                        return
                    self.json(material)
                    return
                if len(parts) == 6 and parts[3] == "materials" and parts[5] == "content" and method == "GET":
                    self.material_content(conn, project_id, int(parts[4]))
                    return
                if len(parts) == 6 and parts[3] == "materials" and parts[5] == "download" and method == "GET":
                    self.material_content(conn, project_id, int(parts[4]), download=True)
                    return
                if len(parts) == 5 and parts[3] == "reports" and method == "GET":
                    archived = report_archive(conn, project_id, parts[4])
                    if not archived:
                        self.error(HTTPStatus.NOT_FOUND, "weekly report not found")
                        return
                    self.json(archived)
                    return
                if len(parts) == 5 and parts[3] == "reports" and method == "PUT":
                    require_role(role, "write")
                    updated = save_report_edit(conn, project_id, parts[4], self.body_json())
                    if not updated:
                        self.error(HTTPStatus.NOT_FOUND, "weekly report not found")
                        return
                    conn.commit()
                    self.json(updated)
                    return
                if len(parts) == 6 and parts[3] == "reports" and parts[5] == "pdf" and method == "GET":
                    self.report_pdf(conn, project_id, parts[4])
                    return
                if len(parts) == 4 and parts[3] == "assistant":
                    # per-account Q&A thread over the current week's report;
                    # any project role may ask, applying a revision needs write
                    if method == "GET":
                        self.json(assistant_thread(conn, project_id, user_id))
                        return
                    if method == "POST":
                        # answers stream from a background run; see .../runs/<id>/events
                        run = start_run(self.server.db_path, project_id, user_id, str(self.body_json().get("question") or ""))
                        self.json({"run": run.public()}, HTTPStatus.ACCEPTED)
                        return
                    if method == "DELETE":
                        clear_assistant_thread(conn, project_id, user_id)
                        conn.commit()
                        self.json(assistant_thread(conn, project_id, user_id))
                        return
                if len(parts) >= 6 and parts[3] == "assistant" and parts[4] == "runs":
                    run = find_run(parts[5], project_id, user_id)
                    if not run:
                        self.error(HTTPStatus.NOT_FOUND, "assistant run not found")
                        return
                    if len(parts) == 7 and parts[6] == "events" and method == "GET":
                        raw_after = self.headers.get("Last-Event-ID") or query.get("after", ["0"])[0]
                        self.stream_run_events(run, int(raw_after) if str(raw_after).isdigit() else 0)
                        return
                    if len(parts) == 7 and parts[6] == "cancel" and method == "POST":
                        run.cancel_requested = True
                        self.json({"run": run.public()})
                        return
                if (
                    len(parts) == 7 and parts[3] == "assistant" and parts[4] == "messages"
                    and parts[5].isdigit() and parts[6] == "apply" and method == "POST"
                ):
                    require_role(role, "write")
                    try:
                        proposal = proposal_for_apply(conn, project_id, user_id, int(parts[5]))
                    except LookupError as exc:
                        self.error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    updated = save_report_edit(
                        conn, project_id, proposal["week_key"], {"content_md": proposal["proposed_report_md"]}
                    )
                    if not updated:
                        self.error(HTTPStatus.NOT_FOUND, "weekly report not found")
                        return
                    mark_proposal_applied(conn, proposal["id"], updated["edited_at"])
                    conn.commit()
                    self.json({"report": updated, **assistant_thread(conn, project_id, user_id)})
                    return
                if len(parts) == 4 and parts[3] == "status" and method == "POST":
                    require_role(role, "manage")
                    payload = self.body_json()
                    status = "active" if payload.get("enabled", True) else "paused"
                    conn.execute(
                        "UPDATE projects SET status = ?, updated_at = ? WHERE id = ?",
                        (status, iso_now(), project_id),
                    )
                    conn.commit()
                    self.json({"id": project_id, "status": status})
                    return
                if len(parts) == 4 and parts[3] == "settings" and method == "PUT":
                    require_role(role, "manage")
                    update_settings(conn, project_id, self.body_json())
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 4 and parts[3] == "suggest-template" and method == "POST":
                    require_role(role, "manage")
                    payload = self.body_json()
                    template_job_id = enqueue_template_generation(conn, self.server.db_path, project_id, str(payload.get("requirements") or ""))
                    conn.commit()
                    self.json({"id": template_job_id, "status": "queued"}, HTTPStatus.ACCEPTED)
                    return
                if len(parts) == 4 and parts[3] == "shares" and method == "GET":
                    if role != "owner":
                        raise PermissionError("只有项目所有者可以查看共享成员")
                    self.json({"shares": share_rows(conn, project_id)})
                    return
                if len(parts) == 4 and parts[3] == "shares" and method == "PUT":
                    if role != "owner":
                        raise PermissionError("只有项目所有者可以管理共享成员")
                    shares = set_share(conn, project_id, self.body_json())
                    conn.commit()
                    self.json({"shares": shares})
                    return
                if len(parts) == 5 and parts[3] == "shares" and parts[4] == "candidates" and method == "GET":
                    if role != "owner":
                        raise PermissionError("只有项目所有者可以查看可共享的账号")
                    self.json({"candidates": share_candidates(conn, project_id)})
                    return
                if len(parts) == 5 and parts[3] == "shares" and parts[4].isdigit() and method == "DELETE":
                    if role != "owner":
                        raise PermissionError("只有项目所有者可以管理共享成员")
                    shares = remove_share(conn, project_id, int(parts[4]))
                    conn.commit()
                    self.json({"shares": shares})
                    return
                if len(parts) >= 4 and parts[3] == "members":
                    tail = parts[4:]
                    if not tail and method == "GET":
                        self.json({"members": list_members(conn, project_id)})
                        return
                    if tail == ["candidates"] and method == "GET":
                        require_role(role, "manage")
                        self.json({"candidates": member_candidates(conn, project_id)})
                        return
                    if not tail and method == "POST":
                        require_role(role, "manage")
                        member_id = add_member(conn, project_id, self.body_json())
                        conn.commit()
                        self.json({"id": member_id, "members": list_members(conn, project_id)}, HTTPStatus.CREATED)
                        return
                    if len(tail) == 1 and tail[0].isdigit() and method in ("PUT", "DELETE"):
                        require_role(role, "manage")
                        if method == "PUT":
                            update_member(conn, project_id, int(tail[0]), self.body_json())
                        else:
                            remove_member(conn, project_id, int(tail[0]))
                        conn.commit()
                        self.json({"members": list_members(conn, project_id)})
                        return
                if len(parts) >= 4 and parts[3] == "workstreams":
                    if self.workstream_route(conn, method, parts, project_id, role, user_id):
                        return
                if len(parts) == 6 and parts[3] == "materials" and parts[5] == "workstreams" and method == "PUT":
                    require_role(role, "upload")
                    payload = self.body_json()
                    set_material_links(conn, project_id, int(parts[4]), payload.get("primary"), payload.get("related") or [])
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 4 and parts[3] == "materials" and method == "POST":
                    require_role(role, "upload")
                    payload = self.body_json()
                    chosen = payload.get("workstream_id")
                    if payload.get("source_type") == "manual":
                        material_id = store_manual_material(conn, project_id, payload)
                        material_ids = [material_id]
                        if chosen:
                            set_material_links(conn, project_id, material_id, chosen)
                    else:
                        files = payload.get("files") if "files" in payload else [payload]
                        if not isinstance(files, list) or not files:
                            raise ValidationError("at least one material file is required")
                        material_ids = add_uploaded_materials(conn, project_id, files, chosen)
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json({"id": material_ids[0], "ids": material_ids}, HTTPStatus.CREATED)
                    return
                if len(parts) == 5 and parts[3] == "materials" and method == "PUT":
                    require_role(role, "upload")
                    payload = self.body_json()
                    if "summary" in payload:
                        update_material_summary(conn, project_id, int(parts[4]), payload)
                    else:
                        update_manual_material(conn, project_id, int(parts[4]), payload)
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 5 and parts[3] == "materials" and method == "DELETE":
                    require_role(role, "manage")
                    storage_path = delete_material(conn, project_id, int(parts[4]))
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    remove_material_file(storage_path)
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 4 and parts[3] == "repos" and method == "POST":
                    require_role(role, "manage")
                    repo_id = add_repo(conn, project_id, self.body_json(), auth_info=git_auth_for_user(conn, user_id))
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json({"id": repo_id}, HTTPStatus.CREATED)
                    return
                if len(parts) == 5 and parts[3] == "repos" and method == "PUT":
                    require_role(role, "manage")
                    update_repo_notes(conn, project_id, int(parts[4]), self.body_json(), auth_info=git_auth_for_user(conn, user_id))
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 5 and parts[3] == "repos" and method == "DELETE":
                    require_role(role, "manage")
                    delete_repo(conn, project_id, int(parts[4]))
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 6 and parts[3] == "repos" and parts[5] == "branches" and method == "GET":
                    self.json(repo_branches(conn, project_id, int(parts[4]), auth_info=git_auth_for_user(conn, user_id)))
                    return
                if len(parts) == 6 and parts[3] == "repos" and parts[5] == "activity" and method == "GET":
                    self.json(repo_activity_detail(conn, project_id, int(parts[4]), auth_info=git_auth_for_user(conn, user_id)))
                    return
                if len(parts) == 6 and parts[3] == "repos" and parts[5] == "refresh" and method == "POST":
                    require_role(role, "manage")
                    refresh_repo(conn, int(parts[4]))
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 4 and parts[3] == "plan" and method == "PUT":
                    require_role(role, "write")
                    save_plan_payload(conn, project_id, self.body_json())
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 4 and parts[3] == "weekly-update" and method == "PUT":
                    require_role(role, "write")
                    save_weekly_update(conn, project_id, self.body_json())
                    evaluate_risks(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
                if len(parts) == 4 and parts[3] == "generate" and method == "POST":
                    require_role(role, "write")
                    payload = self.body_json()
                    job_id = enqueue_report_generation(
                        conn, self.server.db_path, project_id, "manual", force=bool(payload.get("force", True))
                    )
                    conn.commit()
                    self.json({"id": job_id, "status": "queued"}, HTTPStatus.ACCEPTED)
                    return
                if len(parts) == 4 and parts[3] == "schedule-check" and method == "POST":
                    require_role(role, "write")
                    evaluate_schedules(conn, project_id)
                    conn.commit()
                    self.json(workspace(conn, project_id, role, user_id))
                    return
            if len(parts) == 4 and parts[:2] == ["api", "risks"] and parts[2].isdigit() and method == "POST":
                status = parts[3]
                if status not in {"dismissed", "resolved"}:
                    raise ValidationError("invalid risk status")
                risk = conn.execute(
                    "SELECT project_id FROM risk_warnings WHERE id = ?",
                    (int(parts[2]),),
                ).fetchone()
                if risk:
                    # changing risk status writes project content: write role+
                    require_role(project_role(conn, risk["project_id"], user_id), "write")
                    conn.execute(
                        "UPDATE risk_warnings SET status = ?, updated_at = ? WHERE id = ?",
                        (status, iso_now(), int(parts[2])),
                    )
                conn.commit()
                self.json({"ok": True})
                return
        self.error(HTTPStatus.NOT_FOUND, "not found")

    def serve_static(self, path):
        if path in {"", "/"}:
            file_path = STATIC_DIR / "index.html"
        elif path == "/device":
            # standalone device-authorization page for CLI logins
            file_path = STATIC_DIR / "device.html"
        else:
            file_path = STATIC_DIR / path.lstrip("/")
        try:
            # The URL path is attacker-controlled and may carry ".." segments;
            # resolve and confine the target to the static directory so
            # requests like /../.env or /../data/reports.sqlite3 never escape.
            file_path = file_path.resolve()
            file_path.relative_to(STATIC_DIR.resolve())
        except (OSError, ValueError):
            self.error(HTTPStatus.NOT_FOUND, "not found")
            return
        if not file_path.is_file():
            self.error(HTTPStatus.NOT_FOUND, "not found")
            return
        content_type = "text/html"
        if file_path.suffix == ".js":
            content_type = "application/javascript"
        elif file_path.suffix == ".css":
            content_type = "text/css"
        data = file_path.read_bytes()
        self._send_bytes(data, content_type)

    def stream_run_events(self, run, after, heartbeat=15):
        """Server-sent events for an assistant run, resumable after any
        event id (EventSource sends Last-Event-ID on reconnect). The stream
        ends after the run's terminal event."""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        seq = after
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                events, done = run.events_after(seq, heartbeat)
                if events:
                    chunk = "".join(
                        f"id: {n}\nevent: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                        for n, kind, data in events
                    )
                    self.wfile.write(chunk.encode("utf-8"))
                    seq = events[-1][0]
                elif not done:
                    self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
                if done and seq >= len(run.events):
                    return
        except OSError:
            return  # the client went away; the run keeps going

    def workstream_route(self, conn, method, parts, project_id, role, user_id):
        """/api/projects/{id}/workstreams[...]; returns False when no route
        matched so the caller can fall through to 404."""
        timezone = conn.execute("SELECT timezone FROM projects WHERE id = ?", (project_id,)).fetchone()["timezone"]

        def overview(status=HTTPStatus.OK, **extra):
            evaluate_risks(conn, project_id)
            conn.commit()
            self.json({**workstream_overview(conn, project_id, timezone), **extra}, status)

        tail = parts[4:]
        if not tail and method == "GET":
            self.json(workstream_overview(conn, project_id, timezone))
            return True
        if not tail and method == "POST":
            require_role(role, "write")
            workstream_id = create_workstream(conn, project_id, self.body_json())
            overview(HTTPStatus.CREATED, id=workstream_id)
            return True
        if tail == ["seed"] and method == "POST":
            require_role(role, "write")
            created = seed_from_objectives(conn, project_id)
            overview(created=len(created))
            return True
        if tail == ["reorder"] and method == "POST":
            require_role(role, "write")
            reorder_workstreams(conn, project_id, self.body_json().get("ids"))
            overview()
            return True
        if len(tail) == 3 and tail[0] == "git" and tail[1].isdigit() and tail[2] == "link" and method == "PUT":
            require_role(role, "write")
            set_git_item_link(conn, project_id, int(tail[1]), self.body_json().get("workstream_id"))
            overview()
            return True
        if tail == ["organize"] and method == "POST":
            require_role(role, "write")
            job_id = enqueue_workstream_job(conn, self.server.db_path, project_id)
            self.json({"id": job_id, "status": "queued"}, HTTPStatus.ACCEPTED)
            return True
        if tail and tail[0].isdigit():
            workstream_id = int(tail[0])
            if len(tail) == 1 and method == "GET":
                self.json(workstream_detail(conn, project_id, workstream_id, timezone, user_id))
                return True
            if len(tail) == 1 and method == "PUT":
                require_role(role, "write")
                update_workstream(conn, project_id, workstream_id, self.body_json())
                overview()
                return True
            if len(tail) == 1 and method == "DELETE":
                require_role(role, "write")
                delete_workstream(conn, project_id, workstream_id)
                overview()
                return True
            if tail[1:] == ["snapshots"] and method == "PUT":
                require_role(role, "write")
                save_manual_snapshot(conn, project_id, workstream_id, self.body_json())
                conn.commit()
                self.json(workstream_detail(conn, project_id, workstream_id, timezone, user_id))
                return True
            if len(tail) == 4 and tail[1] == "todos" and tail[2].isdigit() and tail[3] == "assignee" and method == "PUT":
                require_role(role, "upload")
                assign_workstream_todo(
                    conn, project_id, workstream_id, int(tail[2]), self.body_json().get("member_id"), user_id
                )
                conn.commit()
                self.json(workstream_detail(conn, project_id, workstream_id, timezone, user_id))
                return True
            milestone_route = tail[1:2] == ["milestones"] and (
                (len(tail) == 2 and method == "POST") or (len(tail) == 3 and tail[2].isdigit() and method in ("PUT", "DELETE"))
            )
            if milestone_route:
                require_role(role, "write")
                get_workstream(conn, project_id, workstream_id)
                body = self.body_json()
                if method == "POST":
                    create_milestone(conn, project_id, workstream_id, body)
                elif method == "PUT":
                    update_milestone(conn, project_id, workstream_id, int(tail[2]), body)
                else:
                    delete_milestone(conn, project_id, workstream_id, int(tail[2]))
                evaluate_risks(conn, project_id)
                conn.commit()
                self.json(workstream_detail(conn, project_id, workstream_id, timezone, user_id))
                return True
        return False

    def json(self, payload, status=HTTPStatus.OK, extra_headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(data, "application/json; charset=utf-8", status=status, extra_headers=extra_headers)

    def bytes_response(self, data, content_type, filename=None, status=HTTPStatus.OK):
        extra = [("Content-Disposition", f'attachment; filename="{filename}"')] if filename else None
        self._send_bytes(data, content_type, status=status, extra_headers=extra)

    def report_pdf(self, conn, project_id, week_key):
        project = dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
        report = conn.execute(
            """
            SELECT id, week_key, content_md, latest_job_id, created_at, updated_at
            FROM weekly_reports
            WHERE project_id = ? AND week_key = ?
            """,
            (project_id, week_key),
        ).fetchone()
        if not report:
            self.error(HTTPStatus.NOT_FOUND, "weekly report not found")
            return
        report_dict = dict(report)
        pdf = report_pdf_bytes(project_id, project, report_dict)
        self.bytes_response(pdf, "application/pdf", pdf_filename(project["name"], week_key))

    def material_content(self, conn, project_id, material_id, download=False):
        with storage_lock:
            row = conn.execute("SELECT * FROM materials WHERE id = ? AND project_id = ?", (material_id, project_id)).fetchone()
            inline_type = material_inline_type(row) if row else ""
            if not row or (not download and not inline_type):
                self.error(HTTPStatus.NOT_FOUND, "material not found")
                return
            try:
                data = material_file_path(row, UPLOAD_DIR).read_bytes()
            except OSError:
                self.error(HTTPStatus.NOT_FOUND, "material file not found")
                return
        headers = []
        if download:
            headers.append(("Content-Disposition", "attachment; filename=\"material\"; filename*=UTF-8''" + quote(row["filename"], safe="")))
        self._send_bytes(data, "application/octet-stream" if download else inline_type, extra_headers=headers)

    def error(self, status, message, extra_headers=None):
        self.json({"error": message}, status, extra_headers=extra_headers)

    def log_message(self, fmt, *args):
        return


def workspace(conn, project_id, role="owner", viewer_id=None):
    evaluate_risks(conn, project_id)
    project = dict(conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())
    week_key = current_week_key(project["timezone"])
    report = conn.execute("SELECT * FROM weekly_reports WHERE project_id = ? AND week_key = ?", (project_id, week_key)).fetchone()
    report_dict = dict(report) if report else None
    if report_dict:
        report_dict["content_html"] = render_markdown(report_dict["content_md"])
    report_history = []
    for row in conn.execute(
        """
        SELECT id, week_key, content_md, latest_job_id, created_at, updated_at
        FROM weekly_reports
        WHERE project_id = ?
        ORDER BY week_key DESC, updated_at DESC
        """,
        (project_id,),
    ):
        item = dict(row)
        item["is_current_week"] = item["week_key"] == week_key
        # Archived bodies load on demand through
        # /api/projects/{id}/reports/{week_key}; rendering every old report
        # here dominated project switch time.
        item.pop("content_md")
        report_history.append(item)
    return {
        "project": project,
        "role": role,
        "week_key": week_key,
        "schedules": [dict(row) for row in conn.execute("SELECT * FROM update_schedules WHERE project_id = ? ORDER BY weekday, local_time", (project_id,))],
        "materials": material_rows(conn, project_id, project["timezone"]),
        "repos": repo_rows(conn, project_id),
        "plan": plan_dict(conn, project_id),
        "weekly_update": row_to_dict(conn.execute("SELECT * FROM weekly_updates WHERE project_id = ? AND week_key = ?", (project_id, week_key)).fetchone()),
        "update_history": [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM weekly_updates WHERE project_id = ? AND week_key != ? ORDER BY week_key DESC LIMIT 12",
                (project_id, week_key),
            )
        ],
        "report": report_dict,
        "report_history": report_history,
        "jobs": [dict(row) for row in conn.execute("SELECT id, week_key, trigger_type, provider, status, input_snapshot_hash, input_summary, failure_reason, queued_at, started_at, completed_at FROM generation_jobs WHERE project_id = ? AND week_key = ? AND trigger_type NOT IN ('template', 'workstreams') ORDER BY id DESC", (project_id, week_key))],
        "workstream_job": row_to_dict(conn.execute("SELECT id, status, output_md, failure_reason, queued_at, started_at, completed_at FROM generation_jobs WHERE project_id = ? AND trigger_type = 'workstreams' ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()),
        "template_job": row_to_dict(conn.execute("SELECT id, week_key, trigger_type, provider, status, input_summary, failure_reason, queued_at, started_at, completed_at FROM generation_jobs WHERE project_id = ? AND trigger_type = 'template' ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()),
        "risks": [dict(row) for row in conn.execute("SELECT * FROM risk_warnings WHERE project_id = ? AND week_key = ? AND rule IN ('missing_update', 'overdue_milestone', 'workstream_overdue', 'workstream_stale') ORDER BY status, severity DESC, updated_at DESC", (project_id, week_key))],
        "source_diagnostics": source_diagnostics(conn, project_id, week_key),
        "workstreams": workstream_overview(conn, project_id, project["timezone"], viewer_id=viewer_id),
        "members": list_members(conn, project_id),
        "progress_status": progress_status(conn, project_id),
    }


def report_archive(conn, project_id, week_key):
    row = conn.execute(
        """
        SELECT week_key, content_md, supplement_json, updated_at
        FROM weekly_reports
        WHERE project_id = ? AND week_key = ?
        """,
        (project_id, week_key),
    ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["content_html"] = render_markdown(item.pop("content_md"))
    raw = item.pop("supplement_json") or ""
    item["supplement"] = json.loads(raw) if raw else None
    return item


def save_report_edit(conn, project_id, week_key, payload):
    """Apply a manual edit to the current project week's report. Historical
    weeks stay read-only and editing never creates a report row. Returns the
    updated payload for the API response, or None when no report row exists."""
    project = conn.execute("SELECT timezone FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not project or week_key != current_week_key(project["timezone"]):
        raise ValidationError("only the current project week report can be edited")
    content_md = (payload or {}).get("content_md")
    if not isinstance(content_md, str) or not content_md.strip():
        raise ValidationError("report content is required")
    now = iso_now()
    cur = conn.execute(
        "UPDATE weekly_reports SET content_md = ?, edited_at = ?, updated_at = ? WHERE project_id = ? AND week_key = ?",
        (content_md, now, now, project_id, week_key),
    )
    if cur.rowcount != 1:
        return None
    return {
        "week_key": week_key,
        "content_html": render_markdown(content_md),
        "updated_at": now,
        "edited_at": now,
    }


def source_diagnostics(conn, project_id, week_key):
    items = []
    latest_job = conn.execute(
        """
        SELECT id, provider, status, failure_reason, started_at, completed_at
        FROM generation_jobs
        WHERE project_id = ? AND week_key = ?
        ORDER BY started_at DESC, id DESC LIMIT 1
        """,
        (project_id, week_key),
    ).fetchone()
    if latest_job and latest_job["status"] == "failed":
        items.append(
            {
                "kind": "generation",
                "severity": "error",
                "title": "Report generation failed",
                "details": latest_job["failure_reason"],
                "source_ref": str(latest_job["id"]),
                "updated_at": latest_job["completed_at"] or latest_job["started_at"],
            }
        )
    for row in conn.execute(
        """
        SELECT id, repo, git_mode, status, status_message, updated_at
        FROM github_repos
        WHERE project_id = ? AND enabled = 1
          AND status IN ('disconnected', 'unauthenticated', 'inaccessible')
        ORDER BY updated_at DESC, id DESC
        """,
        (project_id,),
    ):
        label = "GitLab" if row["git_mode"] == "gitlab" else "GitHub"
        items.append(
            {
                "kind": "github",
                "severity": "warning",
                "title": f"{label} source unavailable",
                "details": f"{row['repo']}: {row['status_message']}",
                "source_ref": str(row["id"]),
                "updated_at": row["updated_at"],
            }
        )
    for row in conn.execute(
        """
        SELECT id, filename, extraction_error, updated_at
        FROM materials
        WHERE project_id = ? AND extraction_status = 'failed'
        ORDER BY updated_at DESC, id DESC
        """,
        (project_id,),
    ):
        items.append(
            {
                "kind": "material",
                "severity": "warning",
                "title": "Material text extraction failed",
                "details": f"{row['filename']}: {row['extraction_error']}",
                "source_ref": str(row["id"]),
                "updated_at": row["updated_at"],
            }
        )
    return items


def plan_dict(conn, project_id):
    plan = load_plan(conn, project_id)
    return {**plan, "version": plan["version"] or 1}


def material_rows(conn, project_id, timezone):
    links = material_links_map(conn, project_id)
    rows = []
    for row in conn.execute(
        """
        SELECT id, filename, source_type, content_type, size_bytes, extraction_status,
               extraction_error, extracted_text, summary, summary_status, summary_error,
               created_at, updated_at
        FROM materials
        WHERE project_id = ?
        ORDER BY id DESC
        """,
        (project_id,),
    ):
        item = dict(row)
        item["editable"] = material_is_editable(row, timezone)
        item["deletable"] = material_is_unlocked(row, timezone)
        item["workstreams"] = links.get(item["id"], {"primary": None, "related": [], "source": ""})
        if item["source_type"] == "manual":
            item["content"] = item.pop("extracted_text") or ""
        else:
            item.pop("extracted_text", None)
        rows.append(item)
    return rows


def material_inline_type(row):
    """Media type for the inline /content view, or "" when only download applies.
    Images use the type sniffed at upload, so a renamed non-image never
    serves as an image."""
    if row["source_type"] != "upload":
        return ""
    suffix = Path(row["filename"]).suffix.lower()
    if suffix == ".pdf":
        return "application/pdf"
    if suffix in SUPPORTED_IMAGE_TYPES and row["content_type"] in SUPPORTED_IMAGE_TYPES.values():
        return row["content_type"]
    return ""


def material_detail(conn, project_id, material_id):
    row = conn.execute(
        """
        SELECT id, filename, source_type, content_type, size_bytes, extraction_status,
               extraction_error, extracted_text, summary, summary_status, storage_path,
               created_at, updated_at
        FROM materials
        WHERE id = ? AND project_id = ?
        """,
        (material_id, project_id),
    ).fetchone()
    if not row:
        return None
    item = dict(row)
    storage_path = item.pop("storage_path") or ""
    item["content"] = item.pop("extracted_text") or ""
    suffix = Path(item["filename"]).suffix.lower()
    if suffix == ".pdf" and item["source_type"] == "upload":
        item["preview_kind"] = "pdf"
    elif material_inline_type(item).startswith("image/"):
        item["preview_kind"] = "image"
        item["content_html"] = render_markdown(item["content"]) if item["content"] else ""
    elif item["source_type"] == "manual" or suffix in {".md", ".markdown"}:
        item["preview_kind"] = "markdown"
        item["content_html"] = render_markdown(item["content"])
    elif suffix in SUPPORTED_HTML_EXTENSIONS and item["source_type"] == "upload":
        # preview the original document, not the tag-stripped text; a missing or
        # undecodable file falls back to the plain-text view of extracted_text
        item["content_html"] = ""
        if storage_path:
            try:
                with storage_lock:
                    current = conn.execute("SELECT * FROM materials WHERE id = ? AND project_id = ?", (material_id, project_id)).fetchone()
                    item["content_html"] = decode_document_bytes(material_file_path(current, UPLOAD_DIR).read_bytes())
            except (OSError, ValueError):
                item["content_html"] = ""
        item["preview_kind"] = "html" if item["content_html"] else "text"
    else:
        item["preview_kind"] = "text"
    return item


def update_settings(conn, project_id, payload):
    validate_timezone(payload.get("timezone") or "Asia/Shanghai")
    validate_provider(payload.get("report_provider") or REPORT_PROVIDER)
    validate_project_status(payload.get("status") or "active")
    for item in payload.get("schedules") or []:
        validate_schedule_item(item)
    now = iso_now()
    conn.execute(
        """
        UPDATE projects
        SET name = ?, description = ?, start_date = ?, end_date = ?, status = ?, timezone = ?,
            report_provider = ?, report_template = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            payload["name"].strip(),
            payload.get("description", ""),
            payload["start_date"],
            payload.get("end_date") or None,
            payload.get("status") or "active",
            payload.get("timezone") or "Asia/Shanghai",
            payload.get("report_provider") or REPORT_PROVIDER,
            payload.get("report_template") or "",
            now,
            project_id,
        ),
    )
    conn.execute("DELETE FROM update_schedules WHERE project_id = ?", (project_id,))
    for item in payload.get("schedules") or []:
        conn.execute(
            "INSERT INTO update_schedules (project_id, weekday, local_time, timezone, enabled, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (project_id, int(item["weekday"]), item["local_time"], item.get("timezone") or payload.get("timezone"), 1 if item.get("enabled", True) else 0, now),
        )


FETCH_FLAG_KEYS = ("fetch_pull_requests", "fetch_issues", "fetch_milestones", "fetch_repo_projects", "fetch_org_projects")


def repo_fetch_flags(payload, row=None):
    """Per-repo fetch switches. Absent keys keep the stored value when a
    row is given (update path) and default to off otherwise, so adding the
    switches never changes the behavior of existing repos."""
    values = {}
    for key in FETCH_FLAG_KEYS:
        if key in payload:
            values[key] = 1 if payload.get(key) else 0
        elif row is not None:
            values[key] = 1 if row[key] else 0
        else:
            values[key] = 0
    return values


def add_repo(conn, project_id, payload, auth_info=None):
    raw_repo = (payload.get("repo") or "").strip()
    git_mode = validate_git_mode(payload.get("git_mode"))
    repo = validate_repo(raw_repo, git_mode)
    info = auth_info or {}
    if git_mode == "gitlab" and not info.get("gitlab_enabled", True):
        raise ValidationError("GitLab 集成已在全局设置中停用，无法添加 GitLab 仓库")
    if git_mode == "github" and not info.get("github_enabled", True):
        raise ValidationError("GitHub 集成已在全局设置中停用，无法添加 GitHub 仓库")
    notes = payload.get("notes") or ""
    requested_branches = validate_branches(payload.get("branches") or [])
    existing = conn.execute(
        "SELECT * FROM github_repos WHERE project_id = ? AND git_mode = ? AND repo = ?",
        (project_id, git_mode, repo),
    ).fetchone()
    # re-adding an existing repo applies only the switches present in the
    # payload; absent ones keep their stored value
    flags = repo_fetch_flags(payload, existing)
    if existing:
        updates = ["notes = ?", "enabled = 1", "updated_at = ?"]
        values = [notes, iso_now()]
        if requested_branches:
            updates.insert(1, "tracked_branches_json = ?")
            values.insert(1, json.dumps(requested_branches))
        updates.extend(f"{key} = ?" for key in FETCH_FLAG_KEYS)
        values.extend(flags[key] for key in FETCH_FLAG_KEYS)
        values.append(existing["id"])
        conn.execute(
            f"UPDATE github_repos SET {', '.join(updates)} WHERE id = ?",
            values,
        )
        return existing["id"]
    result = check_repo(repo, git_mode, auth_info=auth_info)
    branches = requested_branches or [result.get("default_branch") or "main"]
    now = iso_now()
    cur = conn.execute(
        """
        INSERT INTO github_repos
        (project_id, repo, git_mode, gitlab_server, enabled, notes, tracked_branches_json,
         fetch_pull_requests, fetch_issues, fetch_milestones, fetch_repo_projects, fetch_org_projects,
         status, status_message, last_checked_at, last_activity_at, activity_summary, created_at, updated_at)
        VALUES (?, ?, ?, '', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            project_id,
            repo,
            git_mode,
            notes,
            json.dumps(branches),
            flags["fetch_pull_requests"],
            flags["fetch_issues"],
            flags["fetch_milestones"],
            flags["fetch_repo_projects"],
            flags["fetch_org_projects"],
            result["status"],
            result["status_message"],
            now,
            result["last_activity_at"],
            result["activity_summary"],
            now,
            now,
        ),
    )
    return cur.lastrowid


def update_repo_notes(conn, project_id, repo_id, payload, auth_info=None):
    row = conn.execute(
        "SELECT * FROM github_repos WHERE id = ? AND project_id = ?",
        (repo_id, project_id),
    ).fetchone()
    if not row:
        raise ValidationError("repository not found")
    now = iso_now()
    # 只写 payload 里出现的列：整行重写会把并发请求（如快速连点的抓取
    # 开关）刚写入的其他列用本次请求开头读到的旧行值覆盖回去（lost update）
    updates = {"updated_at": now}
    if "notes" in payload:
        updates["notes"] = payload.get("notes") or ""
    requested_branches = validate_branches(payload.get("branches") or [])
    if requested_branches:
        updates["tracked_branches_json"] = json.dumps(requested_branches)
    if "enabled" in payload:
        updates["enabled"] = 1 if payload.get("enabled") else 0
    for key in FETCH_FLAG_KEYS:
        if key in payload:
            updates[key] = 1 if payload.get(key) else 0
    if "workstream_id" in payload:
        set_repo_workstream(conn, project_id, repo_id, payload.get("workstream_id"))
    git_mode = validate_git_mode(payload.get("git_mode")) if "git_mode" in payload else row["git_mode"]
    target_changed = git_mode != row["git_mode"]
    if target_changed:
        conflict = conn.execute(
            "SELECT id FROM github_repos WHERE project_id = ? AND git_mode = ? AND repo = ? AND id != ?",
            (project_id, git_mode, row["repo"], repo_id),
        ).fetchone()
        if conflict:
            raise ValidationError("a repository entry with this git mode already exists")
        updates["git_mode"] = git_mode
        result = check_repo(row["repo"], git_mode, auth_info=auth_info)
        updates.update(
            {
                "status": result["status"],
                "status_message": result["status_message"],
                "activity_summary": result["activity_summary"],
                "last_activity_at": result["last_activity_at"],
                "last_checked_at": now,
            }
        )
        conn.execute(
            f"UPDATE github_repos SET {', '.join(f'{key} = ?' for key in updates)} WHERE id = ? AND project_id = ?",
            (*updates.values(), repo_id, project_id),
        )
        return result
    conn.execute(
        f"UPDATE github_repos SET {', '.join(f'{key} = ?' for key in updates)} WHERE id = ? AND project_id = ?",
        (*updates.values(), repo_id, project_id),
    )
    return None


def delete_repo(conn, project_id, repo_id):
    cur = conn.execute(
        "DELETE FROM github_repos WHERE id = ? AND project_id = ?",
        (repo_id, project_id),
    )
    if cur.rowcount != 1:
        raise ValidationError("repository not found")


def repo_rows(conn, project_id):
    rows = []
    for row in conn.execute("SELECT * FROM github_repos WHERE project_id = ? ORDER BY id", (project_id,)):
        item = dict(row)
        item["tracked_branches"] = json.loads(item.pop("tracked_branches_json") or '["main"]')
        rows.append(item)
    return rows


def repo_branches(conn, project_id, repo_id, auth_info=None):
    row = conn.execute(
        "SELECT repo, git_mode FROM github_repos WHERE id = ? AND project_id = ?",
        (repo_id, project_id),
    ).fetchone()
    if not row:
        raise ValidationError("repository not found")
    return list_branches(row["repo"], row["git_mode"], auth_info=auth_info)


def repo_activity_detail(conn, project_id, repo_id, auth_info=None):
    """On-demand read of the current project week's PR/MR, issue, and
    milestone activity per the repo's fetch switches. GitHub repos with the
    organization-project switch additionally return the org's Projects (v2)
    boards, deduplicated per organization."""
    row = conn.execute(
        f"""
        SELECT repo, git_mode, notes, {', '.join(FETCH_FLAG_KEYS)}
        FROM github_repos WHERE id = ? AND project_id = ?
        """,
        (repo_id, project_id),
    ).fetchone()
    if not row:
        raise ValidationError("repository not found")
    project = conn.execute("SELECT timezone FROM projects WHERE id = ?", (project_id,)).fetchone()
    week_start, week_end = week_bounds(project["timezone"])
    # the extras recipe (flags → fetch → notes attachment) is shared with
    # report context assembly so both surfaces stay in sync
    payload = repo_extras_context(row, week_start, week_end, auth_info)
    payload["fetch_flags"] = {key: 1 if row[key] else 0 for key in FETCH_FLAG_KEYS}
    payload["week_start"] = week_start.isoformat()
    payload["week_end"] = week_end.isoformat()
    if row["git_mode"] == "github" and row["fetch_org_projects"]:
        payload["org_projects"] = fetch_org_projects([row], auth_info)
    else:
        payload["org_projects"] = []
    return payload


def save_weekly_update(conn, project_id, payload):
    project = conn.execute("SELECT timezone FROM projects WHERE id = ?", (project_id,)).fetchone()
    week_key = payload.get("week_key") or current_week_key(project["timezone"])
    now = iso_now()
    conn.execute(
        """
        INSERT INTO weekly_updates
        (project_id, week_key, completed, in_progress, blockers, risks, next_steps, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(project_id, week_key) DO UPDATE SET completed = excluded.completed,
            in_progress = excluded.in_progress, blockers = excluded.blockers, risks = excluded.risks,
            next_steps = excluded.next_steps, updated_at = excluded.updated_at
        """,
        (
            project_id,
            week_key,
            payload.get("completed") or "",
            payload.get("in_progress") or "",
            payload.get("blockers") or "",
            payload.get("risks") or "",
            payload.get("next_steps") or "",
            now,
            now,
        ),
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    run(port=port)
