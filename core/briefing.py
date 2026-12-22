import concurrent.futures
import copy
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

import requests

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

_CHAT_STREAM_LOCK = threading.Lock()
_ACTIVE_CHAT_STREAMS = 0


def set_chat_stream_active(delta: int) -> int:
    """Tracks active chat streams (+1 on enter, -1 on exit) to prevent Ollama contention."""
    global _ACTIVE_CHAT_STREAMS
    with _CHAT_STREAM_LOCK:
        _ACTIVE_CHAT_STREAMS = max(0, _ACTIVE_CHAT_STREAMS + int(delta))
        return _ACTIVE_CHAT_STREAMS


def is_chat_stream_active() -> bool:
    with _CHAT_STREAM_LOCK:
        return _ACTIVE_CHAT_STREAMS > 0


class _ChatStreamGuard:
    def __enter__(self):
        set_chat_stream_active(1)
        return self

    def __exit__(self, *_exc):
        set_chat_stream_active(-1)
        return False


def mark_chat_stream_active():
    """Context manager marking an active chat stream for briefing non-contention."""
    return _ChatStreamGuard()

try:
    from core.scheduler import ReminderEngine
except ImportError:
    ReminderEngine = None  # type: ignore

try:
    from core.memory import SemanticMemory
except ImportError:
    SemanticMemory = None  # type: ignore

try:
    from core.text_cleaner import normalize_for_tts
except ImportError:
    def normalize_for_tts(text: str) -> str:
        clean = (text or "").replace("°C", " degrees Celsius").replace("•", "")
        return re.sub(r"\s+", " ", clean).strip()

try:
    from core.dispatcher import SafeOSDispatcher
except ImportError:
    SafeOSDispatcher = None  # type: ignore

try:
    from core.model_manager import ModelManager
except ImportError:
    ModelManager = None  # type: ignore

try:
    from tools.system_monitor import SystemMonitor
except ImportError:
    SystemMonitor = None  # type: ignore

try:
    from tools.file_manager import FileManager
except ImportError:
    FileManager = None  # type: ignore

try:
    from tools.weather import (
        BUILT_IN_LOCATIONS,
        DEFAULT_LAT,
        DEFAULT_LOC_NAME,
        DEFAULT_LON,
        WMO_CODES,
    )
