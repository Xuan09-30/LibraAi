"""
Ubuntu Learned UI Skill Memory (`tools/ubuntu_skill_memory.py`)

Stores, retrieves, updates, and exports UI interaction playbooks learned by the
Ubuntu Autonomous Agent (`DISPLAY=:1`) through trial-and-error execution, Train
Mode practice, Pause/Resume owner steering, and Take Over demonstrations.

Backed by:
  1. SQLite `ubuntu_skills` table inside Libra's memory database (respecting
     `LIBRA_MEMORY_DB` / `SemanticMemory.db_path`).
  2. Atomic Markdown playbooks in `<vault_dir>/ubuntu_skills/<slug>.md`
     (respecting `LIBRA_VAULT_DIR` / `SemanticMemory.vault_dir`).
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, Union


_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "browse",
        "by",
        "can",
        "check",
        "click",
        "close",
        "do",
        "find",
        "for",
        "from",
        "go",
        "her",
        "his",
        "hover",
        "how",
        "i",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "launch",
        "learn",
        "me",
        "message",
        "messages",
        "move",
        "my",
        "navigate",
        "of",
        "on",
        "onto",
        "open",
        "or",
        "play",
        "please",
        "practice",
        "press",
        "run",
        "scroll",
        "search",
        "send",
        "show",
        "start",
        "teach",
        "that",
        "the",
        "then",
        "this",
        "to",
        "train",
        "type",
        "ubuntu",
        "unread",
        "up",
        "use",
        "using",
        "visit",
        "wait",
        "watch",
        "with",
        "you",
        "your",
    }
)

_KNOWN_APPS = (
    "youtube",
    "chrome",
    "chromium",
    "firefox",
    "discord",
    "whatsapp",
    "telegram",
    "slack",
    "spotify",
    "vscode",
    "code",
    "terminal",
    "files",
    "nautilus",
    "libreoffice",
)

_KNOWN_DOMAINS = (
    "youtube.com",
    "google.com",
    "github.com",
    "web.whatsapp.com",
    "discord.com",
    "reddit.com",
    "gmail.com",
    "mail.google.com",
)


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _slugify(text: str, max_len: int = 64) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")
    if not cleaned:
        cleaned = "ubuntu_skill"
    return cleaned[:max_len].strip("_") or "ubuntu_skill"


def _tokenize(text: str) -> List[str]:
    words = re.findall(r"[a-z0-9][a-z0-9._-]{1,}", str(text or "").lower())
    out: List[str] = []
    seen = set()
    for w in words:
        w = w.strip("._-")
        if not w or w in _STOPWORDS or len(w) < 2:
            continue
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _infer_app_and_domain(goal: str, steps: List[Dict[str, Any]]) -> Tuple[str, str]:
    blob_parts = [str(goal or "").lower()]
    for st in steps or []:
        if not isinstance(st, dict):
            continue
        args = st.get("args") if isinstance(st.get("args"), dict) else {}
        blob_parts.append(str(args.get("app") or "").lower())
        blob_parts.append(str(args.get("url") or "").lower())
        blob_parts.append(str(args.get("title") or "").lower())
        blob_parts.append(str(st.get("target_label") or "").lower())
    blob = " ".join(blob_parts)

    domain = ""
    m_dom = re.search(r"https?://(?:www\.)?([a-z0-9.-]+\.[a-z]{2,})", blob)
    if m_dom:
        domain = m_dom.group(1)
    if not domain:
        for kd in _KNOWN_DOMAINS:
            if kd in blob:
                domain = kd
                break

    app = ""
    for st in steps or []:
        if isinstance(st, dict) and str(st.get("action") or "").lower() == "launch_app":
            args = st.get("args") if isinstance(st.get("args"), dict) else {}
            cand = str(args.get("app") or "").strip().lower()
            if cand:
                app = cand
                break
    if not app:
        for ka in _KNOWN_APPS:
            if re.search(rf"\b{re.escape(ka)}\b", blob):
                app = ka
                break
    if not app and domain:
        app = domain.split(".")[0]
    return app, domain


_POSITIONAL_ARG_KEYS = frozenset({"mark_id", "x", "y", "x1", "y1", "x2", "y2"})
_SENSITIVE_SKILL_KEYS = frozenset({
    "password", "passwd", "passcode", "secret", "token", "api_key", "private_key", "credential", "otp", "totp",
})
_CREDENTIAL_SKILL_RE = re.compile(
    r"\b(?:password|passwd|passcode|credential|secret|api[_\s-]?key|private[_\s-]?key|auth[_\s-]?token|totp|otp)\b",
    re.IGNORECASE,
)


def _sanitize_steps_for_storage(steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    sanitized: List[Dict[str, Any]] = []
    for idx, step in enumerate(steps or [], start=1):
        if not isinstance(step, dict):
            continue
        raw_action = str(step.get("action") or "").strip()
        if not raw_action:
            continue
        raw_args = step.get("args") if isinstance(step.get("args"), dict) else {}
        is_cred_step = bool(
            _CREDENTIAL_SKILL_RE.search(
                f"{step.get('thought', '')} {step.get('target_label', '')} {raw_args.get('target_field', '')}"
            )
            or str(step.get("plan_failure_reason") or "") == "password_prompt_detected"
        )
        clean_args: Dict[str, Any] = {}
        for k, v in raw_args.items():
            if k in _POSITIONAL_ARG_KEYS:
                continue
            k_low = str(k).strip().lower()
            if k_low in _SENSITIVE_SKILL_KEYS or (is_cred_step and k_low in ("text", "follow_text", "message")):
                clean_args[k] = "[REDACTED]" if v else ""
                continue
            # Never store giant base64 images or overly long secrets in skill playbooks
            if isinstance(v, str) and len(v) > 512:
                clean_args[k] = v[:512]
            elif isinstance(v, (str, int, float, bool)) or v is None:
                clean_args[k] = v
            elif isinstance(v, list):
                clean_args[k] = v[:12]
        entry: Dict[str, Any] = {
            "step": int(step.get("step") or idx),
            "action": raw_action,
            "args": clean_args,
        }
        target_label = step.get("target_label") if step.get("target_label") not in (None, "") else raw_args.get("target_label")
        element_type = (
            step.get("element_type")
            or step.get("target_type")
            or raw_args.get("element_type")
            or raw_args.get("target_type")
        )
        window_title = (
            step.get("window_title")
            or raw_args.get("window_title")
            or step.get("active_window")
        )
        semantic_fields = {
            "thought": step.get("thought"),
            "target_label": target_label,
            "element_type": element_type,
            "window_title": window_title,
            "verification": step.get("verification"),
            "note": step.get("note"),
        }
        for opt_key, val in semantic_fields.items():
            if val is not None and val != "":
                entry[opt_key] = val if not isinstance(val, str) else val[:280]
        sanitized.append(entry)
    return sanitized


def _dedup_strings(items: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    seen = set()
    for raw in items or []:
        s = str(raw or "").strip()
        if not s:
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


class UbuntuSkillMemory:
    """Persistent trial-and-error UI skill memory for Libra's Ubuntu desktop agent."""

    def __init__(
        self,
        memory: Any = None,
        db_path: Optional[str] = None,
        vault_dir: Optional[str] = None,
    ):
        self.memory = memory
        if db_path is not None:
            self.db_path = str(db_path)
        elif memory is not None and getattr(memory, "db_path", None):
            self.db_path = str(memory.db_path)
        else:
            self.db_path = os.environ.get("LIBRA_MEMORY_DB", "assets/libra_memory.db")

        if vault_dir is not None:
            self.vault_dir = str(vault_dir)
        elif memory is not None and getattr(memory, "vault_dir", None):
            self.vault_dir = str(memory.vault_dir)
        else:
            self.vault_dir = os.environ.get("LIBRA_VAULT_DIR", "assets/vault")

        self.skills_vault_dir = os.path.join(self.vault_dir, "ubuntu_skills")
        self._ensure_schema()

    def _get_conn(self) -> sqlite3.Connection:
        if self.memory is not None and hasattr(self.memory, "_get_connection"):
            return self.memory._get_connection()
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _close_conn(self, conn: sqlite3.Connection) -> None:
        if self.db_path != ":memory:":
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_schema(self) -> None:
        conn = self._get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ubuntu_skills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    goal_pattern TEXT NOT NULL,
                    keywords TEXT DEFAULT '[]',
                    target_app TEXT DEFAULT '',
                    target_domain TEXT DEFAULT '',
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    post_condition_json TEXT DEFAULT '{}',
                    failure_lessons_json TEXT DEFAULT '[]',
                    fallback_tips_json TEXT DEFAULT '[]',
                    success_count INTEGER DEFAULT 0,
                    fail_count INTEGER DEFAULT 0,
                    source TEXT DEFAULT 'autonomous',
                    pinned INTEGER DEFAULT 0,
                    markdown_path TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_ubuntu_skills_app_domain ON ubuntu_skills(target_app, target_domain)"
            )
            conn.commit()
        finally:
            self._close_conn(conn)

    def _row_to_dict(self, row: Any) -> Dict[str, Any]:
        if isinstance(row, sqlite3.Row):
            d = dict(row)
        else:
            # Handle tuple rows if connection didn't set row_factory
            cols = [
                "id",
                "slug",
                "title",
                "goal_pattern",
                "keywords",
                "target_app",
                "target_domain",
                "steps_json",
                "post_condition_json",
                "failure_lessons_json",
                "fallback_tips_json",
                "success_count",
                "fail_count",
                "source",
                "pinned",
                "markdown_path",
                "created_at",
                "updated_at",
                "last_used_at",
            ]
            d = dict(zip(cols, row))

        def _loads(raw: Any, default: Any) -> Any:
            if isinstance(raw, (list, dict)):
                return raw
            try:
                return json.loads(raw) if raw else default
            except Exception:
                return default

        return {
            "id": int(d.get("id") or 0),
            "slug": str(d.get("slug") or ""),
            "title": str(d.get("title") or ""),
            "goal_pattern": str(d.get("goal_pattern") or ""),
            "keywords": _loads(d.get("keywords"), []),
            "target_app": str(d.get("target_app") or ""),
            "target_domain": str(d.get("target_domain") or ""),
            "steps": _loads(d.get("steps_json"), []),
            "post_condition": _loads(d.get("post_condition_json"), {}),
            "failure_lessons": _loads(d.get("failure_lessons_json"), []),
            "fallback_tips": _loads(d.get("fallback_tips_json"), []),
            "success_count": int(d.get("success_count") or 0),
            "fail_count": int(d.get("fail_count") or 0),
            "source": str(d.get("source") or "autonomous"),
            "pinned": bool(d.get("pinned")),
            "markdown_path": str(d.get("markdown_path") or ""),
            "created_at": str(d.get("created_at") or ""),
            "updated_at": str(d.get("updated_at") or ""),
            "last_used_at": d.get("last_used_at"),
        }

    def _sync_markdown(self, skill: Dict[str, Any]) -> str:
        slug = _slugify(skill.get("slug") or skill.get("title") or skill.get("goal_pattern") or "ubuntu_skill")
        os.makedirs(self.skills_vault_dir, exist_ok=True)
        md_path = os.path.join(self.skills_vault_dir, f"{slug}.md")

        lines = [
            "---",
            f"slug: {slug}",
            f"title: {json.dumps(skill.get('title') or slug)}",
            f"target_app: {json.dumps(skill.get('target_app') or '')}",
            f"target_domain: {json.dumps(skill.get('target_domain') or '')}",
            f"source: {json.dumps(skill.get('source') or 'autonomous')}",
            f"pinned: {'true' if skill.get('pinned') else 'false'}",
            f"success_count: {int(skill.get('success_count') or 0)}",
            f"fail_count: {int(skill.get('fail_count') or 0)}",
            f"keywords: {json.dumps(skill.get('keywords') or [])}",
            "---",
            "",
            f"# {skill.get('title') or slug}",
            "",
            f"**Goal Pattern:** {skill.get('goal_pattern') or ''}",
            "",
            "## Learned Steps",
        ]
        steps = skill.get("steps") or []
        if steps:
            for idx, st in enumerate(steps, start=1):
                action = st.get("action", "?")
                args = json.dumps(st.get("args") or {}, ensure_ascii=False)
                label = st.get("target_label") or ""
                etype = st.get("element_type") or ""
                wtitle = st.get("window_title") or ""
                meta_parts = [p for p in (label, etype, f"in {wtitle}" if wtitle else "") if p]
                suffix = f" ({' | '.join(meta_parts)})" if meta_parts else ""
                lines.append(f"{idx}. `{action}` `{args}`{suffix}")
        else:
            lines.append("- _(No steps recorded yet)_")

        lessons = skill.get("failure_lessons") or []
        lines.extend(["", "## Failure Lessons (What To Avoid)"])
        if lessons:
            for item in lessons:
                lines.append(f"- {item}")
        else:
            lines.append("- None recorded.")

        tips = skill.get("fallback_tips") or []
        lines.extend(["", "## Fallback & Owner Steering Tips"])
        if tips:
            for tip in tips:
                lines.append(f"- {tip}")
        else:
            lines.append("- None recorded.")

        post_cond = skill.get("post_condition") or {}
        if post_cond:
            lines.extend(["", "## Expected Post-Condition", f"```json\n{json.dumps(post_cond, indent=2)}\n```"])

        content = "\n".join(lines).rstrip() + "\n"
        fd, tmp_path = tempfile.mkstemp(prefix=f".{slug}.", suffix=".tmp", dir=self.skills_vault_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp_path, md_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
        return md_path

    def save_skill(
        self,
        goal: str,
        steps: List[Dict[str, Any]],
        *,
        title: Optional[str] = None,
        slug: Optional[str] = None,
        keywords: Optional[List[str]] = None,
        target_app: str = "",
        target_domain: str = "",
        failure_lessons: Optional[List[str]] = None,
        fallback_tips: Optional[List[str]] = None,
        post_condition: Optional[Dict[str, Any]] = None,
        source: str = "autonomous",
        success: Optional[bool] = True,
        pinned: bool = False,
    ) -> Dict[str, Any]:
        goal_clean = str(goal or "").strip() or "Ubuntu UI workflow"
        title_clean = str(title or goal_clean[:72]).strip()
        slug_clean = _slugify(slug or title_clean or goal_clean)
        clean_steps = _sanitize_steps_for_storage(steps)
        inferred_app, inferred_domain = _infer_app_and_domain(goal_clean, clean_steps)
        app_final = str(target_app or inferred_app).strip().lower()
        domain_final = str(target_domain or inferred_domain).strip().lower()

        auto_kw = _tokenize(f"{title_clean} {goal_clean} {app_final} {domain_final}")
        merged_kw = _dedup_strings((keywords or []) + auto_kw)[:24]
        clean_failures = _dedup_strings(failure_lessons)
        clean_tips = _dedup_strings(fallback_tips)
        post_cond_dict = dict(post_condition or {})
        now_str = _utc_now_str()

        conn = self._get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM ubuntu_skills WHERE slug = ?", (slug_clean,))
            existing_row = cur.fetchone()
            if existing_row is not None:
                existing = self._row_to_dict(existing_row)
                merged_kw = _dedup_strings(existing.get("keywords", []) + merged_kw)[:24]
                clean_failures = _dedup_strings(existing.get("failure_lessons", []) + clean_failures)
                clean_tips = _dedup_strings(existing.get("fallback_tips", []) + clean_tips)
                steps_to_store = clean_steps if clean_steps else existing.get("steps", [])
                post_final = post_cond_dict or existing.get("post_condition", {})
                succ_cnt = int(existing.get("success_count") or 0) + (1 if success is True else 0)
                fail_cnt = int(existing.get("fail_count") or 0) + (1 if success is False else 0)
                pin_val = 1 if (pinned or existing.get("pinned")) else 0
                src_final = source or existing.get("source") or "autonomous"
                md_path = os.path.join(self.skills_vault_dir, f"{slug_clean}.md")
                cur.execute(
                    """
                    UPDATE ubuntu_skills
                    SET title = ?, goal_pattern = ?, keywords = ?, target_app = ?, target_domain = ?,
                        steps_json = ?, post_condition_json = ?, failure_lessons_json = ?,
                        fallback_tips_json = ?, success_count = ?, fail_count = ?,
                        source = ?, pinned = ?, markdown_path = ?, updated_at = ?, last_used_at = ?
                    WHERE slug = ?
                    """,
                    (
                        title_clean,
                        goal_clean,
                        json.dumps(merged_kw),
                        app_final or existing.get("target_app", ""),
                        domain_final or existing.get("target_domain", ""),
                        json.dumps(steps_to_store),
                        json.dumps(post_final),
                        json.dumps(clean_failures),
                        json.dumps(clean_tips),
                        succ_cnt,
                        fail_cnt,
                        src_final,
                        pin_val,
                        md_path,
                        now_str,
                        now_str,
                        slug_clean,
                    ),
                )
            else:
                md_path = os.path.join(self.skills_vault_dir, f"{slug_clean}.md")
                cur.execute(
                    """
                    INSERT INTO ubuntu_skills (
                        slug, title, goal_pattern, keywords, target_app, target_domain,
                        steps_json, post_condition_json, failure_lessons_json, fallback_tips_json,
                        success_count, fail_count, source, pinned, markdown_path,
                        created_at, updated_at, last_used_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slug_clean,
                        title_clean,
                        goal_clean,
                        json.dumps(merged_kw),
                        app_final,
                        domain_final,
                        json.dumps(clean_steps),
                        json.dumps(post_cond_dict),
                        json.dumps(clean_failures),
                        json.dumps(clean_tips),
                        1 if success is True else 0,
                        1 if success is False else 0,
                        source or "autonomous",
                        1 if pinned else 0,
                        md_path,
                        now_str,
                        now_str,
                        now_str,
                    ),
                )
            conn.commit()
            cur.execute("SELECT * FROM ubuntu_skills WHERE slug = ?", (slug_clean,))
            saved = self._row_to_dict(cur.fetchone())
        finally:
            self._close_conn(conn)

        saved_md = self._sync_markdown(saved)
        if saved_md != saved.get("markdown_path"):
            conn2 = self._get_conn()
            try:
                conn2.execute("UPDATE ubuntu_skills SET markdown_path = ? WHERE slug = ?", (saved_md, slug_clean))
                conn2.commit()
            finally:
                self._close_conn(conn2)
            saved["markdown_path"] = saved_md
        return saved

    def retrieve_matching_skills(self, goal_text: str, limit: int = 3) -> List[Dict[str, Any]]:
        query = str(goal_text or "").strip().lower()
        q_tokens = set(_tokenize(query))
        q_apps = {a for a in _KNOWN_APPS if re.search(rf"\b{re.escape(a)}\b", query)}
        all_skills = self.list_skills()
        if not all_skills:
            return []
        if not query:
            return all_skills[: max(1, int(limit))]

        scored: List[Tuple[float, Dict[str, Any]]] = []
        for sk in all_skills:
            score = 0.0
            app = str(sk.get("target_app") or "").lower()
            domain = str(sk.get("target_domain") or "").lower()
            title = str(sk.get("title") or "").lower()
            goal_pat = str(sk.get("goal_pattern") or "").lower()
            kw_set = {
                str(k).lower()
                for k in (sk.get("keywords") or [])
                if str(k).strip() and str(k).lower() not in _STOPWORDS
            }
            skill_tokens = kw_set | set(_tokenize(f"{title} {goal_pat} {app} {domain}"))

            if app and re.search(rf"\b{re.escape(app)}\b", query):
                score += 3.0
            if domain and domain in query:
                score += 3.5

            overlap = q_tokens & skill_tokens
            if q_apps and app and app not in q_apps and not (domain and domain in query) and len(overlap) < 2:
                continue

            if overlap:
                score += min(4.5, 1.3 * len(overlap))

            ratio = difflib.SequenceMatcher(None, query, goal_pat).ratio()
            score += 2.0 * ratio

            # Require meaningful semantic relevance (token/app/domain match or strong fuzzy hit)
            if not overlap and not (app and app in query) and not (domain and domain in query) and ratio < 0.62:
                continue

            succ = int(sk.get("success_count") or 0)
            fail = int(sk.get("fail_count") or 0)
            score += min(1.5, 0.3 * succ - 0.1 * fail)
            if sk.get("pinned"):
                score += 0.75

            if score >= 1.2:
                enriched = dict(sk)
                enriched["score"] = round(score, 3)
                scored.append((score, enriched))

        scored.sort(key=lambda item: (item[0], 1 if item[1].get("pinned") else 0, item[1].get("success_count", 0)), reverse=True)
        return [item[1] for item in scored[: max(1, int(limit))]]

    def record_attempt(
        self,
        slug: str,
        success: Optional[bool] = True,
        *,
        failure_lessons: Optional[List[str]] = None,
        fallback_tips: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        slug_clean = _slugify(slug)
        conn = self._get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM ubuntu_skills WHERE slug = ?", (slug_clean,))
            row = cur.fetchone()
            if row is None:
                return None
            existing = self._row_to_dict(row)
            merged_failures = _dedup_strings(existing.get("failure_lessons", []) + (failure_lessons or []))
            merged_tips = _dedup_strings(existing.get("fallback_tips", []) + (fallback_tips or []))
            succ_cnt = int(existing.get("success_count") or 0) + (1 if success is True else 0)
            fail_cnt = int(existing.get("fail_count") or 0) + (1 if success is False else 0)
            now_str = _utc_now_str()
            cur.execute(
                """
                UPDATE ubuntu_skills
                SET success_count = ?, fail_count = ?, failure_lessons_json = ?,
                    fallback_tips_json = ?, updated_at = ?, last_used_at = ?
                WHERE slug = ?
                """,
                (
                    succ_cnt,
                    fail_cnt,
                    json.dumps(merged_failures),
                    json.dumps(merged_tips),
                    now_str,
                    now_str,
                    slug_clean,
                ),
            )
            conn.commit()
            cur.execute("SELECT * FROM ubuntu_skills WHERE slug = ?", (slug_clean,))
            updated = self._row_to_dict(cur.fetchone())
        finally:
            self._close_conn(conn)
        self._sync_markdown(updated)
        return updated

    def record_steering_lesson(
        self,
        goal_text: str,
        steering_note: str,
        *,
        step_context: Optional[Dict[str, Any]] = None,
        slug: Optional[str] = None,
    ) -> Dict[str, Any]:
        note_clean = str(steering_note or "").strip()
        if not note_clean:
            note_clean = "Owner provided live steering guidance."
        ctx_desc = ""
        if isinstance(step_context, dict) and step_context:
            act = step_context.get("action") or ""
            lbl = step_context.get("target_label") or ""
            ctx_desc = f" (during {act} {lbl})".strip()
        tip_entry = f"Owner steering{(' ' + ctx_desc) if ctx_desc else ''}: {note_clean}"

        target_skill: Optional[Dict[str, Any]] = None
        if slug:
            target_skill = self.get_skill(slug)
        if target_skill is None:
            matches = self.retrieve_matching_skills(goal_text, limit=1)
            if matches:
                target_skill = matches[0]

        if target_skill is not None:
            updated = self.record_attempt(
                target_skill["slug"],
                success=None,
                fallback_tips=[tip_entry],
            )
            if updated is not None:
                return updated

        return self.save_skill(
            goal=goal_text,
            steps=[step_context] if isinstance(step_context, dict) and step_context.get("action") else [],
            slug=slug,
            fallback_tips=[tip_entry],
            source="steering",
            success=None,
        )

    def record_takeover_lesson(
        self,
        goal_text: str,
        before_summary: str,
        after_summary: str,
        owner_note: str = "",
        *,
        slug: Optional[str] = None,
    ) -> Dict[str, Any]:
        before_c = str(before_summary or "").strip()
        after_c = str(after_summary or "").strip()
        note_c = str(owner_note or "").strip()

        parts = ["Owner demonstrated manual takeover"]
        if before_c or after_c:
            parts.append(f"[{before_c or 'before'} -> {after_c or 'after'}]")
        if note_c:
            parts.append(f": {note_c}")
        tip_entry = " ".join(parts).strip()

        target_skill: Optional[Dict[str, Any]] = None
        if slug:
            target_skill = self.get_skill(slug)
        if target_skill is None:
            matches = self.retrieve_matching_skills(goal_text, limit=1)
            if matches:
                target_skill = matches[0]

        if target_skill is not None:
            updated = self.record_attempt(
                target_skill["slug"],
                success=None,
                fallback_tips=[tip_entry],
            )
            if updated is not None:
                return updated

        return self.save_skill(
            goal=goal_text,
            steps=[],
            slug=slug,
            fallback_tips=[tip_entry],
            source="takeover",
            success=None,
        )

    def list_skills(self, query: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM ubuntu_skills ORDER BY pinned DESC, success_count DESC, updated_at DESC, id DESC"
            )
            rows = cur.fetchall()
            items = [self._row_to_dict(r) for r in rows]
        finally:
            self._close_conn(conn)

        q = str(query or "").strip().lower()
        if not q:
            return items
        filtered: List[Dict[str, Any]] = []
        for sk in items:
            hay = " ".join(
                [
                    sk.get("slug", ""),
                    sk.get("title", ""),
                    sk.get("goal_pattern", ""),
                    sk.get("target_app", ""),
                    sk.get("target_domain", ""),
                    " ".join(sk.get("keywords") or []),
                ]
            ).lower()
            if q in hay:
                filtered.append(sk)
        return filtered

    def get_skill(self, slug_or_id: Union[str, int]) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            cur = conn.cursor()
            if isinstance(slug_or_id, int) or str(slug_or_id).strip().isdigit():
                cur.execute("SELECT * FROM ubuntu_skills WHERE id = ?", (int(slug_or_id),))
                row = cur.fetchone()
                if row is not None:
                    return self._row_to_dict(row)
            key = str(slug_or_id or "").strip()
            if not key:
                return None
            cur.execute("SELECT * FROM ubuntu_skills WHERE slug = ?", (_slugify(key),))
            row = cur.fetchone()
            if row is not None:
                return self._row_to_dict(row)
            cur.execute("SELECT * FROM ubuntu_skills WHERE LOWER(slug) = ? OR LOWER(title) = ?", (key.lower(), key.lower()))
            row = cur.fetchone()
            if row is not None:
                return self._row_to_dict(row)
            return None
        finally:
            self._close_conn(conn)

    def delete_skill(self, slug_or_id_or_query: Union[str, int]) -> Dict[str, Any]:
        target = self.get_skill(slug_or_id_or_query)
        if target is None and not isinstance(slug_or_id_or_query, int):
            matches = self.retrieve_matching_skills(str(slug_or_id_or_query or ""), limit=1)
            if matches:
                target = matches[0]
            else:
                listed = self.list_skills(str(slug_or_id_or_query or ""))
                if listed:
                    target = listed[0]

        if target is None:
            return {"deleted": False, "message": f"No learned skill matching '{slug_or_id_or_query}' was found."}

        conn = self._get_conn()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM ubuntu_skills WHERE id = ?", (int(target["id"]),))
            conn.commit()
        finally:
            self._close_conn(conn)

        md_path = target.get("markdown_path") or os.path.join(self.skills_vault_dir, f"{target['slug']}.md")
        try:
            if md_path and os.path.exists(md_path):
                os.unlink(md_path)
        except Exception:
            pass

        return {"deleted": True, "skill": target}

    def set_pinned(self, slug_or_id: Union[str, int], pinned: bool) -> Optional[Dict[str, Any]]:
        target = self.get_skill(slug_or_id)
        if target is None:
            return None
        now_str = _utc_now_str()
        conn = self._get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE ubuntu_skills SET pinned = ?, updated_at = ? WHERE id = ?",
                (1 if pinned else 0, now_str, int(target["id"])),
            )
            conn.commit()
            cur.execute("SELECT * FROM ubuntu_skills WHERE id = ?", (int(target["id"]),))
            updated = self._row_to_dict(cur.fetchone())
        finally:
            self._close_conn(conn)
        self._sync_markdown(updated)
        return updated
