"""
Project Libra — Opt-In Gemini Observer & Rescue Coach (`core/cloud_coach.py`)

Guardrails:
  1. Local-First Mandate: Never replaces local Ollama models. Invoked strictly on
     failure (`needs_help`, `loop_warning`, or 2nd planner timeout).
  2. Secret Hygiene: Reads Gemini API key from OS keyring -> `config.local.json` ->
     `GEMINI_API_KEY` env var. Never hardcodes or logs the key.
  3. Permanent Knowledge Distillation: When a coached task succeeds, distills a
     semantic playbook into `assets/vault/ubuntu_skills/` and/or a concise rule into
     `assets/LESSONS.md`. Strictly blocks raw `x,y` coordinates and CAPTCHA /
     "I'm not a robot" goals.
  4. Graceful Offline Fallback: Disabled by default (`cloud_coach.enabled: false`).
     Missing SDK, missing key, quota exhaustion, or network errors degrade cleanly
     to 100% local execution.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from core.config_manager import get_secret, load_merged_config

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_COACH_MODEL = "gemini-3.8-flash"
DEFAULT_COACH_BACKEND = "ai_studio"
DEFAULT_VERTEX_LOCATION = "global"
VERTEX_CLOUD_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
DEFAULT_KEYRING_SERVICE = "ProjectLibra"
DEFAULT_KEYRING_KEY = "gemini_api_key"
DEFAULT_MAX_CALLS_PER_JOB = 2
DEFAULT_TIMEOUT_SEC = 25.0

_PLACEHOLDER_PREFIXES = ("YOUR_", "REPLACE_", "REDACTED", "CHANGEME", "DUMMY", "EXAMPLE")

_CAPTCHA_BLOCK_RE = re.compile(
    r"\b(?:"
    r"captcha|recaptcha|hcaptcha|turnstile|altcha|"
    r"i['’]?m\s+not\s+a\s+robot|i\s+am\s+not\s+a\s+robot|im\s+not\s+a\s+robot|"
    r"not\s+a\s+robot|verify\s+you\s+are\s+human|are\s+you\s+human|"
    r"human\s+verification|bot\s+check|cloudflare\s+challenge"
    r")\b",
    re.IGNORECASE,
)

_RAW_COORD_PATTERNS = (
    re.compile(r"@\s*\(\s*\d{1,5}\s*,\s*\d{1,5}\s*\)"),
    re.compile(r"\(\s*x\s*[:=]\s*\d{1,5}\s*,\s*y\s*[:=]\s*\d{1,5}\s*\)", re.IGNORECASE),
    re.compile(r"\b[xy]\d?\s*[:=]\s*\d{1,5}\b", re.IGNORECASE),
    re.compile(r"\(\s*\d{2,5}\s*,\s*\d{2,5}\s*\)"),
    re.compile(r"\b\d{2,5}\s*,\s*\d{2,5}\s*(?:px|pixels?)\b", re.IGNORECASE),
)

_SENSITIVE_STEP_KEYS = frozenset({"text", "message", "password", "passcode", "secret", "token", "api_key"})


def _is_placeholder_secret(val: Any) -> bool:
    if not isinstance(val, str):
        return True
    s = val.strip()
    if not s:
        return True
    up = s.upper()
    return any(up.startswith(p) for p in _PLACEHOLDER_PREFIXES)


def _slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")
    return (slug[:max_len].strip("_")) or "ubuntu_skill"


def contains_captcha_content(text: Any) -> bool:
    """Returns True if `text` references CAPTCHA / anti-bot / 'I'm not a robot' flows."""
    if not text:
        return False
    return bool(_CAPTCHA_BLOCK_RE.search(str(text)))


def sanitize_semantic_text(text: Any) -> str:
    """Strips raw x,y pixel coordinates from text so only semantic instructions remain."""
    s = str(text or "").strip()
    if not s:
        return ""
    for pat in _RAW_COORD_PATTERNS:
        s = pat.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ,;:-")
    return s


