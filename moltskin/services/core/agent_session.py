"""Stateful multi-turn Agent sessions, SQLite thread persistence, takeover, and confirmation handling."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Iterator
import uuid

from . import agent_local_skills, agent_vision, db
from .agent_context import (
    _build_manual_compact_digest,
    _group_atomic_messages,
    _sanitize_tool_call_history,
    _trim_messages_preserving_turns,
    build_scoped_llm_messages,
    compute_context_usage_snapshot,
)
from .agent_tools_schema import get_active_agent_tools
from .agent_memory import _GENERIC_GREETINGS, _clean_auto_title, _profile_brief, _strip_dir
from .agent_providers import (
    AGENT_INPUT_MODES,
    AGENT_MODES,
    DEFAULT_MAX_TOOL_ROUNDS,
    SETTING_INPUT_MODE,
    SETTING_MODE,
    AgentError,
    _should_trust_env,
    resolve_model_target,
)
from .agent_stream import stream_deepseek_completion
from .agent_tool_context import LIVE_FIELDS
from .agent_tools import (
    _apply_autofill_overrides,
    _apply_draft_overrides,
    _capture_preview_jpeg,
    _filter_calls_by_selected_profiles,
    _needs_confirmation,
    bind_active_tool_context,
    clear_ephemeral_autofill,
    is_local_llm_url,
    resolve_profile_ref,
)
from .agent_tools.common import _hook, parse_tool_args_object

AGENT_RUN_MODES = ("safe", *AGENT_MODES)

def _sse(data: dict[str, Any]) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"



@dataclass
class PendingConfirmation:
    confirm_id: str
    confirm_kind: str  # "account" | "publish" | "picker" | "takeover"
    mode: str
    model: str
    remaining_calls: list[dict[str, Any]]
    profile: dict[str, Any] | None
    profiles: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    question: str = ""
    allow_multiple: bool = True
    editable_drafts: list[dict[str, Any]] = field(default_factory=list)
    default_id: str = ""
    round_num: int = 0
    max_rounds: int = DEFAULT_MAX_TOOL_ROUNDS


def serialize_pending_confirmation(pending: PendingConfirmation | None) -> str:
    if pending is None:
        return ""
    return json.dumps(
        {
            "confirm_id": pending.confirm_id,
            "confirm_kind": pending.confirm_kind,
            "mode": pending.mode,
            "model": pending.model,
            "remaining_calls": pending.remaining_calls,
            "profile": pending.profile,
            "profiles": pending.profiles,
            "actions": pending.actions,
            "question": pending.question,
            "allow_multiple": pending.allow_multiple,
            "editable_drafts": pending.editable_drafts,
            "default_id": pending.default_id,
            "round_num": pending.round_num,
            "max_rounds": pending.max_rounds,
        },
        ensure_ascii=False,
    )


def deserialize_pending_confirmation(raw: str | None) -> PendingConfirmation | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict) or not str(data.get("confirm_id") or "").strip():
        return None
    return PendingConfirmation(
        confirm_id=str(data["confirm_id"]),
        confirm_kind=str(data.get("confirm_kind") or "account"),
        mode=str(data.get("mode") or "confirm_account"),
        model=str(data.get("model") or ""),
        remaining_calls=data["remaining_calls"] if isinstance(data.get("remaining_calls"), list) else [],
        profile=data["profile"] if isinstance(data.get("profile"), dict) else None,
        profiles=data["profiles"] if isinstance(data.get("profiles"), list) else [],
        actions=data["actions"] if isinstance(data.get("actions"), list) else [],
        question=str(data.get("question") or ""),
        allow_multiple=bool(data.get("allow_multiple", True)),
        editable_drafts=data["editable_drafts"] if isinstance(data.get("editable_drafts"), list) else [],
        default_id=str(data.get("default_id") or ""),
        round_num=int(data.get("round_num") or 0),
        max_rounds=int(data.get("max_rounds") or DEFAULT_MAX_TOOL_ROUNDS),
    )


def pending_confirmation_to_ui_event(pending: PendingConfirmation | None) -> dict[str, Any] | None:
    if pending is None or not pending.confirm_id:
        return None
    ev: dict[str, Any] = {
        "type": "confirm_required",
        "confirm_id": pending.confirm_id,
        "confirm_kind": pending.confirm_kind,
        "profile": pending.profile,
        "profiles": pending.profiles,
        "actions": pending.actions,
        "editable_drafts": pending.editable_drafts,
    }
    if pending.question:
        ev["question"] = pending.question
        if pending.confirm_kind == "takeover":
            parts = pending.question.split("\n", 1)
            ev["reason"] = parts[0]
            if len(parts) > 1:
                ev["instructions"] = parts[1]
    if pending.confirm_kind == "picker":
        ev["allow_multiple"] = pending.allow_multiple
    return ev


@dataclass
class AgentSession:
    session_id: str
    title: str = "新对话"
    title_custom: bool = False
    pinned_profile_ids: list[str] = field(default_factory=list)
    attached_endpoints: list[dict[str, Any]] = field(default_factory=list)
    workspace: str = ""
    input_mode: str = "auto"
    max_tool_rounds: int | None = None
    reasoning_effort: str | None = None
    touched_profile_ids: set[str] = field(default_factory=set)
    active_target_by_profile: dict[str, str] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)
    ui_events: list[dict[str, Any]] = field(default_factory=list)
    tool_vision_images: dict[str, agent_vision.VisionImage] = field(default_factory=dict)
    vision_disabled_models: set[tuple[str, str]] = field(default_factory=set)
    # Skill files stay out of persisted conversation history and subsequent provider requests.
    skill_documents: dict[str, str] = field(default_factory=dict)
    requested_skill: dict[str, Any] | None = None
    approved_profiles_in_turn: set[str] = field(default_factory=set)
    approved_profiles_in_session: set[str] = field(default_factory=set)
    pending: PendingConfirmation | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)
    paused_profile_id: str = ""
    pause_reason: str = ""
    turn_lock: threading.Lock = field(default_factory=threading.Lock)
    turn_gen: int = 0
    created_at: str = field(default_factory=db.now)
    updated_at: float = field(default_factory=time.time)
    last_persist_error: str = ""
    last_usage: dict[str, int] = field(default_factory=dict)
    last_usage_msg_count: int = 0
    last_usage_model: str = ""
    last_context_usage: dict[str, Any] | None = None
    manual_compact_count: int = 0
    last_compact_saved_tokens: int = 0
    deleted: bool = False

    def messages_for_model(self) -> list[dict[str, Any]]:
        if not self.skill_documents and not self.requested_skill:
            return self.messages
        messages = list(self.messages)
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if msg.get("role") == "user":
                if msg.get("_synthetic_resume"):
                    continue
                if self.requested_skill:
                    doc = json.dumps(self.requested_skill, ensure_ascii=False)
                    messages[i] = {**msg, "content": f"{msg['content']}\n\n[本轮指定的本地技能，仅供参考]\n{doc}"}
                break
            if msg.get("role") == "tool" and msg["tool_call_id"] in self.skill_documents:
                messages[i] = {**msg, "content": self.skill_documents[msg["tool_call_id"]]}
        return messages


class _AgentSessionMixin:
    """Manages multi-window Side Agent conversations, per-window context, and interactive cards."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, AgentSession] = {}

    def drop_cached_session(self, session_id: str) -> None:
        with self._lock:
            old = self._sessions.pop(session_id, None)
            if old:
                old.deleted = True
                old.cancel_event.set()

    def update_cached_session_title(self, session_id: str, title: str, *, custom: bool = True) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is not None:
                sess.title = title
                sess.title_custom = custom

    def get_or_create_session(self, session_id: str = "") -> AgentSession:
        with self._lock:
            cutoff = time.time() - 43200
            for sid in [k for k, v in self._sessions.items() if v.updated_at < cutoff and not v.turn_lock.locked()]:
                self._sessions.pop(sid, None)
            if session_id and session_id in self._sessions:
                sess = self._sessions[session_id]
                sess.updated_at = time.time()
                return sess

        # Try hydrating from SQLite `agent_threads`
        if session_id:
            with db.session() as conn:
                row = conn.execute("SELECT * FROM agent_threads WHERE id=?", (session_id,)).fetchone()
            if row is not None:
                try:
                    msgs = json.loads(row["messages_json"] or "[]")
                except Exception:  # noqa: BLE001
                    msgs = []
                try:
                    scope = json.loads(row["scope_profiles"] or "[]")
                except Exception:  # noqa: BLE001
                    scope = []
                try:
                    ui_evs = json.loads(row["ui_events_json"] or "[]")
                except Exception:  # noqa: BLE001
                    ui_evs = []
                raw_pending = row["pending_confirm_json"] if "pending_confirm_json" in row.keys() else ""
                restored_pending = deserialize_pending_confirmation(raw_pending)
                hydrated = AgentSession(
                    session_id=row["id"],
                    title=row["title"] or "新对话",
                    title_custom=bool(row["title_custom"]) if "title_custom" in row.keys() else False,
                    pinned_profile_ids=scope if isinstance(scope, list) else [],
                    messages=(
                        msgs
                        if (restored_pending is not None and isinstance(msgs, list))
                        else (_sanitize_tool_call_history(msgs) if isinstance(msgs, list) else [])
                    ),
                    ui_events=ui_evs if isinstance(ui_evs, list) else [],
                    pending=restored_pending,
                    created_at=row["created_at"],
                )
                with self._lock:
                    existing = self._sessions.get(hydrated.session_id)
                    if existing is not None:
                        existing.updated_at = time.time()
                        return existing
                    self._sessions[hydrated.session_id] = hydrated
                return hydrated

        new_sid = session_id or f"ag_{uuid.uuid4().hex[:12]}"
        sess = AgentSession(session_id=new_sid)
        with self._lock:
            existing = self._sessions.get(new_sid)
            if existing is not None:
                existing.updated_at = time.time()
                return existing
            self._sessions[new_sid] = sess
        return sess

    def _persist_session(self, sess: AgentSession) -> bool:
        if sess.deleted or (not sess.messages and not sess.ui_events):
            return True
        ts = db.now()
        # Keep stored UI events compact (strip raw base64 screenshots & huge raw scrape blobs from SQLite)
        slim_ui = []
        for ev in sess.ui_events[-80:]:
            copy_ev = {k: v for k, v in ev.items() if k not in ("preview_image", "window_frames")}
            if isinstance(copy_ev.get("card"), dict):
                card_copy = {ck: cv for ck, cv in copy_ev["card"].items() if ck not in ("screenshot", "raw")}
                if "items" in card_copy and isinstance(card_copy["items"], list):
                    card_copy["items"] = [
                        {ik: iv for ik, iv in it.items() if ik != "preview_image"}
                        if isinstance(it, dict)
                        else it
                        for it in card_copy["items"]
                    ]
                if "rows" in card_copy and isinstance(card_copy["rows"], list) and len(card_copy["rows"]) > 25:
                    card_copy["rows"] = card_copy["rows"][:25]
                    card_copy["rows_truncated_in_history"] = True
                copy_ev["card"] = card_copy
            slim_ui.append(copy_ev)
        # Live previews have already been streamed. Keep only the same UI history
        # that can be restored from disk, without trimming the model conversation.
        sess.ui_events = slim_ui
        trimmed_msgs = _trim_messages_preserving_turns(sess.messages, limit=60)
        if sess.pending is None:
            trimmed_msgs = _sanitize_tool_call_history(trimmed_msgs)
        # Provider-specific reasoning and signatures stay in the live session.
        trimmed_msgs = [{k: v for k, v in m.items() if k not in LIVE_FIELDS} for m in trimmed_msgs]
        pending_json = serialize_pending_confirmation(sess.pending)
        try:
            with db.session() as conn:
                conn.execute(
                    """
                    INSERT INTO agent_threads(id, title, title_custom, scope_profiles, messages_json, ui_events_json, pending_confirm_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      title = CASE WHEN agent_threads.title_custom = 1 THEN agent_threads.title ELSE excluded.title END,
                      title_custom = MAX(agent_threads.title_custom, excluded.title_custom),
                      scope_profiles = excluded.scope_profiles,
                      messages_json = excluded.messages_json,
                      ui_events_json = excluded.ui_events_json,
                      pending_confirm_json = excluded.pending_confirm_json,
                      updated_at = excluded.updated_at
                    """,
                    (
                        sess.session_id,
                        sess.title[:60],
                        1 if sess.title_custom else 0,
                        json.dumps(sess.pinned_profile_ids, ensure_ascii=False),
                        json.dumps(trimmed_msgs, ensure_ascii=False),
                        json.dumps(slim_ui, ensure_ascii=False),
                        pending_json,
                        sess.created_at,
                        ts,
                    ),
                )
                if sess.deleted:
                    conn.rollback()
                    return True
            sess.last_persist_error = ""
            return True
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)[:300]
            sess.last_persist_error = err_msg
            logging.getLogger(__name__).warning("Failed to persist agent session %s: %s", sess.session_id, err_msg)
            try:
                db.log("agent.persist_failed", sess.session_id, {"error": err_msg})
            except Exception:  # noqa: BLE001
                pass
            return False

    def reset_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            old = self._sessions.get(session_id)
            if old:
                old.cancel_event.set()
            new_sess = AgentSession(session_id=f"ag_{uuid.uuid4().hex[:12]}")
            self._sessions[new_sess.session_id] = new_sess
            return {"session_id": new_sess.session_id}

    def stop_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self._sessions.get(session_id)
        if sess is not None:
            with self._lock:
                sess.turn_gen += 1
            sess.pause_event.clear()
            sess.paused_profile_id = ""
            sess.pause_reason = ""
            sess.cancel_event.set()
            clear_ephemeral_autofill(sess.session_id)
            acquired = sess.turn_lock.acquire(timeout=0.5)
            try:
                if acquired:
                    sess.tool_vision_images.clear()
                    sess.skill_documents.clear()
                    sess.requested_skill = None
                    if sess.pending is not None:
                        for tc in sess.pending.remaining_calls:
                            sess.messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": json.dumps({"cancelled": True, "reason": "用户已停止操作"}, ensure_ascii=False),
                                }
                            )
                        sess.pending = None
                        self._persist_session(sess)
            finally:
                if acquired:
                    sess.turn_lock.release()
        return {"stopped": True, "session_id": session_id}

    def rewind_session(self, session_id: str, turn_index: int) -> dict[str, Any]:
        """Truncate a conversation back to *turn_index* (0-based user turn), dropping that turn and any later turns."""
        sess = self.get_or_create_session(session_id)
        with self._lock:
            sess.turn_gen += 1
        sess.pause_event.clear()
        sess.paused_profile_id = ""
        sess.pause_reason = ""
        sess.cancel_event.set()
        clear_ephemeral_autofill(sess.session_id)
        idx = max(0, int(turn_index))
        acquired = sess.turn_lock.acquire(timeout=1.5)
        if not acquired:
            raise AgentError("当前任务仍在收尾退出，请稍后再回退对话")
        try:
            sess.pending = None
            sess.tool_vision_images.clear()
            sess.skill_documents.clear()
            sess.requested_skill = None
            sess.last_usage.clear()
            sess.last_usage_msg_count = 0
            sess.last_context_usage = None
            ui_user_pos = [
                i for i, ev in enumerate(sess.ui_events)
                if isinstance(ev, dict) and ev.get("type") == "user"
            ]
            total_ui_turns = len(ui_user_pos)
            if idx < total_ui_turns:
                turns_to_drop = total_ui_turns - idx
                sess.ui_events = sess.ui_events[: ui_user_pos[idx]]
                msg_user_pos = [
                    i for i, m in enumerate(sess.messages)
                    if isinstance(m, dict) and m.get("role") == "user" and not m.get("_synthetic_resume")
                ]
                if turns_to_drop >= len(msg_user_pos):
                    sess.messages = []
                elif turns_to_drop > 0:
                    cut = msg_user_pos[-turns_to_drop]
                    sess.messages = _sanitize_tool_call_history(sess.messages[:cut])
            else:
                turns_to_drop = 0
                sess.messages = _sanitize_tool_call_history(sess.messages)

            remaining = len([
                ev for ev in sess.ui_events
                if isinstance(ev, dict) and ev.get("type") == "user"
            ])
            if not sess.messages and not sess.ui_events:
                if not sess.title_custom:
                    sess.title = "新对话"
                try:
                    with db.session() as conn:
                        conn.execute("DELETE FROM agent_threads WHERE id=?", (sess.session_id,))
                except Exception:  # noqa: BLE001
                    pass
            else:
                self._persist_session(sess)
        finally:
            sess.turn_lock.release()
        return {
            "session_id": sess.session_id,
            "turn_index": idx,
            "dropped_turns": turns_to_drop,
            "remaining_turns": remaining,
        }

    def pause_for_takeover(self, session_id: str, *, profile_id: str = "", reason: str = "") -> dict[str, Any]:
        """Pause an active Side Agent turn cleanly for manual browser takeover without dropping the conversation."""
        with self._lock:
            sess = self._sessions.get(session_id) if session_id else None
            if sess is None and profile_id:
                # Locate the most recent active session actually touching or pinning this profile
                candidates = [
                    s for s in self._sessions.values()
                    if not s.deleted and (
                        profile_id in s.touched_profile_ids
                        or profile_id in s.pinned_profile_ids
                    )
                ]
                candidates.sort(key=lambda s: (s.turn_lock.locked(), s.updated_at), reverse=True)
                sess = candidates[0] if candidates else None
        if sess is None:
            return {"paused": False, "active_turn": False, "session_id": session_id}
        active_turn = sess.turn_lock.locked()
        if not active_turn:
            return {"paused": False, "active_turn": False, "session_id": sess.session_id}
        sess.paused_profile_id = profile_id or (next(iter(sess.touched_profile_ids), "") if sess.touched_profile_ids else "")
        sess.pause_reason = reason or "你已手动接管该窗口，AI 已暂停操控。完成验证或登录操作后点击「交还 AI 继续」。"
        sess.pause_event.set()
        sess.cancel_event.set()
        return {
            "paused": True,
            "active_turn": True,
            "session_id": sess.session_id,
            "profile_id": sess.paused_profile_id,
        }

    def _compute_session_context_usage(
        self,
        sess: AgentSession | None,
        *,
        model: str = "",
        pinned_profile_ids: list[str] | None = None,
        workspace: str = "",
    ) -> dict[str, Any]:
        resolved = resolve_model_target(model)
        prov_id = resolved["provider"]
        mod_id = resolved["model"]
        model_key = f"{prov_id}::{mod_id}"
        raw_msgs = list(sess.messages_for_model()) if sess is not None else []
        pins = (
            [str(x).strip() for x in pinned_profile_ids if str(x).strip()]
            if pinned_profile_ids is not None
            else (list(sess.pinned_profile_ids) if sess is not None else [])
        )
        touched = set(sess.touched_profile_ids) if sess is not None else set()
        ws = (workspace or (sess.workspace if sess is not None else "")).strip().lower()[:32]
        compaction_meta: dict[str, Any] = {}
        scoped_msgs = _hook("build_scoped_llm_messages", build_scoped_llm_messages)(
            raw_msgs,
            pinned_profile_ids=pins,
            touched_profile_ids=touched,
            workspace=ws,
            compaction_meta=compaction_meta,
        )
        prov_usage: dict[str, Any] | None = None
        if (
            sess is not None
            and sess.last_usage
            and sess.last_usage_model == model_key
            and abs(len(sess.messages) - sess.last_usage_msg_count) <= 1
        ):
            prov_usage = sess.last_usage
        snap = compute_context_usage_snapshot(
            scoped_msgs,
            tools=get_active_agent_tools(),
            provider=prov_id,
            model=mod_id,
            provider_usage=prov_usage,
            compaction_meta=compaction_meta,
            manual_compact_count=sess.manual_compact_count if sess is not None else 0,
            last_compact_saved_tokens=sess.last_compact_saved_tokens if sess is not None else 0,
        )
        if sess is not None:
            sess.last_context_usage = snap
        return snap

    def get_context_usage(
        self,
        session_id: str = "",
        *,
        model: str = "",
        pinned_profile_ids: list[str] | None = None,
        workspace: str = "",
    ) -> dict[str, Any]:
        sid = (session_id or "").strip()
        sess = self.get_or_create_session(sid) if sid else None
        return self._compute_session_context_usage(
            sess,
            model=model,
            pinned_profile_ids=pinned_profile_ids,
            workspace=workspace,
        )

    def compact_session(
        self,
        session_id: str,
        *,
        instructions: str = "",
        model: str = "",
        use_llm: bool = True,
    ) -> dict[str, Any]:
        """Manually compact older messages in a session into a clean structured summary."""
        sid = (session_id or "").strip()
        if not sid:
            snap = self._compute_session_context_usage(None, model=model)
            return {
                "compacted": False,
                "reason": "当前尚未开始对话，暂无需压缩",
                "before_tokens": snap["used_tokens"],
                "after_tokens": snap["used_tokens"],
                "saved_tokens": 0,
                "saved_percent": 0,
                "context_usage": snap,
            }
        sess = self.get_or_create_session(sid)
        if not sess.turn_lock.acquire(timeout=1.5):
            raise AgentError("当前任务正在运行中，请等待完成或停止后再压缩上下文")
        try:
            before_snap = self._compute_session_context_usage(sess, model=model)
            sanitized = _sanitize_tool_call_history([m for m in sess.messages if m.get("role") != "system"])
            groups = _group_atomic_messages(sanitized)
            if len(groups) < 3:
                return {
                    "compacted": False,
                    "reason": "当前对话轮次较少，暂无需压缩",
                    "before_tokens": before_snap["used_tokens"],
                    "after_tokens": before_snap["used_tokens"],
                    "saved_tokens": 0,
                    "saved_percent": 0,
                    "context_usage": before_snap,
                }

            # Keep latest user turn + final response (up to last 2 atomic groups) for seamless continuity.
            keep_count = 2 if len(groups) >= 4 else 1
            older_groups = groups[:-keep_count]
            kept_tail = [m for grp in groups[-keep_count:] for m in grp]
            # Strip bulky provider replay blobs from kept tail too.
            kept_tail = [{k: v for k, v in m.items() if k not in LIVE_FIELDS} for m in kept_tail]

            clean_instr = (instructions or "").strip()[:300]
            summary_text = _build_manual_compact_digest(older_groups, clean_instr)

            # Optionally refine summary with the active LLM when available and permitted.
            if use_llm:
                try:
                    resolved = resolve_model_target(model)
                    local_only = bool(db.get_setting("agent_local_only", False)) or os.environ.get("MOLTSKIN_AGENT_LOCAL_ONLY", "").strip() == "1"
                    api_key = resolved["api_key"]
                    if not api_key and not _should_trust_env(str(resolved.get("base_url") or "")):
                        api_key = "local"
                    if api_key and (not local_only or is_local_llm_url(str(resolved.get("base_url") or ""))):
                        transcript_lines: list[str] = []
                        for grp in older_groups:
                            for m in grp:
                                r = m.get("role")
                                c = str(m.get("content") or "").strip()
                                if r == "tool":
                                    c = c[:360]
                                else:
                                    c = c[:700]
                                if c:
                                    transcript_lines.append(f"[{r}] {c}")
                        transcript = "\n".join(transcript_lines)[-18_000:]
                        if transcript:
                            focus_hint = f"\n用户额外要求保留：{clean_instr}" if clean_instr else ""
                            sum_msgs = [
                                {
                                    "role": "system",
                                    "content": (
                                        "你是会话上下文压缩助手。请把以下浏览器多窗口助手的历史对话提炼成 6–10 条高密度中文要点，"
                                        "务必保留：窗口序号/ID/名称、关键 URL、已完成动作、未完成事项、关键报错或用户约束。"
                                        "不要调用任何工具，直接输出精炼清单，不要客套话。"
                                    ),
                                },
                                {"role": "user", "content": f"需要压缩的历史记录：\n{transcript}{focus_hint}"},
                            ]
                            cancel_ev = threading.Event()
                            timer = threading.Timer(22.0, cancel_ev.set)
                            timer.daemon = True
                            timer.start()
                            try:
                                eff_model = f"{resolved['provider']}::{resolved['model']}" if "::" in (model or "") else resolved["model"]
                                parts: list[str] = []
                                for ev in _hook("stream_deepseek_completion", stream_deepseek_completion)(
                                    sum_msgs,
                                    model=eff_model,
                                    api_key=api_key,
                                    cancel_event=cancel_ev,
                                    reasoning_effort="off",
                                ):
                                    if ev.get("type") == "text" and ev.get("delta"):
                                        parts.append(str(ev["delta"]))
                                llm_sum = "".join(parts).strip()
                                if len(llm_sum) >= 24:
                                    summary_text = f"[上下文已手动压缩摘要]\n{llm_sum[:2600]}"
                            finally:
                                timer.cancel()
                except Exception:  # noqa: BLE001 - always fall back cleanly to deterministic digest
                    pass

            # Assemble compacted conversation preserving strict user -> assistant alternation.
            anchor_user: dict[str, Any] = {
                "role": "user",
                "content": summary_text,
                "_synthetic_resume": True,
            }
            if kept_tail and kept_tail[0].get("role") == "user":
                anchor_ack: dict[str, Any] = {
                    "role": "assistant",
                    "content": "已了解上述压缩后的历史上下文，我将直接基于最新进展继续执行。",
                }
                new_messages = [anchor_user, anchor_ack, *kept_tail]
            else:
                new_messages = [anchor_user, *kept_tail]

            sess.messages = _sanitize_tool_call_history(new_messages)
            sess.tool_vision_images.clear()
            sess.last_usage.clear()
            sess.last_usage_msg_count = 0
            sess.last_usage_model = ""
            sess.manual_compact_count += 1
            after_snap = self._compute_session_context_usage(sess, model=model)
            before_tok = int(before_snap["used_tokens"])
            after_tok = int(after_snap["used_tokens"])
            saved_tok = max(0, before_tok - after_tok)
            saved_pct = round((saved_tok / before_tok) * 100) if before_tok > 0 else 0
            sess.last_compact_saved_tokens = saved_tok
            after_snap["compaction"]["last_saved_tokens"] = saved_tok
            sess.last_context_usage = after_snap
            notice_ev = {
                "type": "notice",
                "code": "CONTEXT_COMPACTED",
                "message": (
                    f"上下文已压缩：约释放 {saved_tok:,} tokens（-{saved_pct}%）"
                    if saved_tok > 0
                    else "已完成上下文结构整理与归档"
                ),
            }
            sess.ui_events.append(notice_ev)
            self._persist_session(sess)
            return {
                "compacted": True,
                "before_tokens": before_tok,
                "after_tokens": after_tok,
                "saved_tokens": saved_tok,
                "saved_percent": saved_pct,
                "summary": summary_text,
                "context_usage": after_snap,
            }
        finally:
            sess.turn_lock.release()

    def _build_takeover_confirm_event(
        self,
        sess: AgentSession,
        *,
        mode: str,
        model: str,
        profile_id: str = "",
        reason: str = "",
        instructions: str = "",
        remaining_calls: list[dict[str, Any]] | None = None,
        round_num: int = 0,
        max_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    ) -> dict[str, Any]:
        confirm_id = f"cfm_{uuid.uuid4().hex[:10]}"
        pid = (profile_id or sess.paused_profile_id or (sess.pinned_profile_ids[0] if sess.pinned_profile_ids else "")).strip()
        prof = _strip_dir(_hook("_profile_brief", _profile_brief)(pid)) if pid else None
        frames: list[dict[str, Any]] = []
        if pid and prof and prof.get("status") == "running":
            snap = _hook("_capture_preview_jpeg", _capture_preview_jpeg)(pid)
            if snap:
                frames.append({"profile": prof, "preview_image": snap})
        clean_reason = (reason or sess.pause_reason or "需要你在接管大屏中完成人工操作，完成后点击「交还 AI 继续」。").strip()
        clean_instr = (instructions or "").strip()
        question = f"{clean_reason}\n{clean_instr}" if clean_instr else clean_reason
        sess.pending = PendingConfirmation(
            confirm_id=confirm_id,
            confirm_kind="takeover",
            mode=mode,
            model=model,
            remaining_calls=list(remaining_calls or []),
            profile=prof,
            profiles=[prof] if prof else [],
            actions=[],
            question=question,
            allow_multiple=False,
            round_num=round_num,
            max_rounds=max_rounds,
        )
        return {
            "type": "confirm_required",
            "confirm_id": confirm_id,
            "confirm_kind": "takeover",
            "question": question,
            "reason": clean_reason,
            "instructions": clean_instr,
            "profile": prof,
            "profiles": [prof] if prof else [],
            "actions": [],
            "editable_drafts": [],
            "window_frames": frames,
        }

    def stream_user_turn(
        self,
        *,
        user_message: str,
        session_id: str = "",
        mode: str = "",
        input_mode: str = "",
        model: str = "",
        max_tool_rounds: int | None = None,
        reasoning_effort: str | None = None,
        pinned_profile_ids: list[str] | None = None,
        attached_endpoints: list[dict[str, Any]] | None = None,
        attached_media: list[dict[str, Any]] | None = None,
        workspace: str = "",
        completion_fn: Callable[..., Iterator[dict[str, Any]]] | None = None,
    ) -> Iterator[str]:
        fn_impl = completion_fn or _hook("stream_deepseek_completion", stream_deepseek_completion)
        sess = self.get_or_create_session(session_id)
        # Signal any in-flight turn on this session to abort before acquiring the turn lock
        with self._lock:
            sess.turn_gen += 1
            my_gen = sess.turn_gen
        sess.cancel_event.set()
        if not sess.turn_lock.acquire(timeout=4.0):
            yield _sse({"type": "error", "code": "SESSION_BUSY", "message": "上一轮任务正在安全退出，请稍后重试"})
            yield _sse({"type": "done", "awaiting_confirm": False})
            return
        try:
            if sess.turn_gen != my_gen:
                yield _sse({"type": "done", "awaiting_confirm": False})
                return
            turn_cancel = threading.Event()
            sess.cancel_event = turn_cancel
            sess.pause_event.clear()
            sess.paused_profile_id = ""
            sess.pause_reason = ""
            sess.workspace = (workspace or "").strip().lower()[:32]
            sess.max_tool_rounds = max_tool_rounds
            if reasoning_effort is not None:
                sess.reasoning_effort = reasoning_effort
            sess.skill_documents.clear()
            sess.requested_skill = None
            sess.attached_endpoints = list(attached_endpoints or [])
            sess.updated_at = time.time()
            sess.approved_profiles_in_turn.clear()

            if pinned_profile_ids is not None:
                pins = [str(x).strip() for x in pinned_profile_ids if str(x).strip()]
                if pins and pins != sess.pinned_profile_ids:
                    # A new explicit selection supersedes previous turns' implicit scope.
                    sess.touched_profile_ids.clear()
                sess.pinned_profile_ids = pins
                sess.touched_profile_ids.update(sess.pinned_profile_ids)

            had_pending = sess.pending is not None
            if had_pending:
                for tc in sess.pending.remaining_calls:
                    sess.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps({"cancelled": True, "reason": "用户发起了新指令"}, ensure_ascii=False),
                        }
                    )
                sess.pending = None

            sess.messages = _sanitize_tool_call_history(sess.messages)
            if had_pending:
                self._persist_session(sess)

            # DeepSeek thinking with tools can require reasoning from all preceding turns.
            # Scoped Chat state is reattached only for the same endpoint and model.
            for msg in sess.messages:
                if msg.get("role") == "assistant":
                    msg.pop("reasoning_content", None)
                    msg.pop("_responses", None)

            normalized_media = agent_vision.normalize_attached_media(attached_media, inline_text=user_message)
            clean_prompt = user_message.strip()
            if not clean_prompt and normalized_media:
                has_img = any(m["kind"] == "image" for m in normalized_media)
                clean_prompt = (
                    "请查看并分析附带的图片内容"
                    if has_img
                    else f"请帮我把附带的 {len(normalized_media)} 个素材排入定时发帖日历"
                )
            if (
                not sess.title_custom
                and (sess.title == "新对话" or sess.title.lower() in _GENERIC_GREETINGS)
                and len(clean_prompt) >= 2
                and not clean_prompt.isdigit()
            ):
                derived = _clean_auto_title(clean_prompt)
                if derived and derived != "新对话":
                    sess.title = derived

            settings = db.get_settings({
                SETTING_MODE: "confirm_account",
                SETTING_INPUT_MODE: "auto",
                "agent_local_only": False,
            })
            eff_mode = mode if mode in AGENT_RUN_MODES else settings[SETTING_MODE]
            if eff_mode not in AGENT_RUN_MODES:
                eff_mode = "confirm_account"
            raw_in_mode = (input_mode or "").strip().lower()
            eff_input_mode = raw_in_mode if raw_in_mode in AGENT_INPUT_MODES else str(settings[SETTING_INPUT_MODE] or "auto")
            if eff_input_mode not in AGENT_INPUT_MODES:
                eff_input_mode = "auto"
            sess.input_mode = eff_input_mode
            resolved = resolve_model_target(model)
            local_only = bool(settings["agent_local_only"]) or os.environ.get("MOLTSKIN_AGENT_LOCAL_ONLY", "").strip() == "1"
            if local_only and not is_local_llm_url(str(resolved.get("base_url") or "")):
                yield _sse(
                    {
                        "type": "error",
                        "code": "LOCAL_ONLY_BLOCKED",
                        "message": "已开启「禁止上云」本地安全模式，当前模型接口为远程云端地址，已阻止发送数据。请切换至本地 Ollama / LM Studio 或关闭禁止上云开关。",
                    }
                )
                yield _sse({"type": "done", "awaiting_confirm": False})
                return
            eff_model = f"{resolved['provider']}::{resolved['model']}" if "::" in (model or "") else resolved["model"]
            api_key = resolved["api_key"]
            if not api_key and not _should_trust_env(str(resolved.get("base_url") or "")):
                api_key = "local"

            yield _sse(
                {
                    "type": "session",
                    "session_id": sess.session_id,
                    "title": sess.title,
                    "mode": eff_mode,
                    "input_mode": eff_input_mode,
                    "model": resolved["model"],
                    "provider": resolved["provider"],
                    "pinned_profile_ids": sess.pinned_profile_ids,
                }
            )

            if not api_key and fn_impl is stream_deepseek_completion:
                yield _sse(
                    {
                        "type": "error",
                        "code": "NO_API_KEY",
                        "message": f"尚未配置 {resolved['provider_name']} API Key，请点击右上角接口设置图标或前往「设置」填写。",
                    }
                )
                yield _sse({"type": "done"})
                return

            # Only a leading $name typed by the user can opt in a manual-only skill for this turn.
            name = agent_local_skills.requested_name(clean_prompt)
            if name:
                local = agent_local_skills.active(name).get(name)
                if not local:
                    yield _sse({"type": "error", "code": "SKILL_UNAVAILABLE", "message": f"本地技能 {name} 未启用或不可用"})
                    yield _sse({"type": "done", "awaiting_confirm": False})
                    return
                sess.requested_skill = agent_local_skills.render(*local, "", 0)

            llm_user_content = clean_prompt
            if normalized_media and not any(m["url"] in llm_user_content for m in normalized_media):
                media_lines = "\n".join(
                    f"- {m['filename']} ({m['kind']}): {m['url']}"
                    for m in normalized_media
                )
                llm_user_content = (
                    f"{llm_user_content}\n\n"
                    f"[用户附带的本地媒体附件（图片已随多模态输入传入模型；如需排入定时发帖，可将以下 URL 传入 schedule_calendar_post 的 media_urls）：\n"
                    f"{media_lines}\n]"
                )
            user_msg: dict[str, Any] = {"role": "user", "content": llm_user_content}
            if normalized_media:
                user_msg["attachments"] = normalized_media
            sess.messages.append(user_msg)
            user_ui_ev: dict[str, Any] = {
                "type": "user",
                "text": clean_prompt,
                "pinned": list(sess.pinned_profile_ids),
                "endpoints": list(sess.attached_endpoints),
                "ts": db.now(),
            }
            if normalized_media:
                user_ui_ev["media"] = normalized_media
            sess.ui_events.append(user_ui_ev)
            if sess.requested_skill:
                notice = {"type": "notice", "code": "LOCAL_SKILL", "message": f"已加载本地技能 ${name}"}
                sess.ui_events.append(notice)
                yield _sse(notice)
            yield from self._drive_loop(
                sess,
                mode=eff_mode,
                model=eff_model,
                api_key=api_key,
                completion_fn=fn_impl,
                cancel_ev=turn_cancel,
            )
        finally:
            sess.turn_lock.release()

    def stream_confirmation(
        self,
        *,
        session_id: str,
        confirm_id: str,
        approved: bool,
        mode_override: str = "",
        input_mode_override: str = "",
        selected_profile_ids: list[str] | None = None,
        draft_overrides: dict[str, str] | None = None,
        trust_session: bool = False,
        autofill_overrides: dict[str, dict[str, Any]] | None = None,
        reject_note: str = "",
        completion_fn: Callable[..., Iterator[dict[str, Any]]] | None = None,
    ) -> Iterator[str]:
        fn_impl = completion_fn or _hook("stream_deepseek_completion", stream_deepseek_completion)
        sess = self.get_or_create_session(session_id)
        with self._lock:
            sess.turn_gen += 1
            my_gen = sess.turn_gen
        sess.cancel_event.set()
        if not sess.turn_lock.acquire(timeout=4.0):
            yield _sse({"type": "error", "code": "SESSION_BUSY", "message": "上一轮任务正在安全退出，请稍后重试"})
            yield _sse({"type": "done", "awaiting_confirm": False})
            return
        try:
            if sess.turn_gen != my_gen:
                yield _sse({"type": "done", "awaiting_confirm": False})
                return
            turn_cancel = threading.Event()
            sess.cancel_event = turn_cancel
            sess.pause_event.clear()
            sess.paused_profile_id = ""
            sess.pause_reason = ""
            pending = sess.pending
            if pending is None or pending.confirm_id != confirm_id:
                yield _sse({"type": "error", "code": "CONFIRM_EXPIRED", "message": "该确认请求已过期或已处理"})
                yield _sse({"type": "done"})
                return

            eff_mode = mode_override if mode_override in AGENT_RUN_MODES else pending.mode
            eff_model = pending.model
            resolved_cfm = resolve_model_target(eff_model)
            local_only = bool(db.get_setting("agent_local_only", False)) or os.environ.get("MOLTSKIN_AGENT_LOCAL_ONLY", "").strip() == "1"
            if local_only and not is_local_llm_url(str(resolved_cfm.get("base_url") or "")):
                # Keep `sess.pending` intact so the user can retry after switching to a local model.
                yield _sse(
                    {
                        "type": "error",
                        "code": "LOCAL_ONLY_BLOCKED",
                        "message": "已开启「禁止上云」本地安全模式，当前模型接口为远程云端地址，已阻止继续发送数据。",
                    }
                )
                yield _sse({"type": "done", "awaiting_confirm": True})
                return

            sess.pending = None
            raw_in_ov = (input_mode_override or "").strip().lower()
            if raw_in_ov in AGENT_INPUT_MODES:
                sess.input_mode = raw_in_ov
            api_key = resolved_cfm["api_key"]
            if not api_key and not _should_trust_env(str(resolved_cfm.get("base_url") or "")):
                api_key = "local"
            is_cloud_cfm = not is_local_llm_url(str(resolved_cfm.get("base_url") or ""))
            resume_round = max(0, int(pending.round_num or 0))
            resume_max_rounds = int(pending.max_rounds) if pending.max_rounds is not None else DEFAULT_MAX_TOOL_ROUNDS

            yield _sse({"type": "session", "session_id": sess.session_id, "title": sess.title, "mode": eff_mode, "model": eff_model})

            try:
                # Special handling for Human Takeover Card (AI-requested or user-initiated pause)
                if pending.confirm_kind == "takeover":
                    clean_note = (reject_note or "").strip()[:320]
                    if not approved:
                        for tc in pending.remaining_calls:
                            sess.messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": json.dumps(
                                        {"cancelled": True, "human_completed": False, "message": clean_note or "用户中止了接管后的任务"},
                                        ensure_ascii=False,
                                    ),
                                }
                            )
                        yield _sse({"type": "confirm_resolved", "confirm_id": confirm_id, "approved": False, "reject_note": clean_note})
                        self._persist_session(sess)
                        yield _sse({"type": "done", "awaiting_confirm": False})
                        return

                    if pending.remaining_calls and str((pending.remaining_calls[0].get("function") or {}).get("name") or "") == "request_human_takeover":
                        lead_tc = pending.remaining_calls[0]
                        sess.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": lead_tc["id"],
                                "content": json.dumps(
                                    {
                                        "approved": True,
                                        "human_completed": True,
                                        "note": clean_note or "用户已完成人工操作并交还控制权，请先调用 snapshot_page 确认最新页面状态后继续。",
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        )
                        yield _sse({"type": "confirm_resolved", "confirm_id": confirm_id, "approved": True, "reject_note": clean_note})
                        rest_calls = pending.remaining_calls[1:]
                        if rest_calls:
                            paused = yield from self._execute_tool_batch(
                                sess,
                                rest_calls,
                                mode=eff_mode,
                                model=eff_model,
                                approved_call_ids=set(),
                                cancel_ev=turn_cancel,
                                round_num=resume_round,
                                max_rounds=resume_max_rounds,
                                is_cloud_llm=is_cloud_cfm,
                            )
                            if paused:
                                self._persist_session(sess)
                                yield _sse({"type": "done", "awaiting_confirm": True})
                                return
                    else:
                        resume_txt = (
                            f"我已完成手动接管操作（补充说明：{clean_note}），现在交还控制权给你。请先调用 snapshot_page 确认页面最新状态，再继续完成之前的任务。"
                            if clean_note
                            else "我已完成手动接管操作，现在交还控制权给你。请先调用 snapshot_page 确认页面最新状态，再继续完成之前的任务。"
                        )
                        sess.messages.append({"role": "user", "content": resume_txt, "_synthetic_resume": True})
                        yield _sse({"type": "confirm_resolved", "confirm_id": confirm_id, "approved": True, "reject_note": clean_note})
                    yield from self._drive_loop(
                        sess,
                        mode=eff_mode,
                        model=eff_model,
                        api_key=api_key,
                        completion_fn=fn_impl,
                        cancel_ev=turn_cancel,
                        max_rounds=resume_max_rounds,
                        start_round=resume_round,
                    )
                    return

                # Special handling for Interactive Account Picker Card (`ask_account_choice`)
                if pending.confirm_kind == "picker":
                    lead_tc = pending.remaining_calls[0]
                    chosen = [str(x).strip() for x in (selected_profile_ids or []) if str(x).strip()]
                    if not approved or not chosen:
                        sess.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": lead_tc["id"],
                                "content": json.dumps({"cancelled": True, "selected_profiles": []}, ensure_ascii=False),
                            }
                        )
                        yield _sse({"type": "confirm_resolved", "confirm_id": confirm_id, "approved": False})
                    else:
                        sess.touched_profile_ids.update(chosen)
                        chosen_briefs = [_strip_dir(_hook("_profile_brief", _profile_brief)(pid)) for pid in chosen]
                        sess.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": lead_tc["id"],
                                "content": json.dumps(
                                    {"approved": True, "selected_profile_ids": chosen, "selected_profiles": chosen_briefs},
                                    ensure_ascii=False,
                                ),
                            }
                        )
                        yield _sse(
                            {
                                "type": "confirm_resolved",
                                "confirm_id": confirm_id,
                                "approved": True,
                                "selected_profile_ids": chosen,
                            }
                        )
                    if len(pending.remaining_calls) > 1:
                        paused = yield from self._execute_tool_batch(
                            sess,
                            pending.remaining_calls[1:],
                            mode=eff_mode,
                            model=eff_model,
                            approved_call_ids=set(),
                            cancel_ev=turn_cancel,
                            round_num=resume_round,
                            max_rounds=resume_max_rounds,
                            is_cloud_llm=is_cloud_cfm,
                        )
                        if paused:
                            self._persist_session(sess)
                            yield _sse({"type": "done", "awaiting_confirm": True})
                            return
                    yield from self._drive_loop(
                        sess,
                        mode=eff_mode,
                        model=eff_model,
                        api_key=api_key,
                        completion_fn=fn_impl,
                        cancel_ev=turn_cancel,
                        max_rounds=resume_max_rounds,
                        start_round=resume_round,
                    )
                    return

                if not approved:
                    clean_note = (reject_note or "").strip()[:320]
                    cancel_msg = (
                        f"用户取消了此次操作并补充说明：{clean_note}"
                        if clean_note
                        else "用户取消了此次操作，请询问用户是否需要更换账号或修改内容"
                    )
                    for tc in pending.remaining_calls:
                        payload_obj: dict[str, Any] = {"approved": False, "message": cancel_msg}
                        if clean_note:
                            payload_obj["user_feedback"] = clean_note
                        sess.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": json.dumps(payload_obj, ensure_ascii=False),
                            }
                        )
                    yield _sse({"type": "confirm_resolved", "confirm_id": confirm_id, "approved": False, "reject_note": clean_note})
                    yield from self._drive_loop(
                        sess,
                        mode=eff_mode,
                        model=eff_model,
                        api_key=api_key,
                        completion_fn=fn_impl,
                        cancel_ev=turn_cancel,
                        max_rounds=resume_max_rounds,
                        start_round=resume_round,
                    )
                    return

                if draft_overrides:
                    _apply_draft_overrides(pending.remaining_calls, draft_overrides)
                if autofill_overrides:
                    _apply_autofill_overrides(pending.remaining_calls, autofill_overrides, session_id=sess.session_id)

                calls_to_run = list(pending.remaining_calls)
                active_pids: set[str] = {
                    str(p_obj["id"]) for p_obj in pending.profiles if p_obj and p_obj.get("id")
                }
                if selected_profile_ids is not None and len(pending.profiles) > 1:
                    chosen_set = {str(x).strip() for x in selected_profile_ids if str(x).strip()}
                    calls_to_run, skipped_msgs = _filter_calls_by_selected_profiles(calls_to_run, chosen_set)
                    sess.messages.extend(skipped_msgs)
                    active_pids = chosen_set

                for pid in active_pids:
                    sess.approved_profiles_in_turn.add(pid)
                    sess.touched_profile_ids.add(pid)
                    if trust_session:
                        sess.approved_profiles_in_session.add(pid)

                approved_cids: set[str] = set()
                trusted_after = sess.approved_profiles_in_turn | sess.approved_profiles_in_session
                allowed_gates = (None, "account", "publish") if pending.confirm_kind == "publish" else (None, "account")
                with bind_active_tool_context(
                    session_id=sess.session_id,
                    active_target_by_profile=sess.active_target_by_profile,
                    is_cloud_llm=is_cloud_cfm,
                ):
                    for i, tc in enumerate(calls_to_run):
                        cid = str(tc.get("id") or f"call_{i}")
                        fn = tc.get("function") or {}
                        t_name = str(fn.get("name") or "")
                        t_args, parse_err = parse_tool_args_object(fn.get("arguments") or "{}")
                        if parse_err:
                            if i == 0:
                                approved_cids.add(cid)
                            break
                        if "profile_id" in t_args and isinstance(t_args.get("profile_id"), (str, int)):
                            resolved_pid = resolve_profile_ref(
                                t_args.get("profile_id"),
                                pinned_profile_ids=sess.pinned_profile_ids,
                                allow_pinned_fallback=True,
                            )
                            if resolved_pid:
                                t_args["profile_id"] = resolved_pid
                        # Never auto-approve interactive picker / takeover gates!
                        if t_name in ("ask_account_choice", "request_human_takeover"):
                            break
                        gate = _needs_confirmation(eff_mode, t_name, t_args, trusted_after)
                        if i == 0 or gate in allowed_gates:
                            approved_cids.add(cid)
                        else:
                            break

                yield _sse({
                    "type": "confirm_resolved",
                    "confirm_id": confirm_id,
                    "approved": True,
                    "trust_session": bool(trust_session),
                })

                if calls_to_run:
                    paused = yield from self._execute_tool_batch(
                        sess,
                        calls_to_run,
                        mode=eff_mode,
                        model=eff_model,
                        approved_call_ids=approved_cids,
                        cancel_ev=turn_cancel,
                        round_num=resume_round,
                        max_rounds=resume_max_rounds,
                        is_cloud_llm=is_cloud_cfm,
                    )
                    if paused:
                        self._persist_session(sess)
                        yield _sse({"type": "done", "awaiting_confirm": True})
                        return

                yield from self._drive_loop(
                    sess,
                    mode=eff_mode,
                    model=eff_model,
                    api_key=api_key,
                    completion_fn=fn_impl,
                    cancel_ev=turn_cancel,
                    max_rounds=resume_max_rounds,
                    start_round=resume_round,
                )
            except GeneratorExit:
                if sess.pending is None:
                    sess.messages = _sanitize_tool_call_history(sess.messages)
                self._persist_session(sess)
                raise
            except AgentError as exc:
                if sess.pending is None:
                    sess.messages = _sanitize_tool_call_history(sess.messages)
                self._persist_session(sess)
                yield _sse({"type": "error", "code": "AGENT_ERROR", "message": str(exc)})
                yield _sse({"type": "done", "awaiting_confirm": False})
            except Exception as exc:  # noqa: BLE001
                if sess.pending is None:
                    sess.messages = _sanitize_tool_call_history(sess.messages)
                self._persist_session(sess)
                yield _sse({"type": "error", "code": "INTERNAL_ERROR", "message": f"执行异常：{exc}"})
                yield _sse({"type": "done", "awaiting_confirm": False})
            finally:
                clear_ephemeral_autofill(sess.session_id)
                if sess.pending is None:
                    sess.skill_documents.clear()
                    sess.requested_skill = None
        finally:
            sess.turn_lock.release()
