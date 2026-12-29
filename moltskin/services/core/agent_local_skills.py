"""Opt-in local SKILL.md sources for the Side Agent. No shell or plugin loading."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any

import yaml

from . import config, db, security

SETTING = "agent_local_skill_sources"
MAX_SOURCES = 8
MAX_ENABLED = 64
MAX_FILE_BYTES = 256 * 1024
PAGE_CHARS = 12000
NAME = re.compile(r"(?![\d.]+$)[^\W_][\w.-]{0,63}")


@dataclass(frozen=True)
class LocalSkill:
    name: str
    summary: str
    manual: bool
    folder: Path

    def public(self) -> dict[str, Any]:
        return {"name": self.name, "summary": self.summary, "manual": self.manual}


def _plain(path: Path, *, directory: bool = False) -> bool:
    """Ignore links, junctions, special files and oversized documents."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if directory:
        return stat.S_ISDIR(info.st_mode)
    return stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE_BYTES


def _read(path: Path) -> str:
    if not _plain(path):
        raise ValueError("技能文件不可用或超过 256 KiB")
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES or b"\0" in data:
        raise ValueError("无效的技能文件")
    return data.decode("utf-8-sig").replace("\r\n", "\n")


def _parse(folder: Path) -> tuple[LocalSkill, str]:
    text = _read(folder / "SKILL.md")
    match = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*\n", text, re.DOTALL)
    if not match or match.end() > 16384:
        raise ValueError("无效的 SKILL.md 文件头")
    # Read scalars as text. No implicit dates, Python object construction or custom tags.
    meta = yaml.load(match[1], Loader=yaml.BaseLoader)
    if not isinstance(meta, dict):
        raise ValueError("无效的技能元数据")
    name = meta.get("name", folder.name)
    summary = meta.get("description") or meta.get("summary")
    body = text[match.end():].strip()
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("无效的技能名")
    if not isinstance(summary, str) or not summary.strip() or not body:
        raise ValueError("技能缺少说明或正文")
    flag = meta.get("disable-model-invocation", "false")
    if not isinstance(flag, str) or flag.lower() not in ("true", "false"):
        raise ValueError("无效的 disable-model-invocation")
    summary, _ = security.redact_sensitive_text(" ".join(summary.split()))
    return LocalSkill(name, summary[:512], flag.lower() == "true", folder), body


def _root(raw: str) -> Path:
    raw = raw.strip()
    if not raw or raw.replace("\\", "/").startswith("//") or "\0" in raw:
        raise ValueError("请粘贴本地目录的绝对路径。")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("请粘贴本地目录的绝对路径。")
    if path.name == "SKILL.md" and path.is_file():
        path = path.parent
    path = path.resolve(strict=True)
    if not _plain(path, directory=True):
        raise ValueError("无法打开该技能目录")
    if (path / "SKILL.md").is_file():
        return path
    for sub in (".agents/skills", ".claude/skills", ".codex/skills", "skills"):
        target = path / sub
        if _plain(target, directory=True) and target.resolve() == target:
            return target
    return path


def _scan(root: Path) -> tuple[dict[str, LocalSkill], list[str]]:
    skills: dict[str, LocalSkill] = {}
    skipped: list[str] = []
    if (root / "SKILL.md").is_file():
        candidates = [root]
    else:
        candidates = []
        for path in root.iterdir():
            if path.name.startswith(".") or not _plain(path, directory=True):
                continue
            if (path / "SKILL.md").is_file():
                candidates.append(path)
                if len(candidates) > 512:
                    raise ValueError("该目录超过 512 个技能，请选择较小的目录")
    for folder in sorted(candidates):
        try:
            item, _ = _parse(folder)
        except (OSError, ValueError, yaml.YAMLError, RecursionError):
            skipped.append(folder.name)
            continue
        if item.name in skills:
            raise ValueError(f"目录中存在重名技能 {item.name}")
        skills[item.name] = item
    return skills, skipped


def _source(root: Path, items: dict[str, LocalSkill], skipped: list[str], enabled: list[str]) -> dict[str, Any]:
    return {
        "path": str(root),
        "skills": [item.public() for item in items.values()],
        "enabled": enabled,
        "skipped": skipped,
    }


def scan_source(raw: str) -> dict[str, Any]:
    try:
        root = _root(raw)
        items, skipped = _scan(root)
    except (OSError, RuntimeError) as exc:
        raise ValueError("无法打开该技能目录") from exc
    if not items:
        raise ValueError("未发现有效的 SKILL.md，请检查目录和文件头")
    return _source(root, items, skipped, [])


def _saved() -> list[dict[str, Any]]:
    # The bundled catalog also runs before daemon startup (e.g. CLI and offline callers).
    if not config.DB_PATH.is_file():
        return []
    try:
        return db.get_setting(SETTING, [])
    except sqlite3.OperationalError as exc:
        if "no such table: settings" in str(exc):
            return []
        raise


