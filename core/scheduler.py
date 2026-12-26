import json
import os
import re
import sys
import sqlite3
import time
import threading
import subprocess
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List
import pytz
import dateparser

from core.sqlite_pool import get_sqlite_pool


class ReminderEngine:
    """
    Timezone-aware Reminder, Timer & Alarm Engine with Native Windows 11 Action Center Toasts (v10.0).
    Handles natural language time parsing ('in 45 minutes', 'at 5 PM', '15 minute timer'),
    persistence in SQLite, missed reminder sweeps on startup, Windows 11 Action Center toast notifications,
    and a background daemon thread for triggering due events with Kokoro TTS announcements.
    """

    def __init__(
        self,
        db_filename: str = "assets/libra_memory.db",
        timezone_str: str = "Asia/Kuala_Lumpur",
    ):
        self.timezone_str = timezone_str
        self.tz = pytz.timezone(timezone_str)

        if db_filename == ":memory:":
            self.db_path = ":memory:"
            self._shared_conn = None
        else:
            project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            self.db_path = os.path.join(project_root, db_filename)
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            self._shared_conn = None

        self._watchdog_thread = None
        self._watchdog_running = False
        self.toast_history: List[Dict[str, Any]] = []

        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        if self.db_path == ":memory:":
            if self._shared_conn is None:
                conn = sqlite3.connect(":memory:", check_same_thread=False, timeout=15.0)
                try:
                    conn.execute("PRAGMA busy_timeout=5000;")
                    conn.execute("PRAGMA temp_store=MEMORY;")
                except Exception:
                    pass
                self._shared_conn = conn
            return self._shared_conn
        return get_sqlite_pool().get_connection(self.db_path)

    def _init_db(self):
        """Initializes the reminders table and idempotently migrates scheduled Ubuntu task columns."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task TEXT NOT NULL,
                trigger_epoch REAL NOT NULL,
                target_time_str TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                target_env TEXT DEFAULT 'local_reminder',
                payload_json TEXT DEFAULT '{}',
                recurrence TEXT DEFAULT '',
                last_job_id TEXT DEFAULT '',
                result_summary TEXT DEFAULT ''
            );
        """)
        existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(reminders)").fetchall()}
        additive_cols = {
            "target_env": "TEXT DEFAULT 'local_reminder'",
            "payload_json": "TEXT DEFAULT '{}'",
            "recurrence": "TEXT DEFAULT ''",
            "last_job_id": "TEXT DEFAULT ''",
            "result_summary": "TEXT DEFAULT ''",
        }
        for col_name, col_def in additive_cols.items():
            if col_name not in existing_cols:
                cursor.execute(f"ALTER TABLE reminders ADD COLUMN {col_name} {col_def}")
        conn.commit()
        if self.db_path != ":memory:":
            conn.close()

    def send_windows_toast(
        self,
        title: str,
        message: str,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Dispatches a native Windows 11 Action Center Toast Notification with sound
        using built-in WinRT ToastNotificationManager via headless PowerShell.
        Requires zero external paid dependencies or C++ compilation.
        """
        clean_title = (title or "Libra Reminder").replace("'", "").replace('"', "").strip()
        clean_msg = (message or "Your scheduled reminder is due.").replace("'", "").replace('"', "").strip()

        record = {
            "title": clean_title,
            "message": clean_msg,
            "timestamp": datetime.now(self.tz).isoformat(),
            "dry_run": dry_run,
        }
        self.toast_history.append(record)

        if dry_run or sys.platform != "win32":
            return {
                "status": "toast_sent",
                "mode": "dry_run",
                "title": clean_title,
                "message": clean_msg,
            }

        ps_script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
            "$template = '<toast><visual><binding template=\"ToastGeneric\">"
            f"<text>{clean_title}</text><text>{clean_msg}</text>"
            "</binding></visual><audio src=\"ms-winsoundevent:Notification.Reminder\"/></toast>'; "
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
            "$xml.LoadXml($template); "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($toast);"
        )

        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            return {
                "status": "toast_sent",
                "mode": "winrt_native",
                "title": clean_title,
                "message": clean_msg,
            }
        except Exception as e:
            print(f"[ReminderEngine Toast Warning]: {e}")
            return {
                "status": "toast_fallback",
                "error": str(e),
                "title": clean_title,
                "message": clean_msg,
            }

    @staticmethod
    def parse_reminder_request(prompt: str) -> Optional[Dict[str, str]]:
        """
        Extracts {'task': ..., 'time': ...} from natural language reminder/timer/alarm requests:
          - 'Remind me to take a break in 45 minutes'
          - 'Remind me in 15 minutes to check the oven'
          - 'Set a timer for 15 minutes' / 'Set a 10 minute timer for laundry'
          - 'Remind me at 5 PM to check the build'
          - 'Wake me up at 8 AM' / 'Set an alarm for 7:30 AM'
        """
        # Punctuation normalization: replace commas/semicolons with spaces
        q = (prompt or "").strip().rstrip(".?!")
        q_norm = re.sub(r"[,;]+", " ", q).strip()
        q_low = q_norm.lower()

        # Clean conversational prefixes: "okay now i want you to", "can you please", "hey libra"
        q_clean = re.sub(
            r"^(?:(?:okay|alright|hey\s+libra|libra|uhh|now|first|please|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|can\s+i(?:\s+please)?|could\s+i(?:\s+please)?|i\s+want\s+you\s+to|i\s+want\s+to|i\s+need\s+you\s+to|would\s+you(?:\s+please)?|i\s+want\s+a|let\'s\s+set|let\'s|i|we)\s+)+",
            "",
            q_low,
        ).strip()

        # Strip trailing conversational politeness / filler
        q_clean = re.sub(r"\s+(?:please|for\s+me|thanks|thank\s+you|again)[\.\?!]*$", "", q_clean, flags=re.IGNORECASE).strip()

        for target_str in [q_clean, q_low]:
            # 1. "Set [a/the] [duration] timer [for task / for me]"
            m_timer_alt = re.search(
                r"^(?:please\s+)?(?:set|start)\s+(?:a|the)?\s*([0-9]+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?))\s+timer(?:\s+(?:for|to)\s+(.+))?[\.\?!]*$",
                target_str,
            )
            if m_timer_alt:
                dur = m_timer_alt.group(1).strip()
                raw_task = (m_timer_alt.group(2) or "Timer").strip()
                task = "Timer" if raw_task.lower() in ["me", "for me", "us", "please", "again"] else raw_task
                return {"task": task, "time": f"in {dur}"}

            # 2. "Set [a/the] timer [for me] [for/to/of] [duration] [for/to task]" / "timer [duration]"
            m_timer = re.search(
                r"^(?:please\s+)?(?:(?:set|start)\s+(?:a|the)?\s*timer|timer)\s+(?:for\s+me\s+)?(?:for|to|of)?\s*([0-9]+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)(?:\s+and\s+[0-9]+\s*(?:seconds?|secs?|minutes?|mins?))?)(?:\s+(?:for|to)\s+(.+))?[\.\?!]*$",
                target_str,
            )
            if m_timer:
                dur = m_timer.group(1).strip()
                raw_task = (m_timer.group(2) or "Timer").strip()
                task = "Timer" if raw_task.lower() in ["me", "for me", "us", "please", "again"] else raw_task
                return {"task": task, "time": f"in {dur}"}

            # 3. "Set an alarm for [time]" / "Wake me up at/in [time]"
            m_alarm = re.search(
                r"^(?:please\s+)?(?:set\s+(?:an|the)?\s*alarm\s+for|wake\s+me\s+up\s+(?:at|in))\s+(.+)$",
                target_str,
            )
            if m_alarm:
                raw_t = m_alarm.group(1).strip()
                if re.match(r"^[0-9]+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)", raw_t):
                    raw_t = f"in {raw_t}"
                return {"task": "Alarm", "time": raw_t}

            # 4. "Remind me in [duration] to [task]"
            m_in_first = re.search(
                r"^(?:please\s+)?remind\s+me\s+in\s+([0-9]+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?))\s+(?:to\s+)?(.+)?$",
                target_str,
            )
            if m_in_first:
                dur = m_in_first.group(1).strip()
                task = (m_in_first.group(2) or "Reminder").strip()
                return {
                    "time": f"in {dur}",
                    "task": task,
                }

            # 5. "Remind me at [time] to [task]"
            m_at_first = re.search(
                r"^(?:please\s+)?remind\s+me\s+(?:at|on)\s+([0-9:apm\s]+?)\s+to\s+(.+)$",
                target_str,
            )
            if m_at_first:
                return {
                    "time": m_at_first.group(1).strip(),
                    "task": m_at_first.group(2).strip(),
                }

            # 6. "Remind me to [task] in [duration]"
            m_to_in = re.search(
                r"^(?:please\s+)?remind\s+me\s+to\s+(.+?)\s+in\s+([0-9]+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?))$",
                target_str,
            )
            if m_to_in:
                return {
                    "task": m_to_in.group(1).strip(),
                    "time": f"in {m_to_in.group(2).strip()}",
                }

            # 7. "Remind me to [task] at [time]"
            m_to_at = re.search(
                r"^(?:please\s+)?remind\s+me\s+to\s+(.+?)\s+at\s+([0-9:apm\s]+)$",
                target_str,
            )
            if m_to_at:
                return {
                    "task": m_to_at.group(1).strip(),
                    "time": m_to_at.group(2).strip(),
                }

            # 8. Generic "Remind me to [task]"
            m_generic = re.search(r"^(?:please\s+)?remind\s+me\s+to\s+(.+)$", target_str)
            if m_generic:
                return {
                    "task": m_generic.group(1).strip(),
                    "time": "in 1 hour",
                }

        return None

    def parse_target_time(self, natural_time_str: str) -> float | None:
        """
        Parses natural language time string into a Unix epoch timestamp (float).
        Settings enforce timezone-awareness ('Asia/Kuala_Lumpur') and prefer future dates.
        Rejects historical times (dt <= now).
        """
        if not natural_time_str or not str(natural_time_str).strip():
            return None

        raw = str(natural_time_str).strip()
        if raw.isdigit():
            raw = f"in {raw} minutes"
        elif re.match(r"^[0-9]+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)$", raw, re.IGNORECASE):
            raw = f"in {raw}"

        now = datetime.now(self.tz)

        # Fast-path relative duration parser ("in 45 minutes", "in 15 mins", "in 2 hours", "in 30 seconds")
        rel_match = re.match(
            r"^in\s+([0-9]+(?:\.[0-9]+)?)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)$",
            raw.strip(),
            re.IGNORECASE,
        )
        if rel_match:
            val = float(rel_match.group(1))
            unit = rel_match.group(2).lower()
            if unit.startswith("sec"):
                delta = timedelta(seconds=val)
            elif unit.startswith("min"):
                delta = timedelta(minutes=val)
            else:
                delta = timedelta(hours=val)
            return float((now + delta).timestamp())

        settings = {
            "TIMEZONE": self.timezone_str,
            "RETURN_AS_TIMEZONE_AWARE": True,
            "PREFER_DATES_FROM": "future",
            "RELATIVE_BASE": now.replace(tzinfo=None),
        }

        parsed = dateparser.parse(raw, settings=settings)
        if not parsed:
            return None

        # Ensure timezone localized
        if parsed.tzinfo is None:
            parsed = self.tz.localize(parsed)
        else:
            parsed = parsed.astimezone(self.tz)

        epoch = parsed.timestamp()
        if epoch <= now.timestamp():
            return None

        return float(epoch)

    def add_reminder(self, task: str, natural_time_str: str, show_toast: bool = False, dry_run: bool = False) -> dict:
        """
        Parses natural time string, writes row with status='pending',
        and returns scheduled confirmation details.
        """
        clean_task = (task or "Reminder").strip()
        epoch = self.parse_target_time(natural_time_str)

        if epoch is None:
            return {
                "success": False,
                "error": f"Could not parse valid future time from '{natural_time_str}'",
                "task": clean_task,
                "time_str": natural_time_str,
            }

        target_dt = datetime.fromtimestamp(epoch, tz=self.tz)
        formatted_target = target_dt.strftime("%Y-%m-%d %I:%M %p")
        short_time = target_dt.strftime("%I:%M %p").lstrip("0")

        reminder_id = 0
        if not dry_run:
            conn = self._get_connection()
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO reminders (task, trigger_epoch, target_time_str, status, created_at)
                VALUES (?, ?, ?, 'pending', ?)
                """,
                (clean_task, epoch, formatted_target, datetime.now(self.tz).isoformat()),
            )
            reminder_id = cursor.lastrowid
            conn.commit()
            if self.db_path != ":memory:":
                conn.close()

        if show_toast:
            self.send_windows_toast(
                title="Libra Reminder Scheduled",
                message=f"{clean_task.capitalize()} — set for {short_time}",
                dry_run=dry_run,
            )

        if clean_task.lower() == "timer":
            spoken = f"Timer set for {natural_time_str.replace('in ', '')} (triggers at {short_time})."
        else:
            spoken = f"Got it — I'll remind you to {clean_task} at {short_time}."

        return {
            "success": True,
            "id": reminder_id,
            "task": clean_task,
            "trigger_epoch": epoch,
            "target_time_str": formatted_target,
            "short_time": short_time,
            "natural_time_str": natural_time_str,
            "target_env": "local_reminder",
            "status": "pending",
            "message": spoken,
        }

    @staticmethod
    def _parse_payload_json(raw: Any) -> Dict[str, Any]:
        if isinstance(raw, dict):
            return dict(raw)
        try:
            parsed = json.loads(str(raw or "{}"))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def parse_scheduled_task_request(prompt: str) -> Optional[Dict[str, Any]]:
        """
        Parses natural-language scheduled tasks targeting the Ubuntu server (F22):
          - 'schedule a task on my Ubuntu server at 8 PM to open Discord and type hi'
          - 'schedule on Ubuntu in 15 minutes to open WhatsApp and reply okay to mom'
          - 'every day at 9 AM run backup check on Ubuntu'
          - 'every 2 hours on Ubuntu check system status'
          - 'in 20 minutes run on Ubuntu: open Chrome and check github.com'
        Returns None for plain local reminders or non-scheduling queries.
        """
        raw = (prompt or "").strip().rstrip(".?!")
        if not raw:
            return None
        low = raw.lower()

        mentions_ubuntu = bool(re.search(r"\b(?:ubuntu(?:\s+server|\s+node)?|remote\s+server|remote\s+node)\b", low))
        if not mentions_ubuntu:
            return None

        has_schedule_cue = bool(
            re.search(
                r"\b(?:schedule|every\s+(?:day|hour|weekday|\d+\s*(?:minutes?|mins?|hours?|hrs?))|daily|hourly|at\s+\d|in\s+\d+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)|tomorrow)\b",
                low,
            )
        )
        if not has_schedule_cue:
            return None

        recurrence = ""
        time_expr = ""

        # Detect recurrence
        m_every_n = re.search(r"\bevery\s+(\d+)\s*(minutes?|mins?|hours?|hrs?)\b", low)
        if m_every_n:
            n_val = int(m_every_n.group(1))
            unit = "hours" if m_every_n.group(2).startswith("h") else "minutes"
            recurrence = f"every {n_val} {unit}"
            time_expr = f"in {n_val} {unit}"
        elif re.search(r"\b(?:every\s+weekday|weekdays)\b", low):
            recurrence = "weekdays"
        elif re.search(r"\b(?:every\s+day|daily)\b", low):
            recurrence = "daily"
        elif re.search(r"\b(?:every\s+hour|hourly)\b", low):
            recurrence = "hourly"
            time_expr = "in 1 hour"

        # Extract explicit time expression if not already inferred from every-N
        if not time_expr:
            m_rel = re.search(r"\bin\s+(\d+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?))\b", low)
            m_at = re.search(r"\b(?:at|for)\s+((?:tomorrow\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\b", low)
            m_tom = re.search(r"\b(tomorrow(?:\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?)?)\b", low)
            if m_rel:
                time_expr = f"in {m_rel.group(1).strip()}"
            elif m_at:
                time_expr = m_at.group(1).strip()
            elif m_tom:
                time_expr = m_tom.group(1).strip()
            elif recurrence in ("daily", "weekdays"):
                time_expr = "in 24 hours"

        if not time_expr:
            return None

        # Extract the actual goal/action to execute on Ubuntu
        goal = ""
        for pat in (
            r"(?:to|:)\s+(.+)$",
            r"\b(?:run|execute|do)\s+(?:on\s+(?:my\s+)?ubuntu(?:\s+server)?\s+)?(.+)$",
        ):
            m_g = re.search(pat, raw, re.IGNORECASE)
            if m_g:
                cand = m_g.group(1).strip()
                # Strip trailing schedule / ubuntu clauses from goal
                cand = re.sub(
                    r"\s+(?:on|in)\s+(?:my\s+)?(?:ubuntu(?:\s+server|\s+node)?|remote\s+(?:server|node))\s*$",
                    "",
                    cand,
                    flags=re.IGNORECASE,
                ).strip()
                cand = re.sub(
                    r"\s+(?:at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?|in\s+\d+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)|every\s+(?:day|hour|\d+\s*(?:mins?|minutes?|hrs?|hours?)))\s*$",
                    "",
                    cand,
                    flags=re.IGNORECASE,
                ).strip()
                if len(cand) >= 3:
                    goal = cand
                    break

        if not goal:
            # Strip scheduling boilerplate to leave core goal
            cleaned = re.sub(
                r"\b(?:please\s+)?(?:schedule(?:\s+a\s+task)?|every\s+(?:day|hour|weekday|\d+\s*(?:minutes?|mins?|hours?|hrs?))|daily|hourly|on\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)?|in\s+\d+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)|at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?|tomorrow)\b",
                " ",
                raw,
                flags=re.IGNORECASE,
            )
            goal = re.sub(r"\s+", " ", cleaned).strip(" ,:-")

        if not goal:
            return None

        return {
            "task": goal,
            "time": time_expr,
            "target_env": "ubuntu_task",
            "recurrence": recurrence,
            "payload": {
                "goal": goal,
                "unattended": True,
                "kind": "autonomous_gui",
            },
        }

    def add_scheduled_task(
        self,
        task: str,
        natural_time_str: str,
        *,
        target_env: str = "ubuntu_task",
        payload: Optional[Dict[str, Any]] = None,
        recurrence: str = "",
        show_toast: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Schedules an autonomous task (typically `target_env='ubuntu_task'`) in SQLite."""
        clean_task = (task or "Scheduled Ubuntu Task").strip()
        epoch = self.parse_target_time(natural_time_str)
        if epoch is None:
            return {
                "success": False,
                "error": f"Could not parse valid future time from '{natural_time_str}'",
                "task": clean_task,
                "time_str": natural_time_str,
                "target_env": target_env,
            }

        target_dt = datetime.fromtimestamp(epoch, tz=self.tz)
        formatted_target = target_dt.strftime("%Y-%m-%d %I:%M %p")
        short_time = target_dt.strftime("%I:%M %p").lstrip("0")
        payload_dict = dict(payload) if isinstance(payload, dict) else {"goal": clean_task, "unattended": True}
        payload_dict.setdefault("goal", clean_task)
        payload_dict.setdefault("unattended", True)
        payload_str = json.dumps(payload_dict, ensure_ascii=False)
        clean_rec = str(recurrence or "").strip().lower()

        reminder_id = 0
        if not dry_run:
            conn = self._get_connection()
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO reminders (
                    task, trigger_epoch, target_time_str, status, created_at,
                    target_env, payload_json, recurrence, last_job_id, result_summary
                )
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, '', '')
                """,
                (
                    clean_task,
                    epoch,
                    formatted_target,
                    datetime.now(self.tz).isoformat(),
                    str(target_env or "ubuntu_task"),
                    payload_str,
                    clean_rec,
                ),
            )
            reminder_id = cursor.lastrowid
            conn.commit()
            if self.db_path != ":memory:":
                conn.close()

        if show_toast:
            self.send_windows_toast(
                title="Libra Ubuntu Task Scheduled",
                message=f"{clean_task} — set for {short_time}",
                dry_run=dry_run,
            )

        rec_note = f" ({clean_rec})" if clean_rec else ""
        spoken = f"Scheduled on Ubuntu for {short_time}{rec_note}: {clean_task}."
        return {
            "success": True,
            "id": reminder_id,
            "task": clean_task,
            "trigger_epoch": epoch,
            "target_time_str": formatted_target,
            "short_time": short_time,
            "natural_time_str": natural_time_str,
            "target_env": str(target_env or "ubuntu_task"),
            "payload": payload_dict,
            "recurrence": clean_rec,
            "status": "pending",
            "message": spoken,
        }

    def record_task_execution(
        self,
        reminder_id: int,
        *,
        last_job_id: str = "",
        result_summary: str = "",
    ) -> None:
        """Persists the Ubuntu offload job_id and summary back onto the scheduled task row."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE reminders SET last_job_id = ?, result_summary = ? WHERE id = ?",
            (str(last_job_id or ""), str(result_summary or "")[:1000], int(reminder_id)),
        )
        conn.commit()
        if self.db_path != ":memory:":
            conn.close()

    def _compute_next_recurrence_epoch(self, base_epoch: float, recurrence: str) -> Optional[float]:
        rec = str(recurrence or "").strip().lower()
        if not rec:
            return None
        base_dt = datetime.fromtimestamp(base_epoch, tz=self.tz)
        now_dt = datetime.now(self.tz)
        dt = base_dt

        m_every = re.match(r"^every\s+(\d+)\s*(minutes?|mins?|hours?|hrs?)$", rec)
        if m_every:
            val = max(1, int(m_every.group(1)))
            delta = timedelta(hours=val) if m_every.group(2).startswith("h") else timedelta(minutes=val)
            while dt <= now_dt:
                dt += delta
            return float(dt.timestamp())

        if rec == "hourly":
            while dt <= now_dt:
                dt += timedelta(hours=1)
            return float(dt.timestamp())

        if rec == "daily":
            while dt <= now_dt:
                dt += timedelta(days=1)
            return float(dt.timestamp())

        if rec == "weekdays":
            while dt <= now_dt or dt.weekday() >= 5:
                dt += timedelta(days=1)
            return float(dt.timestamp())

        return None

    def list_pending_reminders(self) -> List[Dict[str, Any]]:
        """Returns all active pending reminders & scheduled tasks ordered by trigger time."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, task, trigger_epoch, target_time_str, created_at,
                   target_env, payload_json, recurrence, last_job_id, result_summary
            FROM reminders
            WHERE status = 'pending'
            ORDER BY trigger_epoch ASC
            """
        )
        rows = cursor.fetchall()
        if self.db_path != ":memory:":
            conn.close()

        items = []
        for r in rows:
            items.append({
                "id": r[0],
                "task": r[1],
                "trigger_epoch": r[2],
                "target_time_str": r[3],
                "status": "pending",
                "created_at": r[4],
                "target_env": r[5] or "local_reminder",
                "payload": self._parse_payload_json(r[6]),
                "recurrence": r[7] or "",
                "last_job_id": r[8] or "",
                "result_summary": r[9] or "",
            })
        return items

    def cancel_reminders(self, target: str = "all") -> Dict[str, Any]:
        """Cancels pending reminders (all or matching a task keyword)."""
        conn = self._get_connection()
        cursor = conn.cursor()
        if not target or target.lower() in ["all", "everything", "timers", "reminders", "my reminders", "my timers"]:
            cursor.execute("UPDATE reminders SET status = 'cancelled' WHERE status = 'pending'")
        else:
            cursor.execute(
                "UPDATE reminders SET status = 'cancelled' WHERE status = 'pending' AND LOWER(task) LIKE ?",
                (f"%{target.lower()}%",),
            )
        count = cursor.rowcount
        conn.commit()
        if self.db_path != ":memory:":
            conn.close()

        if count > 0:
            msg = f"Cleared {count} pending reminder{'s' if count > 1 else ''}."
        else:
            msg = "You don't have any active reminders to cancel."
        return {"status": "success", "cancelled_count": count, "voice_response": msg}

    def check_missed_on_startup(self) -> list[dict]:
        """
        Sweeps database for trigger_epoch <= now_epoch AND status='pending'.
        Updates their status to 'missed' and returns the list of missed events.
        """
        now_epoch = time.time()
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT id, task, trigger_epoch, target_time_str, created_at,
                   target_env, payload_json, recurrence, last_job_id, result_summary
            FROM reminders
            WHERE trigger_epoch <= ? AND status = 'pending'
            ORDER BY trigger_epoch ASC
            """,
            (now_epoch,),
        )
        rows = cursor.fetchall()
        missed = []

        if rows:
            ids = [r[0] for r in rows]
            cursor.execute(
                f"UPDATE reminders SET status = 'missed' WHERE id IN ({','.join(['?']*len(ids))})",
                ids,
            )
            conn.commit()

            for r in rows:
                missed.append({
                    "id": r[0],
                    "task": r[1],
                    "trigger_epoch": r[2],
                    "target_time_str": r[3],
                    "status": "missed",
                    "created_at": r[4],
                    "target_env": r[5] or "local_reminder",
                    "payload": self._parse_payload_json(r[6]),
                    "recurrence": r[7] or "",
                    "last_job_id": r[8] or "",
                    "result_summary": r[9] or "",
                })

        if self.db_path != ":memory:":
            conn.close()

        return missed

    def get_due_reminders(self, trigger_toast: bool = True, dry_run: bool = False) -> list[dict]:
        """
        Queries trigger_epoch <= now_epoch AND status='pending'.
        Marks matched rows as 'completed', automatically enqueues the next occurrence for
        recurring schedules, dispatches Windows 11 Action Center toasts, and returns due items.
        """
        now_epoch = time.time()
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT id, task, trigger_epoch, target_time_str, created_at,
                   target_env, payload_json, recurrence, last_job_id, result_summary
            FROM reminders
            WHERE trigger_epoch <= ? AND status = 'pending'
            ORDER BY trigger_epoch ASC
            """,
            (now_epoch,),
        )
        rows = cursor.fetchall()
        due = []

        if rows:
            ids = [r[0] for r in rows]
            cursor.execute(
                f"UPDATE reminders SET status = 'completed' WHERE id IN ({','.join(['?']*len(ids))})",
                ids,
            )

            for r in rows:
                target_env = r[5] or "local_reminder"
                payload_dict = self._parse_payload_json(r[6])
                recurrence = r[7] or ""

                if recurrence and not dry_run:
                    next_epoch = self._compute_next_recurrence_epoch(float(r[2]), recurrence)
                    if next_epoch:
                        next_dt = datetime.fromtimestamp(next_epoch, tz=self.tz)
                        next_fmt = next_dt.strftime("%Y-%m-%d %I:%M %p")
                        cursor.execute(
                            """
                            INSERT INTO reminders (
                                task, trigger_epoch, target_time_str, status, created_at,
                                target_env, payload_json, recurrence, last_job_id, result_summary
                            )
                            VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, '', '')
                            """,
                            (
                                r[1],
                                next_epoch,
                                next_fmt,
                                datetime.now(self.tz).isoformat(),
                                target_env,
                                r[6] or "{}",
                                recurrence,
                            ),
                        )

                item = {
                    "id": r[0],
                    "task": r[1],
                    "trigger_epoch": r[2],
                    "target_time_str": r[3],
                    "status": "completed",
                    "created_at": r[4],
                    "target_env": target_env,
                    "payload": payload_dict,
                    "recurrence": recurrence,
                    "last_job_id": r[8] or "",
                    "result_summary": r[9] or "",
                }
                due.append(item)
                if trigger_toast:
                    if target_env == "ubuntu_task":
                        t_title = "Libra Scheduled Ubuntu Task"
                        t_msg = f"Dispatching Ubuntu task: {r[1]}"
                    else:
                        is_timer = "timer" in str(r[1]).lower()
                        t_title = "Libra Timer Finished" if is_timer else "Libra Reminder"
                        t_msg = f"Hold up, your {r[1]} went off right now!" if is_timer else f"Hold up, it's time to {r[1]}."
                    self.send_windows_toast(
                        title=t_title,
                        message=t_msg,
                        dry_run=dry_run,
                    )
            conn.commit()

        if self.db_path != ":memory:":
            conn.close()

        return due

    def start_watchdog(self, notify_callback, check_interval_sec: float = 1.0):
        """
        Runs a daemon background thread that sleeps and checks get_due_reminders().
        If due reminders exist, fires a Windows 11 toast and calls notify_callback(task_dict).
        """
        if self._watchdog_running:
            return

        self._watchdog_running = True

        def _watchdog_loop():
            while self._watchdog_running:
                try:
                    due = self.get_due_reminders(trigger_toast=True, dry_run=False)
                    for item in due:
                        if notify_callback:
                            notify_callback(item)
                except Exception as e:
                    print(f"[Reminder Watchdog Error]: {e}")
                time.sleep(check_interval_sec)

        self._watchdog_thread = threading.Thread(
            target=_watchdog_loop,
            daemon=True,
            name="LibraReminderWatchdog",
        )
        self._watchdog_thread.start()

    def stop_watchdog(self):
        """Stops the watchdog background thread."""
        self._watchdog_running = False
