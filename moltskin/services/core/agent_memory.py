"""Per-window agent memory & persisted conversation thread history."""

from __future__ import annotations

from datetime import datetime
import json
import re
import sqlite3
from typing import Any

from . import db, launcher, social_accounts


def _strip_dir(prof: dict[str, Any] | None) -> dict[str, Any] | None:
    if not prof:
        return None
    return {k: v for k, v in prof.items() if k != "user_data_dir"}


def _profile_rows(profile_ids: list[str] | None = None) -> list[sqlite3.Row]:
    """Read profile and memory together. Rank before filtering so @numbers stay global."""
    launcher.reap_stale(profile_ids=profile_ids)
    where = "" if profile_ids is None else "WHERE p.id IN (SELECT value FROM json_each(?))"
    params = () if profile_ids is None else (json.dumps(profile_ids),)
    with db.session() as conn:
        return conn.execute(
            f"""
            WITH ranked AS (
                SELECT id, ROW_NUMBER() OVER (
                    ORDER BY CASE WHEN COALESCE(sort_order, 0) > 0 THEN 0 ELSE 1 END,
                             COALESCE(sort_order, 0), created_at, id
                ) AS seq
                FROM profiles
            )
            SELECT ranked.seq, p.id, p.name, p.status, p.headless, p.user_data_dir, p.remark,
                   p.social_platform, p.account_username, p.account_password != '' AS has_password,
                   p.totp_secret != '' AS has_totp, p.cookie_robot_warmed_at,
                   g.name AS group_name, px.exit_ip AS proxy_ip, px.country AS proxy_country,
                   m.persona, m.sop_playbook, m.sop_updated_at, m.sop_runs_since,
                   m.facts_json, m.recent_json, m.last_url, m.updated_at
            FROM ranked
            JOIN profiles p ON p.id = ranked.id
            LEFT JOIN groups g ON g.id = p.group_id
            LEFT JOIN proxies px ON px.id = p.proxy_id
            LEFT JOIN agent_window_memories m ON m.profile_id = p.id
            {where}
            ORDER BY ranked.seq
            """,
            params,
        ).fetchall()


def _profile_from_row(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": r["seq"],
        "id": r["id"],
        "name": r["name"],
        "status": r["status"],
        "headless": bool(r["headless"]),
        "user_data_dir": r["user_data_dir"],
        "group": r["group_name"] or "未分组",
        "social_platform": r["social_platform"] or "",
        "social_platforms": social_accounts.parse_platforms(r["social_platform"] or ""),
        "account_username": r["account_username"] or "",
        "has_password": bool(r["has_password"]),
        "has_totp": bool(r["has_totp"]),
        "warmed": bool(r["cookie_robot_warmed_at"]),
        "has_memory": bool(
            (r["persona"] or "").strip()
            or (r["sop_playbook"] or "").strip()
            or (r["facts_json"] and r["facts_json"] != "[]")
        ),
        "persona_brief": (r["persona"] or "")[:80],
        "proxy": f"{r['proxy_ip']} ({r['proxy_country'] or ''})" if r["proxy_ip"] else "直连（跟随本机 IP）",
        "remark": r["remark"] or "",
    }


def _ordered_profiles_with_seq() -> list[dict[str, Any]]:
    return [_profile_from_row(row) for row in _profile_rows()]


def _profile_brief(profile_id: str) -> dict[str, Any] | None:
    if not profile_id:
        return None
    rows = _profile_rows([profile_id])
    return _profile_from_row(rows[0]) if rows else None


def _local_hhmm() -> str:
    return datetime.now().astimezone().strftime("%m-%d %H:%M")