def requested_name(prompt: str) -> str:
    """Reserve a leading $name only after the user has configured local skills."""
    if not prompt.startswith("$"):
        return ""
    name = prompt.split(maxsplit=1)[0][1:]
    return name if NAME.fullmatch(name) and _saved() else ""


def settings() -> dict[str, Any]:
    sources = []
    for src in _saved():
        root = Path(src["path"])
        try:
            if root.resolve(strict=True) != root:
                raise ValueError("目录路径已改变")
            items, skipped = _scan(root)
        except (OSError, RuntimeError, ValueError):
            sources.append({**_source(root, {}, [], []), "unavailable": True})
            continue
        enabled = [name for name, folder in src["enabled"].items()
                   if name in items and items[name].folder == root / folder]
        sources.append(_source(root, items, skipped, enabled))
    return {"sources": sources}


def configure(sources: list[dict[str, Any]]) -> dict[str, Any]:
    from .agent_skills import get_skill

    saved = []
    paths: set[Path] = set()
    names: set[str] = set()
    for src in sources:
        try:
            root = _root(src["path"])
            items, _ = _scan(root)
        except (OSError, RuntimeError) as exc:
            raise ValueError("无法打开该技能目录") from exc
        if root in paths or not items:
            raise ValueError("目录重复或未发现有效的 SKILL.md")
        paths.add(root)
        enabled = {}
        for name in src["enabled"]:
            key = name.casefold()
            if name not in items or key in names or get_skill(name) is not None:
                raise ValueError(f"技能不存在或名称冲突 {name}")
            names.add(key)
            enabled[name] = str(items[name].folder.relative_to(root))
        saved.append({"path": str(root), "enabled": enabled})
    if len(names) > MAX_ENABLED:
        raise ValueError(f"最多同时启用 {MAX_ENABLED} 个本地技能")
    db.set_setting(SETTING, saved)
    return settings()


def active(name: str = "") -> dict[str, tuple[LocalSkill, str]]:
    """Re-open only explicitly approved entries. Never auto-enable a new folder or renamed skill."""
    result = {}
    for src in _saved():
        if not src["enabled"] or (name and name not in src["enabled"]):
            continue
        root = Path(src["path"])
        try:
            if root.resolve(strict=True) != root or not _plain(root, directory=True):
                continue
        except (OSError, RuntimeError):
            continue
        for key, relative in src["enabled"].items():
            if name and key != name:
                continue
            folder = root / relative
            if (folder != root and folder.parent != root) or not _plain(folder, directory=True):
                continue
            try:
                item, body = _parse(folder)
            except (OSError, ValueError, yaml.YAMLError, RecursionError):
                continue
            if item.name == key:
                result[key] = (item, body)
    return result


def _reference(folder: Path, reference: str) -> str:
    parts = reference.split("/")
    if (
        len(reference) > 512 or parts[0] != "references" or not reference.lower().endswith(".md")
        or any(not part or part.startswith(".") or part.endswith((" ", ".")) for part in parts)
        or any(c in reference for c in ("\\", ":", "\0"))
    ):
        raise ValueError("无效的参考资料路径")
    path = folder
    for part in parts[:-1]:
        path /= part
        if not _plain(path, directory=True):
            raise ValueError("参考资料目录不可用")
    return _read(path / parts[-1])


def render(item: LocalSkill, body: str, reference: str, offset: int) -> dict[str, Any]:
    reference = reference.partition("#")[0]
    # Resolve a sibling link by approved skill name. Never join ".." to a filesystem path.
    link = re.fullmatch(r"\.\./([^/]+)/(SKILL\.md|references/.+\.md)", reference)
    if link:
        target = active(link[1]).get(link[1])
        if (
            not target or target[0].manual or target[0].folder.name != link[1]
            or target[0].folder.parent != item.folder.parent
        ):
            return {"found": False, "error": "请单独启用被引用的同级技能。仅手动调用的技能需由用户指定。"}
        item, body = target
        reference = "" if link[2] == "SKILL.md" else link[2]
    if reference:
        try:
            body = _reference(item.folder, reference)
        except (OSError, ValueError):
            return {"found": False, "error": "仅可读取本技能 references/ 下可用的 Markdown 文件"}
    text, _ = security.redact_sensitive_text(body)
    if type(offset) is not int or not 0 <= offset < len(text):
        return {"found": False, "error": "无效的技能文档偏移量"}
    end = offset + PAGE_CHARS
    return {
        "found": True,
        "source": "local",
        "name": item.name,
        "title": item.name,
        "tools": [],
        "reference": reference,
        "playbook": text[offset:end],
        "next_offset": end if end < len(text) else None,
    }
