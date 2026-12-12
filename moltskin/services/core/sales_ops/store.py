"""SQLite store, cross-window deduplication & conversion metrics for Sales & High-Value Social Inquiry Hub."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import json
import re
from typing import Any
from urllib.parse import urlparse
import uuid

from .. import db

SALES_CHANNELS = (
    "linkedin",
    "x",
    "instagram",
    "tiktok",
    "youtube",
    "whatsapp",
    "email",
    "xiaohongshu",
    "website",
    "other",
)
SALES_TIERS = ("S", "A", "B", "C")
SALES_STAGES = ("new", "to_contact", "chatting", "quoted", "negotiating", "won", "lost")
ACTIVITY_TYPES = ("note", "dm", "email", "call", "quote", "stage_change", "ai_draft", "window_open")

_HANDLE_CLEAN_RE = re.compile(r"^@+|[\s/]+$")
_NON_DIGIT_RE = re.compile(r"[^\d]")
_FREE_EMAIL_DOMAINS = frozenset({
    "gmail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
    "me.com", "qq.com", "163.com", "126.com", "proton.me", "protonmail.com",
})


def _ensure_tables(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_leads (
            id                   TEXT PRIMARY KEY,
            name                 TEXT NOT NULL,
            company              TEXT NOT NULL DEFAULT '',
            role_title           TEXT NOT NULL DEFAULT '',
            channel              TEXT NOT NULL DEFAULT 'linkedin',
            social_handle        TEXT NOT NULL DEFAULT '',
            profile_url          TEXT NOT NULL DEFAULT '',
            conversation_url     TEXT NOT NULL DEFAULT '',
            email                TEXT NOT NULL DEFAULT '',
            whatsapp             TEXT NOT NULL DEFAULT '',
            phone                TEXT NOT NULL DEFAULT '',
            country              TEXT NOT NULL DEFAULT '',
            followers_count      INTEGER NOT NULL DEFAULT 0,
            intent_tier          TEXT NOT NULL DEFAULT 'A',
            stage                TEXT NOT NULL DEFAULT 'new',
            estimated_value      REAL NOT NULL DEFAULT 0.0,
            currency             TEXT NOT NULL DEFAULT 'USD',
            tags_json            TEXT NOT NULL DEFAULT '[]',
            owner                TEXT NOT NULL DEFAULT '',
            profile_id           TEXT NOT NULL DEFAULT '',
            source_type          TEXT NOT NULL DEFAULT 'manual',
            source_ref           TEXT NOT NULL DEFAULT '',
            last_message_snippet TEXT NOT NULL DEFAULT '',
            next_followup_at     TEXT NOT NULL DEFAULT '',
            last_contacted_at    TEXT NOT NULL DEFAULT '',
            contact_count        INTEGER NOT NULL DEFAULT 0,
            notes                TEXT NOT NULL DEFAULT '',
            dedupe_keys_json     TEXT NOT NULL DEFAULT '[]',
            created_at           TEXT NOT NULL,
            updated_at           TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_leads_stage ON sales_leads(stage, updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_leads_profile ON sales_leads(profile_id, updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_leads_tier ON sales_leads(intent_tier, updated_at DESC)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_activities (
            id          TEXT PRIMARY KEY,
            lead_id     TEXT NOT NULL REFERENCES sales_leads(id) ON DELETE CASCADE,
            kind        TEXT NOT NULL DEFAULT 'note',
            direction   TEXT NOT NULL DEFAULT 'outbound',
            content     TEXT NOT NULL DEFAULT '',
            profile_id  TEXT NOT NULL DEFAULT '',
            meta_json   TEXT NOT NULL DEFAULT '{}',
            created_at  TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_act_lead ON sales_activities(lead_id, created_at DESC)")


def _clean_url(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if not re.match(r"^https?://", text, re.I):
        if re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/.*)?$", text):
            text = "https://" + text
        else:
            return ""
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return text[:600]


def normalize_channel(value: str) -> str:
    raw = (value or "").strip().lower()
    aliases = {
        "twitter": "x",
        "x.com": "x",
        "ig": "instagram",
        "insta": "instagram",
        "tt": "tiktok",
        "yt": "youtube",
        "wa": "whatsapp",
        "mail": "email",
        "gmail": "email",
        "outlook": "email",
        "xhs": "xiaohongshu",
        "rednote": "xiaohongshu",
        "web": "website",
        "site": "website",
    }
    raw = aliases.get(raw, raw)
    return raw if raw in SALES_CHANNELS else "other"


def normalize_tier(value: str) -> str:
    raw = (value or "A").strip().upper()
    return raw if raw in SALES_TIERS else "A"


def normalize_stage(value: str) -> str:
    raw = (value or "new").strip().lower()
    return raw if raw in SALES_STAGES else "new"


def normalize_tags(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = re.split(r"[,，;\n]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        clean = item.strip()[:32]
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append(clean)
        if len(out) >= 12:
            break
    return out


def compute_dedupe_keys(
    *,
    email: str = "",
    whatsapp: str = "",
    phone: str = "",
    social_handle: str = "",
    channel: str = "",
    profile_url: str = "",
) -> list[str]:
    """Compute normalized cross-window contact keys to prevent duplicate outreach."""
    keys: list[str] = []
    seen: set[str] = set()

    def _add(k: str) -> None:
        if k and k not in seen:
            seen.add(k)
            keys.append(k)

    em = (email or "").strip().lower()
    if em and "@" in em:
        _add(f"email:{em}")
        dom = em.split("@", 1)[1].strip()
        if dom and "." in dom and dom not in _FREE_EMAIL_DOMAINS:
            _add(f"domain:{dom}")

    for raw_num in (whatsapp, phone):
        digits = _NON_DIGIT_RE.sub("", str(raw_num or ""))
        if len(digits) >= 7:
            _add(f"tel:{digits[-10:]}")

    handle = _HANDLE_CLEAN_RE.sub("", (social_handle or "").strip().lower())
    if handle and len(handle) >= 2:
        ch = normalize_channel(channel)
        _add(f"handle:{ch}:{handle}")

    purl = _clean_url(profile_url)
    if purl:
        parsed = urlparse(purl)
        host = parsed.netloc.lower().removeprefix("www.")
        path = parsed.path.rstrip("/").lower()
        if host and path and path != "/":
            _add(f"url:{host}{path}")
        elif host and host not in ("linkedin.com", "x.com", "twitter.com", "instagram.com", "tiktok.com", "youtube.com"):
            _add(f"domain:{host}")

    return keys


def _load_profile_map(conn) -> dict[str, dict[str, Any]]:
    rows = conn.execute("SELECT id, name, status, social_platform FROM profiles").fetchall()
    return {
        str(r["id"]): {
            "id": str(r["id"]),
            "name": str(r["name"] or ""),
            "status": str(r["status"] or "stopped"),
            "social_platform": str(r["social_platform"] or ""),
        }
        for r in rows
    }


def _is_overdue(iso_str: str, stage: str) -> bool:
    if not iso_str or stage in ("won", "lost"):
        return False
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt < datetime.now(timezone.utc)
    except ValueError:
        return False


def _serialize_lead(row, profile_map: dict[str, dict[str, Any]], conflicts_map: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    pid = str(row["profile_id"] or "")
    pinfo = profile_map.get(pid) or {}
    try:
        tags = json.loads(row["tags_json"] or "[]")
        if not isinstance(tags, list):
            tags = []
    except Exception:  # noqa: BLE001
        tags = []
    try:
        dedupe_keys = json.loads(row["dedupe_keys_json"] or "[]")
        if not isinstance(dedupe_keys, list):
            dedupe_keys = []
    except Exception:  # noqa: BLE001
        dedupe_keys = []
    lid = str(row["id"])
    stage = str(row["stage"] or "new")
    next_fu = str(row["next_followup_at"] or "")
    conflicts = (conflicts_map or {}).get(lid, [])
    return {
        "id": lid,
        "name": str(row["name"] or ""),
        "company": str(row["company"] or ""),
        "role_title": str(row["role_title"] or ""),
        "channel": str(row["channel"] or "other"),
        "social_handle": str(row["social_handle"] or ""),
        "profile_url": str(row["profile_url"] or ""),
        "conversation_url": str(row["conversation_url"] or ""),
        "email": str(row["email"] or ""),
        "whatsapp": str(row["whatsapp"] or ""),
        "phone": str(row["phone"] or ""),
        "country": str(row["country"] or ""),
        "followers_count": int(row["followers_count"] or 0),
        "intent_tier": str(row["intent_tier"] or "A"),
        "stage": stage,
        "estimated_value": float(row["estimated_value"] or 0.0),
        "currency": str(row["currency"] or "USD"),
        "tags": tags,
        "owner": str(row["owner"] or ""),
        "profile_id": pid,
        "profile_name": pinfo.get("name", ""),
        "profile_status": pinfo.get("status", ""),
        "source_type": str(row["source_type"] or "manual"),
        "source_ref": str(row["source_ref"] or ""),
        "last_message_snippet": str(row["last_message_snippet"] or ""),
        "next_followup_at": next_fu,
        "overdue": _is_overdue(next_fu, stage),
        "last_contacted_at": str(row["last_contacted_at"] or ""),
        "contact_count": int(row["contact_count"] or 0),
        "notes": str(row["notes"] or ""),
        "dedupe_keys": dedupe_keys,
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
        "created_at": str(row["created_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def _build_conflicts_map(rows, profile_map: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    key_to_rows: dict[str, list[Any]] = {}
    parsed_keys: dict[str, list[str]] = {}
    for r in rows:
        lid = str(r["id"])
        try:
            keys = json.loads(r["dedupe_keys_json"] or "[]")
        except Exception:  # noqa: BLE001
            keys = []
        if not isinstance(keys, list):
            keys = []
        parsed_keys[lid] = keys
        for k in keys:
            key_to_rows.setdefault(str(k), []).append(r)

    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        lid = str(r["id"])
        seen_other: set[str] = set()
        hits: list[dict[str, Any]] = []
        for k in parsed_keys.get(lid, []):
            for other in key_to_rows.get(k, []):
                oid = str(other["id"])
                if oid == lid or oid in seen_other:
                    continue
                seen_other.add(oid)
                opid = str(other["profile_id"] or "")
                hits.append({
                    "lead_id": oid,
                    "name": str(other["name"] or ""),
                    "channel": str(other["channel"] or ""),
                    "stage": str(other["stage"] or ""),
                    "profile_id": opid,
                    "profile_name": (profile_map.get(opid) or {}).get("name", ""),
                    "matched_key": k,
                    "last_contacted_at": str(other["last_contacted_at"] or ""),
                })
        if hits:
            out[lid] = hits
    return out


def find_conflicts_for_keys(dedupe_keys: list[str], *, exclude_lead_id: str = "") -> list[dict[str, Any]]:
    if not dedupe_keys:
        return []
    key_set = set(dedupe_keys)
    with db.session() as conn:
        _ensure_tables(conn)
        pmap = _load_profile_map(conn)
        rows = conn.execute("SELECT * FROM sales_leads ORDER BY updated_at DESC").fetchall()
    hits: list[dict[str, Any]] = []
    for r in rows:
        oid = str(r["id"])
        if exclude_lead_id and oid == exclude_lead_id:
            continue
        try:
            rkeys = set(json.loads(r["dedupe_keys_json"] or "[]"))
        except Exception:  # noqa: BLE001
            rkeys = set()
        overlap = sorted(key_set & rkeys)
        if overlap:
            opid = str(r["profile_id"] or "")
            hits.append({
                "lead_id": oid,
                "name": str(r["name"] or ""),
                "channel": str(r["channel"] or ""),
                "stage": str(r["stage"] or ""),
                "profile_id": opid,
                "profile_name": (pmap.get(opid) or {}).get("name", ""),
                "matched_key": overlap[0],
                "last_contacted_at": str(r["last_contacted_at"] or ""),
            })
    return hits


def list_leads(
    *,
    q: str = "",
    channel: str = "",
    tier: str = "",
    stage: str = "",
    profile_id: str = "",
    overdue_only: bool = False,
) -> dict[str, Any]:
    query = (q or "").strip().lower()
    ch_filter = (channel or "").strip().lower()
    tier_filter = (tier or "").strip().upper()
    stage_filter = (stage or "").strip().lower()
    pid_filter = (profile_id or "").strip()

    with db.session() as conn:
        _ensure_tables(conn)
        pmap = _load_profile_map(conn)
        rows = conn.execute("SELECT * FROM sales_leads ORDER BY updated_at DESC, created_at DESC").fetchall()

    conflicts_map = _build_conflicts_map(rows, pmap)
    all_items = [_serialize_lead(r, pmap, conflicts_map) for r in rows]

    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    by_stage = {s: 0 for s in SALES_STAGES}
    by_channel: dict[str, int] = {}
    today_new = 0
    tier_s = 0
    overdue_cnt = 0
    pipeline_value = 0.0
    won_value = 0.0
    conflict_leads = 0
    for it in all_items:
        by_stage[it["stage"]] = by_stage.get(it["stage"], 0) + 1
        by_channel[it["channel"]] = by_channel.get(it["channel"], 0) + 1
        if it["created_at"].startswith(today_prefix):
            today_new += 1
        if it["intent_tier"] == "S" and it["stage"] != "lost":
            tier_s += 1
        if it["overdue"]:
            overdue_cnt += 1
        if it["conflict_count"] > 0:
            conflict_leads += 1
        if it["stage"] == "won":
            won_value += it["estimated_value"]
        elif it["stage"] != "lost":
            pipeline_value += it["estimated_value"]

    total_all = len(all_items)
    won_count = by_stage.get("won", 0)
    conversion_rate = round((won_count / total_all) * 100.0, 1) if total_all else 0.0

    filtered: list[dict[str, Any]] = []
    for it in all_items:
        if ch_filter and it["channel"] != ch_filter:
            continue
        if tier_filter and it["intent_tier"] != tier_filter:
            continue
        if stage_filter and it["stage"] != stage_filter:
            continue
        if pid_filter and it["profile_id"] != pid_filter:
            continue
        if overdue_only and not it["overdue"]:
            continue
        if query:
            hay = " ".join([
                it["name"], it["company"], it["role_title"], it["social_handle"],
                it["email"], it["whatsapp"], it["phone"], it["country"],
                it["profile_name"], it["owner"], it["last_message_snippet"],
                it["notes"], " ".join(it["tags"]),
            ]).lower()
            if query not in hay:
                continue
        filtered.append(it)

    # Sort overdue high-value leads first when viewing active list
    tier_rank = {"S": 0, "A": 1, "B": 2, "C": 3}
    filtered.sort(key=lambda x: (0 if x["overdue"] else 1, tier_rank.get(x["intent_tier"], 9), x["updated_at"]), reverse=False)
    # Keep newest updated first within same overdue+tier bucket
    filtered.sort(key=lambda x: x["updated_at"], reverse=True)
    filtered.sort(key=lambda x: (0 if x["overdue"] else 1, tier_rank.get(x["intent_tier"], 9)))

    return {
        "items": filtered,
        "summary": {
            "total": total_all,
            "today_new": today_new,
            "tier_s": tier_s,
            "overdue": overdue_cnt,
            "chatting": by_stage.get("chatting", 0),
            "quoted_or_negotiating": by_stage.get("quoted", 0) + by_stage.get("negotiating", 0),
            "won": won_count,
            "conversion_rate": conversion_rate,
            "pipeline_value": round(pipeline_value, 2),
            "won_value": round(won_value, 2),
            "conflict_leads": conflict_leads,
            "by_stage": by_stage,
            "by_channel": by_channel,
        },
    }


def get_lead(lead_id: str) -> dict[str, Any]:
    with db.session() as conn:
        _ensure_tables(conn)
        row = conn.execute("SELECT * FROM sales_leads WHERE id = ?", (lead_id,)).fetchone()
        if row is None:
            raise KeyError("未找到该线索")
        pmap = _load_profile_map(conn)
        all_rows = conn.execute("SELECT * FROM sales_leads").fetchall()
        act_rows = conn.execute(
            "SELECT * FROM sales_activities WHERE lead_id = ? ORDER BY created_at DESC LIMIT 80",
            (lead_id,),
        ).fetchall()
    conflicts_map = _build_conflicts_map(all_rows, pmap)
    item = _serialize_lead(row, pmap, conflicts_map)
    item["activities"] = [
        {
            "id": str(a["id"]),
            "lead_id": str(a["lead_id"]),
            "kind": str(a["kind"]),
            "direction": str(a["direction"]),
            "content": str(a["content"]),
            "profile_id": str(a["profile_id"] or ""),
            "profile_name": (pmap.get(str(a["profile_id"] or "")) or {}).get("name", ""),
            "meta": json.loads(a["meta_json"] or "{}"),
            "created_at": str(a["created_at"]),
        }
        for a in act_rows
    ]
    return item


def create_lead(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()[:120]
    social_handle = str(payload.get("social_handle") or "").strip()[:100]
    email = str(payload.get("email") or "").strip()[:200]
    whatsapp = str(payload.get("whatsapp") or "").strip()[:60]
    phone = str(payload.get("phone") or "").strip()[:60]
    if not name:
        name = social_handle.lstrip("@") or (email.split("@")[0] if "@" in email else "") or whatsapp or phone
    if not name:
        raise ValueError("请至少填写客户姓名、社媒账号、邮箱或 WhatsApp 中的一项")

    channel = normalize_channel(str(payload.get("channel") or "linkedin"))
    profile_url = _clean_url(str(payload.get("profile_url") or ""))
    conversation_url = _clean_url(str(payload.get("conversation_url") or "")) or profile_url
    tier = normalize_tier(str(payload.get("intent_tier") or "A"))
    stage = normalize_stage(str(payload.get("stage") or "new"))
    tags = normalize_tags(payload.get("tags"))
    try:
        followers = max(0, int(payload.get("followers_count") or 0))
    except (TypeError, ValueError):
        followers = 0
    try:
        est_val = max(0.0, float(payload.get("estimated_value") or 0.0))
    except (TypeError, ValueError):
        est_val = 0.0

    dedupe_keys = compute_dedupe_keys(
        email=email,
        whatsapp=whatsapp,
        phone=phone,
        social_handle=social_handle,
        channel=channel,
        profile_url=profile_url,
    )
    now = db.now()
    lead_id = f"sl_{uuid.uuid4().hex[:12]}"
    pid = str(payload.get("profile_id") or "").strip()

    with db.session() as conn:
        _ensure_tables(conn)
        if pid:
            exists = conn.execute("SELECT 1 FROM profiles WHERE id = ?", (pid,)).fetchone()
            if exists is None:
                pid = ""
        conn.execute(
            """
            INSERT INTO sales_leads (
                id, name, company, role_title, channel, social_handle, profile_url, conversation_url,
                email, whatsapp, phone, country, followers_count, intent_tier, stage, estimated_value,
                currency, tags_json, owner, profile_id, source_type, source_ref, last_message_snippet,
                next_followup_at, last_contacted_at, contact_count, notes, dedupe_keys_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
            """,
            (
                lead_id,
                name,
                str(payload.get("company") or "").strip()[:120],
                str(payload.get("role_title") or "").strip()[:120],
                channel,
                social_handle,
                profile_url,
                conversation_url,
                email,
                whatsapp,
                phone,
                str(payload.get("country") or "").strip()[:60],
                followers,
                tier,
                stage,
                est_val,
                str(payload.get("currency") or "USD").strip().upper()[:8] or "USD",
                json.dumps(tags, ensure_ascii=False),
                str(payload.get("owner") or "").strip()[:60],
                pid,
                str(payload.get("source_type") or "manual").strip()[:32],
                str(payload.get("source_ref") or "").strip()[:200],
                str(payload.get("last_message_snippet") or "").strip()[:1000],
                str(payload.get("next_followup_at") or "").strip()[:40],
                "",
                str(payload.get("notes") or "").strip()[:2000],
                json.dumps(dedupe_keys, ensure_ascii=False),
                now,
                now,
            ),
        )
        snippet = str(payload.get("last_message_snippet") or "").strip()
        if snippet:
            conn.execute(
                """
                INSERT INTO sales_activities(id, lead_id, kind, direction, content, profile_id, meta_json, created_at)
                VALUES (?, ?, 'dm', 'inbound', ?, ?, '{}', ?)
                """,
                (f"sa_{uuid.uuid4().hex[:12]}", lead_id, snippet[:1000], pid, now),
            )
    db.log("sales.lead.create", pid or None, {"lead_id": lead_id, "channel": channel, "tier": tier})
    return get_lead(lead_id)


def update_lead(lead_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    with db.session() as conn:
        _ensure_tables(conn)
        row = conn.execute("SELECT * FROM sales_leads WHERE id = ?", (lead_id,)).fetchone()
        if row is None:
            raise KeyError("未找到该线索")

        cur = dict(row)
        str_fields = {
            "name": 120,
            "company": 120,
            "role_title": 120,
            "social_handle": 100,
            "email": 200,
            "whatsapp": 60,
            "phone": 60,
            "country": 60,
            "owner": 60,
            "last_message_snippet": 1000,
            "next_followup_at": 40,
            "notes": 2000,
        }
        for k, limit in str_fields.items():
            if k in payload and payload[k] is not None:
                cur[k] = str(payload[k]).strip()[:limit]
        if not cur["name"]:
            raise ValueError("客户姓名不能为空")

        if "channel" in payload:
            cur["channel"] = normalize_channel(str(payload["channel"] or ""))
        if "intent_tier" in payload:
            cur["intent_tier"] = normalize_tier(str(payload["intent_tier"] or ""))
        old_stage = cur["stage"]
        if "stage" in payload:
            cur["stage"] = normalize_stage(str(payload["stage"] or ""))
        if "profile_url" in payload:
            cur["profile_url"] = _clean_url(str(payload["profile_url"] or ""))
        if "conversation_url" in payload:
            cur["conversation_url"] = _clean_url(str(payload["conversation_url"] or ""))
        if "followers_count" in payload:
            try:
                cur["followers_count"] = max(0, int(payload["followers_count"] or 0))
            except (TypeError, ValueError):
                pass
        if "estimated_value" in payload:
            try:
                cur["estimated_value"] = max(0.0, float(payload["estimated_value"] or 0.0))
            except (TypeError, ValueError):
                pass
        if "currency" in payload and payload["currency"]:
            cur["currency"] = str(payload["currency"]).strip().upper()[:8]
        if "tags" in payload:
            cur["tags_json"] = json.dumps(normalize_tags(payload["tags"]), ensure_ascii=False)
        if "profile_id" in payload:
            pid = str(payload["profile_id"] or "").strip()
            if pid:
                exists = conn.execute("SELECT 1 FROM profiles WHERE id = ?", (pid,)).fetchone()
                cur["profile_id"] = pid if exists is not None else ""
            else:
                cur["profile_id"] = ""

        dedupe_keys = compute_dedupe_keys(
            email=cur["email"],
            whatsapp=cur["whatsapp"],
            phone=cur["phone"],
            social_handle=cur["social_handle"],
            channel=cur["channel"],
            profile_url=cur["profile_url"],
        )
        now = db.now()
        conn.execute(
            """
            UPDATE sales_leads SET
                name=?, company=?, role_title=?, channel=?, social_handle=?, profile_url=?, conversation_url=?,
                email=?, whatsapp=?, phone=?, country=?, followers_count=?, intent_tier=?, stage=?,
                estimated_value=?, currency=?, tags_json=?, owner=?, profile_id=?, last_message_snippet=?,
                next_followup_at=?, notes=?, dedupe_keys_json=?, updated_at=?
            WHERE id=?
            """,
            (
                cur["name"], cur["company"], cur["role_title"], cur["channel"], cur["social_handle"],
                cur["profile_url"], cur["conversation_url"], cur["email"], cur["whatsapp"], cur["phone"],
                cur["country"], cur["followers_count"], cur["intent_tier"], cur["stage"],
                cur["estimated_value"], cur["currency"], cur["tags_json"], cur["owner"], cur["profile_id"],
                cur["last_message_snippet"], cur["next_followup_at"], cur["notes"],
                json.dumps(dedupe_keys, ensure_ascii=False), now, lead_id,
            ),
        )
        if cur["stage"] != old_stage:
            conn.execute(
                """
                INSERT INTO sales_activities(id, lead_id, kind, direction, content, profile_id, meta_json, created_at)
                VALUES (?, ?, 'stage_change', 'internal', ?, ?, ?, ?)
                """,
                (
                    f"sa_{uuid.uuid4().hex[:12]}",
                    lead_id,
                    f"阶段更新：{old_stage} → {cur['stage']}",
                    cur["profile_id"],
                    json.dumps({"from": old_stage, "to": cur["stage"]}),
                    now,
                ),
            )
    return get_lead(lead_id)


def delete_lead(lead_id: str) -> None:
    with db.session() as conn:
        _ensure_tables(conn)
        cur = conn.execute("DELETE FROM sales_leads WHERE id = ?", (lead_id,))
        if cur.rowcount == 0:
            raise KeyError("未找到该线索")
    db.log("sales.lead.delete", None, {"lead_id": lead_id})


def add_activity(
    lead_id: str,
    *,
    kind: str = "note",
    direction: str = "outbound",
    content: str = "",
    profile_id: str = "",
    next_followup_at: str | None = None,
    new_stage: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_kind = kind if kind in ACTIVITY_TYPES else "note"
    clean_dir = direction if direction in ("inbound", "outbound", "internal") else "outbound"
    clean_content = (content or "").strip()[:3000]
    if not clean_content:
        raise ValueError("跟进内容不能为空")
    now = db.now()
    act_id = f"sa_{uuid.uuid4().hex[:12]}"

    with db.session() as conn:
        _ensure_tables(conn)
        row = conn.execute("SELECT * FROM sales_leads WHERE id = ?", (lead_id,)).fetchone()
        if row is None:
            raise KeyError("未找到该线索")
        pid = (profile_id or str(row["profile_id"] or "")).strip()
        conn.execute(
            """
            INSERT INTO sales_activities(id, lead_id, kind, direction, content, profile_id, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (act_id, lead_id, clean_kind, clean_dir, clean_content, pid, json.dumps(meta or {}, ensure_ascii=False), now),
        )
        contact_bump = 1 if clean_kind in ("dm", "email", "call", "quote") else 0
        next_fu = str(next_followup_at).strip()[:40] if next_followup_at is not None else str(row["next_followup_at"] or "")
        stage = normalize_stage(new_stage) if new_stage else str(row["stage"])
        if contact_bump and stage in ("new", "to_contact"):
            stage = "chatting"
        last_contact = now if contact_bump else str(row["last_contacted_at"] or "")
        snippet = clean_content[:300] if clean_kind in ("dm", "email", "quote") else str(row["last_message_snippet"] or "")
        conn.execute(
            """
            UPDATE sales_leads
            SET stage=?, next_followup_at=?, last_contacted_at=?, contact_count=contact_count+?,
                last_message_snippet=?, updated_at=?
            WHERE id=?
            """,
            (stage, next_fu, last_contact, contact_bump, snippet, now, lead_id),
        )
    return get_lead(lead_id)


def export_leads_csv() -> str:
    data = list_leads()
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow([
        "id", "name", "company", "role_title", "channel", "social_handle", "intent_tier", "stage",
        "estimated_value", "currency", "followers_count", "email", "whatsapp", "phone", "country",
        "profile_name", "profile_url", "conversation_url", "tags", "owner", "next_followup_at",
        "last_contacted_at", "contact_count", "notes",
    ])
    for it in data["items"]:
        writer.writerow([
            it["id"], it["name"], it["company"], it["role_title"], it["channel"], it["social_handle"],
            it["intent_tier"], it["stage"], it["estimated_value"], it["currency"], it["followers_count"],
            it["email"], it["whatsapp"], it["phone"], it["country"], it["profile_name"],
            it["profile_url"], it["conversation_url"], ",".join(it["tags"]), it["owner"],
            it["next_followup_at"], it["last_contacted_at"], it["contact_count"], it["notes"],
        ])
    return buf.getvalue()
