"""浏览器会话历史与操作日志 API 路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from ..core import db, launcher, log_redaction, security
from ..core.profile_helpers import raise_launch_error

router = APIRouter(tags=["sessions-logs"])


@router.get("/api/v1/sessions")
def list_sessions(request: Request, profile_id: str = "", page: int = 1, page_size: int = 50):
    allowed = security.allowed_profile_ids_for_auth(getattr(request.state, "auth", None))
    where_parts: list[str] = []
    params: list[object] = []
    if profile_id:
        where_parts.append("profile_id=?")
        params.append(profile_id)
    if allowed is not None:
        allowed_sorted = sorted(allowed)
        where_parts.append(f"profile_id IN ({','.join('?' for _ in allowed_sorted)})")
        params.extend(allowed_sorted)
    where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    offset = max(page - 1, 0) * page_size
    with db.session() as conn:
        rows = conn.execute(
            f"SELECT * FROM sessions{where} ORDER BY started_at DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
    return {"data": [dict(row) for row in rows]}


@router.get("/api/v1/sessions/{session_id}")
def get_session(session_id: str, request: Request):
    with db.session() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"code": "SESSION_NOT_FOUND", "message": "会话不存在"})
    ok_acl, acl_code, acl_msg = security.check_profile_acl(getattr(request.state, "auth", None), [str(row["profile_id"])])
    if not ok_acl:
        raise HTTPException(403, detail={"code": acl_code, "message": acl_msg, "required_scope": "profile-acl"})
    return {"data": dict(row)}


@router.post("/api/v1/sessions/{session_id}/stop")
def stop_session(session_id: str, request: Request):
    with db.session() as conn:
        row = conn.execute("SELECT profile_id FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is not None:
        ok_acl, acl_code, acl_msg = security.check_profile_acl(getattr(request.state, "auth", None), [str(row["profile_id"])])
        if not ok_acl:
            raise HTTPException(403, detail={"code": acl_code, "message": acl_msg, "required_scope": "profile-acl"})
    try:
        return {"data": launcher.stop(session_id)}
    except launcher.LaunchError as exc:
        raise_launch_error(exc)


def _resolve_log_target_names(conn, target_ids: set[str]) -> dict[str, str]:
    clean_ids = sorted(tid for tid in target_ids if tid)
    if not clean_ids:
        return {}
    names: dict[str, str] = {}
    placeholders = ",".join("?" for _ in clean_ids)
    for table, col in (
        ("schedules", "name"),
        ("profiles", "name"),
        ("proxies", "name"),
        ("groups", "name"),
    ):
        try:
            for row in conn.execute(f"SELECT id, {col} FROM {table} WHERE id IN ({placeholders})", clean_ids):
                if row["id"] and row[col]:
                    names[str(row["id"])] = str(row[col])
        except Exception:  # noqa: BLE001
            continue
    return names


def query_activity_logs(
    *,
    limit: int = 50,
    offset: int = 0,
    action: str = "",
    target_id: str = "",
    keyword: str = "",
    only_errors: bool = False,
    allowed_profile_ids: frozenset[str] | None = None,
    excluded_target_ids: frozenset[str] | None = None,
    redact: bool = False,
    parse_detail: bool = False,
    include_target_name: bool = False,
    max_detail_chars: int = 4000,
) -> tuple[int, list[dict[str, Any]]]:
    """Query `logs` with optional ACL scoping, filtering, target-name enrichment, and sensitive-data redaction."""
    eff_limit = max(1, min(int(limit), 200))
    eff_offset = max(0, int(offset))
    where_parts: list[str] = []
    params: list[object] = []

    if action.strip():
        where_parts.append("action LIKE ?")
        params.append(f"%{action.strip()}%")
    if target_id.strip():
        where_parts.append("target_id = ?")
        params.append(target_id.strip())
    if keyword.strip():
        pat = f"%{keyword.strip()}%"
        where_parts.append("(action LIKE ? OR COALESCE(target_id, '') LIKE ? OR COALESCE(detail, '') LIKE ?)")
        params.extend((pat, pat, pat))
    if only_errors:
        where_parts.append(
            "("
            "LOWER(action) LIKE '%error%' "
            "OR LOWER(action) LIKE '%fail%' "
            "OR LOWER(action) LIKE '%crash%' "
            "OR LOWER(action) LIKE '%warn%' "
            "OR COALESCE(detail, '') LIKE '%\"ok\": false%' "
            "OR COALESCE(detail, '') LIKE '%\"ok\":false%' "
            "OR COALESCE(detail, '') LIKE '%\"error\"%' "
            "OR (COALESCE(detail, '') LIKE '%\"failed\"%' "
            "    AND COALESCE(detail, '') NOT LIKE '%\"failed\": 0%' "
            "    AND COALESCE(detail, '') NOT LIKE '%\"failed\":0%')"
            ")"
        )
    if allowed_profile_ids is not None:
        allowed_sorted = sorted(allowed_profile_ids)
        if not allowed_sorted:
            return 0, []
        where_parts.append(f"target_id IN ({','.join('?' for _ in allowed_sorted)})")
        params.extend(allowed_sorted)
    if excluded_target_ids:
        excl_sorted = sorted(excluded_target_ids)
        where_parts.append(f"(target_id IS NULL OR target_id NOT IN ({','.join('?' for _ in excl_sorted)}))")
        params.extend(excl_sorted)

    where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    with db.session() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) AS n FROM logs{where}", params).fetchone()["n"])
        rows = [
            dict(row)
            for row in conn.execute(
                f"SELECT * FROM logs{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, eff_limit, eff_offset),
            ).fetchall()
        ]
        name_map = (
            _resolve_log_target_names(conn, {str(r["target_id"]) for r in rows if r.get("target_id")})
            if include_target_name and rows
            else {}
        )

    out: list[dict[str, Any]] = []
    for item in rows:
        if include_target_name:
            tid = str(item.get("target_id") or "")
            item["target_name"] = name_map.get(tid, "")
        if redact:
            item = log_redaction.redact_log_row(item, parse_detail=parse_detail, max_detail_chars=max_detail_chars)
        elif parse_detail:
            import json as _json

            raw_d = item.get("detail")
            if isinstance(raw_d, str) and raw_d.strip():
                try:
                    item["detail"] = _json.loads(raw_d)
                except _json.JSONDecodeError:
                    pass
        out.append(item)
    return total, out


@router.get("/api/v1/logs")
def list_logs(
    request: Request,
    response: Response,
    page: int = 1,
    page_size: int = 50,
    action: str = "",
    target_id: str = "",
    q: str = "",
    only_errors: bool = False,
    redact: bool = False,
):
    auth_ctx = getattr(request.state, "auth", None)
    agent_hdr = request.headers.get("x-moltskin-agent", "").strip()
    is_ext_ai = security.is_external_ai_caller(auth_ctx, agent_hdr)
    allowed = security.allowed_profile_ids_for_auth(auth_ctx)
    effective_redact = bool(redact or is_ext_ai)
    eff_page = max(1, int(page))
    eff_size = max(1, min(int(page_size), 200))
    total, rows = query_activity_logs(
        limit=eff_size,
        offset=(eff_page - 1) * eff_size,
        action=action,
        target_id=target_id,
        keyword=q,
        only_errors=only_errors,
        allowed_profile_ids=allowed,
        excluded_target_ids=(security.blocked_ai_profile_ids() if is_ext_ai else None),
        redact=effective_redact,
        parse_detail=False,
        include_target_name=effective_redact,
    )
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Page"] = str(eff_page)
    response.headers["X-Page-Size"] = str(eff_size)
    if effective_redact:
        response.headers["X-Logs-Redacted"] = "1"
    return {"data": rows}