def _json_list(raw: str | None) -> list[Any]:
    try:
        value = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def _memory_values(row: sqlite3.Row | None) -> dict[str, Any]:
    # The same decoder serves API reads, model context and read-modify-write operations.
    facts = _json_list(row["facts_json"]) if row else []
    recent = _json_list(row["recent_json"]) if row else []
    return {
        "persona": (row["persona"] or "") if row else "",
        "sop_playbook": (row["sop_playbook"] or "") if row else "",
        "sop_updated_at": (row["sop_updated_at"] or "") if row else "",
        "sop_runs_since": int(row["sop_runs_since"] or 0) if row else 0,
        "facts": [f for f in facts if isinstance(f, dict) and isinstance(f.get("key"), str) and "value" in f],
        "recent": [entry for entry in recent if isinstance(entry, str)],
        "last_url": (row["last_url"] or "") if row else "",
        "updated_at": row["updated_at"] if row else None,
    }


def _window_memory(profile_id: str, row: sqlite3.Row | None) -> dict[str, Any]:
    return {
        "profile_id": profile_id,
        "profile": _strip_dir(_profile_from_row(row)) if row else None,
        **_memory_values(row),
    }


def get_window_memory(profile_id: str) -> dict[str, Any]:
    rows = _profile_rows([profile_id])
    return _window_memory(profile_id, rows[0] if rows else None)


def list_window_memories(*, profile_ids: list[str] | None = None) -> list[dict[str, Any]]:
    out = []
    for row in _profile_rows(profile_ids):
        mem = _window_memory(row["id"], row)
        mem["has_memory"] = bool(mem["persona"] or mem["sop_playbook"] or mem["facts"] or mem["recent"])
        out.append(mem)
    return out


def upsert_window_memory(
    profile_id: str,
    *,
    persona: str | None = None,
    sop_playbook: str | None = None,
    sop_updated_at: str | None = None,
    sop_runs_since: int | None = None,
    facts: list[dict[str, str]] | None = None,
    fact_key: str = "",
    fact_value: str = "",
    append_recent: str = "",
    last_url: str | None = None,
) -> dict[str, Any]:
    # Serialize the read and merge with the write. Two parallel tools may append to
    # the same window, and neither may overwrite facts the other just committed.
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT m.* FROM profiles p LEFT JOIN agent_window_memories m ON m.profile_id = p.id WHERE p.id=?",
            (profile_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"环境不存在：{profile_id}")
        current = _memory_values(row)

        ts = db.now()
        next_persona = current["persona"] if persona is None else str(persona).strip()[:800]
        if sop_playbook is None:
            next_sop = current["sop_playbook"]
            next_sop_ts = current["sop_updated_at"] if sop_updated_at is None else str(sop_updated_at)
            next_sop_runs = current["sop_runs_since"] if sop_runs_since is None else max(0, int(sop_runs_since))
        else:
            next_sop = str(sop_playbook).strip()[:1200]
            next_sop_ts = (ts if next_sop else "") if sop_updated_at is None else str(sop_updated_at)
            next_sop_runs = 0 if sop_runs_since is None else max(0, int(sop_runs_since))

        next_facts: list[dict[str, str]]
        if facts is not None:
            next_facts = [
                {"key": str(f.get("key") or "").strip()[:40], "value": str(f.get("value") or "").strip()[:240]}
                for f in facts
                if str(f.get("key") or "").strip() and str(f.get("value") or "").strip()
            ][:25]
        else:
            next_facts = list(current["facts"])

        k_clean = fact_key.strip()[:40]
        v_clean = fact_value.strip()[:240]
        if k_clean:
            replaced = False
            for item in next_facts:
                if item.get("key", "").lower() == k_clean.lower():
                    if v_clean:
                        item["value"] = v_clean
                    else:
                        next_facts.remove(item)
                    replaced = True
                    break
            if not replaced and v_clean:
                next_facts.append({"key": k_clean, "value": v_clean})
            next_facts = next_facts[-25:]

        next_recent = list(current["recent"])
        if append_recent.strip():
            entry = f"[{_local_hhmm()}] {append_recent.strip()[:160]}"
            if not next_recent or next_recent[-1] != entry:
                next_recent.append(entry)
            next_recent = next_recent[-12:]

        next_url = current["last_url"] if last_url is None else str(last_url).strip()[:500]

        conn.execute(
            """
            INSERT INTO agent_window_memories(
              profile_id, persona, sop_playbook, sop_updated_at, sop_runs_since,
              facts_json, recent_json, last_url, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
              persona = excluded.persona,
              sop_playbook = excluded.sop_playbook,
              sop_updated_at = excluded.sop_updated_at,
              sop_runs_since = excluded.sop_runs_since,
              facts_json = excluded.facts_json,
              recent_json = excluded.recent_json,
              last_url = excluded.last_url,
              updated_at = excluded.updated_at
            """,
            (
                profile_id,
                next_persona,
                next_sop,
                next_sop_ts,
                next_sop_runs,
                json.dumps(next_facts, ensure_ascii=False),
                json.dumps(next_recent, ensure_ascii=False),
                next_url,
                ts,
            ),
        )
    return get_window_memory(profile_id)


