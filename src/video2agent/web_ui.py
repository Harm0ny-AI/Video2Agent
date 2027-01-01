"""Built-in bilingual local Settings Web UI for Video2Agent MCP & CLI users.

Serves a self-contained single-page HTML/CSS/JS settings console bound strictly
to 127.0.0.1 with a random per-session token and Origin validation so MCP users
outside DSH get the exact same visual setup experience (environment checks,
cloud API key & provider, local Whisper/OCR models, Bilibili/Douyin accounts,
search/cache policy, and MCP client config) without API keys ever entering chat.
"""

from __future__ import annotations

import hmac
import importlib
import json
import secrets
import subprocess
import sys
import threading
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import __version__, bili_auth, cloud, fast_asr, local_models, update_check
from .config import Config, doctor, load_config
from .douyin_search import login_status as douyin_login_status
from .storage import cache_policy, cached_usage, plan_cache_purge, release_media
from .ui_settings import patch_ui_settings, read_ui_settings
from .util import Video2AgentError, human_bytes

_MAX_BODY_BYTES = 64 * 1024

_INSTALL_ALLOWLIST: dict[str, str] = {
    "asr": f"video2agent[asr]=={__version__}",
    "fast-asr": f"video2agent[fast-asr]=={__version__}",
    "ocr": f"video2agent[ocr]=={__version__}",
    "browser": f"video2agent[browser]=={__version__}",
}

def _subprocess_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _extra_install_commands(mode: str) -> dict[str, str]:
    installer = "uv tool install" if mode in {"ephemeral_uvx", "uv_pip"} else "pip install"
    return {component: f'{installer} "video2agent[{component}]"' for component in _INSTALL_ALLOWLIST}


def _extra_install_hint(component: str, mode: str, lang: str = "en") -> str:
    command = _extra_install_commands(mode)[component]
    zh = lang == "zh"
    if mode == "ephemeral_uvx":
        alternate = f'uvx --with "video2agent[{component}]" video2agent mcp'
        if zh:
            return f"当前通过临时会话运行。可长期安装：{command}\n也可启动临时会话：{alternate}\n配置云端语音识别和 OCR 后即可使用，无需安装本机组件。"
        return f"This is a temporary uvx session. Install for regular use with:\n{command}\nOr start another temporary session with:\n{alternate}\nCloud ASR and OCR work once configured, without local extras."
    if zh:
        return f"当前环境无法从设置页安装本机组件。请运行：{command}\n配置云端语音识别和 OCR 后即可使用，无需安装本机组件。"
    return f"Settings cannot add local extras in this environment. Run:\n{command}\nCloud ASR and OCR work once configured, without local extras."


def _mcp_configs() -> dict[str, Any]:
    return {
        "uvx": {"mcpServers": {"video2agent": {"command": "uvx", "args": ["video2agent", "mcp"]}}},
        "cli": {"mcpServers": {"video2agent": {"command": "video2agent", "args": ["mcp"]}}},
    }


def _safe_models_status(cfg: Config) -> dict[str, Any]:
    try:
        return local_models.status(cfg)
    except Exception as exc:  # noqa: BLE001
        selected = str(cfg.get("asr_model") or fast_asr.DEFAULT_MODEL)
        canonical = fast_asr.canonical_fast_asr_model(selected)
        tier = next((tier["id"] for tier in local_models.TIERS if tier["model"] == (canonical or selected)), "custom")
        return {
            "ok": False,
            "asr": {"selected": selected, "cached": False, "extra": "fast-asr" if canonical else "asr",
                    "runtime_available": False, "usable": False, "bytes": 0, "path": None},
            "tiers": local_models.TIERS,
            "tier": tier,
            "custom": tier == "custom",
            "ocr": {"available": False, "engine": "RapidOCR", "selected": "builtin"},
            "error": str(exc),
        }


def _safe_cache_state(cfg: Config) -> dict[str, Any]:
    try:
        usage = cached_usage(cfg)
    except Exception:  # noqa: BLE001
        usage = 0
    try:
        policy = cache_policy(cfg)
    except Exception:  # noqa: BLE001
        policy = {"expire": True, "days": 7, "limit_enabled": True, "limit_gb": 20}
    return {
        "bytes": usage,
        "human": human_bytes(usage),
        "policy": policy,
    }


def _safe_doctor(cfg: Config) -> dict[str, Any]:
    from . import cli

    res = doctor(cfg)
    if cli._DEP_ERROR:
        res["ok"] = False
        res["required_ok"] = False
        res.setdefault("checks", []).insert(0, {
            "name": "python_deps",
            "ok": False,
            "detail": "Video2Agent is missing components needed to run.",
            "remedy": "Follow the installation guide to repair Video2Agent, then reopen Settings.",
            "required": True,
        })
    return res


def _safe_douyin_status(cfg: Config, controller: "_UiController") -> dict[str, Any]:
    try:
        st = douyin_login_status(cfg)
    except Exception:  # noqa: BLE001
        st = {"logged_in": False, "reason": "unknown"}
    stage = ""
    status_file = cfg.home / "cookies" / "douyin_login.json"
    if status_file.is_file():
        try:
            loaded = json.loads(status_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                stage = str(loaded.get("stage") or "")
        except (OSError, ValueError):
            pass
    return {
        "logged_in": bool(st.get("logged_in")),
        "reason": str(st.get("reason") or ""),
        "stage": stage,
        "task": controller.douyin_task_state(),
    }


def _safe_bili_status(cfg: Config) -> dict[str, Any]:
    try:
        st = bili_auth.login_status(cfg)
    except Exception:  # noqa: BLE001
        return {"logged_in": False, "uid": "", "nickname": ""}
    out: dict[str, Any] = {"logged_in": bool(st.get("logged_in")), "uid": str(st.get("uid") or ""), "nickname": ""}
    if out["logged_in"]:
        try:
            from . import bili_account

            info = bili_account.AccountClient(cfg=cfg).info()
            out["nickname"] = str(info.get("uname") or info.get("name") or "")
        except Exception:  # noqa: BLE001
            pass
    return out


class _UiController:
    """Thread-safe state + background task manager for one local settings server."""

    def __init__(self, cfg: Config, token: str, bound_port: int = 0) -> None:
        self.cfg = cfg
        self.token = token
        self.bound_port = bound_port
        self._lock = threading.Lock()
        self._install_task: dict[str, Any] = {"running": False, "component": "", "ok": None, "error": ""}
        self._model_task: dict[str, Any] = {"running": False, "model": "", "ok": None, "error": None}
        self._douyin_task: dict[str, Any] = {"running": False, "ok": None, "error": ""}
        self._upgrade_task: dict[str, Any] = {"running": False, "ok": None}

    def reload_cfg(self) -> Config:
        self.cfg = load_config(self.cfg.home, self.cfg.overrides or None)
        return self.cfg

    def build_state(self) -> dict[str, Any]:
        cfg = self.reload_cfg()
        installer = local_models.detect_python_installer()
        try:
            cloud_st = cloud.status(cfg)
        except Exception as exc:  # noqa: BLE001
            cloud_st = {"ok": False, "configured": False, "error": str(exc)}
        return {
            "ok": True,
            "version": __version__,
            "update": update_check.read_update_status(cfg.home),
            "upgrade_task": self.upgrade_task_state(),
            "platform": sys.platform,
            "doctor": _safe_doctor(cfg),
            "cloud": cloud_st,
            "models": _safe_models_status(cfg),
            "ui_settings": read_ui_settings(cfg),
            "cache": _safe_cache_state(cfg),
            "bilibili": _safe_bili_status(cfg),
            "douyin": _safe_douyin_status(cfg, self),
            "mcp_config": _mcp_configs(),
            "installer": {
                "mode": installer["mode"],
                "can_install_python_extras": installer["can_install_python_extras"],
                "commands": _extra_install_commands(installer["mode"]),
            },
            "tasks": {
                "install": self.install_task_state(),
                "model": self.model_task_state(),
                "douyin": self.douyin_task_state(),
            },
        }

    def install_task_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._install_task)

    def model_task_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._model_task)

    def douyin_task_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._douyin_task)

    def upgrade_task_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._upgrade_task)

    def start_upgrade(self) -> dict[str, Any]:
        with self._lock:
            if self._upgrade_task["running"] or self._upgrade_task.get("restart_required"):
                return {"ok": True, "started": False, "task": dict(self._upgrade_task)}
            self._upgrade_task = {"running": True, "ok": None}

        def worker() -> None:
            try:
                result = update_check.perform_upgrade(self.reload_cfg())
            except Exception:  # noqa: BLE001
                result = {"ok": False, "message": "The update could not be installed. Try again later."}
            with self._lock:
                self._upgrade_task = {**result, "running": False}

        try:
            threading.Thread(target=worker, name="video2agent-upgrade", daemon=True).start()
        except RuntimeError:
            with self._lock:
                self._upgrade_task = {"running": False, "ok": False}
            return {"ok": True, "started": False, "task": self.upgrade_task_state()}
        return {"ok": True, "started": True, "task": self.upgrade_task_state()}

    def start_install(self, component: str) -> dict[str, Any]:
        comp = str(component or "").strip().lower()
        pkg = _INSTALL_ALLOWLIST.get(comp)
        if not pkg and comp != "ffmpeg":
            raise Video2AgentError(
                "E_INSTALL_COMPONENT",
                f"Unsupported component: {comp or '<empty>'}",
                "Choose a component listed in Settings.",
            )
        cmd_prefix = None
        with self._lock:
            if self._model_task["running"] and self._model_task.get("setup"):
                raise Video2AgentError("E_BUSY", "Local speech setup is in progress. Try again when it finishes.")
            if self._install_task["running"]:
                return {"ok": True, "started": False, "task": dict(self._install_task)}
            if pkg:
                installer = local_models.detect_python_installer()
                if not installer["can_install_python_extras"]:
                    self._install_task = {
                        "running": False, "component": comp, "ok": False,
                        "error": _extra_install_hint(comp, installer["mode"]),
                    }
                    return {"ok": True, "started": False, "task": dict(self._install_task)}
                cmd_prefix = installer["cmd_prefix"]
            self._install_task = {"running": True, "component": comp, "ok": None, "error": ""}

        def _worker() -> None:
            ok = False
            err = ""
            try:
                if comp == "ffmpeg":
                    from .ffmpeg_tools import require_media_tools

                    require_media_tools(self.cfg.home)
                    ok = True
                    return
                proc = subprocess.run(
                    cmd_prefix + [pkg],
                    capture_output=True,
                    text=True,
                    timeout=300,
                    **_subprocess_kwargs(),
                )
                ok = proc.returncode == 0
                if ok and comp in {"asr", "fast-asr"}:
                    importlib.invalidate_caches()
                    selected = str(self.cfg.get("asr_model") or fast_asr.DEFAULT_MODEL)
                    if comp == "fast-asr":
                        ok = fast_asr.fast_asr_runtime_available(fast_asr.canonical_fast_asr_model(selected))
                    else:
                        ok = local_models.asr_runtime_available()
                    if not ok:
                        err = "Local speech recognition is still unavailable after installation."
                elif not ok:
                    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                    err = tail[-1] if tail else "Installation failed."
            except Exception as exc:  # noqa: BLE001
                ok = False
                err = str(exc) or "Installation failed."
            finally:
                with self._lock:
                    self._install_task = {"running": False, "component": comp, "ok": ok,
                                          "error": "" if ok else (err or "Installation failed.")}

        threading.Thread(target=_worker, name=f"v2a-ui-install-{comp}", daemon=True).start()
        return {"ok": True, "started": True, "task": self.install_task_state()}

    def start_model_download(self, model: str, *, setup: bool = False) -> dict[str, Any]:
        selected = local_models._clean_model(model or str(self.cfg.get("asr_model") or fast_asr.DEFAULT_MODEL))
        with self._lock:
            if setup and self._install_task["running"]:
                raise Video2AgentError("E_BUSY", "An installation is in progress. Try again when it finishes.")
            if self._model_task["running"]:
                return {"ok": True, "started": False, "task": dict(self._model_task)}
            self._model_task = {"running": True, "model": selected, "ok": None, "error": None, "setup": setup}

        def _worker() -> None:
            ok = False
            err = None
            try:
                cfg = self.reload_cfg()
                if setup:
                    local_models.setup_local_asr(cfg, selected)
                else:
                    local_models.download(cfg, selected)
                ok = True
            except Video2AgentError as exc:
                err = {"code": exc.code, "message": exc.message, "remedy": exc.remedy}
            except Exception:  # noqa: BLE001
                err = {"code": "E_MODEL_DOWNLOAD", "message": "Model download failed.", "remedy": "Check your network and try again."}
            finally:
                with self._lock:
                    self._model_task = {"running": False, "model": selected, "ok": ok, "error": err}

        threading.Thread(target=_worker, name="v2a-ui-model-dl", daemon=True).start()
        return {"ok": True, "started": True, "task": self.model_task_state()}

    def start_douyin_login(self) -> dict[str, Any]:
        with self._lock:
            if self._douyin_task["running"]:
                return {"ok": True, "started": False, "task": dict(self._douyin_task)}
            self._douyin_task = {"running": True, "ok": None, "error": ""}

        def _worker() -> None:
            ok = False
            err = ""
            try:
                from . import browser

                cfg = self.reload_cfg()
                cookies = cfg.home / "cookies" / "douyin.txt"
                qr = cfg.home / "cookies" / "douyin_qr.png"
                status_out = cfg.home / "cookies" / "douyin_login.json"
                browser.qr_login(cookies, qr, timeout=180.0, headless=False, status_path=status_out)
                ok = True
            except Exception as exc:  # noqa: BLE001
                ok = False
                err = str(getattr(exc, "message", None) or exc)
            finally:
                with self._lock:
                    self._douyin_task = {"running": False, "ok": ok, "error": err}

        threading.Thread(target=_worker, name="v2a-ui-douyin-login", daemon=True).start()
        return {"ok": True, "started": True, "task": self.douyin_task_state()}


