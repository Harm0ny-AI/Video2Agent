from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .util import Video2AgentError, ensure_dir

_GLOBAL_SKILL_TARGETS = ("dsh", "antigravity", "codex", "claude")
VALID_SKILL_TARGETS = (*_GLOBAL_SKILL_TARGETS, "all")


def skill_source(variant: str = "dsh") -> Path:
    folder = "video2agent-mcp" if variant == "mcp" else "video2agent"
    # Installed wheel: src/video2agent/skills/<folder>; repo: skills/<folder>.
    here = Path(__file__).resolve().parent
    for p in (here / "skills" / folder, here.parents[1] / "skills" / folder):
        if p.exists():
            return p
    raise Video2AgentError(
        "E_SKILL_SOURCE",
        f"Skill source not found ({folder}).",
        "Reinstall video2agent, or install the skill manually from the repository.",
    )


def install_skill(target: Path, *, force: bool = False, variant: str = "dsh") -> Path:
    src = skill_source(variant=variant)
    target = target.expanduser().resolve()
    if target.exists() and not force:
        # Copy over existing files but keep unrelated local edits.
        ensure_dir(target)
    ensure_dir(target)
    shutil.copytree(src, target, dirs_exist_ok=True)
    return target


def dsh_skill_target(project: bool = False, cwd: str | Path | None = None, *, home_dir: str | Path | None = None) -> Path:
    base_root = Path(cwd or Path.cwd()) if project else Path(home_dir or Path.home())
    return base_root / ".dsh" / "skills" / "video2agent"


def skill_target(
    target: str,
    *,
    project: bool = False,
    cwd: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> Path:
    name = str(target or "dsh").strip().lower()
    if name == "dsh":
        return dsh_skill_target(project=project, cwd=cwd, home_dir=home_dir)
    if project:
        root = Path(cwd or Path.cwd())
        if name in ("antigravity", "codex"):
            return root / ".agents" / "skills" / "video2agent"
        if name == "claude":
            return root / ".claude" / "skills" / "video2agent"
    else:
        home = Path(home_dir or Path.home())
        if name == "antigravity":
            return home / ".gemini" / "config" / "skills" / "video2agent"
        if name == "codex":
            return home / ".codex" / "skills" / "video2agent"
        if name == "claude":
            return home / ".claude" / "skills" / "video2agent"
    raise Video2AgentError(
        "E_SKILL_TARGET",
        f"Unknown setup target: {target}",
        "Use --target dsh|antigravity|codex|claude|all.",
    )


def setup_dsh(project: bool = False, force: bool = False, cwd: str | Path | None = None) -> dict[str, Any]:
    target = install_skill(dsh_skill_target(project=project, cwd=cwd), force=force, variant="dsh")
    return {
        "ok": True,
        "target": "dsh",
        "skill_path": str(target),
        "scope": "project" if project else "global",
        "next": "Restart/reload DSH, then ask it to use the video2agent skill. MCP is optional and not required.",
    }


def setup_skills(
    target: str = "dsh",
    *,
    project: bool = False,
    force: bool = False,
    cwd: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> dict[str, Any]:
    chosen = str(target or "dsh").strip().lower()
    if chosen not in VALID_SKILL_TARGETS:
        raise Video2AgentError(
            "E_SKILL_TARGET",
            f"Unknown setup target: {target}",
            "Use --target dsh|antigravity|codex|claude|all.",
        )
    if chosen == "dsh" and home_dir is None:
        return setup_dsh(project=project, force=force, cwd=cwd)

    targets = _GLOBAL_SKILL_TARGETS if chosen == "all" else (chosen,)
    installed: list[dict[str, str]] = []
    seen_paths: set[Path] = set()
    for t in targets:
        variant = "dsh" if t == "dsh" else "mcp"
        dest = skill_target(t, project=project, cwd=cwd, home_dir=home_dir).expanduser().resolve()
        if dest not in seen_paths:
            install_skill(dest, force=force, variant=variant)
            seen_paths.add(dest)
        installed.append({"target": t, "variant": variant, "skill_path": str(dest)})

    first_path = installed[0]["skill_path"]
    if chosen == "all":
        next_msg = "Reload/restart your clients so the new Video2Agent MCP & DSH skills take effect."
    else:
        next_msg = (
            "Restart/reload DSH, then ask it to use the video2agent skill. MCP is optional and not required."
            if chosen == "dsh"
            else f"Reload/restart {chosen}; it will now proactively match Video2Agent MCP tools on video links, platforms, and local recordings."
        )
    return {
        "ok": True,
        "target": chosen,
        "skill_path": first_path,
        "installed": installed,
        "scope": "project" if project else "global",
        "next": next_msg,
    }


def refresh_installed_skills(*, home_dir: str | Path | None = None) -> dict[str, Any]:
    updated: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []
    for target in _GLOBAL_SKILL_TARGETS:
        dest = skill_target(target, home_dir=home_dir)
        if not (dest / "SKILL.md").is_file():
            skipped.append(target)
            continue
        variant = "dsh" if target == "dsh" else "mcp"
        source = skill_source(variant)
        for file in source.rglob("*"):
            if not file.is_file():
                continue
            installed = dest / file.relative_to(source)
            if not installed.is_file() or installed.read_bytes() != file.read_bytes():
                install_skill(dest, force=True, variant=variant)
                updated.append(target)
                break
        else:
            unchanged.append(target)
    return {"ok": True, "updated": updated, "unchanged": unchanged, "skipped": skipped}