@dataclass
class CoachHint:
    ok: bool
    hint: str = ""
    diagnosis: str = ""
    lesson_rule: str = ""
    playbook_steps: List[str] = field(default_factory=list)
    reason: str = ""
    model: str = ""
    trigger: str = ""


@dataclass
class DistillResult:
    written: bool
    playbook_path: str = ""
    lessons_path: str = ""
    blocked_reason: str = ""


def resolve_gemini_api_key(
    *,
    config: Optional[Dict[str, Any]] = None,
    project_root: Optional[str] = None,
    keyring_service: Optional[str] = None,
    keyring_key: Optional[str] = None,
) -> Optional[str]:
    """
    Resolves the Gemini API key with strict precedence:
      1. Windows / OS keyring (`ProjectLibra` / `gemini_api_key`)
      2. `config.local.json` (`cloud_coach.api_key` or `gemini_api_key`)
      3. `GEMINI_API_KEY` environment variable
    Never logs or echoes the resolved secret.
    """
    cfg = config if isinstance(config, dict) else {}
    cc_cfg = cfg.get("cloud_coach") if isinstance(cfg.get("cloud_coach"), dict) else {}
    svc = str(keyring_service or cc_cfg.get("keyring_service") or DEFAULT_KEYRING_SERVICE).strip()
    kname = str(keyring_key or cc_cfg.get("keyring_key") or DEFAULT_KEYRING_KEY).strip()

    # 1. OS keyring
    kr_val = get_secret(svc, kname)
    if not _is_placeholder_secret(kr_val):
        return str(kr_val).strip()

    # 2. config.local.json (prefer reading config.local.json directly; also check passed config)
    root = project_root or PROJECT_ROOT
    local_cfg_path = os.path.join(root, "config.local.json")
    local_cfg: Dict[str, Any] = {}
    if os.path.isfile(local_cfg_path):
        try:
            with open(local_cfg_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                local_cfg = loaded
        except Exception:
            local_cfg = {}

    for src in (local_cfg, cfg):
        if not isinstance(src, dict):
            continue
        src_cc = src.get("cloud_coach") if isinstance(src.get("cloud_coach"), dict) else {}
        for candidate in (src_cc.get("api_key"), src.get("gemini_api_key")):
            if not _is_placeholder_secret(candidate):
                return str(candidate).strip()

    # 3. GEMINI_API_KEY environment variable (process env, then Windows HKCU\Environment fallback)
    env_val = os.environ.get("GEMINI_API_KEY", "").strip()
    if not _is_placeholder_secret(env_val):
        return env_val
    if os.name == "nt" and "PYTEST_CURRENT_TEST" not in os.environ and os.environ.get("LIBRA_TEST_MODE") != "1":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg_key:
                reg_val, _ = winreg.QueryValueEx(reg_key, "GEMINI_API_KEY")
                if not _is_placeholder_secret(reg_val):
                    return str(reg_val).strip()
        except Exception:
            pass

    return None


class CloudCoach:
    """
    Optional Gemini Observer & Rescue Coach for Project Libra.
    Disabled by default unless `cloud_coach.enabled` is true in merged config.
    """

    def __init__(
        self,
        *,
        project_root: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
        vault_dir: Optional[str] = None,
        lessons_path: Optional[str] = None,
    ):
        self.project_root = project_root or PROJECT_ROOT
        self._explicit_config = config
        self._client_factory = client_factory
        self.vault_dir = vault_dir or os.path.join(self.project_root, "assets", "vault", "ubuntu_skills")
        self.lessons_path = lessons_path or os.path.join(self.project_root, "assets", "LESSONS.md")
        self._client: Optional[Any] = None
        self._client_key_fingerprint: Optional[Any] = None

    def _load_config(self) -> Dict[str, Any]:
        if isinstance(self._explicit_config, dict):
            return self._explicit_config
        try:
            return load_merged_config(project_root=self.project_root)
        except Exception:
            return {}

    def _coach_section(self) -> Dict[str, Any]:
        cfg = self._load_config()
        sec = cfg.get("cloud_coach")
        return sec if isinstance(sec, dict) else {}

    def is_enabled(self) -> bool:
        return bool(self._coach_section().get("enabled", False))

    @property
    def backend(self) -> str:
        raw = str(self._coach_section().get("backend") or "").strip().lower()
        if raw in ("vertexai", "vertex", "vertex_ai"):
            return "vertexai"
        return DEFAULT_COACH_BACKEND

    @property
    def project(self) -> str:
        return str(self._coach_section().get("project") or "").strip()

    @property
    def location(self) -> str:
        raw = str(self._coach_section().get("location") or "").strip()
        return raw or DEFAULT_VERTEX_LOCATION

    @property
    def credentials_path(self) -> str:
        raw = str(self._coach_section().get("credentials_path") or "").strip()
        if not raw:
            return ""
        if os.path.isabs(raw):
            return raw
        return os.path.abspath(os.path.join(self.project_root, raw))

    @property
    def model(self) -> str:
        raw = str(self._coach_section().get("model") or "").strip()
        return raw or DEFAULT_COACH_MODEL

    @property
    def max_calls_per_job(self) -> int:
        try:
            val = int(self._coach_section().get("max_calls_per_job", DEFAULT_MAX_CALLS_PER_JOB))
            return max(0, val)
        except (TypeError, ValueError):
            return DEFAULT_MAX_CALLS_PER_JOB

    @property
    def timeout_sec(self) -> float:
        try:
            val = float(self._coach_section().get("timeout_sec", DEFAULT_TIMEOUT_SEC))
            return max(1.0, val)
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT_SEC

    def _get_client(self, api_key: str) -> Optional[Any]:
        fp = ("ai_studio", hash(api_key))
        if self._client is not None and self._client_key_fingerprint == fp:
            return self._client
        if self._client_factory is not None:
            self._client = self._client_factory(api_key)
            self._client_key_fingerprint = fp
            return self._client
        try:
            from google import genai  # type: ignore
        except Exception as exc:
            logger.warning(f"[CloudCoach] google-genai SDK unavailable ({type(exc).__name__}); falling back to local.")
            return None
        try:
            self._client = genai.Client(api_key=api_key)
            self._client_key_fingerprint = fp
            return self._client
        except Exception as exc:
            logger.warning(f"[CloudCoach] Failed to initialize Gemini client ({type(exc).__name__}); falling back to local.")
            return None

    def _get_vertex_client(self) -> tuple[Optional[Any], str]:
        project = self.project
        location = self.location
        cred_path = self.credentials_path
        if not project:
            logger.warning("[CloudCoach] Vertex AI backend enabled, but cloud_coach.project is empty; staying offline.")
            return None, "missing_project"
        if not cred_path or not os.path.isfile(cred_path):
            logger.warning("[CloudCoach] Vertex AI credentials file missing; staying offline.")
            return None, "missing_credentials"

        fp = ("vertexai", project, location, cred_path)
        if self._client is not None and self._client_key_fingerprint == fp:
            return self._client, ""

        try:
            from google.oauth2 import service_account  # type: ignore

            creds = service_account.Credentials.from_service_account_file(
                cred_path,
                scopes=list(VERTEX_CLOUD_SCOPES),
            )
        except Exception as exc:
            logger.warning(f"[CloudCoach] Failed to load Vertex AI credentials ({type(exc).__name__}); falling back to local.")
            return None, "credentials_error"

        if self._client_factory is not None:
            self._client = self._client_factory(creds)
            self._client_key_fingerprint = fp
            return self._client, ""

        try:
            from google import genai  # type: ignore
        except Exception as exc:
            logger.warning(f"[CloudCoach] google-genai SDK unavailable ({type(exc).__name__}); falling back to local.")
            return None, "sdk_unavailable"

        try:
            self._client = genai.Client(
                vertexai=True,
                project=project,
                location=location,
                credentials=creds,
            )
            self._client_key_fingerprint = fp
            return self._client, ""
        except Exception as exc:
            logger.warning(f"[CloudCoach] Failed to initialize Vertex AI client ({type(exc).__name__}); falling back to local.")
            return None, "sdk_unavailable"

    @staticmethod
    def _compact_steps(recent_steps: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for s in (recent_steps or [])[-6:]:
            if not isinstance(s, dict):
                continue
            raw_args = s.get("args") if isinstance(s.get("args"), dict) else {}
            safe_args: Dict[str, Any] = {}
            for k, v in raw_args.items():
                k_low = str(k).lower()
                if k_low in _SENSITIVE_STEP_KEYS:
                    safe_args[k] = "[REDACTED]"
                elif k_low in ("x", "y", "x1", "y1", "x2", "y2"):
                    continue
                else:
                    safe_args[k] = v
            out.append(
                {
                    "step": s.get("step"),
                    "action": s.get("action"),
                    "status": s.get("status"),
                    "verification": s.get("verification", ""),
                    "target_label": s.get("target_label", ""),
                    "args": safe_args,
                    "thought": str(s.get("thought") or "")[:160],
                    "retry_reason": str(s.get("retry_reason") or "")[:160],
                    "plan_failure_reason": str(s.get("plan_failure_reason") or ""),
                }
            )
        return out

    @staticmethod
    def _decode_screenshot_part(screenshot_b64: str = "", screenshot_img: Any = None) -> Optional[Any]:
        raw_bytes: Optional[bytes] = None
        mime = "image/jpeg"
        if screenshot_b64:
            b64_clean = str(screenshot_b64).strip()
            if "," in b64_clean and b64_clean.lower().startswith("data:image"):
                header, b64_clean = b64_clean.split(",", 1)
                if "png" in header.lower():
                    mime = "image/png"
            try:
                raw_bytes = base64.b64decode(b64_clean)
                if raw_bytes.startswith(b"\x89PNG"):
                    mime = "image/png"
            except Exception:
                raw_bytes = None
        elif screenshot_img is not None and hasattr(screenshot_img, "save"):
            try:
                buf = io.BytesIO()
                screenshot_img.convert("RGB").save(buf, format="JPEG", quality=80)
                raw_bytes = buf.getvalue()
                mime = "image/jpeg"
            except Exception:
                raw_bytes = None

        if not raw_bytes:
            return None

        try:
            from google.genai import types  # type: ignore

            return types.Part.from_bytes(data=raw_bytes, mime_type=mime)
        except Exception:
            return {"mime_type": mime, "data": raw_bytes}

    @staticmethod
    def _parse_response_json(raw_text: str) -> Dict[str, Any]:
        txt = str(raw_text or "").strip()
        if not txt:
            return {}
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.DOTALL)
        if fence:
            txt = fence.group(1).strip()
        elif not txt.startswith("{"):
            brace = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            if brace:
                txt = brace.group(0)
        try:
            parsed = json.loads(txt)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        return {"hint": txt[:240]}

    def observe_and_coach(
        self,
        *,
        goal: str,
        trigger: str,
        screenshot_b64: str = "",
        screenshot_img: Any = None,
        active_window: str = "",
        recent_steps: Optional[List[Dict[str, Any]]] = None,
        failure_detail: str = "",
    ) -> CoachHint:
        """
        Inspects a failed/stuck local Ubuntu task and returns a concise corrective
        hint for the local Ollama planner. Never raises; returns `CoachHint(ok=False)`
        on any disabled/missing-key/quota/network condition.
        """
        if not self.is_enabled():
            return CoachHint(ok=False, reason="disabled", trigger=trigger)

        if contains_captcha_content(goal) or contains_captcha_content(failure_detail):
            logger.info("[CloudCoach] Skipped coaching for CAPTCHA/anti-bot flow.")
            return CoachHint(ok=False, reason="captcha_blocked", trigger=trigger)

        api_key: Optional[str] = None
        if self.backend == "vertexai":
            client, err_reason = self._get_vertex_client()
            if client is None:
                return CoachHint(ok=False, reason=err_reason or "sdk_unavailable", trigger=trigger)
        else:
            cfg = self._load_config()
            api_key = resolve_gemini_api_key(config=cfg, project_root=self.project_root)
            if not api_key:
                logger.warning("[CloudCoach] Enabled, but no Gemini API key found in keyring, config.local.json, or GEMINI_API_KEY; staying offline.")
                return CoachHint(ok=False, reason="missing_api_key", trigger=trigger)

            client = self._get_client(api_key)
            if client is None:
                return CoachHint(ok=False, reason="sdk_unavailable", trigger=trigger)

        model_name = self.model
        context_payload = {
            "goal": str(goal or "").strip(),
            "trigger": str(trigger or "").strip(),
            "active_window": str(active_window or "").strip(),
            "failure_detail": str(failure_detail or "")[:240],
            "recent_steps": self._compact_steps(recent_steps),
        }
        prompt = (
            "You are Project Libra's Rescue Coach observing a stuck local Ubuntu vision agent.\n"
            "Inspect the screenshot (if attached) and recent steps, diagnose why the local model got stuck, "
            "and return a concise, actionable semantic hint for the local model's next step.\n"
            "STRICT RULES:\n"
            "- NEVER include raw pixel x,y coordinates.\n"
            "- NEVER coach around CAPTCHAs, 'I'm not a robot', or human verification gates.\n"
            "- Keep `hint` under 30 words and `lesson_rule` under 25 words.\n"
            'Respond ONLY with valid JSON: '
            '{"diagnosis": "<short cause>", "hint": "<next semantic step for local model>", '
            '"lesson_rule": "<reusable general rule>", "playbook_steps": ["<semantic step 1>", "..."]}\n\n'
            f"Context:\n{json.dumps(context_payload, ensure_ascii=False)}"
        )

        contents: List[Any] = [prompt]
        img_part = self._decode_screenshot_part(screenshot_b64=screenshot_b64, screenshot_img=screenshot_img)
        if img_part is not None:
            contents.append(img_part)

        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
            )
            raw_text = str(getattr(response, "text", "") or "").strip()
            if not raw_text:
                return CoachHint(ok=False, reason="empty_response", model=model_name, trigger=trigger)

            parsed = self._parse_response_json(raw_text)
            hint = sanitize_semantic_text(parsed.get("hint") or "")
            diagnosis = sanitize_semantic_text(parsed.get("diagnosis") or "")
            lesson_rule = sanitize_semantic_text(parsed.get("lesson_rule") or "")
            raw_steps = parsed.get("playbook_steps")
            playbook_steps: List[str] = []
            if isinstance(raw_steps, list):
                for item in raw_steps[:6]:
                    clean_step = sanitize_semantic_text(item)
                    if clean_step and not contains_captcha_content(clean_step):
                        playbook_steps.append(clean_step)

            if not hint or contains_captcha_content(hint) or contains_captcha_content(diagnosis):
                return CoachHint(ok=False, reason="blocked_or_empty_hint", model=model_name, trigger=trigger)

            return CoachHint(
                ok=True,
                hint=hint,
                diagnosis=diagnosis,
                lesson_rule=lesson_rule,
                playbook_steps=playbook_steps,
                model=model_name,
                trigger=trigger,
            )
        except Exception as exc:
            err_name = type(exc).__name__
            err_msg = str(exc)
            # Ensure API key can never leak into logs
            if api_key and api_key in err_msg:
                err_msg = err_msg.replace(api_key, "[REDACTED]")
            low = err_msg.lower()
            if "429" in low or "402" in low or "quota" in low or "resource_exhausted" in low or "payment required" in low:
                reason = "quota_exceeded"
            elif "401" in low or "403" in low or "permission" in low or "api key" in low:
                reason = "auth_error"
            elif "timeout" in low or "timed out" in low or "connection" in low or "network" in low:
                reason = "network_error"
            else:
                reason = f"api_error:{err_name}"
            logger.warning(f"[CloudCoach] Gemini request failed ({reason}); falling back to local execution.")
            return CoachHint(ok=False, reason=reason, model=model_name, trigger=trigger)

    def distill_success(
        self,
        *,
        goal: str,
        steps: Optional[List[Dict[str, Any]]] = None,
        coach_notes: Optional[List[Dict[str, Any]]] = None,
    ) -> DistillResult:
        """
        Distills a rescued, succeeded task into:
          - A semantic Markdown playbook in `assets/vault/ubuntu_skills/<slug>.md`
          - A concise rule in `assets/LESSONS.md`
        Strictly blocks CAPTCHA / 'I'm not a robot' flows and strips all raw x,y coordinates.
        """
        clean_goal = str(goal or "").strip()
        notes = [n for n in (coach_notes or []) if isinstance(n, dict)]

        # 1. Hard CAPTCHA block across goal, notes, and step labels
        check_blobs = [clean_goal]
        for n in notes:
            check_blobs.extend([
                str(n.get("diagnosis") or ""),
                str(n.get("hint") or ""),
                str(n.get("lesson_rule") or ""),
                " ".join(str(x) for x in (n.get("playbook_steps") or [])),
            ])
        for s in (steps or []):
            if isinstance(s, dict):
                check_blobs.append(str(s.get("target_label") or ""))
                check_blobs.append(str(s.get("thought") or ""))
        if any(contains_captcha_content(blob) for blob in check_blobs):
            logger.info("[CloudCoach] Blocked distillation for CAPTCHA/anti-bot content.")
            return DistillResult(written=False, blocked_reason="captcha_blocked")

        # 2. Collect semantic playbook steps (coordinate-free)
        semantic_steps: List[str] = []
        for n in notes:
            for raw_st in (n.get("playbook_steps") or []):
                cleaned = sanitize_semantic_text(raw_st)
                if cleaned and cleaned not in semantic_steps:
                    semantic_steps.append(cleaned)

        if not semantic_steps:
            for s in (steps or []):
                if not isinstance(s, dict):
                    continue
                act = str(s.get("action") or "").strip().lower()
                if act in ("done", "wait", "needs_help", "observe", "replan") or s.get("status") != "success":
                    continue
                label = sanitize_semantic_text(s.get("target_label") or "")
                args = s.get("args") if isinstance(s.get("args"), dict) else {}
                if act in ("click", "click_mark", "double_click", "right_click", "hover"):
                    if not label:
                        continue  # Reject raw-coordinate-only clicks without semantic label
                    desc = f"{'click' if act == 'click_mark' else act} element '{label}'"
                elif act == "launch_app":
                    app = sanitize_semantic_text(args.get("app") or "")
                    desc = f"launch app '{app}'" if app else "launch target app"
                elif act == "open_url":
                    url = sanitize_semantic_text(args.get("url") or "")
                    desc = f"open URL '{url}'" if url else "open target URL"
                elif act in ("type_text", "paste_text"):
                    field_lbl = label or sanitize_semantic_text(args.get("target_field") or "active input field")
                    desc = f"enter text into '{field_lbl}'"
                elif act == "press_key":
                    key = sanitize_semantic_text(args.get("key") or "")
                    desc = f"press key '{key}'" if key else "press key"
                elif act == "hotkey":
                    keys = args.get("keys") or []
                    kstr = "+".join(str(k) for k in keys) if isinstance(keys, (list, tuple)) else str(keys)
                    desc = f"press hotkey '{sanitize_semantic_text(kstr)}'"
                else:
                    desc = sanitize_semantic_text(f"{act} {label}".strip())
                desc = sanitize_semantic_text(desc)
                if desc and desc not in semantic_steps:
                    semantic_steps.append(desc)

        playbook_path = ""
        if clean_goal and semantic_steps:
            playbook_path = self._write_playbook(clean_goal, semantic_steps, notes)

        # 3. Append concise deduplicated rule to LESSONS.md
        lesson_rule = ""
        avoid_txt = ""
        for n in reversed(notes):
            if n.get("lesson_rule"):
                lesson_rule = sanitize_semantic_text(n["lesson_rule"])
            elif n.get("hint") and not lesson_rule:
                lesson_rule = sanitize_semantic_text(n["hint"])
            if n.get("diagnosis") and not avoid_txt:
                avoid_txt = sanitize_semantic_text(n["diagnosis"])

        lessons_written_path = ""
        if clean_goal and lesson_rule:
            lessons_written_path = self._append_lesson(clean_goal, avoid_txt or "local planner stall", lesson_rule)

        return DistillResult(
            written=bool(playbook_path or lessons_written_path),
            playbook_path=playbook_path,
            lessons_path=lessons_written_path,
        )

    def _write_playbook(
        self,
        goal: str,
        semantic_steps: List[str],
        notes: List[Dict[str, Any]],
    ) -> str:
        os.makedirs(self.vault_dir, exist_ok=True)
        slug = _slugify(goal)
        target_path = os.path.join(self.vault_dir, f"{slug}.md")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")

        lines = [
            f"# {goal}",
            "",
            f"- **Source:** cloud_coach_distilled ({ts})",
            "- **Coordinate Policy:** semantic-only (no raw x,y pixels)",
            "",
            "## Semantic Steps",
        ]
        for idx, step in enumerate(semantic_steps[:10], start=1):
            lines.append(f"{idx}. {step}")

        lessons = [
            sanitize_semantic_text(n.get("lesson_rule") or n.get("hint") or "")
            for n in notes
            if (n.get("lesson_rule") or n.get("hint"))
        ]
        if lessons:
            lines.extend(["", "## Recovery Lessons"])
            for item in dict.fromkeys(lessons):
                lines.append(f"- {item}")

        content = "\n".join(lines).strip() + "\n"
        fd, tmp_path = tempfile.mkstemp(prefix=".coach_", suffix=".md", dir=self.vault_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp_path, target_path)
            return target_path
        except Exception as exc:
            logger.warning(f"[CloudCoach] Failed to write playbook: {exc}")
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            return ""

    def _append_lesson(self, trigger_goal: str, avoid: str, corrected_action: str) -> str:
        parent = os.path.dirname(os.path.abspath(self.lessons_path))
        if parent:
            os.makedirs(parent, exist_ok=True)

        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        clean_trigger = sanitize_semantic_text(trigger_goal)
        clean_avoid = sanitize_semantic_text(avoid)
        clean_action = sanitize_semantic_text(corrected_action)
        dedup_key = f"- **Trigger**: `{clean_trigger}` | **Avoid**: `{clean_avoid}` | **Corrected Action**: `{clean_action}`"
        entry_line = f"{dedup_key} ({ts})\n"

        try:
            existing = ""
            if os.path.isfile(self.lessons_path):
                with open(self.lessons_path, "r", encoding="utf-8") as fh:
                    existing = fh.read()
            if dedup_key in existing:
                return self.lessons_path
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            with open(self.lessons_path, "a", encoding="utf-8") as fh:
                fh.write(prefix + entry_line)
            return self.lessons_path
        except Exception as exc:
            logger.warning(f"[CloudCoach] Failed to append lesson: {exc}")
            return ""