def _clean_cache(cfg: Config, *, dry_run: bool = False) -> dict[str, Any]:
    policy = cache_policy(cfg)
    before = cached_usage(cfg)
    if not cfg.db_path.is_file():
        return {
            "ok": True,
            "dry_run": dry_run,
            "released_count": 0,
            "freed_bytes": 0,
            "freed_human": human_bytes(0),
            "cache": _safe_cache_state(cfg),
        }
    from .db import Database

    retention_days = policy["days"] if policy["expire"] else None
    max_gb = policy["limit_gb"] if policy["limit_enabled"] else None
    freed = 0
    evicted: list[dict[str, Any]] = []
    with Database(cfg.db_path) as db:
        plan = plan_cache_purge(cfg, db, older_than_days=retention_days, max_gb=max_gb, include_empty=False)
        for item in plan:
            if dry_run:
                evicted.append(item)
                freed += int(item.get("bytes") or 0)
            else:
                res = release_media(cfg, db, item["video_id"], reason=item.get("reason", "expiry"))
                evicted.append(res)
                if "cache_bytes" in res or not res.get("error"):
                    freed += int(res.get("bytes") or 0)
    after = max(0, before - freed) if dry_run else cached_usage(cfg)
    return {
        "ok": True,
        "dry_run": dry_run,
        "released_count": len(evicted),
        "freed_bytes": freed,
        "freed_human": human_bytes(freed),
        "cache": {
            "bytes": after,
            "human": human_bytes(after),
            "policy": policy,
        },
    }


def _render_html(*, token: str, default_lang: str) -> str:
    boot = json.dumps({"token": token, "defaultLang": default_lang}, ensure_ascii=False)
    return _HTML_TEMPLATE.replace("__V2A_BOOT_JSON__", boot)


def _make_handler(controller: _UiController, default_lang: str):
    class UiHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def _send_error(self, status: int, code: str, message: str, remedy: str | None = None) -> None:
            self._send_json(status, {"ok": False, "error": {"code": code, "message": message, "remedy": remedy}})

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            allowed = {
                f"http://127.0.0.1:{controller.bound_port}",
                f"http://localhost:{controller.bound_port}",
            }
            return origin.rstrip("/") in allowed

        def _authorize_api(self) -> bool:
            if not self._origin_ok():
                self._send_error(403, "E_FORBIDDEN", "Invalid request origin.")
                return False
            supplied = self.headers.get("X-V2A-Token") or ""
            if not hmac.compare_digest(supplied, controller.token):
                self._send_error(403, "E_FORBIDDEN", "Invalid or missing session token.")
                return False
            return True

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise Video2AgentError("E_ARGS", "Invalid Content-Length header.") from exc
            if length < 0 or length > _MAX_BODY_BYTES:
                raise Video2AgentError("E_ARGS", "Request body too large.")
            if length == 0:
                return {}
            body = self.rfile.read(length)
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise Video2AgentError("E_ARGS", "Invalid JSON payload.") from exc
            if not isinstance(data, dict):
                raise Video2AgentError("E_ARGS", "Expected a JSON object.")
            return data

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path or "/"
            query = parse_qs(parsed.query or "")
            if path in ("/", "/index.html"):
                tok = (query.get("token") or [""])[0]
                if not hmac.compare_digest(tok, controller.token):
                    self._send_bytes(
                        403,
                        "text/plain; charset=utf-8",
                        b"Forbidden: open the URL printed by video2agent ui (missing or invalid token).",
                    )
                    return
                req_lang = (query.get("lang") or [default_lang])[0].strip().lower()
                if req_lang not in ("auto", "en", "zh"):
                    req_lang = default_lang
                html = _render_html(token=controller.token, default_lang=req_lang).encode("utf-8")
                self._send_bytes(200, "text/html; charset=utf-8", html)
                return

            if not path.startswith("/api/"):
                self._send_error(404, "E_NOT_FOUND", f"Not found: {path}")
                return
            if not self._authorize_api():
                return
            try:
                cfg = controller.reload_cfg()
                if path == "/api/state":
                    self._send_json(200, controller.build_state())
                    return
                if path == "/api/update/status":
                    if query.get("force") == ["1"]:
                        update = update_check.check_for_update(cfg.home, force=True)
                    else:
                        update = update_check.read_update_status(cfg.home)
                    self._send_json(200, {"ok": True, "update": update, "task": controller.upgrade_task_state()})
                    return
                if path == "/api/env/install/status":
                    self._send_json(200, {
                        "ok": True,
                        "task": controller.install_task_state(),
                        "doctor": _safe_doctor(cfg),
                        "models": _safe_models_status(cfg),
                    })
                    return
                if path == "/api/models/download/status":
                    self._send_json(200, {
                        "ok": True,
                        "task": controller.model_task_state(),
                        "models": _safe_models_status(cfg),
                    })
                    return
                if path == "/api/bili/poll":
                    key = str((query.get("key") or [""])[0] or "").strip()
                    if not key:
                        raise Video2AgentError("E_ARGS", "Missing key parameter.")
                    res = bili_auth.poll_login(key)
                    out: dict[str, Any] = {"ok": True, "state": res.get("state")}
                    if res.get("state") == "ok":
                        saved = bili_auth.save_login(cfg, res.get("cookies") or {})
                        out.update({"saved": True, "uid": saved.get("uid", "")})
                        out["bilibili"] = _safe_bili_status(cfg)
                    elif res.get("state") == "failed":
                        raise Video2AgentError(
                            "E_BILI_QR",
                            "QR scan confirmed, but no login session was returned.",
                            "Generate a new QR code and scan again.",
                        )
                    self._send_json(200, out)
                    return
                if path == "/api/douyin/status":
                    self._send_json(200, {"ok": True, "douyin": _safe_douyin_status(cfg, controller)})
                    return
                self._send_error(404, "E_NOT_FOUND", f"Unknown API endpoint: {path}")
            except Video2AgentError as exc:
                self._send_error(400, exc.code, exc.message, exc.remedy)
            except Exception as exc:  # noqa: BLE001
                self._send_error(500, "E_INTERNAL", str(exc) or type(exc).__name__)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path or "/"
            if not path.startswith("/api/"):
                self._send_error(404, "E_NOT_FOUND", f"Not found: {path}")
                return
            self._handle_write(path)

        def do_PATCH(self) -> None:  # noqa: N802
            path = urlparse(self.path).path or "/"
            if path != "/api/ui-settings":
                self._send_error(404, "E_NOT_FOUND", f"Not found: {path}")
                return
            self._handle_write(path)

        def _handle_write(self, path: str) -> None:
            if not self._authorize_api():
                return
            try:
                cfg = controller.reload_cfg()
                data = self._read_json()

                if path == "/api/update/upgrade":
                    self._send_json(200, controller.start_upgrade())
                    return
                if path == "/api/doctor/refresh":
                    self._send_json(200, {
                        "ok": True,
                        "doctor": _safe_doctor(cfg),
                        "models": _safe_models_status(cfg),
                    })
                    return
                if path == "/api/env/install":
                    res = controller.start_install(str(data.get("component") or ""))
                    self._send_json(200, res)
                    return
                if path == "/api/cloud/save-key":
                    saved = cloud.save_key(cfg, str(data.get("key") or ""))
                    self._send_json(200, {"ok": True, "saved": saved, "cloud": cloud.status(cfg)})
                    return
                if path == "/api/cloud/config":
                    config_payload = {
                        k: data[k]
                        for k in ("provider", "base_url", "asr_model", "ocr_model", "asr_enabled")
                        if k in data
                    }
                    if config_payload:
                        cloud.set_config(cfg, config_payload)
                    if "ocr_enabled" in data:
                        cloud.set_ocr_enabled(cfg, bool(data["ocr_enabled"]))
                    if "asr_enabled" in data and not config_payload:
                        cloud.set_asr_enabled(cfg, bool(data["asr_enabled"]))
                    self._send_json(200, {"ok": True, "cloud": cloud.status(cfg)})
                    return
                if path == "/api/cloud/test":
                    res = cloud.test(cfg)
                    self._send_json(200, {"ok": True, "test": res, "cloud": cloud.status(cfg)})
                    return
                if path == "/api/cloud/clear":
                    cloud.clear_key(cfg)
                    self._send_json(200, {"ok": True, "cloud": cloud.status(cfg)})
                    return
                if path == "/api/models/select":
                    st = local_models.select(cfg, str(data.get("model") or ""))
                    self._send_json(200, {"ok": True, "models": st})
                    return
                if path in {"/api/models/download", "/api/models/setup"}:
                    res = controller.start_model_download(
                        str(data.get("model") or ""), setup=path == "/api/models/setup",
                    )
                    self._send_json(200, res)
                    return
                if path == "/api/models/uninstall":
                    result = local_models.uninstall(cfg, str(data.get("model") or ""))
                    st = result if result["model"] == cfg.get("asr_model") else {**result, **local_models.status(cfg)}
                    self._send_json(200, {"ok": True, "models": st})
                    return
                if path == "/api/models/select-ocr":
                    st = local_models.select_ocr(cfg, str(data.get("config_path") or ""))
                    self._send_json(200, {"ok": True, "models": st})
                    return
                if path == "/api/models/uninstall-ocr":
                    st = local_models.uninstall_ocr(cfg, str(data.get("config_path") or ""))
                    self._send_json(200, {"ok": True, "models": st})
                    return
                if path == "/api/bili/start":
                    info = bili_auth.start_login()
                    qr_url = bili_auth.render_qr(info["url"])
                    self._send_json(200, {"ok": True, "key": info["key"], "qr_data_url": qr_url})
                    return
                if path == "/api/bili/logout":
                    bili_auth.clear_login(cfg)
                    self._send_json(200, {"ok": True, "bilibili": _safe_bili_status(cfg)})
                    return
                if path == "/api/douyin/start":
                    res = controller.start_douyin_login()
                    self._send_json(200, res)
                    return
                if path == "/api/douyin/logout":
                    from .browser import clear_persistent_profile

                    for name in ("douyin.txt", "douyin_qr.png", "douyin_login.json"):
                        p = cfg.home / "cookies" / name
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass
                    clear_persistent_profile(cfg.home / "cookies" / "douyin.txt")
                    self._send_json(200, {"ok": True, "douyin": _safe_douyin_status(cfg, controller)})
                    return
                if path in ("/api/settings", "/api/ui-settings"):
                    saved = patch_ui_settings(cfg, data)
                    self._send_json(200, {
                        "ok": True,
                        "ui_settings": saved,
                        "cache": _safe_cache_state(cfg),
                    })
                    return
                if path == "/api/cache/gc":
                    dry = bool(data.get("dry_run", False))
                    self._send_json(200, _clean_cache(cfg, dry_run=dry))
                    return
                self._send_error(404, "E_NOT_FOUND", f"Unknown API endpoint: {path}")
            except Video2AgentError as exc:
                self._send_error(400, exc.code, exc.message, exc.remedy)
            except Exception as exc:  # noqa: BLE001
                self._send_error(500, "E_INTERNAL", str(exc) or type(exc).__name__)

    return UiHandler