def _advance_window_sop(memory: dict[str, Any], playbook: str | None = None) -> None:
    """Only update the SOP version seen before the background model request."""
    pid = memory["profile_id"]
    ts = db.now()
    expected = (pid, memory["sop_updated_at"], memory["sop_playbook"])
    with db.session() as conn:
        if playbook is None:
            conn.execute(
                "UPDATE agent_window_memories SET sop_runs_since=sop_runs_since+1, updated_at=? "
                "WHERE profile_id=? AND sop_updated_at=? AND sop_playbook=?",
                (ts, *expected),
            )
        elif memory["updated_at"] is None:
            conn.execute(
                "INSERT INTO agent_window_memories(profile_id, sop_playbook, sop_updated_at, updated_at) "
                "SELECT id, ?, ?, ? FROM profiles WHERE id=? ON CONFLICT(profile_id) DO NOTHING",
                (playbook.strip()[:1200], ts, ts, pid),
            )
        else:
            # Never recreate cleared memory or overwrite a newer manual edit.
            conn.execute(
                "UPDATE agent_window_memories SET sop_playbook=?, sop_updated_at=?, sop_runs_since=0, updated_at=? "
                "WHERE profile_id=? AND sop_updated_at=? AND sop_playbook=?",
                (playbook.strip()[:1200], ts, ts, *expected),
            )


def clear_window_memory(profile_id: str) -> dict[str, Any]:
    with db.session() as conn:
        conn.execute("DELETE FROM agent_window_memories WHERE profile_id=?", (profile_id,))
    return {"profile_id": profile_id, "cleared": True}


# ---------------------------------------------------------------------------
# Persistent Conversation Threads (`agent_threads`)
# ---------------------------------------------------------------------------

_TITLE_FILLER_PREFIX_RE = re.compile(
    r"^(?:(?:嗯|呃|啊|哦|那个|你好|嗨|请问|麻烦|拜托)[，,、。！!\s]+|"
    r"(?:请实际执行这一轮|请执行这一轮|请帮我|麻烦帮我|请你帮我|都给我|都帮我|帮我|给我|请你|请)\s*)+"
)
_WINDOW_SPOKEN_RE = re.compile(r"^(\d+\s*个窗口)呢[，,、\s]*(?:就是)?\s*(?:都给我|给我|都帮我|帮我)?\s*")
_GENERIC_GREETINGS = {"你好", "您好", "hi", "hello", "在吗", "测试", "test"}


def _clean_auto_title(raw_text: str, max_len: int = 44) -> str:
    s = re.sub(r"\s+", " ", (raw_text or "").strip())
    s = re.sub(r"^(?:@#?\d+\s*\S+\s*)+", "", s).strip()
    for _ in range(3):
        nxt = _TITLE_FILLER_PREFIX_RE.sub("", s).strip()
        nxt = _WINDOW_SPOKEN_RE.sub(r"\1", nxt).strip()
        if nxt == s:
            break
        s = nxt
    s = re.sub(r"[，,]\s*然后(?=.{4,})", "，", s)
    s = re.sub(r"[，,]\s*(?:最后告诉我结果怎么样|我看一下|我看看|看看结果)[。！？!?]*$", "", s)
    s = s.strip(" ，,、。；;：:")
    if not s:
        return "新对话"
    # Prefer a crisp first sentence if it lands within a natural title length
    for sep in ("。", "！", "!", "？", "?"):
        idx = s.find(sep)
        if 6 <= idx <= max_len:
            s = s[:idx].strip(" ，,、；;")
            break
    if len(s) <= max_len:
        return s
    # Cut cleanly at a clause boundary near max_len instead of mid-phrase when possible
    window = s[: max_len + 1]
    best_cut = -1
    for sep in ("，", ",", "；", ";", "—"):
        pos = window.rfind(sep)
        if pos >= 18:
            best_cut = max(best_cut, pos)
    if best_cut >= 18:
        return s[:best_cut].rstrip(" ，,、；;")
    return s[: max_len - 1].rstrip(" ，,、；;") + "…"


