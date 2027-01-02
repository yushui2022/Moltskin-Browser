"""Recycle bin (trash), restore, purge, and pending cleanup routes for profiles."""

from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request

from ...core import recycle, security
from ...core.profile_helpers import get_profile_row, serialize_profile
from ...core.schemas import TrashBatchRequest

router = APIRouter()


def _blocked_ai_ids(request: Request) -> frozenset[str]:
    return security.blocked_ai_profile_ids_for_request(request)


@router.get("/api/v1/trash/profiles")
def list_trashed_profiles(request: Request):
    items = recycle.list_profiles()
    allowed = security.allowed_profile_ids_for_auth(getattr(request.state, "auth", None))
    if allowed is not None:
        items = [item for item in items if str(item.get("id") or "") in allowed]
    blocked = _blocked_ai_ids(request)
    if blocked:
        items = [item for item in items if str(item.get("id") or "") not in blocked]
    return {"data": items}


@router.delete("/api/v1/trash/profiles")
def empty_trashed_profiles(request: Request, allow_record_only: bool = False):
    """一键清空回收站全部已删除环境及其本地数据目录。"""
    blocked = _blocked_ai_ids(request)
    return {"data": recycle.purge_many(None, allow_record_only=allow_record_only, exclude_profile_ids=blocked)}


@router.post("/api/v1/trash/profiles/purge")
def purge_trashed_profiles_batch(
    request: Request,
    payload: TrashBatchRequest = Body(default_factory=TrashBatchRequest),
):
    """批量永久删除指定回收站环境（ids 为空时清空全部）。"""
    blocked = _blocked_ai_ids(request)
    if payload.ids:
        security.raise_if_ai_profile_blocked(payload.ids, blocked)
    return {
        "data": recycle.purge_many(
            payload.ids,
            allow_record_only=payload.allow_record_only,
            exclude_profile_ids=blocked,
        )
    }


@router.post("/api/v1/trash/profiles/restore")
def restore_trashed_profiles_batch(request: Request, payload: TrashBatchRequest):
    """批量恢复回收站中的指定环境。"""
    if not payload.ids:
        raise HTTPException(422, detail={"code": "EMPTY_IDS", "message": "请至少选择 1 个回收站环境"})
    security.raise_if_ai_profile_blocked(payload.ids, _blocked_ai_ids(request))
    return {"data": recycle.restore_many(payload.ids)}


@router.post("/api/v1/profiles/{profile_id}/trash")
def trash_profile(profile_id: str, request: Request):
    security.raise_if_ai_profile_blocked([profile_id], _blocked_ai_ids(request))
    return {"data": recycle.archive(profile_id)}


@router.post("/api/v1/trash/profiles/{profile_id}/restore")
def restore_trashed_profile(
    profile_id: str,
    request: Request,
    allow_empty_dir: bool = False,
    allow_unverified_legacy: bool = False,
):
    security.raise_if_ai_profile_blocked([profile_id], _blocked_ai_ids(request))
    meta = recycle.restore(
        profile_id,
        allow_empty_dir=allow_empty_dir,
        allow_unverified_legacy=allow_unverified_legacy,
    )
    data = serialize_profile(get_profile_row(profile_id))
    if meta.get("warning"):
        data["restore_warning"] = meta["warning"]
    return {"data": data}


@router.delete("/api/v1/trash/profiles/{profile_id}")
def purge_trashed_profile(profile_id: str, request: Request, allow_record_only: bool = False):
    security.raise_if_ai_profile_blocked([profile_id], _blocked_ai_ids(request))
    meta = recycle.purge(profile_id, allow_record_only=allow_record_only)
    return {"data": {"id": profile_id, "deleted": True, "record_only": bool(meta.get("record_only"))}}


@router.get("/api/v1/trash/profile-cleanups")
def list_profile_cleanups(request: Request):
    allowed = security.allowed_profile_ids_for_auth(getattr(request.state, "auth", None))
    blocked = _blocked_ai_ids(request)
    items = recycle.list_cleanups(allowed)
    if blocked:
        items = [item for item in items if str(item.get("profile_id") or "") not in blocked]
    return {"data": items}


@router.post("/api/v1/profiles/{profile_id}/cleanup/{cleanup_id}")
def retry_profile_cleanup(profile_id: str, cleanup_id: str, request: Request):
    security.raise_if_ai_profile_blocked([profile_id], _blocked_ai_ids(request))
    recycle.finish_cleanup(profile_id, cleanup_id)
    return {"data": {"id": profile_id, "cleaned": True}}