class _UiHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@dataclass
class UiServerHandle:
    url: str
    base_url: str
    port: int
    token: str
    _httpd: ThreadingHTTPServer
    _thread: threading.Thread
    _closed: bool = False

    def is_alive(self) -> bool:
        return not self._closed and self._thread.is_alive()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        self._thread.join(timeout=2.0)


def start_ui_server(
    cfg: Config,
    *,
    port: int = 0,
    open_browser: bool = True,
    lang: str | None = None,
) -> UiServerHandle:
    """Start the local Settings UI HTTP server on 127.0.0.1 in a daemon thread."""
    token = secrets.token_urlsafe(24)
    chosen_lang = str(lang or read_ui_settings(cfg).get("language") or "auto").strip().lower()
    if chosen_lang not in ("auto", "en", "zh"):
        chosen_lang = "auto"

    controller = _UiController(cfg, token)
    handler_cls = _make_handler(controller, chosen_lang)
    httpd = _UiHttpServer(("127.0.0.1", int(port)), handler_cls)
    bound_port = int(httpd.server_address[1])
    controller.bound_port = bound_port

    thread = threading.Thread(target=httpd.serve_forever, name=f"v2a-ui-{bound_port}", daemon=True)
    thread.start()
    update_check.maybe_refresh_update_cache_async(cfg.home)

    base_url = f"http://127.0.0.1:{bound_port}"
    lang_q = f"&lang={chosen_lang}" if chosen_lang in ("en", "zh") else ""
    url = f"{base_url}/?token={token}{lang_q}"
    if open_browser:
        try:
            webbrowser.open(url, new=2)
        except Exception:  # noqa: BLE001
            pass

    return UiServerHandle(
        url=url,
        base_url=base_url,
        port=bound_port,
        token=token,
        _httpd=httpd,
        _thread=thread,
    )