except ImportError:
    BUILT_IN_LOCATIONS = {
        "kuala lumpur": ("Kuala Lumpur", 3.1390, 101.6869, "Malaysia"),
        "kl": ("Kuala Lumpur", 3.1390, 101.6869, "Malaysia"),
    }
    DEFAULT_LAT = 3.1390
    DEFAULT_LON = 101.6869
    DEFAULT_LOC_NAME = "Kuala Lumpur"
    WMO_CODES = {0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast"}


class BriefingCard(dict):
    """
    Dict-based unified daily briefing card satisfying Interface Contract #2
    (`isinstance(card, dict)` and direct JSON serialization) while exposing a
    backward-compatible `_data` property for callers expecting `res._data`.
    """

    @property
    def _data(self) -> Dict[str, Any]:
        return dict(self)


class BriefingResponse(str):
    """
    Dual-Contract Response string and dict adapter.
    Behaves as a pure str when string methods are called,
    while also supporting dict subscripting for backward compatibility.
    """

    def __new__(cls, content: str, data: Optional[Dict[str, Any]] = None):
        obj = super().__new__(cls, content)
        obj._data = data or {}
        return obj

    def get(self, key: str, default: Any = None) -> Any:
        if key in ("briefing", "summary"):
            return str(self)
        if key == "voice_response":
            return self._data.get("voice_response", str(self))
        return self._data.get(key, default)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            if key in ("briefing", "summary"):
                return str(self)
            if key == "voice_response":
                return self._data.get("voice_response", str(self))
            if key in self._data:
                return self._data[key]
        return super().__getitem__(key)

    def __contains__(self, item: Any) -> bool:
        if isinstance(item, str) and item in self._data:
            return True
        return super().__contains__(item)


class BriefingAndWorkspaces:
    """
    Unified Daily Briefing & Workspace Synthesizer.
    Collects concurrent telemetry across:
      1. User-configured city live weather & 12-hour rain probability (Open-Meteo).
      2. Uncommitted Git repository changes and current branch.
      3. Overdue & due-today schedule reminders.
      4. Cross-platform disk storage, CPU/RAM, and GPU/VRAM vitals from SystemMonitor.
    Produces ONE consistent 3-bullet card persisted daily in SQLite `preferences`,
    with fast non-blocking Ollama synthesis (`think: False`, 8s timeout), Gaming Light
    Mode deferral, and deterministic offline fallback without fabricated metrics.
    """

    def __init__(
        self,
        scheduler: Optional[Any] = None,
        monitor: Optional[Any] = None,
        memory: Optional[Any] = None,
        dispatcher: Optional[Any] = None,
        model_mgr: Optional[Any] = None,
        file_mgr: Optional[Any] = None,
        llm: Optional[Any] = None,
        tts: Optional[Any] = None,
        vram_governor: Optional[Any] = None,
    ):
        self.scheduler = scheduler if scheduler is not None else (ReminderEngine() if ReminderEngine is not None else None)
        self.monitor = monitor if monitor is not None else (SystemMonitor() if SystemMonitor is not None else None)
        self.memory = memory if memory is not None else (SemanticMemory() if SemanticMemory is not None else None)
        self.dispatcher = dispatcher if dispatcher is not None else (SafeOSDispatcher() if SafeOSDispatcher is not None else None)
        self.model_mgr = model_mgr if model_mgr is not None else (ModelManager() if ModelManager is not None else None)
        self.file_mgr = file_mgr if file_mgr is not None else (FileManager() if FileManager is not None else None)
        self.llm = llm
        self.tts = tts
        self.vram_governor = vram_governor
        self.last_briefing_card: Optional[Dict[str, Any]] = None

    # -------------------------------------------------------------
    # PREFERENCES, GAMING MODE & LOCATION HELPERS
    # -------------------------------------------------------------
    def _get_pref(self, key: str) -> Optional[str]:
        if self.memory is None or not hasattr(self.memory, "get_preference"):
            return None
        try:
            val = self.memory.get_preference(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        except Exception:
            pass
        return None

    def _set_pref(self, key: str, value: str) -> None:
        if self.memory is None or not hasattr(self.memory, "set_preference"):
            return
        try:
            self.memory.set_preference(key, value)
        except Exception:
            pass

    def _resolve_vram_governor(self) -> Optional[Any]:
        if self.vram_governor is not None:
            return self.vram_governor
        llm_gov = getattr(self.llm, "vram_governor", None) if self.llm is not None else None
        if llm_gov is not None:
            return llm_gov
        try:
            from core.vram_governor import VRAMAutoGovernor
            return getattr(VRAMAutoGovernor, "_instance", None)
        except Exception:
            return None

    def _is_gaming_mode_active(self) -> bool:
        gov = self._resolve_vram_governor()
        if gov is None:
            return False
        try:
            fn = getattr(gov, "is_gaming_lite_mode", None)
            if callable(fn):
                res = fn()
                if isinstance(res, bool):
                    return res
            for attr in ("gaming_lite_mode", "gaming_mode_active", "gaming_mode"):
                val = getattr(gov, attr, None)
                if isinstance(val, bool):
                    return val
        except Exception:
            pass
        return False

    def _is_pre_game_active(self) -> bool:
        gov = self._resolve_vram_governor()
        if gov is None:
            return False
        try:
            fn = getattr(gov, "is_pre_game_mode", None)
            if callable(fn):
                res = fn()
                if isinstance(res, bool):
                    return res
            val = getattr(gov, "pre_game_active", None)
            if isinstance(val, bool):
                return val
        except Exception:
            pass
        return False

    @staticmethod
    def _user_profile_candidate_paths() -> List[str]:
        paths: List[str] = []
        explicit = os.environ.get("LIBRA_USER_PROFILE_PATH", "").strip()
        if explicit:
            paths.append(explicit)
        assets_dir = os.environ.get("LIBRA_ASSETS_DIR", "").strip()
        if assets_dir:
            paths.append(os.path.join(assets_dir, "user_profile.json"))
        else:
            paths.append(os.path.join(PROJECT_ROOT, "assets", "user_profile.json"))
        return paths

    def _get_user_name(self) -> str:
        try:
            pref = self._get_pref("name") or self._get_pref("user_name")
            if pref:
                return pref
            for profile_path in self._user_profile_candidate_paths():
                if os.path.isfile(profile_path):
                    with open(profile_path, "r", encoding="utf-8-sig") as f:
                        prof = json.load(f)
                    if isinstance(prof, dict):
                        for field in ("user_name", "name"):
                            val = prof.get(field)
                            if isinstance(val, str) and val.strip() and val.strip().lower() != "your name":
                                return val.strip()
        except Exception:
            pass
        return "Commander"

    @staticmethod
    def _coerce_coord(value: Any) -> Optional[float]:
        if isinstance(value, bool) or value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _geocode_city(self, city: str) -> Dict[str, Any]:
        """
        Resolves a city name to coordinates without ever substituting Kuala Lumpur
        coordinates for an unresolved offline foreign city.
        """
        clean_city = (city or "").strip()
        if not clean_city:
            return {
                "city": DEFAULT_LOC_NAME,
                "latitude": DEFAULT_LAT,
                "longitude": DEFAULT_LON,
            }

        norm = clean_city.lower()
        primary_part = norm.split(",")[0].strip()
        for key in (norm, primary_part):
            if key in BUILT_IN_LOCATIONS:
                loc_name, lat, lon, _ = BUILT_IN_LOCATIONS[key]
                return {
                    "city": loc_name,
                    "latitude": float(lat),
                    "longitude": float(lon),
                }

        try:
            geo_url = (
                "https://geocoding-api.open-meteo.com/v1/search"
                f"?name={urllib.parse.quote(clean_city)}&count=1&language=en&format=json"
            )
            resp = requests.get(geo_url, timeout=2.0)
            if resp.status_code == 200:
                payload = resp.json()
                results = payload.get("results") if isinstance(payload, dict) else None
                if isinstance(results, list) and results:
                    top = results[0]
                    lat = self._coerce_coord(top.get("latitude"))
                    lon = self._coerce_coord(top.get("longitude"))
                    if lat is not None and lon is not None:
                        return {
                            "city": str(top.get("name") or clean_city).strip(),
                            "latitude": lat,
                            "longitude": lon,
                        }
        except Exception:
            pass

        return {
            "city": clean_city,
            "latitude": None,
            "longitude": None,
        }

    def _read_profile_db_location(self) -> Optional[str]:
        if self.memory is None or not hasattr(self.memory, "_get_connection"):
            return None
        conn = None
        db_path = getattr(self.memory, "db_path", None)
        try:
            conn = self.memory._get_connection()
            cursor = conn.cursor()
            has_table = cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_profiles'"
            ).fetchone()
            if not has_table:
                return None

            admin_email = ""
            try:
                from core.config_manager import load_section
                ws_cfg = load_section("web_server")
                cand = str(ws_cfg.get("admin_email") or "").strip().lower()
                if cand and "@" in cand and cand != "redacted":
                    admin_email = cand
            except Exception:
                pass

            if admin_email:
                row = cursor.execute(
                    "SELECT location FROM user_profiles WHERE LOWER(TRIM(email)) = ? LIMIT 1",
                    (admin_email,),
                ).fetchone()
                if row and isinstance(row[0], str) and row[0].strip():
                    return row[0].strip()

            rows = cursor.execute(
                "SELECT email, location FROM user_profiles ORDER BY updated_at DESC LIMIT 10"
            ).fetchall()
            for email_val, loc_val in rows:
                em = str(email_val or "").strip().lower()
                if em == "guest@libra.local" or em.endswith("@guest.libra.local"):
                    continue
                if isinstance(loc_val, str) and loc_val.strip():
                    return loc_val.strip()
        except Exception:
            pass
        finally:
            if conn is not None and db_path != ":memory:":
                try:
                    conn.close()
                except Exception:
                    pass
        return None

    def _resolve_user_location(self) -> Dict[str, Any]:
        """
        Resolves briefing city & coordinates in deterministic precedence order:
          1. SQLite `preferences` (`briefing_city`, `city`, `location`)
          2. User profile JSON (`home_anchor` / `city` / `location`)
          3. SQLite `user_profiles.location` (host/non-guest)
          4. `config.local.json` / `config.json` `briefing` section
          5. `LIBRA_USER_PATH` (`USER.md` Primary Location)
          6. `self.llm.city`
          7. Default (`Kuala Lumpur`, `3.1390`, `101.6869`)
        """
        # 1. SQLite preferences
        pref_city = self._get_pref("briefing_city") or self._get_pref("city") or self._get_pref("location")
        if pref_city:
            return self._geocode_city(pref_city)

        # 2. User profile JSON
        for profile_path in self._user_profile_candidate_paths():
            if not os.path.isfile(profile_path):
                continue
            try:
                with open(profile_path, "r", encoding="utf-8-sig") as f:
                    prof = json.load(f)
                if not isinstance(prof, dict):
                    continue
                anchor = prof.get("home_anchor") if isinstance(prof.get("home_anchor"), dict) else {}
                city_val = (
                    anchor.get("city")
                    or anchor.get("area")
                    or prof.get("city")
                    or prof.get("location")
                )
                lat = self._coerce_coord(anchor.get("latitude", prof.get("latitude")))
                lon = self._coerce_coord(anchor.get("longitude", prof.get("longitude")))
                if isinstance(city_val, str) and city_val.strip():
                    if lat is not None and lon is not None:
                        return {"city": city_val.strip(), "latitude": lat, "longitude": lon}
                    return self._geocode_city(city_val.strip())
            except Exception:
                continue

        # 3. SQLite user_profiles table
        db_loc = self._read_profile_db_location()
        if db_loc:
            return self._geocode_city(db_loc)

        # 4. Config manager `briefing` section
        try:
            from core.config_manager import load_section
            b_cfg = load_section("briefing")
            cfg_city = b_cfg.get("city")
            if isinstance(cfg_city, str) and cfg_city.strip():
                lat = self._coerce_coord(b_cfg.get("latitude"))
                lon = self._coerce_coord(b_cfg.get("longitude"))
                if lat is not None and lon is not None:
                    return {"city": cfg_city.strip(), "latitude": lat, "longitude": lon}
                return self._geocode_city(cfg_city.strip())
        except Exception:
            pass

        # 5. USER.md Primary Location
        user_md = os.environ.get("LIBRA_USER_PATH", "").strip()
        if not user_md:
            assets_dir = os.environ.get("LIBRA_ASSETS_DIR", "").strip()
            user_md = os.path.join(assets_dir, "USER.md") if assets_dir else os.path.join(PROJECT_ROOT, "assets", "USER.md")
        if os.path.isfile(user_md):
            try:
                with open(user_md, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                m = re.search(r"Primary\s+Location\*\*:\s*([^(\n]+)", content, flags=re.IGNORECASE)
                if m:
                    raw_loc = m.group(1).strip().strip("*").strip()
                    if raw_loc:
                        return self._geocode_city(raw_loc)
            except Exception:
                pass

        # 6. Attached LLM default city
        llm_city = getattr(self.llm, "city", None) if self.llm is not None else None
        if isinstance(llm_city, str) and llm_city.strip():
            return self._geocode_city(llm_city.strip())

        # 7. Default fallback
        return {
            "city": DEFAULT_LOC_NAME,
            "latitude": DEFAULT_LAT,
            "longitude": DEFAULT_LON,
        }

    # -------------------------------------------------------------
    # UNAVAILABLE TELEMETRY FACTORIES & NON-DESTRUCTIVE NORMALIZERS
    # -------------------------------------------------------------
    @staticmethod
    def _unavailable_weather(city: str = DEFAULT_LOC_NAME) -> Dict[str, Any]:
        return {
            "available": False,
            "city": city or DEFAULT_LOC_NAME,
            "temp_c": None,
            "rain_chance": None,
            "max_rain_prob_12h": None,
            "condition": "Unavailable",
            "summary": f"Weather telemetry unavailable for {city or DEFAULT_LOC_NAME}.",
        }

    @staticmethod
    def _unavailable_hardware() -> Dict[str, Any]:
        return {
            "available": False,
            "cpu_percent": None,
            "ram_percent": None,
            "gpu_temp_c": None,
            "vram_used_gb": None,
            "vram_total_gb": None,
            "nvme_free_gb": None,
            "nvme_total_gb": None,
            "ram_used_gb": None,
            "ram_total_gb": None,
        }

    @staticmethod
    def _unavailable_git() -> Dict[str, Any]:
        return {
            "available": False,
            "dirty_count": 0,
            "branch": "",
            "summary": "Git status unavailable",
            "status": "unavailable",
            "files_summary": "Git status unavailable",
        }

    @staticmethod
    def _unavailable_reminders() -> Dict[str, Any]:
        return {
            "available": False,
            "count": 0,
            "items": [],
            "overdue_count": 0,
            "due_today_count": 0,
            "overdue_tasks": [],
            "due_today_tasks": [],
            "summary": "Reminders unavailable.",
        }

    @classmethod
    def _normalize_weather(cls, raw: Any, default_city: str) -> Dict[str, Any]:
        if not isinstance(raw, dict):
            return cls._unavailable_weather(default_city)
        out = dict(raw)
        city = str(out.get("city") or default_city or DEFAULT_LOC_NAME).strip()
        temp_c = out.get("temp_c")
        rain = out.get("rain_chance")
        if rain is None and out.get("max_rain_prob_12h") is not None:
            rain = out.get("max_rain_prob_12h")
        if "available" not in out:
            out["available"] = temp_c is not None
        out["city"] = city
        out["temp_c"] = float(temp_c) if temp_c is not None else None
        out["rain_chance"] = int(round(float(rain))) if rain is not None else None
        out["max_rain_prob_12h"] = out["rain_chance"]
        out.setdefault("condition", "Clear" if out["available"] else "Unavailable")
        return out

    @classmethod
    def _normalize_hardware(cls, raw: Any) -> Dict[str, Any]:
        if not isinstance(raw, dict):
            return cls._unavailable_hardware()
        out = dict(raw)
        if "gpu_temp" in out and "gpu_temp_c" not in out:
            out["gpu_temp_c"] = out.pop("gpu_temp")
        else:
            out.pop("gpu_temp", None)
        if out.get("vram_used_gb") is None and out.get("gpu_vram_used_mb") is not None:
            try:
                out["vram_used_gb"] = round(float(out["gpu_vram_used_mb"]) / 1024.0, 2)
            except (TypeError, ValueError):
                out["vram_used_gb"] = None
        if out.get("vram_total_gb") is None and out.get("gpu_vram_total_mb") is not None:
            try:
                out["vram_total_gb"] = round(float(out["gpu_vram_total_mb"]) / 1024.0, 2)
            except (TypeError, ValueError):
                out["vram_total_gb"] = None
        for key in ("cpu_percent", "ram_percent", "gpu_temp_c", "vram_used_gb", "vram_total_gb", "nvme_free_gb"):
            out.setdefault(key, None)
        if "available" not in out:
            out["available"] = any(
                out.get(k) is not None
                for k in ("cpu_percent", "ram_percent", "gpu_temp_c", "vram_used_gb", "nvme_free_gb")
            )
        return out

    @classmethod
    def _normalize_git(cls, raw: Any) -> Dict[str, Any]:
        if not isinstance(raw, dict):
            return cls._unavailable_git()
        out = dict(raw)
        dirty_count = int(out.get("dirty_count", 0) or 0)
        out["dirty_count"] = dirty_count
        out.setdefault("branch", "")
        summary = out.get("summary") or out.get("files_summary") or (
            f"{dirty_count} uncommitted file{'s' if dirty_count != 1 else ''}" if dirty_count else "working tree clean"
        )
        out["summary"] = summary
        out["files_summary"] = out.get("files_summary") or summary
        if "available" not in out:
            out["available"] = out.get("status") != "unavailable"
        out.setdefault("status", ("dirty" if dirty_count else "clean") if out["available"] else "unavailable")
        return out

    @classmethod
    def _normalize_reminders(cls, raw: Any) -> Dict[str, Any]:
        if not isinstance(raw, dict):
            return cls._unavailable_reminders()
        out = dict(raw)
        items = out.get("items")
        if not isinstance(items, list):
            items = []
            for t in (out.get("overdue_tasks") or []):
                items.append({"task": str(t), "status": "overdue"})
            for t in (out.get("due_today_tasks") or []):
                items.append({"task": str(t), "status": "due_today"})
        overdue_count = int(out.get("overdue_count", sum(1 for i in items if isinstance(i, dict) and i.get("status") == "overdue")) or 0)
        due_today_count = int(out.get("due_today_count", sum(1 for i in items if isinstance(i, dict) and i.get("status") == "due_today")) or 0)
        count = int(out.get("count", len(items) if items else (overdue_count + due_today_count)) or 0)
        out.setdefault("available", True)
        out["count"] = count
        out["items"] = items
        out["overdue_count"] = overdue_count
        out["due_today_count"] = due_today_count
        out.setdefault("summary", f"{overdue_count} overdue and {due_today_count} tasks scheduled today.")
        return out

    # -------------------------------------------------------------
    # CONCURRENT TELEMETRY COLLECTION
    # -------------------------------------------------------------
    def collect_tactical_telemetry(self) -> Dict[str, Any]:
        """
        Concurrently gathers weather (with rain probability), git repository status,
        overdue/due-today reminders, and hardware vitals (disk + CPU/RAM + GPU/VRAM)
        within a strict bounded wall-clock budget. Never fabricates fallback metrics.
        """
        resolved_loc = self._resolve_user_location()
        default_city = resolved_loc["city"]

        results: Dict[str, Any] = {
            "weather": self._unavailable_weather(default_city),
            "hardware": self._unavailable_hardware(),
            "git": self._unavailable_git(),
            "reminders": self._unavailable_reminders(),
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        try:
            futs = {
                "weather": executor.submit(self._fetch_weather_telemetry),
                "git": executor.submit(self._fetch_git_telemetry),
                "reminders": executor.submit(self._fetch_reminders_telemetry),
                "hardware": executor.submit(self._fetch_hardware_telemetry),
            }
            done, _ = concurrent.futures.wait(futs.values(), timeout=4.5)

            for key, fut in futs.items():
                if fut not in done:
                    continue
                try:
                    raw = fut.result(timeout=0)
                except sqlite3.ProgrammingError:
                    if key == "reminders":
                        try:
                            raw = self._fetch_reminders_telemetry()
                        except Exception:
                            raw = None
                    else:
                        raw = None
                except Exception:
                    raw = None

                if raw is None:
                    continue
                if key == "weather":
                    results["weather"] = self._normalize_weather(raw, default_city)
                elif key == "hardware":
                    results["hardware"] = self._normalize_hardware(raw)
                elif key == "git":
                    results["git"] = self._normalize_git(raw)
                elif key == "reminders":
                    results["reminders"] = self._normalize_reminders(raw)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        return results

    def _fetch_weather_telemetry(self) -> Dict[str, Any]:
        """Queries Open-Meteo for the resolved city's live weather & 12h rain probability."""
        loc = self._resolve_user_location()
        city = loc["city"]
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        if lat is None or lon is None:
            return self._unavailable_weather(city)

        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            "&current_weather=true"
            "&hourly=precipitation_probability,temperature_2m"
            "&timezone=auto"
        )
        try:
            resp = requests.get(url, timeout=3.0)
            if resp.status_code == 200:
                data = resp.json()
                current = data.get("current_weather") or data.get("current") or {}
                temp = current.get("temperature")
                if temp is None:
                    temp = current.get("temperature_2m")
                if temp is None:
                    return self._unavailable_weather(city)

                hourly = data.get("hourly") or {}
                daily = data.get("daily") or {}
                rain_probs = [
                    p for p in (hourly.get("precipitation_probability") or [])[:12]
                    if p is not None
                ]
                if not rain_probs:
                    rain_probs = [
                        p for p in (daily.get("precipitation_probability_max") or [])[:1]
                        if p is not None
                    ]
                rain_chance = int(round(max(rain_probs))) if rain_probs else None
                wcode = current.get("weathercode", current.get("weather_code"))
                condition = WMO_CODES.get(int(wcode), "Clear") if wcode is not None else "Clear"
                wind = current.get("windspeed", current.get("wind_speed_10m"))
                rain_desc = f" with {rain_chance}% rain chance." if rain_chance is not None else "."
                return {
                    "available": True,
                    "city": city,
                    "temp_c": float(temp),
                    "rain_chance": rain_chance,
                    "max_rain_prob_12h": rain_chance,
                    "condition": condition,
                    "wind_kmh": wind,
                    "summary": f"In {city}, currently {temp}°C ({condition}){rain_desc}",
                }
        except Exception:
            pass

        return self._unavailable_weather(city)

    def _fetch_git_telemetry(self) -> Dict[str, Any]:
        """Inspects branch and uncommitted changes across the repository."""
        kwargs: Dict[str, Any] = {
            "cwd": PROJECT_ROOT,
            "capture_output": True,
            "text": True,
            "timeout": 2.0,
        }
        if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            res = subprocess.run(["git", "status", "--porcelain=v1", "-b"], **kwargs)
            if res.returncode == 0:
                raw_lines = res.stdout.splitlines()
                branch = ""
                file_lines: List[str] = []
                for idx, line in enumerate(raw_lines):
                    if idx == 0 and line.startswith("## "):
                        b_raw = line[3:].strip()
                        if b_raw.startswith("No commits yet on "):
                            b_raw = b_raw[len("No commits yet on "):].strip()
                        if "..." in b_raw:
                            b_raw = b_raw.split("...", 1)[0].strip()
                        if b_raw.startswith("HEAD"):
                            branch = "HEAD"
                        else:
                            branch = b_raw
                    elif line.strip():
                        file_lines.append(line.strip())

                dirty_count = len(file_lines)
                summary = (
                    f"{dirty_count} uncommitted file{'s' if dirty_count != 1 else ''}"
                    if dirty_count
                    else "working tree clean"
                )
                return {
                    "available": True,
                    "dirty_count": dirty_count,
                    "branch": branch,
                    "summary": summary,
                    "status": "dirty" if dirty_count else "clean",
                    "files_summary": summary,
                }
        except Exception:
            pass
        return self._unavailable_git()

    def _fetch_reminders_telemetry(self) -> Dict[str, Any]:
        """Fetches overdue and due-today schedule reminders."""
        conn = None
        db_path = None
        try:
            if self.scheduler is not None and hasattr(self.scheduler, "_get_connection"):
                conn = self.scheduler._get_connection()
                db_path = getattr(self.scheduler, "db_path", None)
            elif self.memory is not None and hasattr(self.memory, "_get_connection"):
                conn = self.memory._get_connection()
                db_path = getattr(self.memory, "db_path", None)
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminders'"
                ).fetchone()
                if not has_table:
                    return self._unavailable_reminders()
            else:
                return self._unavailable_reminders()

            cursor = conn.cursor()
            now_epoch = time.time()
            today_end = now_epoch + 86400

            try:
                cursor.execute("""
                    SELECT task, trigger_epoch, status, target_time_str
                    FROM reminders
                    WHERE status = 'pending'
                    ORDER BY trigger_epoch ASC
                    LIMIT 20
                """)
                rows = cursor.fetchall()
                has_target_str = True
            except sqlite3.OperationalError:
                cursor.execute("""
                    SELECT task, trigger_epoch, status
                    FROM reminders
                    WHERE status = 'pending'
                    ORDER BY trigger_epoch ASC
                    LIMIT 20
                """)
                rows = cursor.fetchall()
                has_target_str = False

            overdue: List[str] = []
            due_today: List[str] = []
            items: List[Dict[str, Any]] = []
            for r in rows:
                task_name = r[0]
                trigger_ep = float(r[1])
                due_label = r[3] if has_target_str and len(r) > 3 else ""
                if trigger_ep < now_epoch:
                    overdue.append(task_name)
                    items.append({
                        "task": task_name,
                        "trigger_epoch": trigger_ep,
                        "status": "overdue",
                        "due": due_label,
                    })
                elif trigger_ep <= today_end:
                    due_today.append(task_name)
                    items.append({
                        "task": task_name,
                        "trigger_epoch": trigger_ep,
                        "status": "due_today",
                        "due": due_label,
                    })

            return {
                "available": True,
                "count": len(items),
                "items": items,
                "overdue_count": len(overdue),
                "due_today_count": len(due_today),
                "overdue_tasks": overdue,
                "due_today_tasks": due_today,
                "summary": f"{len(overdue)} overdue and {len(due_today)} tasks scheduled today.",
            }
        except sqlite3.ProgrammingError as exc:
            if "same thread" in str(exc).lower():
                raise
            return self._unavailable_reminders()
        except Exception:
            return self._unavailable_reminders()
        finally:
            if conn is not None and db_path != ":memory:":
                try:
                    conn.close()
                except Exception:
                    pass

    def _fetch_hardware_telemetry(self) -> Dict[str, Any]:
        """Collects cross-platform disk capacity, CPU/RAM, and GPU/VRAM telemetry."""
        nvme_free_gb: Optional[float] = None
        nvme_total_gb: Optional[float] = None
        try:
            if os.name == "nt":
                drive = os.path.splitdrive(PROJECT_ROOT)[0]
                disk_target = (drive + "\\") if drive else "C:\\"
            else:
                disk_target = "/"
            total, _used, free = shutil.disk_usage(disk_target)
            nvme_total_gb = round(total / (1024 ** 3), 1)
            nvme_free_gb = round(free / (1024 ** 3), 1)
        except Exception:
            nvme_free_gb = None
            nvme_total_gb = None

        cpu_percent: Optional[float] = None
        ram_percent: Optional[float] = None
        ram_used_gb: Optional[float] = None
        ram_total_gb: Optional[float] = None
        gpu_temp_c: Optional[float] = None
        vram_used_gb: Optional[float] = None
        vram_total_gb: Optional[float] = None

        if self.monitor is not None and hasattr(self.monitor, "get_system_metrics"):
            try:
                metrics = self.monitor.get_system_metrics() or {}
                if isinstance(metrics, dict):
                    cpu_percent = metrics.get("cpu_percent")
                    ram_percent = metrics.get("ram_percent")
                    ram_used_gb = metrics.get("ram_used_gb")
                    ram_total_gb = metrics.get("ram_total_gb")
                    gpu_temp_c = metrics.get("gpu_temp_c")
                    if metrics.get("vram_used_gb") is not None:
                        vram_used_gb = round(float(metrics["vram_used_gb"]), 2)
                    elif metrics.get("gpu_vram_used_mb") is not None:
                        vram_used_gb = round(float(metrics["gpu_vram_used_mb"]) / 1024.0, 2)
                    if metrics.get("vram_total_gb") is not None:
                        vram_total_gb = round(float(metrics["vram_total_gb"]), 2)
                    elif metrics.get("gpu_vram_total_mb") is not None:
                        vram_total_gb = round(float(metrics["gpu_vram_total_mb"]) / 1024.0, 2)
            except Exception:
                pass

        available = any(
            val is not None
            for val in (cpu_percent, ram_percent, gpu_temp_c, vram_used_gb, nvme_free_gb)
        )
        return {
            "available": available,
            "cpu_percent": cpu_percent,
            "ram_percent": ram_percent,
            "gpu_temp_c": gpu_temp_c,
            "vram_used_gb": vram_used_gb,
            "vram_total_gb": vram_total_gb,
            "nvme_free_gb": nvme_free_gb,
            "nvme_total_gb": nvme_total_gb,
            "ram_used_gb": ram_used_gb,
            "ram_total_gb": ram_total_gb,
        }

    # -------------------------------------------------------------
    # UNIFIED 3-BULLET BRIEFING SYNTHESIZER & CACHE
    # -------------------------------------------------------------
    def _build_deterministic_bullets(self, telemetry: Dict[str, Any]) -> List[str]:
        """Builds 3 concise, accurate bullets using only available telemetry (zero fake numbers)."""
        w = telemetry.get("weather") or {}
        r = telemetry.get("reminders") or {}
        h = telemetry.get("hardware") or {}
        g = telemetry.get("git") or {}

        city = str(w.get("city") or DEFAULT_LOC_NAME).strip()
        if w.get("available") and w.get("temp_c") is not None:
            temp_val = float(w["temp_c"])
            temp_str = f"{temp_val:.1f}".rstrip("0").rstrip(".")
            cond = str(w.get("condition") or "").strip()
            cond_part = f", {cond}" if cond and cond.lower() != "unavailable" else ""
            rain = w.get("rain_chance")
            rain_part = f", {int(rain)}% rain chance over the next 12h" if rain is not None else ""
            b1 = f"• Weather ({city}): {temp_str}°C{cond_part}{rain_part}."
        else:
            b1 = f"• Weather ({city}): live weather forecast currently unavailable."

        if r.get("available"):
            overdue = int(r.get("overdue_count", 0) or 0)
            due_today = int(r.get("due_today_count", 0) or 0)
            b2 = (
                f"• Reminders & Schedule: {overdue} overdue reminder{'s' if overdue != 1 else ''}, "
                f"{due_today} scheduled for today."
            )
        else:
            b2 = "• Reminders & Schedule: reminder schedule telemetry currently unavailable."

        hw_parts: List[str] = []
        if h.get("cpu_percent") is not None:
            hw_parts.append(f"CPU {float(h['cpu_percent']):.0f}%")
        if h.get("ram_percent") is not None:
            hw_parts.append(f"RAM {float(h['ram_percent']):.0f}%")
        if h.get("gpu_temp_c") is not None:
            gpu_seg = f"GPU {float(h['gpu_temp_c']):.0f}°C"
            if h.get("vram_used_gb") is not None and h.get("vram_total_gb") is not None:
                gpu_seg += f" ({float(h['vram_used_gb']):.1f}/{float(h['vram_total_gb']):.1f} GB VRAM)"
            hw_parts.append(gpu_seg)
        if h.get("nvme_free_gb") is not None:
            hw_parts.append(f"{float(h['nvme_free_gb']):.1f} GB disk free")

        if g.get("available"):
            branch = str(g.get("branch") or "").strip()
            branch_label = f" ({branch})" if branch else ""
            git_part = f"Git{branch_label}: {g.get('summary', 'working tree clean')}"
        else:
            git_part = "Git status unavailable"

        if hw_parts:
            b3 = f"• System & Hardware: {', '.join(hw_parts)}; {git_part}."
        else:
            b3 = f"• System & Hardware: system hardware metrics unavailable; {git_part}."

        return [b1, b2, b3]

    def _normalize_bullets(self, bullets: Any, telemetry: Dict[str, Any]) -> List[str]:
        cleaned: List[str] = []
        if isinstance(bullets, list):
            for item in bullets:
                if not isinstance(item, str):
                    continue
                line = re.sub(r"^(?:[•\-\*]|\d+[\.\)])\s*", "", item.strip()).strip()
                if line:
                    cleaned.append(f"• {line}")
        if len(cleaned) >= 3:
            return cleaned[:3]
        return self._build_deterministic_bullets(telemetry)

    @staticmethod
    def _is_valid_cached_card(card: Any, today_str: str) -> bool:
        if not isinstance(card, dict):
            return False
        if card.get("date") != today_str:
            return False
        bullets = card.get("bullets")
        if not isinstance(bullets, list) or len(bullets) != 3:
            return False
        if not all(isinstance(b, str) and b.startswith("• ") and len(b) > 2 for b in bullets):
            return False
        if not isinstance(card.get("telemetry"), dict):
            return False
        if not isinstance(card.get("spoken_text"), str):
            return False
        if not isinstance(card.get("generated_at"), str) or not card["generated_at"]:
            return False
        return True

    def _load_cached_card(self, today_str: str) -> Optional[Dict[str, Any]]:
        last_date = self._get_pref("last_briefing_date")

        # 1. Check in-memory cache first if date matches
        if self._is_valid_cached_card(self.last_briefing_card, today_str):
            if last_date is None or last_date == today_str:
                return copy.deepcopy(self.last_briefing_card)

        # 2. Load persisted card from SQLite preferences
        if last_date == today_str:
            raw_json = self._get_pref("last_briefing_card_json")
            if raw_json:
                try:
                    parsed = json.loads(raw_json)
                    if self._is_valid_cached_card(parsed, today_str):
                        self.last_briefing_card = copy.deepcopy(parsed)
                        return copy.deepcopy(parsed)
                except Exception:
                    return None
        return None

    def generate_tactical_briefing(
        self,
        force: bool = False,
        deliver_audio: bool = False,
        *,
        skip_llm: bool = False,
        persist: bool = True,
    ) -> BriefingCard:
        """
        Generates or returns today's unified 3-bullet Daily Briefing card.
        Persists serialized card in SQLite `preferences` (`last_briefing_date`,
        `last_briefing_card_json`) so restarts on the same calendar day return
        instantly (`cached: True`) when `force=False`.
        """
        today_str = date.today().isoformat()

        if not force:
            cached = self._load_cached_card(today_str)
            if cached is not None:
                cached["cached"] = True
                cached.setdefault("status", "success")
                cached.setdefault("summary", "\n".join(cached["bullets"]))
                cached.setdefault("voice_response", cached["spoken_text"])
                if deliver_audio and cached.get("spoken_text"):
                    self._speak_tactical_briefing(cached["spoken_text"])
                return BriefingCard(copy.deepcopy(cached))

        # 1. Concurrently gather telemetry
        telemetry = self.collect_tactical_telemetry()
        city = str((telemetry.get("weather") or {}).get("city") or self._resolve_user_location()["city"]).strip()

        # 2. Synthesize 3 bullets (Gaming Mode / dry-run skips 8B LLM cleanly)
        gaming_deferred = self._is_gaming_mode_active()
        if gaming_deferred or skip_llm:
            bullets = self._build_deterministic_bullets(telemetry)
        else:
            llm_bullets = self._synthesize_bullets_with_llm(telemetry)
            bullets = self._normalize_bullets(llm_bullets, telemetry)

        briefing_summary = "\n".join(bullets)
        spoken_text = normalize_for_tts(" ".join(b.lstrip("• ").strip() for b in bullets))
        generated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        card_data: Dict[str, Any] = {
            "status": "success",
            "date": today_str,
            "city": city,
            "cached": False,
            "generated_at": generated_at,
            "title": f"DAILY BRIEFING // {today_str}",
            "bullets": bullets,
            "spoken_text": spoken_text,
            "summary": briefing_summary,
            "voice_response": spoken_text,
            "telemetry": telemetry,
            "gaming_mode_deferred_llm": bool(gaming_deferred),
        }

        if persist:
            self.last_briefing_card = copy.deepcopy(card_data)
            self._set_pref("last_briefing_date", today_str)
            try:
                self._set_pref("last_briefing_card_json", json.dumps(card_data))
            except Exception:
                pass

        if deliver_audio:
            self._speak_tactical_briefing(spoken_text)

        return BriefingCard(copy.deepcopy(card_data))

    def _synthesize_bullets_with_llm(self, telemetry: Dict[str, Any]) -> List[str]:
        """Prompts local Ollama chat model for strictly 3 concise briefing bullets."""
        if is_chat_stream_active():
            return []
        try:
            city = str((telemetry.get("weather") or {}).get("city") or DEFAULT_LOC_NAME).strip()
            ollama_host = (
                getattr(self.llm, "host", None)
                or getattr(self.model_mgr, "ollama_host", None)
                or "http://localhost:11434"
            ).rstrip("/")
            models_dict = getattr(self.llm, "models", None)
            model_name = models_dict.get("chat", "qwen3:8b") if isinstance(models_dict, dict) else "qwen3:8b"
            keep_alive = "0s" if self._is_pre_game_active() else "15m"

            sys_prompt = (
                "You are Libra, a calm, precise AI companion. "
                "Synthesize the provided telemetry into strictly 3 concise bullet points:\n"
                f"• Bullet 1: Weather in {city} (temperature, condition, rain chance — or state unavailable if available is false).\n"
                "• Bullet 2: Reminders & schedule (overdue and due-today counts — or state unavailable if available is false).\n"
                "• Bullet 3: System hardware & Git workspace (CPU/RAM/GPU/disk free and Git status — omit null fields).\n"
                "Rules: Output ONLY 3 bullet points starting with '• '. "
                "Never invent or fabricate numbers, meetings, or tasks when a field is null or available is false."
            )
            user_msg = f"Telemetry Data:\n{json.dumps(telemetry, indent=2)}"

            from core.model_manager import get_model_num_ctx
            resp = requests.post(
                f"{ollama_host}/api/chat",
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_msg},
                    ],
                    "stream": False,
                    "think": False,
                    "keep_alive": keep_alive,
                    "options": {
                        "temperature": 0.3,
                        "num_predict": 220,
                        "num_ctx": get_model_num_ctx(model_name),
                    },
                },
                timeout=8.0,
            )
            if resp.status_code == 200:
                raw = resp.json().get("message", {}).get("content", "")
                raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
                lines: List[str] = []
                for line in raw.splitlines():
                    s = line.strip()
                    if (
                        not s
                        or s.startswith("#")
                        or s.startswith("---")
                        or s.lower().startswith("here")
                        or s.lower().startswith("sure")
                    ):
                        continue
                    cleaned = re.sub(r"^(?:[•\-\*]|\d+[\.\)])\s*", "", s).strip()
                    if cleaned:
                        lines.append(f"• {cleaned}")
                if len(lines) >= 3:
                    return lines[:3]
        except Exception as e:
            print(f"[Briefing LLM Warning]: {e}")
        return []

    def _speak_tactical_briefing(self, text: str):
        """Speaks the briefing via Kokoro TTS (af_heart), supporting both .speak() and synthesize_stream()."""
        def _speech_worker():
            try:
                if self.tts is None:
                    from core.kokoro_tts import KokoroTTS
                    self.tts = KokoroTTS(voice="af_heart")
                if callable(getattr(self.tts, "speak", None)):
                    self.tts.speak(text)
                elif callable(getattr(self.tts, "synthesize_stream", None)):
                    for _chunk in self.tts.synthesize_stream(text):
                        pass
            except Exception as e:
                print(f"[Briefing Kokoro TTS Warning]: {e}")

        threading.Thread(target=_speech_worker, daemon=True).start()

    def check_and_trigger_daily_briefing(self, deliver_audio: bool = False) -> BriefingCard:
        """
        Called on workstation unlock or daily first access.
        Always returns today's unified briefing card (reloading persisted SQLite cache
        after same-day restarts instead of returning None) and speaks at most once per day.
        """
        today_str = date.today().isoformat()
        last_date = self._get_pref("last_briefing_date")
        should_speak = bool(deliver_audio and last_date != today_str)
        return self.generate_tactical_briefing(force=False, deliver_audio=should_speak)

    # -------------------------------------------------------------
    # UNIFIED CHAT / VOICE ENTRYPOINT (BACKWARD COMPATIBLE)
    # -------------------------------------------------------------
    def generate_briefing(
        self,
        force: Any = False,
        dry_run: bool = False,
        user_name: Optional[str] = None,
    ) -> BriefingResponse:
        """
        Unified chat/voice briefing entrypoint sharing the exact same daily card
        as `generate_tactical_briefing`. Supports both modern `generate_briefing(force=..., dry_run=...)`
        and legacy `generate_briefing("Chen", dry_run=True)` / `generate_briefing(user_name="Chen")`.
        """
        if isinstance(force, str) and user_name is None:
            user_name = force
            force = False
        force_bool = bool(force)

        card = self.generate_tactical_briefing(
            force=force_bool,
            deliver_audio=False,
            skip_llm=dry_run,
            persist=not dry_run,
        )
        display_text = "\n".join(card["bullets"])
        spoken = card["spoken_text"]
        voice_text = f"Good morning {user_name}! {spoken}" if user_name else spoken

        data = dict(card)
        data["voice_response"] = voice_text
        data["components"] = card["telemetry"]
        return BriefingResponse(display_text, data=data)

    def launch_workspace(self, mode: str, dry_run: bool = False) -> Dict[str, Any]:
        """Workspace profiles: coding / gaming."""
        clean_mode = (mode or "").strip().lower()
        if any(w in clean_mode for w in ["code", "coding", "dev", "program"]):
            if self.model_mgr is not None:
                self.model_mgr.set_game_mode(False, dry_run=dry_run)
            if self.file_mgr is not None:
                self.file_mgr.open_in_explorer(PROJECT_ROOT, dry_run=dry_run)
            return {
                "status": "activated",
                "action": "launch_workspace",
                "mode": "coding",
                "voice_response": "Coding workspace active. Game mode disabled and project folder opened in Explorer.",
            }
        elif "game" in clean_mode:
            if self.model_mgr is not None:
                self.model_mgr.set_game_mode(True, dry_run=dry_run)
            if self.dispatcher is not None:
                self.dispatcher.launch_app(
                    "steam",
                    dry_run=dry_run,
                    raw_trigger=f"briefing_workspace:{clean_mode}",
                    route="briefing.gaming",
                )
            return {
                "status": "activated",
                "action": "launch_workspace",
                "mode": "gaming",
                "voice_response": "Gaming workspace active. Game mode enabled, VRAM freed, and Steam launched.",
            }
        return {
            "status": "unknown_mode",
            "action": "launch_workspace",
            "mode": clean_mode,
            "voice_response": f"Workspace mode '{clean_mode}' is not recognized. Please choose coding or gaming.",
        }

    def activate_profile(self, mode: str, dry_run: bool = False) -> Dict[str, Any]:
        return self.launch_workspace(mode, dry_run=dry_run)

    def gather_context(self) -> Dict[str, Any]:
        """Alias for collect_tactical_telemetry."""
        return self.collect_tactical_telemetry()


# Aliases
BriefingEngine = BriefingAndWorkspaces
DailyBriefing = BriefingAndWorkspaces