def _clean_markdown_snippet(raw_text: str, max_len: int = 76) -> str:
    """First meaningful line of a markdown reply; label-only lines ("当前进度：") merge with the next line."""
    if not raw_text:
        return ""
    cleaned = re.sub(r"```[\s\S]*?```", " ", raw_text)
    label = ""
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("|") or line.startswith("---") or line.startswith("> [!"):
            continue
        line = re.sub(r"^#{1,6}\s+", "", line)
        line = re.sub(r"^[-*•]\s+", "", line)
        line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        line = re.sub(r"`([^`]+)`", r"\1", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) < 3:
            continue
        if re.search(r"[:：]$", line) and len(line) <= 24:
            # Heading/label with no body yet (e.g. "当前进度与阻塞点:") — keep it as a prefix.
            label = line.rstrip(":： ")
            continue
        if label:
            line = f"{label}：{line}"
        return line if len(line) <= max_len else line[: max_len - 1].rstrip() + "…"
    return ""


def _summarize_thread_row(row: Any, *, ui_events: list[Any] | None = None) -> dict[str, Any] | None:
    keys = set(row.keys())
    pinned = bool(row["pinned"]) if "pinned" in keys else False
    title_custom = bool(row["title_custom"]) if "title_custom" in keys else False
    scope = [p for p in _json_list(row["scope_profiles"]) if isinstance(p, str) and p]
    if ui_events is None:
        ui_events = _json_list(row["ui_events_json"]) if "ui_events_json" in keys else []

    user_texts: list[str] = []
    bot_texts: list[str] = []
    has_steps = False
    for ev in ui_events:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        if ev_type == "user":
            txt = str(ev.get("text") or "").strip()
            if txt:
                user_texts.append(txt)
            for pid in ev.get("pinned") or []:
                if isinstance(pid, str) and pid and pid not in scope and len(scope) < 12:
                    scope.append(pid)
        elif ev_type == "bot_text":
            txt = str(ev.get("text") or "").strip()
            if txt:
                bot_texts.append(txt)
        elif ev_type in ("step", "card"):
            has_steps = True

    # Full tool results can be large. Only old or incomplete UI histories need them.
    messages = []
    if not user_texts or not bot_texts:
        if "messages_json" not in keys:
            return None  # List reads retry incomplete previews together with full messages.
        messages = _json_list(row["messages_json"])
    if not user_texts and messages:
        for m in messages:
            if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
                txt = m["content"].strip()
                if txt:
                    user_texts.append(txt)
    if not bot_texts and messages:
        for m in messages:
            if isinstance(m, dict) and m.get("role") == "assistant" and isinstance(m.get("content"), str):
                txt = m["content"].strip()
                if txt:
                    bot_texts.append(txt)

    raw_title = str(row["title"] or "").strip() or "新对话"
    max_user_len = max((len(t) for t in user_texts), default=0)

    # Filter out aborted single-keystroke / empty ghost threads that have no reply and no custom state
    if (
        not pinned
        and not title_custom
        and raw_title == "新对话"
        and not bot_texts
        and not has_steps
        and max_user_len <= 2
    ):
        return None

    display_title = raw_title
    needs_rederive = (
        not title_custom
        and user_texts
        and (
            raw_title == "新对话"
            or raw_title.endswith("…")
            or bool(_TITLE_FILLER_PREFIX_RE.match(raw_title))
        )
    )
    if needs_rederive:
        # Pick first substantive non-greeting, non-numeric user prompt
        chosen = next(
            (
                t
                for t in user_texts
                if len(t) >= 3 and not t.isdigit() and t.lower() not in _GENERIC_GREETINGS
            ),
            user_texts[0],
        )
        derived = _clean_auto_title(chosen)
        if derived and derived != "新对话":
            display_title = derived

    preview = ""
    for bt in reversed(bot_texts):
        cand = _clean_markdown_snippet(bt)
        if cand and cand != display_title and not cand.startswith(("你好。需要我做什么", "您好，需要我做什么")):
            preview = cand
            break

    search_blob = " ".join(user_texts[:6])[:260]
    return {
        "id": row["id"],
        "title": display_title,
        "title_custom": title_custom,
        "pinned": pinned,
        "turn_count": len(user_texts),
        "preview": preview,
        "search_text": search_blob,
        "scope_profiles": scope,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_agent_threads(limit: int = 50) -> list[dict[str, Any]]:
    # Keep both reads in one snapshot. The ordered dict also preserves the
    # position of old threads which need a second pass for missing UI events.
    previews: dict[str, dict[str, Any] | None] = {}
    with db.session() as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            """
            SELECT id, title, title_custom, pinned, scope_profiles, ui_events_json, created_at, updated_at
            FROM agent_threads
            ORDER BY pinned DESC, updated_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 100)),),
        )
        for row in rows:
            previews[row["id"]] = _summarize_thread_row(row)
        missing = [key for key, preview in previews.items() if preview is None]
        if missing:
            for row in conn.execute(
                "SELECT * FROM agent_threads WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(missing),)
            ):
                previews[row["id"]] = _summarize_thread_row(row)
    return [preview for preview in previews.values() if preview is not None]


def get_agent_thread(thread_id: str) -> dict[str, Any] | None:
    with db.session() as conn:
        row = conn.execute("SELECT * FROM agent_threads WHERE id=?", (thread_id,)).fetchone()
    if row is None:
        return None
    ui_events = _json_list(row["ui_events_json"])
    summary = _summarize_thread_row(row, ui_events=ui_events)
    return {
        "id": row["id"],
        "title": summary["title"] if summary else (row["title"] or "新对话"),
        "title_custom": bool(row["title_custom"]) if "title_custom" in row.keys() else False,
        "pinned": bool(row["pinned"]) if "pinned" in row.keys() else False,
        "scope_profiles": _json_list(row["scope_profiles"]),
        "ui_events": ui_events,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def update_agent_thread(
    thread_id: str,
    *,
    title: str | None = None,
    pinned: bool | None = None,
) -> dict[str, Any] | None:
    updates: list[str] = []
    params: list[Any] = []
    clean_title: str | None = None
    if title is not None:
        clean_title = re.sub(r"\s+", " ", str(title)).strip()[:60]
        if not clean_title:
            raise ValueError("对话标题不能为空")
        updates.extend(["title=?", "title_custom=1"])
        params.append(clean_title)
    if pinned is not None:
        updates.append("pinned=?")
        params.append(1 if pinned else 0)
    if not updates:
        return get_agent_thread(thread_id)

    with db.session() as conn:
        cur = conn.execute(
            f"UPDATE agent_threads SET {', '.join(updates)} WHERE id=?",
            (*params, thread_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM agent_threads WHERE id=?", (thread_id,)).fetchone()

    if clean_title is not None:
        from . import agent as _agent

        _agent.orchestrator.update_cached_session_title(thread_id, clean_title, custom=True)
    return _summarize_thread_row(row) if row is not None else None


def delete_agent_thread(thread_id: str) -> dict[str, Any]:
    with db.session() as conn:
        conn.execute("DELETE FROM agent_threads WHERE id=?", (thread_id,))
    from . import agent as _agent

    _agent.orchestrator.drop_cached_session(thread_id)
    return {"id": thread_id, "deleted": True}


# ---------------------------------------------------------------------------
# Tool Specifications for Multi-Window & Memory-Aware DeepSeek Agent
# ---------------------------------------------------------------------------