def serve_ui(
    cfg: Config,
    *,
    port: int = 0,
    open_browser: bool = True,
    lang: str | None = None,
) -> int:
    """Run the local Settings UI until Ctrl+C."""
    handle = start_ui_server(cfg, port=port, open_browser=open_browser, lang=lang)
    print(f"Video2Agent Settings UI: {handle.url}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        while handle.is_alive():
            handle._thread.join(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        handle.close()
    return 0


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Video2Agent Settings</title>
  <style>
    :root {
      --bg: #f5f5f3;
      --surface: #ffffff;
      --soft: rgba(10, 132, 255, 0.08);
      --soft-border: rgba(10, 132, 255, 0.24);
      --accent: #0a84ff;
      --accent-hover: #0066d6;
      --text: #18181b;
      --muted: #63605a;
      --border: #e4e4e7;
      --ok-bg: rgba(46, 160, 67, 0.14);
      --ok-text: #1a7f37;
      --warn-bg: rgba(217, 119, 6, 0.14);
      --warn-text: #b45309;
      --err-bg: rgba(220, 38, 38, 0.12);
      --err-text: #b91c1c;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #111216;
        --surface: #181a20;
        --soft: rgba(10, 132, 255, 0.13);
        --soft-border: rgba(10, 132, 255, 0.30);
        --accent: #3b9eff;
        --accent-hover: #60b2ff;
        --text: #f4f4f5;
        --muted: #a1a1aa;
        --border: #2a2d37;
        --ok-bg: rgba(46, 160, 67, 0.22);
        --ok-text: #4ade80;
        --warn-bg: rgba(245, 158, 11, 0.20);
        --warn-text: #fbbf24;
        --err-bg: rgba(248, 113, 113, 0.18);
        --err-text: #fca5a5;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 28px 18px 56px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
      font-size: 14px;
      line-height: 1.5;
    }
    .wrap { max-width: 940px; margin: 0 auto; }
    .top {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      margin-bottom: 18px;
    }
    h1 { margin: 0; font-size: 24px; letter-spacing: -0.02em; }
    .sub { margin: 4px 0 0; color: var(--muted); font-size: 13px; }
    .lang-pill {
      display: inline-flex;
      border: 1px solid var(--border);
      background: var(--surface);
      border-radius: 999px;
      padding: 2px;
      gap: 2px;
      flex: none;
    }
    .lang-pill button {
      border: 0;
      background: transparent;
      color: var(--muted);
      border-radius: 999px;
      padding: 4px 12px;
      cursor: pointer;
      font-size: 12px;
      font-weight: 600;
    }
    .lang-pill button.active {
      background: var(--accent);
      color: #fff;
    }
    .card {
      background: var(--soft);
      border: 1px solid var(--soft-border);
      border-radius: 14px;
      padding: 14px 16px;
      margin-bottom: 14px;
    }
    .card.neutral {
      background: var(--surface);
      border-color: var(--border);
    }
    .card-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .card-title { font-weight: 700; font-size: 15px; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      border-radius: 999px;
      padding: 3px 10px;
      font-size: 12px;
      font-weight: 600;
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--text);
    }
    .badge.ok { background: var(--ok-bg); color: var(--ok-text); border-color: transparent; }
    .badge.warn { background: var(--warn-bg); color: var(--warn-text); border-color: transparent; }
    .badge.err { background: var(--err-bg); color: var(--err-text); border-color: transparent; }
    .pills { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
    .env-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .update-bar { border-top: 1px solid var(--border); margin-top: 12px; padding-top: 10px; }
    .update-bar .row { margin-top: 0; }
    .grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; margin-top: 10px; }
    .hint { color: var(--muted); font-size: 12.5px; margin-top: 6px; }
    .install-command { display: block; overflow-wrap: anywhere; user-select: all; }
    .msg { margin-top: 8px; padding: 8px 10px; border-radius: 8px; font-size: 12.5px; }
    .msg.ok { background: var(--ok-bg); color: var(--ok-text); }
    .msg.err { background: var(--err-bg); color: var(--err-text); }
    .msg.warn { background: var(--warn-bg); color: var(--warn-text); }
    .ui-footer {
      margin-top: 22px;
      padding-top: 14px;
      border-top: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      color: var(--muted);
      font-size: 12.5px;
    }
    .ui-footer a {
      color: var(--muted);
      text-decoration: none;
    }
    .ui-footer a:hover {
      color: var(--accent);
      text-decoration: underline;
    }
    .ui-footer-links {
      display: inline-flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }
    button, a.btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      border: 1px solid var(--accent);
      background: transparent;
      color: var(--accent);
      border-radius: 8px;
      padding: 6px 12px;
      font: inherit;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      transition: background 0.15s ease;
    }
    button:hover:not(:disabled), a.btn:hover { background: var(--soft); }
    button.primary, a.btn.primary { background: var(--accent); color: #fff; }
    button.primary:hover:not(:disabled), a.btn.primary:hover { background: var(--accent-hover); }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
    input[type="text"], input[type="password"], input[type="url"], input[type="number"], select {
      width: 100%;
      padding: 7px 10px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      font: inherit;
      font-size: 13px;
    }
    input[type="number"] { width: 96px; }
    label.check {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      cursor: pointer;
      font-size: 13px;
      font-weight: 500;
    }
    label.field { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
    .cloud-switches { display: grid; gap: 8px; margin-top: 12px; }
    .cloud-switches.inactive { opacity: 0.58; }
    .cloud-switches.inactive label { cursor: default; }
    .cloud-key { border-top: 1px solid var(--border); margin-top: 14px; padding-top: 10px; }
    .cloud-sites { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 14px; }
    .cloud-sites a { color: var(--accent); text-decoration: none; }
    .cloud-sites a:hover, .cloud-sites a:focus-visible { text-decoration: underline; }
    pre {
      margin: 8px 0 0;
      padding: 10px 12px;
      border-radius: 10px;
      background: var(--surface);
      border: 1px solid var(--border);
      font-size: 12px;
      overflow-x: auto;
    }
    .qr-box { margin-top: 10px; display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
    .qr-box img { width: 152px; height: 152px; border-radius: 10px; background: #fff; padding: 6px; border: 1px solid var(--border); }
    .tiers { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-top: 10px; }
    @media (max-width: 720px) {
      .tiers { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    button.tier {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      justify-content: flex-start;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      border-radius: 10px;
      padding: 9px 10px;
      cursor: pointer;
      text-align: left;
      overflow-wrap: anywhere;
    }
    button.tier.selected { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
    .tier-name { font-weight: 700; font-size: 13px; }
    .tier-meta { font-size: 11.5px; font-weight: 500; color: var(--muted); margin-top: 2px; }
    .tier-note { margin-top: 6px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div id="app">Loading...</div>
  </div>
  <script>
    const BOOT = __V2A_BOOT_JSON__;
    const I18N = {
      en: {
        subtitle: "Environment checks, local models, optional cloud services, platform accounts, and preferences.",
        envTitle: "Environment Check",
        recheck: "Recheck",
        checkUpdates: "Check Updates",
        checkingUpdates: "Checking…",
        updateAvailable: "New version available",
        currentVersion: "Current version",
        updateNow: "Update Now",
        updating: "Updating…",
        updateDone: "Update complete. Restart your AI client to use the new version.",
        skillsRefreshed: "Installed Skills were refreshed.",
        updateFailed: "The update could not be installed. Try again later.",
        updateCheckFailed: "Could not check for updates. Try again later.",
        updateCurrent: "You’re up to date.",
        updateUnknown: "No update check result is available.",
        updateManual: "Run this command to update, then restart your AI client.",
        copyUpdate: "Copy",
        copyUpdateFailed: "Select and copy the command manually.",
        installOcr: "Install Local Text Reading",
        installBrowser: "Prepare Browser Sign-In",
        installing: "Installing...",
        extraInstallTemporary: "This temporary uvx session uses a separate install for local components. Copy and run the command you need.",
        extraInstallUnavailable: "Settings cannot add local components in this environment. Copy and run the command you need.",
        extraInstallCloud: "You can also set up cloud transcription and text reading below.",
        extraInstallFailed: "Could not install the local component. Check your connection and try again.",
        installFfmpeg: "Prepare Media Tools",
        ffmpegGuide: "Media tools are set up when you first need them. You can also prepare them now.",
        ffmpegInstallFailed: "Could not prepare media tools. Check your connection and try again.",
        mediaTools: "Media tools",
        videoDownload: "Video downloads",
        textReading: "Local text reading",
        browserLogin: "Browser sign-in",
        cloudDisconnected: "Not connected",
        getApiKey: "Get an API key",
        siteCn: "SiliconFlow China",
        siteIntl: "SiliconFlow Global",
        keyPlaceholderNew: "Paste API Key",
        keyPlaceholderSaved: "Saved (enter a new Key to replace)",
        saveKey: "Save Key",
        saving: "Saving...",
        testConn: "Test Connection",
        testing: "Testing...",
        clearKey: "Clear",
        envKeyNote: "Currently using an environment variable API key.",
        cloudTitle: "Cloud Service (Optional)",
        provider: "Provider",
        baseUrl: "Base URL",
        asrModel: "Cloud Speech Model",
        ocrModel: "Cloud Text Reading Model",
        useCloudAsr: "Use cloud for speech transcription when captions are missing",
        useCloudOcr: "Use cloud when reading on-screen text",
        cloudNeedsKey: "Local transcription and text reading work out of the box. Save an API key below only if you prefer cloud processing.",
        saveCloud: "Save Cloud Config",
        localTitle: "Local Models",
        localAsrLabel: "Speech Recognition",
        customModel: "Custom model ID or local directory",
        selectModel: "Select",
        downloadModel: "Download",
        downloading: "Downloading...",
        uninstallModel: "Uninstall",
        legacyModels: "Previously downloaded models",
        useLegacyModel: "Use",
        resetCustomOcr: "Remove custom OCR",
        confirmResetCustomOcr: "Remove the custom OCR selection and its downloaded cache?",
        cachedYes: "Ready",
        cachedNo: "Model download required",
        asrDisabled: "Local recognition is off",
        enableAsr: "Install local speech and download model",
        asrSetupUnavailable: "Local speech setup is unavailable here. You can connect cloud speech in Cloud settings.",
        asrInstallFailed: "Could not enable local recognition. Check your connection and try again.",
        ocrBuiltin: "On-screen text reading: Ready (PP-OCRv4, built-in)",
        ocrSystem: "On-screen text reading: Ready (System built-in)",
        ocrHighAccuracy: "On-screen text reading: Ready (High accuracy)",
        ocrNotReady: "On-screen text reading: Not ready (install in Environment Check)",
        accountsTitle: "Platform Accounts (Optional)",
        accountsNote: "YouTube and local video files work without any account login.",
        biliTitle: "Bilibili",
        biliValue: "Sign in to read your favorites, history, and subtitles that require login.",
        dyTitle: "Douyin",
        dyValue: "Sign in to read your works, favorites, and likes, and reduce verification prompts during search.",
        loggedIn: "Signed in",
        loggedOut: "Not signed in",
        startQr: "Scan QR to Sign In",
        qrExpired: "QR code expired",
        dyLoginBtn: "Open Browser to Sign In",
        dyLoggingIn: "Waiting for browser login...",
        logout: "Sign Out",
        scanHint: "Scan with the Bilibili mobile app, then wait a moment for confirmation.",
        dyHint: "Complete the login and any verification in the browser window that opens.",
        prefsTitle: "Search & Cache Policy",
        searchPlatform: "Default Search Platform",
        hardsubPriority: "Uncaptioned video priority",
        hardsubPriorityAsr: "Speech recognition first (on-screen subtitles as backup)",
        hardsubPriorityOcr: "On-screen subtitles first (speech recognition as backup)",
        hardsubPriorityHint: "Applies when a video has no caption track and speech recognition is set up. Without speech recognition, on-screen subtitles are tried automatically.",
        spAuto: "Auto (English -> YouTube w/ fallback; Chinese -> Bilibili)",
        spYoutube: "YouTube",
        spBilibili: "Bilibili",
        spBoth: "YouTube + Bilibili",
        douyinSearch: "Include Douyin when searching across platforms (requires Douyin login)",
        cacheExpire: "Auto-free cached video media & frames after",
        daysUnit: "days (transcripts and on-screen text stay searchable)",
        cacheLimit: "Cap media cache size at",
        gbUnit: "GB",
        savePrefs: "Save Preferences",
        cleanCache: "Clean Expired Cache Now",
        cacheUsage: "Current media cache",
        mcpTitle: "MCP Client Setup",
        mcpNote: "Paste into Claude Desktop, Cursor, Windsurf, Cline, Cherry Studio, or Antigravity.",
        mcpSkillTip: "Tip: run `video2agent setup --target all` (or claude / codex / antigravity) to install the companion Agent Skill so clients trigger video tools proactively.",
        copyUvx: "Copy uvx Config",
        copyCli: "Copy local configuration",
        copied: "Copied to clipboard",
        confirmClearKey: "Clear the saved API key?",
        confirmUninstall: "Delete downloaded model cache from disk?",
        confirmLogout: "Sign out of this platform account?",
        testOk: "Connection OK",
        savedOk: "Saved.",
        footerDocs: "Docs",
        footerIssues: "Report an Issue",
        footerGithub: "GitHub",
      },
      zh: {
        subtitle: "环境检查、本机模型、可选云端服务、平台账号与偏好。",
        envTitle: "环境检查",
        recheck: "重新检测",
        checkUpdates: "检查更新",
        checkingUpdates: "正在检查…",
        updateAvailable: "发现新版本",
        currentVersion: "当前版本",
        updateNow: "立即更新",
        updating: "正在更新…",
        updateDone: "更新完成。请重启 AI 客户端以使用新版本。",
        skillsRefreshed: "已刷新安装的技能。",
        updateFailed: "未能安装更新，请稍后重试。",
        updateCheckFailed: "未能检查更新，请稍后重试。",
        updateCurrent: "当前已是最新版本。",
        updateUnknown: "暂无更新检查结果。",
        updateManual: "运行以下命令更新，然后重启 AI 客户端。",
        copyUpdate: "复制",
        copyUpdateFailed: "请选中命令并手动复制。",
        installOcr: "安装本机画面识字",
        installBrowser: "准备浏览器登录",
        installing: "正在安装…",
        extraInstallTemporary: "当前通过 uvx 临时运行。本机组件需单独安装，请复制并运行所需命令。",
        extraInstallUnavailable: "当前环境无法从设置页安装本机组件，请复制并运行所需命令。",
        extraInstallCloud: "也可在下方配置云端转写与识字。",
        extraInstallFailed: "无法安装本机组件，请检查网络后重试。",
        installFfmpeg: "准备音视频组件",
        ffmpegGuide: "首次处理音视频时会自动准备所需组件，也可在此提前准备。",
        ffmpegInstallFailed: "无法准备音视频组件，请检查网络后重试。",
        mediaTools: "音视频处理",
        videoDownload: "视频下载",
        textReading: "本机画面识字",
        browserLogin: "浏览器登录",
        cloudDisconnected: "尚未连接",
        getApiKey: "获取 API Key",
        siteCn: "硅基流动国内站",
        siteIntl: "硅基流动国际站",
        keyPlaceholderNew: "粘贴 API Key",
        keyPlaceholderSaved: "已保存，输入新 Key 可替换",
        saveKey: "保存 Key",
        saving: "保存中…",
        testConn: "测试连接",
        testing: "测试中…",
        clearKey: "清除",
        envKeyNote: "当前使用的是系统环境变量中的 Key。",
        cloudTitle: "云端服务（可选）",
        provider: "服务商",
        baseUrl: "Base URL",
        asrModel: "云端语音模型",
        ocrModel: "云端识字模型",
        useCloudAsr: "无字幕视频优先使用云端转写",
        useCloudOcr: "精读画面文字时使用云端识字",
        cloudNeedsKey: "本地转写和识字无需密钥。使用云端服务时，请先保存 API Key。",
        saveCloud: "保存云端配置",
        localTitle: "本机模型",
        localAsrLabel: "语音转写",
        customModel: "自定义模型 ID 或本地目录",
        selectModel: "选用",
        downloadModel: "下载模型",
        downloading: "下载中…",
        uninstallModel: "卸载缓存",
        legacyModels: "旧版已下载模型",
        useLegacyModel: "使用",
        resetCustomOcr: "移除自定义 OCR",
        confirmResetCustomOcr: "移除自定义 OCR 设置及其下载缓存？",
        cachedYes: "可用",
        cachedNo: "已启用，需下载模型",
        asrDisabled: "尚未启用本地识别",
        enableAsr: "启用本地识别并下载模型",
        asrSetupUnavailable: "此处暂时无法启用本地识别，可前往云端设置连接语音识别服务。",
        asrInstallFailed: "无法启用本地识别，请检查网络后重试。",
        ocrBuiltin: "本机画面识字：已就绪（PP-OCRv4，内置）",
        ocrSystem: "本机画面识字：已就绪（系统内置）",
        ocrHighAccuracy: "本机画面识字：已就绪（本地高精度）",
        ocrNotReady: "本机画面识字：未就绪（可在环境检查中安装）",
        accountsTitle: "平台账号（可选）",
        accountsNote: "YouTube 链接与本地视频无需登录任何账号即可直接使用。",
        biliTitle: "B 站",
        biliValue: "登录后可读取你的收藏夹、历史记录，并获取需要登录的官方字幕。",
        dyTitle: "抖音",
        dyValue: "登录后可读取你的作品、收藏与喜欢列表，并减少搜索时的验证中断。",
        loggedIn: "已登录",
        loggedOut: "未登录",
        startQr: "扫码登录",
        qrExpired: "二维码已过期",
        dyLoginBtn: "打开浏览器登录",
        dyLoggingIn: "正在等待浏览器完成登录…",
        logout: "退出登录",
        scanHint: "请用手机 B 站 App 扫描二维码并在手机上确认。",
        dyHint: "请在弹出的浏览器窗口中完成登录或安全验证，完成后会自动同步状态。",
        prefsTitle: "检索与缓存策略",
        searchPlatform: "默认搜索平台",
        hardsubPriority: "无字幕视频优先方式",
        hardsubPriorityAsr: "语音识别优先（画面字幕兜底）",
        hardsubPriorityOcr: "画面字幕优先（语音识别兜底）",
        hardsubPriorityHint: "仅在视频没有自带字幕且已配置语音识别时生效；未配置语音识别时会自动尝试画面字幕。",
        spAuto: "自动（英文优先 YouTube 并在不可达时回退 B 站；中文优先 B 站）",
        spYoutube: "仅 YouTube",
        spBilibili: "仅 B 站",
        spBoth: "YouTube + B 站",
        douyinSearch: "跨平台搜索时默认包含抖音（需先登录抖音）",
        cacheExpire: "自动清理超过指定天数的原片与抽帧缓存：",
        daysUnit: "天（字幕、转写与画面文字保留可查）",
        cacheLimit: "媒体缓存体积上限：",
        gbUnit: "GB",
        savePrefs: "保存偏好",
        cleanCache: "立即清理缓存",
        cacheUsage: "当前缓存占用",
        mcpTitle: "MCP 客户端配置",
        mcpNote: "复制到 Claude Desktop、Cursor、Windsurf、Cline、Cherry Studio 或 Antigravity 的 MCP 配置文件。",
        mcpSkillTip: "提示：运行 `video2agent setup --target all`（或 claude / codex / antigravity）安装配套 Agent Skill，可让客户端遇到视频问题时自动调用 MCP。",
        copyUvx: "复制 uvx 配置",
        copyCli: "复制本机配置",
        copied: "已复制到剪贴板",
        confirmClearKey: "清除已保存的 API Key？",
        confirmUninstall: "从磁盘删除已下载的本机模型缓存？",
        confirmLogout: "确定退出当前平台登录？",
        testOk: "连接成功",
        savedOk: "已保存。",
        footerDocs: "使用文档",
        footerIssues: "反馈问题",
        footerGithub: "GitHub 仓库",
      },
    };

    const TIER_EN = {
      fast: { label: "Fast Default", size: "~229 MB", cpu: "4 cores", note: "Fast transcription for Chinese, English, Japanese, Korean, and Cantonese." },
      en_pro: { label: "English & EU Pro", size: "~640 MB", cpu: "6 cores / 8 GB", note: "Fast, accurate transcription for English and 25 European languages." },
      multi: { label: "99-Language Turbo", size: "~989 MB", cpu: "6–8 cores / 8 GB", note: "Fast, accurate transcription across 99 languages, including less common ones." },
      zh_pro: { label: "ZH / ZH-EN Pro", size: "~1.66 GB", cpu: "8 cores / 16 GB", note: "High accuracy for Chinese and mixed Chinese-English technical terms." },
    };

    function detectLang(defaultLang) {
      if (defaultLang === "en" || defaultLang === "zh") return defaultLang;
      const nav = (navigator.language || "").toLowerCase();
      return nav.startsWith("zh") ? "zh" : "en";
    }

    const appState = {
      lang: detectLang(BOOT.defaultLang),
      data: null,
      keyInput: "",
      cloudDraft: null,
      prefsDraft: null,
      prefsDirty: new Set(),
      customModel: "",
      biliQr: null,
      biliKey: "",
      msg: { cloud: null, models: null, accounts: null, douyin: null, prefs: null, env: null, update: null },
      busy: {},
    };

    function t(key) { return (I18N[appState.lang] || I18N.en)[key] || key; }

    async function api(path, opts = {}) {
      const headers = { "X-V2A-Token": BOOT.token, ...(opts.headers || {}) };
      if (opts.body !== undefined) headers["Content-Type"] = "application/json";
      const res = await fetch(path, {
        method: opts.method || (opts.body !== undefined ? "POST" : "GET"),
        headers,
        body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      });
      const json = await res.json().catch(() => ({ ok: false, error: { message: "Invalid server response" } }));
      if (!res.ok || json.ok === false) {
        const err = (json && json.error) || {};
        throw new Error(err.remedy ? `${err.message} (${err.remedy})` : (err.message || "Request failed"));
      }
      return json;
    }

    function esc(s) {
      return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    }

    function syncCloudDraft(data) {
      const c = data.cloud || {};
      appState.cloudDraft = {
        provider: c.provider || "siliconflow",
        base_url: c.base_url || "https://api.siliconflow.cn/v1",
        asr_model: c.asr_model || "",
        ocr_model: c.ocr_model || "",
        asr_enabled: c.asr_enabled !== false,
        ocr_enabled: !!c.ocr_enabled,
      };
    }

    function syncPrefsDraft(data) {
      appState.prefsDirty.clear();
      const u = data.ui_settings || {};
      appState.prefsDraft = {
        searchPlatform: u.searchPlatform || "auto",
        hardsubPriority: u.hardsubPriority || "asr",
        douyinSearch: !!u.douyinSearch,
        cacheExpire: u.cacheExpire !== false,
        cacheDays: Number(u.cacheDays || 7),
        cacheLimitEnabled: u.cacheLimitEnabled !== false,
        cacheLimitGb: Number(u.cacheLimitGb || 20),
      };
    }

    function syncDrafts(data) {
      syncCloudDraft(data);
      syncPrefsDraft(data);
      appState.customModel = ((data.models || {}).asr || {}).selected || "sensevoice";
    }

    function editPref(key, value) {
      appState.prefsDraft[key] = value;
      appState.prefsDirty.add(key);
    }

    async function refreshState() {
      const data = await api("/api/state");
      appState.data = data;
      if (!appState.cloudDraft) syncDrafts(data);
      render();
    }

    function msgHtml(item) {
      if (!item) return "";
      return `<div class="msg ${esc(item.kind || "ok")}">${esc(item.key ? t(item.key) : item.text)}</div>`;
    }

    function renderUpdateBar(d) {
      const update = d.update || {};
      const task = d.upgrade_task || {};
      if (!update.update_available && !task.running && task.ok == null) return "";
      const manual = task.requires_manual || !update.can_self_upgrade;
      const command = task.upgrade_command || update.upgrade_command || "";
      const version = (value) => "v" + String(value).replace(/^v/i, "");
      const available = update.update_available
        ? `${t("updateAvailable")} ${version(update.latest_version)} · ${t("currentVersion")} ${version(update.current_version)}`
        : "";
      return `<div class="update-bar">
        <div class="row">
          ${available ? `<span>${esc(available)}</span>` : ""}
          ${task.running ? `<span role="status">${esc(t("updating"))}</span>` : ""}
          ${update.update_available && !manual && !task.running && !task.upgraded
            ? `<button id="btn-upgrade" ${appState.busy.upgrade ? "disabled" : ""}>${esc(t("updateNow"))}</button>` : ""}
        </div>
        ${task.upgraded ? msgHtml({ kind: "ok", text: t("updateDone") +
          (task.skills_refreshed?.updated?.length ? " " + t("skillsRefreshed") : "") }) : ""}
        ${task.ok === false ? msgHtml({ kind: "err", key: "updateFailed" }) : ""}
        ${manual && command && !task.running && !task.upgraded ? `
          <div class="hint">${esc(t("updateManual"))}</div>
          <div class="row"><code id="update-command" class="install-command">${esc(command)}</code>
            <button id="btn-copy-update">${esc(t("copyUpdate"))}</button></div>` : ""}
      </div>`;
    }

    async function refreshUpdate(force = false) {
      const res = await api("/api/update/status" + (force ? "?force=1" : ""));
      appState.data.update = res.update;
      appState.data.upgrade_task = res.task;
      return res;
    }

    async function pollUpgrade() {
      try {
        await refreshUpdate();
        render();
      } catch {
        // Keep the last known task state if the connection drops briefly.
      }
      if (appState.data.upgrade_task?.running) setTimeout(pollUpgrade, 1000);
    }

    function render() {
      const root = document.getElementById("app");
      const d = appState.data;
      if (!d) { root.innerHTML = `<div class="card">Loading…</div>`; return; }

      const checks = {};
      for (const c of (d.doctor && d.doctor.checks) || []) checks[c.name] = c;
      const ffReady = Boolean(checks.ffmpeg?.ok && checks.ffprobe?.ok);
      const ytCheck = checks.yt_dlp_python || checks["yt-dlp"] || { ok: false };
      const ocrCheck = checks.rapidocr || { ok: false };
      const pwCheck = checks.browser || { ok: false };
      const cloud = d.cloud || {};
      const cd = appState.cloudDraft || {};
      const pd = appState.prefsDraft || {};
      const models = d.models || {};
      const asr = models.asr || {};
      const asrExtra = asr.extra || "asr";
      const asrState = !asr.runtime_available ? "asrDisabled" : asr.usable ? "cachedYes" : "cachedNo";
      const ocr = models.ocr || {};
      const legacyModels = (models.cached_models || []).filter((model) => model.legacy);
      const ocrState = !ocr.available ? "ocrNotReady" : ocr.engine_package === "lite_ocr" ? "ocrBuiltin" : ocr.zero_install ? "ocrSystem" : "ocrHighAccuracy";
      const bili = d.bilibili || {};
      const dy = d.douyin || {};
      const instTask = (d.tasks && d.tasks.install) || {};
      const installer = d.installer || {};
      const extrasBlocked = installer.can_install_python_extras === false;
      const extraInstallHint = (components) => {
        const commands = components.map((comp) => installer.commands?.[comp]).filter(Boolean);
        if (!extrasBlocked || !commands.length) return "";
        const guide = installer.mode === "ephemeral_uvx" ? "extraInstallTemporary" : "extraInstallUnavailable";
        return `<div class="hint">${esc(t(guide))}
          ${commands.map((command) => `<code class="install-command">${esc(command)}</code>`).join("")}
          ${esc(t("extraInstallCloud"))}
        </div>`;
      };
      const mdlTask = (d.tasks && d.tasks.model) || {};
      const dyTask = dy.task || {};

      const presets = cloud.presets || [
        { id: "siliconflow", label: "SiliconFlow", base_url: "https://api.siliconflow.cn/v1" },
        { id: "custom", label: appState.lang === "zh" ? "自定义（OpenAI 兼容）" : "Custom (OpenAI-compatible)", base_url: "" },
      ];

      const pill = (ok, label) => `<span class="badge ${ok ? "ok" : "warn"}">${ok ? "●" : "○"} ${esc(label)}</span>`;
      const tierCards = (models.tiers || []).map((tier) => {
        const selected = asr.selected === tier.model || models.tier === tier.id;
        const enMeta = TIER_EN[tier.id] || {};
        const label = appState.lang === "zh" ? tier.label : (enMeta.label || tier.label);
        const size = appState.lang === "zh" ? tier.size : (enMeta.size || tier.size);
        const note = appState.lang === "zh" ? tier.note : (enMeta.note || tier.note);
        const cpu = appState.lang === "zh" ? tier.cpu_short : (enMeta.cpu || tier.cpu_short);
        return `<button type="button" class="tier ${selected ? "selected" : ""}" data-select-model="${esc(tier.model)}" aria-pressed="${selected}" ${mdlTask.running ? "disabled" : ""}>
          <span class="tier-name">${esc(label)}</span>
          <span class="tier-meta">${esc(tier.model)} · ${esc(size)}</span>
          <span class="tier-meta">${esc(cpu)}</span>
          <span class="tier-meta tier-note">${esc(note)}</span>
        </button>`;
      }).join("");

      root.innerHTML = `
        <div class="top">
          <div>
            <h1>Video2Agent <span style="font-size:13px;font-weight:500;color:var(--muted)">v${esc(d.version)}</span></h1>
            <p class="sub">${esc(t("subtitle"))}</p>
          </div>
          <div class="lang-pill">
            <button data-lang="en" class="${appState.lang === "en" ? "active" : ""}">EN</button>
            <button data-lang="zh" class="${appState.lang === "zh" ? "active" : ""}">中文</button>
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div class="env-actions">
              <span class="card-title" id="environment">${esc(t("envTitle"))}</span>
              <span class="badge">v${esc(d.version)}</span>
            </div>
            <div class="env-actions">
              <button id="btn-check-updates" ${appState.busy.update || d.upgrade_task?.running ? "disabled" : ""}>${esc(t(appState.busy.update ? "checkingUpdates" : "checkUpdates"))}</button>
              <button id="btn-recheck">${esc(t("recheck"))}</button>
            </div>
          </div>
          <div class="pills">
            ${pill(ffReady, t("mediaTools"))}
            ${pill(ytCheck.ok, t("videoDownload"))}
            ${pill(Boolean(ocr.available), t("textReading"))}
            ${pill(pwCheck.ok, t("browserLogin"))}
          </div>
          <div class="row">
            ${!ffReady ? `<button id="btn-install-ffmpeg" ${instTask.running ? "disabled" : ""}>${esc(instTask.running && instTask.component === "ffmpeg" ? t("installing") : t("installFfmpeg"))}</button>` : ""}
            ${!extrasBlocked && !ocrCheck.ok ? `<button id="btn-install-ocr" ${instTask.running ? "disabled" : ""}>${esc(instTask.running && instTask.component === "ocr" ? t("installing") : t("installOcr"))}</button>` : ""}
            ${!extrasBlocked && !pwCheck.ok ? `<button id="btn-install-browser" ${instTask.running ? "disabled" : ""}>${esc(instTask.running && instTask.component === "browser" ? t("installing") : t("installBrowser"))}</button>` : ""}
          </div>
          ${!ffReady ? `<div class="hint">${esc(t("ffmpegGuide"))}</div>` : ""}
          ${extraInstallHint([!ocrCheck.ok && "ocr", !pwCheck.ok && "browser"].filter(Boolean))}
          ${msgHtml(appState.msg.env)}
          ${renderUpdateBar(d)}
          ${msgHtml(appState.msg.update)}
        </div>

        <div class="card">
          <div class="card-head">
            <span class="card-title" id="models">${esc(t("localTitle"))}</span>
            <span class="badge ${asr.usable ? "ok" : "warn"}">${esc(asr.selected || "sensevoice")} · ${esc(t(asrState))}</span>
          </div>
          <div class="hint">${esc(t("localAsrLabel"))}</div>
          <div class="tiers">${tierCards}</div>
          <div class="row">
            <input id="inp-local-model" type="text" value="${esc(appState.customModel)}" placeholder="${esc(t("customModel"))}" style="flex:1;min-width:180px">
            <button id="btn-select-model" ${mdlTask.running ? "disabled" : ""}>${esc(t("selectModel"))}</button>
            ${asr.runtime_available
              ? `<button id="btn-download-model" class="primary" ${mdlTask.running ? "disabled" : ""}>${esc(mdlTask.running ? t("downloading") : t("downloadModel"))}</button>`
              : extrasBlocked ? "" : `<button id="btn-enable-asr" class="primary" ${instTask.running || mdlTask.running ? "disabled" : ""}>${esc(mdlTask.running ? t("installing") : t("enableAsr"))}</button>`}
            <button id="btn-uninstall-model" ${!asr.cached || asr.uninstallable === false || mdlTask.running ? "disabled" : ""}>${esc(t("uninstallModel"))}</button>
          </div>
          ${legacyModels.length ? `<div class="row">
            <span class="hint">${esc(t("legacyModels"))}</span>
            ${legacyModels.map((model) => `<span>
              ${esc(model.model)}
              <button data-select-model="${esc(model.model)}" ${mdlTask.running ? "disabled" : ""}>${esc(t("useLegacyModel"))}</button>
              <button data-uninstall-model="${esc(model.model)}" ${mdlTask.running ? "disabled" : ""}>${esc(t("uninstallModel"))}</button>
            </span>`).join("")}
          </div>` : ""}
          ${!asr.runtime_available && extrasBlocked ? (extraInstallHint([asrExtra]) || `<div class="hint">${esc(t("asrSetupUnavailable"))}</div>`) : ""}
          <div class="hint">${esc(t(ocrState))}</div>
          ${ocr.selected === "custom" ? `<div class="row"><button id="btn-reset-custom-ocr">${esc(t("resetCustomOcr"))}</button></div>` : ""}
          ${msgHtml(appState.msg.models)}
        </div>

        <div class="card neutral">
          <div class="card-head">
            <span class="card-title" id="cloud">${esc(t("cloudTitle"))}</span>
            <span class="badge ${cloud.configured ? "ok" : "warn"}">${cloud.configured ? esc(appState.lang === "zh" ? "已配置 · ****" + (cloud.last4 || "") : "Configured · ****" + (cloud.last4 || "")) : esc(t("cloudDisconnected"))}</span>
          </div>
          <div class="grid2">
            <div>
              <label class="field" for="sel-provider">${esc(t("provider"))}</label>
              <select id="sel-provider">
                ${presets.map((p) => `<option value="${esc(p.id)}" ${cd.provider === p.id ? "selected" : ""}>${esc(p.label)}</option>`).join("")}
              </select>
            </div>
            <div>
              <label class="field" for="inp-base-url">${esc(t("baseUrl"))}</label>
              <input id="inp-base-url" type="url" value="${esc(cd.base_url || "")}" placeholder="https://api.example.com/v1">
            </div>
            <div>
              <label class="field" for="inp-cloud-asr">${esc(t("asrModel"))}</label>
              <input id="inp-cloud-asr" type="text" value="${esc(cd.asr_model || "")}">
            </div>
            <div>
              <label class="field" for="inp-cloud-ocr">${esc(t("ocrModel"))}</label>
              <input id="inp-cloud-ocr" type="text" value="${esc(cd.ocr_model || "")}">
            </div>
          </div>
          <div class="cloud-switches${cloud.configured ? "" : " inactive"}">
            <label class="check"><input id="chk-cloud-asr" type="checkbox" ${!cloud.configured ? "disabled" : cd.asr_enabled !== false ? "checked" : ""}> ${esc(t("useCloudAsr"))}</label>
            <label class="check"><input id="chk-cloud-ocr" type="checkbox" ${!cloud.configured ? "disabled" : cd.ocr_enabled ? "checked" : ""}> ${esc(t("useCloudOcr"))}</label>
          </div>
          <div class="row">
            <button id="btn-save-cloud" class="primary">${esc(t("saveCloud"))}</button>
          </div>
          <div class="cloud-key">
            ${!cloud.configured ? `<div class="hint">${esc(t("cloudNeedsKey"))}</div>` : ""}
            <div class="row">
              <input id="inp-cloud-key" type="password" value="${esc(appState.keyInput)}" placeholder="${esc(cloud.configured ? t("keyPlaceholderSaved") : t("keyPlaceholderNew"))}" aria-label="API Key" autocomplete="new-password" style="flex:1;min-width:190px">
              <button id="btn-save-key" ${appState.busy.key ? "disabled" : ""}>${esc(appState.busy.key ? t("saving") : t("saveKey"))}</button>
              <button id="btn-test-cloud" ${appState.busy.test || !cloud.configured ? "disabled" : ""}>${esc(appState.busy.test ? t("testing") : t("testConn"))}</button>
              <button id="btn-clear-key" ${!cloud.configured || cloud.source === "env" ? "disabled" : ""}>${esc(t("clearKey"))}</button>
            </div>
            ${cloud.source === "env" ? `<div class="hint">${esc(t("envKeyNote"))}</div>` : ""}
            ${cd.provider === "siliconflow" ? `<div class="hint cloud-sites">
              <span>${esc(t("getApiKey"))}</span>
              <a href="${esc(cloud.site_url || "https://cloud.siliconflow.cn")}" target="_blank" rel="noreferrer noopener">${esc(t("siteCn"))} ↗</a>
              <a href="${esc(cloud.international_url || "https://www.siliconflow.com")}" target="_blank" rel="noreferrer noopener">${esc(t("siteIntl"))} ↗</a>
            </div>` : ""}
          </div>
          ${msgHtml(appState.msg.cloud)}
        </div>

        <div class="card neutral">
          <div class="card-head">
            <span class="card-title" id="accounts">${esc(t("accountsTitle"))}</span>
          </div>
          <div class="hint">${esc(t("accountsNote"))}</div>
          <div class="grid2">
            <div class="card neutral" style="margin:0">
              <div class="card-head">
                <span class="card-title">${esc(t("biliTitle"))}</span>
                <span class="badge ${bili.logged_in ? "ok" : "warn"}">${bili.logged_in ? esc(t("loggedIn") + (bili.nickname ? " · " + bili.nickname : (bili.uid ? " · " + bili.uid : ""))) : esc(t("loggedOut"))}</span>
              </div>
              <div class="hint">${esc(t("biliValue"))}</div>
              <div class="row">
                <button id="btn-bili-start">${esc(t("startQr"))}</button>
                <button id="btn-bili-logout" ${!bili.logged_in ? "disabled" : ""}>${esc(t("logout"))}</button>
              </div>
              ${appState.biliQr ? `<div class="qr-box"><img src="${esc(appState.biliQr)}" alt="Bilibili QR"><div class="hint">${esc(t("scanHint"))}</div></div>` : ""}
            </div>
            <div class="card neutral" style="margin:0">
              <div class="card-head">
                <span class="card-title">${esc(t("dyTitle"))}</span>
                <span class="badge ${dy.logged_in ? "ok" : "warn"}">${dy.logged_in ? esc(t("loggedIn")) : esc(t("loggedOut"))}</span>
              </div>
              <div class="hint">${esc(t("dyValue"))}</div>
              <div class="row">
                <button id="btn-dy-start" ${appState.busy.douyin || dyTask.running ? "disabled" : ""}>${esc(appState.busy.douyin || dyTask.running ? t("dyLoggingIn") : t("dyLoginBtn"))}</button>
                <button id="btn-dy-logout" ${!dy.logged_in || appState.busy.douyin || dyTask.running ? "disabled" : ""}>${esc(t("logout"))}</button>
              </div>
              ${msgHtml(appState.msg.douyin)}
            </div>
          </div>
          ${msgHtml(appState.msg.accounts)}
        </div>

        <div class="card neutral">
          <div class="card-head">
            <span class="card-title" id="preferences">${esc(t("prefsTitle"))}</span>
            <span class="badge">${esc(t("cacheUsage"))}: ${esc((d.cache && d.cache.human) || "0 B")}</span>
          </div>
          <div style="margin-top:10px">
            <label class="field">${esc(t("searchPlatform"))}</label>
            <select id="sel-search-platform">
              <option value="auto" ${pd.searchPlatform === "auto" ? "selected" : ""}>${esc(t("spAuto"))}</option>
              <option value="youtube" ${pd.searchPlatform === "youtube" ? "selected" : ""}>${esc(t("spYoutube"))}</option>
              <option value="bilibili" ${pd.searchPlatform === "bilibili" ? "selected" : ""}>${esc(t("spBilibili"))}</option>
              <option value="youtube_bilibili" ${pd.searchPlatform === "youtube_bilibili" ? "selected" : ""}>${esc(t("spBoth"))}</option>
            </select>
          </div>
          <div style="margin-top:10px">
            <label class="field" for="sel-hardsub-priority">${esc(t("hardsubPriority"))}</label>
            <select id="sel-hardsub-priority" aria-describedby="hint-hardsub-priority">
              <option value="asr" ${pd.hardsubPriority === "asr" ? "selected" : ""}>${esc(t("hardsubPriorityAsr"))}</option>
              <option value="ocr" ${pd.hardsubPriority === "ocr" ? "selected" : ""}>${esc(t("hardsubPriorityOcr"))}</option>
            </select>
            <div id="hint-hardsub-priority" class="hint">${esc(t("hardsubPriorityHint"))}</div>
          </div>
          <div class="row">
            <label class="check"><input id="chk-dy-search" type="checkbox" ${pd.douyinSearch ? "checked" : ""}> ${esc(t("douyinSearch"))}</label>
          </div>
          <div class="row">
            <label class="check"><input id="chk-cache-expire" type="checkbox" ${pd.cacheExpire !== false ? "checked" : ""}> ${esc(t("cacheExpire"))}</label>
            <input id="inp-cache-days" type="number" min="1" max="365" value="${esc(pd.cacheDays || 7)}">
            <span class="hint" style="margin:0">${esc(t("daysUnit"))}</span>
          </div>
          <div class="row">
            <label class="check"><input id="chk-cache-limit" type="checkbox" ${pd.cacheLimitEnabled !== false ? "checked" : ""}> ${esc(t("cacheLimit"))}</label>
            <input id="inp-cache-gb" type="number" min="1" max="20" value="${esc(pd.cacheLimitGb || 20)}">
            <span class="hint" style="margin:0">${esc(t("gbUnit"))}</span>
          </div>
          <div class="row">
            <button id="btn-save-prefs" class="primary">${esc(t("savePrefs"))}</button>
            <button id="btn-clean-cache">${esc(t("cleanCache"))}</button>
          </div>
          ${msgHtml(appState.msg.prefs)}
        </div>

        <div class="card neutral">
          <div class="card-head">
            <span class="card-title">${esc(t("mcpTitle"))}</span>
          </div>
          <div class="hint">${esc(t("mcpNote"))}</div>
          <div class="hint">${esc(t("mcpSkillTip"))}</div>
          <div class="row">
            <button id="btn-copy-uvx">${esc(t("copyUvx"))}</button>
            <button id="btn-copy-cli">${esc(t("copyCli"))}</button>
          </div>
          <pre id="pre-mcp">${esc(JSON.stringify(d.mcp_config.uvx, null, 2))}</pre>
        </div>

        <footer class="ui-footer">
          <span>Video2Agent v${esc(d.version || "")}</span>
          <span class="ui-footer-links">
            <a href="https://github.com/Harm0ny-AI/Video2Agent#readme" target="_blank" rel="noopener noreferrer">${esc(t("footerDocs"))}</a>
            <span>·</span>
            <a href="https://github.com/Harm0ny-AI/Video2Agent/issues" target="_blank" rel="noopener noreferrer">${esc(t("footerIssues"))}</a>
            <span>·</span>
            <a href="https://github.com/Harm0ny-AI/Video2Agent" target="_blank" rel="noopener noreferrer">${esc(t("footerGithub"))}</a>
          </span>
        </footer>
      `;

      bindEvents();
    }

    function bindEvents() {
      document.querySelectorAll("[data-lang]").forEach((btn) => {
        btn.onclick = async () => {
          appState.lang = btn.getAttribute("data-lang");
          render();
          try { await api("/api/settings", { body: { language: appState.lang } }); } catch {}
        };
      });

      const byId = (id) => document.getElementById(id);

      byId("btn-check-updates").onclick = async () => {
        appState.busy.update = true;
        appState.msg.update = null;
        render();
        try {
          const { update } = await refreshUpdate(true);
          if (update.check_error) appState.msg.update = { kind: "err", key: "updateCheckFailed" };
          else if (!update.update_available) appState.msg.update = { kind: "ok", key: update.checked_at ? "updateCurrent" : "updateUnknown" };
        } catch {
          appState.msg.update = { kind: "err", key: "updateCheckFailed" };
        } finally {
          appState.busy.update = false;
          render();
        }
      };

      const upgradeButton = byId("btn-upgrade");
      if (upgradeButton) upgradeButton.onclick = async () => {
        appState.busy.upgrade = true;
        appState.msg.update = null;
        render();
        try {
          const { task } = await api("/api/update/upgrade", { body: {} });
          appState.data.upgrade_task = task;
          if (task.running) setTimeout(pollUpgrade, 1000);
        } catch {
          appState.msg.update = { kind: "err", key: "updateFailed" };
        } finally {
          appState.busy.upgrade = false;
          render();
        }
      };

      const copyUpdateButton = byId("btn-copy-update");
      if (copyUpdateButton) copyUpdateButton.onclick = async () => {
        try {
          await navigator.clipboard.writeText(byId("update-command").textContent);
          appState.msg.update = { kind: "ok", key: "copied" };
        } catch {
          appState.msg.update = { kind: "warn", key: "copyUpdateFailed" };
        }
        render();
      };

      byId("btn-recheck").onclick = async () => {
        const res = await api("/api/doctor/refresh", { body: {} });
        appState.data.doctor = res.doctor;
        appState.data.models = res.models;
        render();
      };

      const speechExtra = (component) => component === "asr" || component === "fast-asr";
      const installFailure = (component) => t(speechExtra(component) ? "asrInstallFailed"
        : component === "ffmpeg" ? "ffmpegInstallFailed" : "extraInstallFailed");
      const pollInstall = async () => {
        const res = await api("/api/env/install/status");
        appState.data.tasks.install = res.task;
        appState.data.doctor = res.doctor;
        appState.data.models = res.models;
        if (res.task && res.task.running) {
          render();
          setTimeout(pollInstall, 1500);
        } else {
          const component = res.task?.component;
          appState.msg[speechExtra(component) ? "models" : "env"] = res.task?.ok
            ? { kind: "ok", text: t("savedOk") }
            : { kind: "err", text: installFailure(component) };
          render();
        }
      };

      for (const [id, component, panel] of [
        ["btn-install-ffmpeg", "ffmpeg", "env"], ["btn-install-ocr", "ocr", "env"],
        ["btn-install-browser", "browser", "env"],
      ]) {
        const button = byId(id);
        if (!button) continue;
        button.onclick = async () => {
          appState.msg[panel] = null;
          try {
            await api("/api/env/install", { body: { component } });
            await pollInstall();
          } catch {
            appState.msg[panel] = { kind: "err", text: installFailure(component) };
            render();
          }
        };
      }

      byId("inp-cloud-key").oninput = (e) => { appState.keyInput = e.target.value; };
      byId("btn-save-key").onclick = async () => {
        if (!appState.keyInput.trim()) return;
        appState.busy.key = true; appState.msg.cloud = null; render();
        try {
          const res = await api("/api/cloud/save-key", { body: { key: appState.keyInput } });
          appState.data.cloud = res.cloud;
          appState.keyInput = "";
          appState.msg.cloud = { kind: "ok", text: t("savedOk") };
        } catch (err) {
          appState.msg.cloud = { kind: "err", text: err.message };
        } finally {
          appState.busy.key = false; render();
        }
      };

      byId("btn-test-cloud").onclick = async () => {
        appState.busy.test = true; appState.msg.cloud = null; render();
        try {
          const res = await api("/api/cloud/test", { body: {} });
          appState.data.cloud = res.cloud;
          appState.msg.cloud = { kind: "ok", text: `${t("testOk")} (${res.test.models_seen} models)` };
        } catch (err) {
          appState.msg.cloud = { kind: "err", text: err.message };
        } finally {
          appState.busy.test = false; render();
        }
      };

      byId("btn-clear-key").onclick = async () => {
        if (!window.confirm(t("confirmClearKey"))) return;
        const res = await api("/api/cloud/clear", { body: {} });
        appState.data.cloud = res.cloud;
        appState.msg.cloud = { kind: "ok", text: t("savedOk") };
        render();
      };

      byId("sel-provider").onchange = (e) => {
        const val = e.target.value;
        appState.cloudDraft.provider = val;
        if (val === "siliconflow") appState.cloudDraft.base_url = "https://api.siliconflow.cn/v1";
        render();
      };
      byId("inp-base-url").oninput = (e) => { appState.cloudDraft.base_url = e.target.value; };
      byId("inp-cloud-asr").oninput = (e) => { appState.cloudDraft.asr_model = e.target.value; };
      byId("inp-cloud-ocr").oninput = (e) => { appState.cloudDraft.ocr_model = e.target.value; };
      byId("chk-cloud-asr").onchange = (e) => { appState.cloudDraft.asr_enabled = e.target.checked; };
      byId("chk-cloud-ocr").onchange = (e) => { appState.cloudDraft.ocr_enabled = e.target.checked; };
      byId("btn-save-cloud").onclick = async () => {
        appState.msg.cloud = null;
        try {
          const res = await api("/api/cloud/config", { body: appState.cloudDraft });
          appState.data.cloud = res.cloud;
          syncCloudDraft(appState.data);
          appState.msg.cloud = { kind: "ok", text: t("savedOk") };
        } catch (err) {
          appState.msg.cloud = { kind: "err", text: err.message };
        }
        render();
      };

      document.querySelectorAll("[data-select-model]").forEach((el) => {
        el.onclick = async () => {
          if (appState.data.tasks?.model?.running) return;
          const m = el.getAttribute("data-select-model");
          appState.customModel = m;
          try {
            const res = await api("/api/models/select", { body: { model: m } });
            appState.data.models = res.models;
            appState.msg.models = null;
          } catch (err) {
            appState.msg.models = { kind: "err", text: err.message };
          }
          render();
        };
      });
      byId("inp-local-model").oninput = (e) => { appState.customModel = e.target.value; };
      byId("btn-select-model").onclick = async () => {
        try {
          const res = await api("/api/models/select", { body: { model: appState.customModel } });
          appState.data.models = res.models;
          appState.msg.models = { kind: "ok", text: t("savedOk") };
        } catch (err) {
          appState.msg.models = { kind: "err", text: err.message };
        }
        render();
      };

      const pollModel = async () => {
        const res = await api("/api/models/download/status");
        appState.data.tasks.model = res.task;
        appState.data.models = res.models;
        if (res.task && res.task.running) {
          render();
          setTimeout(pollModel, 1500);
        } else {
          appState.msg.models = res.task && res.task.ok
            ? { kind: "ok", text: t("savedOk") }
            : { kind: "err", text: t("asrInstallFailed") };
          render();
        }
      };
      for (const [id, endpoint] of [["btn-enable-asr", "setup"], ["btn-download-model", "download"]]) {
        const button = byId(id);
        if (!button) continue;
        button.onclick = async () => {
          button.disabled = true;
          appState.msg.models = null;
          try {
            await api("/api/models/" + endpoint, { body: { model: appState.data.models?.asr?.selected } });
            await pollModel();
          } catch (err) {
            appState.msg.models = { kind: "err", text: t("asrInstallFailed") };
            render();
          }
        };
      }
      const removeModel = async (endpoint, body, confirmMessage) => {
        if (!window.confirm(t(confirmMessage))) return;
        try {
          const res = await api("/api/models/" + endpoint, { body });
          appState.data.models = res.models;
          appState.msg.models = { kind: "ok", text: t("savedOk") };
        } catch (err) {
          appState.msg.models = { kind: "err", text: err.message };
        }
        render();
      };
      byId("btn-uninstall-model").onclick = () => removeModel("uninstall", { model: appState.data.models?.asr?.selected }, "confirmUninstall");
      document.querySelectorAll("[data-uninstall-model]").forEach((button) => {
        button.onclick = () => removeModel("uninstall", { model: button.dataset.uninstallModel }, "confirmUninstall");
      });
      const resetOcr = byId("btn-reset-custom-ocr");
      if (resetOcr) resetOcr.onclick = () => removeModel("uninstall-ocr", {}, "confirmResetCustomOcr");

      const pollBili = async (key) => {
        if (appState.biliKey !== key) return;
        try {
          const res = await api("/api/bili/poll?key=" + encodeURIComponent(key));
          if (res.saved) {
            appState.data.bilibili = res.bilibili || { logged_in: true, uid: res.uid };
            appState.biliQr = null;
            appState.biliKey = "";
            appState.msg.accounts = { kind: "ok", text: t("loggedIn") };
            render();
            return;
          }
          if (res.state === "expired") {
            appState.biliQr = null;
            appState.biliKey = "";
            appState.msg.accounts = { kind: "warn", text: t("qrExpired") };
            render();
            return;
          }
          setTimeout(() => pollBili(key), 2000);
        } catch (err) {
          appState.biliKey = "";
          appState.msg.accounts = { kind: "err", text: err.message };
          render();
        }
      };
      byId("btn-bili-start").onclick = async () => {
        appState.msg.accounts = null;
        try {
          const res = await api("/api/bili/start", { body: {} });
          appState.biliQr = res.qr_data_url;
          appState.biliKey = res.key;
          render();
          setTimeout(() => pollBili(res.key), 1500);
        } catch (err) {
          appState.msg.accounts = { kind: "err", text: err.message };
          render();
        }
      };
      byId("btn-bili-logout").onclick = async () => {
        if (!window.confirm(t("confirmLogout"))) return;
        const res = await api("/api/bili/logout", { body: {} });
        appState.data.bilibili = res.bilibili;
        appState.biliQr = null;
        render();
      };

      const pollDouyin = async () => {
        try {
          const res = await api("/api/douyin/status");
          appState.data.douyin = res.douyin;
          if (res.douyin?.task?.running) {
            render();
            setTimeout(pollDouyin, 2000);
            return;
          }
          const error = res.douyin?.task?.error;
          appState.msg.douyin = error ? { kind: "err", text: error } : null;
        } catch (err) {
          appState.msg.douyin = { kind: "err", text: err.message };
        }
        appState.busy.douyin = false;
        render();
      };
      byId("btn-dy-start").onclick = async () => {
        appState.busy.douyin = true;
        appState.msg.douyin = { key: "dyHint", kind: "warn" };
        render();
        try {
          await api("/api/douyin/start", { body: {} });
        } catch (err) {
          appState.busy.douyin = false;
          appState.msg.douyin = { kind: "err", text: err.message };
          render();
          return;
        }
        await pollDouyin();
      };
      byId("btn-dy-logout").onclick = async () => {
        if (!window.confirm(t("confirmLogout"))) return;
        const res = await api("/api/douyin/logout", { body: {} });
        appState.data.douyin = res.douyin;
        appState.msg.douyin = null;
        render();
      };

      byId("sel-search-platform").onchange = (e) => editPref("searchPlatform", e.target.value);
      byId("sel-hardsub-priority").onchange = (e) => editPref("hardsubPriority", e.target.value);
      byId("chk-dy-search").onchange = (e) => editPref("douyinSearch", e.target.checked);
      byId("chk-cache-expire").onchange = (e) => editPref("cacheExpire", e.target.checked);
      byId("inp-cache-days").oninput = (e) => editPref("cacheDays", Number(e.target.value || 7));
      byId("chk-cache-limit").onchange = (e) => editPref("cacheLimitEnabled", e.target.checked);
      byId("inp-cache-gb").oninput = (e) => editPref("cacheLimitGb", Number(e.target.value || 20));
      byId("btn-save-prefs").onclick = async () => {
        if (appState.busy.prefs) return;
        appState.busy.prefs = true;
        const patch = Object.fromEntries([...appState.prefsDirty].map((key) => [key, appState.prefsDraft[key]]));
        try {
          const res = await api("/api/ui-settings", { method: "PATCH", body: patch });
          const pending = [...appState.prefsDirty]
            .filter((key) => patch[key] !== appState.prefsDraft[key])
            .map((key) => [key, appState.prefsDraft[key]]);
          appState.data.ui_settings = res.ui_settings;
          appState.data.cache = res.cache;
          syncPrefsDraft(appState.data);
          for (const [key, value] of pending) editPref(key, value);
          appState.msg.prefs = { kind: "ok", text: t("savedOk") };
        } catch (err) {
          appState.msg.prefs = { kind: "err", text: err.message };
        } finally {
          appState.busy.prefs = false;
        }
        render();
      };
      byId("btn-clean-cache").onclick = async () => {
        try {
          const res = await api("/api/cache/gc", { body: {} });
          appState.data.cache = res.cache;
          appState.msg.prefs = { kind: "ok", text: `${res.freed_human} (${res.released_count})` };
        } catch (err) {
          appState.msg.prefs = { kind: "err", text: err.message };
        }
        render();
      };

      byId("btn-copy-uvx").onclick = async () => {
        const text = JSON.stringify(appState.data.mcp_config.uvx, null, 2);
        byId("pre-mcp").textContent = text;
        try { await navigator.clipboard.writeText(text); } catch {}
      };
      byId("btn-copy-cli").onclick = async () => {
        const text = JSON.stringify(appState.data.mcp_config.cli, null, 2);
        byId("pre-mcp").textContent = text;
        try { await navigator.clipboard.writeText(text); } catch {}
      };
    }

    refreshState().then(() => {
      document.getElementById(window.location.hash.slice(1))?.scrollIntoView();
      if (appState.data.upgrade_task?.running) setTimeout(pollUpgrade, 1000);
      else if (!appState.busy.update) setTimeout(async () => {
        if (appState.busy.update || appState.busy.upgrade || appState.data.upgrade_task?.running) return;
        try {
          await refreshUpdate();
          render();
        } catch {}
      }, 3000);
    });
  </script>
</body>
</html>
"""
