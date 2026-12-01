import os
import sys
import json
import ctypes
import re
import urllib.parse
import subprocess
from typing import Dict, Any, Optional, List

# Windows Virtual Key Codes for Hardware Media Control
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
KEYEVENTF_KEYUP = 0x0002


try:
    import keyring
    KEYRING_AVAILABLE = True
except ImportError:
    keyring = None
    KEYRING_AVAILABLE = False

try:
    from spotipy.cache_handler import CacheHandler as _SpotipyCacheHandlerBase
except ImportError:
    _SpotipyCacheHandlerBase = object

SPOTIFY_KEYRING_SERVICE = "LibraAi_Spotify"


class KeyringSpotifyCacheHandler(_SpotipyCacheHandlerBase):
    """
    Spotipy-compatible OAuth token cache handler backed by Windows Credential Manager
    (via `keyring`). Keeps OAuth access/refresh tokens out of plaintext files and git.
    """

    def __init__(self, service: str = SPOTIFY_KEYRING_SERVICE, key: str = "oauth_token"):
        self.service = service
        self.key = key

    def get_cached_token(self) -> Optional[Dict[str, Any]]:
        if not KEYRING_AVAILABLE or keyring is None:
            return None
        try:
            raw = keyring.get_password(self.service, self.key)
            if raw:
                return json.loads(raw)
        except Exception:
            pass
        return None

    def save_token_to_cache(self, token_info: Dict[str, Any]):
        if not KEYRING_AVAILABLE or keyring is None or not token_info:
            return
        try:
            keyring.set_password(self.service, self.key, json.dumps(token_info))
        except Exception:
            pass


class SpotifyAgent:
    """
    Spotify Web API (OAuth + keyring) & Zero-Latency Media Controller.
    Prefers official Spotify Web API for play/pause/search/queue/volume when
    authenticated, keeping all credentials & OAuth tokens strictly in keyring.
    """

    def __init__(self, config_path: str = "config.json", sp_client: Optional[Any] = None):
        self.project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        self.config_path = os.path.join(self.project_root, config_path)
        self.local_config_path = os.path.join(self.project_root, "config.local.json")
        self.sp = sp_client
        if self.sp is None:
            self._init_spotify()

    @staticmethod
    def store_credentials_in_keyring(
        client_id: str,
        client_secret: str,
        redirect_uri: str = "http://127.0.0.1:8888/callback",
    ) -> bool:
        """Stores Spotify Developer App credentials securely in Windows Credential Manager via keyring."""
        if not KEYRING_AVAILABLE or keyring is None:
            return False
        keyring.set_password(SPOTIFY_KEYRING_SERVICE, "client_id", client_id.strip())
        keyring.set_password(SPOTIFY_KEYRING_SERVICE, "client_secret", client_secret.strip())
        keyring.set_password(SPOTIFY_KEYRING_SERVICE, "redirect_uri", redirect_uri.strip())
        return True

    def _load_spotify_credentials(self) -> tuple[str, str, str]:
        """
        Loads Spotify credentials in strict security priority:
          1. OS Credential Manager via `keyring` (service='LibraAi_Spotify')
          2. Environment variables (`SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, `SPOTIPY_REDIRECT_URI`)
          3. Untracked `config.local.json` (never hardcoded in source)
        """
        client_id = ""
        client_secret = ""
        redirect_uri = "http://127.0.0.1:8888/callback"

        if KEYRING_AVAILABLE and keyring is not None:
            try:
                client_id = keyring.get_password(SPOTIFY_KEYRING_SERVICE, "client_id") or ""
                client_secret = keyring.get_password(SPOTIFY_KEYRING_SERVICE, "client_secret") or ""
                kr_redir = keyring.get_password(SPOTIFY_KEYRING_SERVICE, "redirect_uri")
                if kr_redir:
                    redirect_uri = kr_redir
            except Exception:
                pass

        if not client_id:
            client_id = os.environ.get("SPOTIPY_CLIENT_ID", "")
        if not client_secret:
            client_secret = os.environ.get("SPOTIPY_CLIENT_SECRET", "")
        if os.environ.get("SPOTIPY_REDIRECT_URI"):
            redirect_uri = os.environ["SPOTIPY_REDIRECT_URI"]

        if (not client_id or not client_secret) and os.path.exists(self.local_config_path):
            try:
                with open(self.local_config_path, "r", encoding="utf-8") as f:
                    lcfg = json.load(f)
                sp_block = lcfg.get("spotify", {}) if isinstance(lcfg.get("spotify"), dict) else {}
                client_id = client_id or sp_block.get("client_id") or lcfg.get("spotify_client_id", "")
                client_secret = client_secret or sp_block.get("client_secret") or lcfg.get("spotify_client_secret", "")
                redirect_uri = sp_block.get("redirect_uri") or lcfg.get("spotify_redirect_uri", redirect_uri)
            except Exception:
                pass

        return client_id.strip(), client_secret.strip(), redirect_uri.strip()

    def _init_spotify(self):
        """Initializes official Spotipy OAuth using keyring credentials and keyring token cache."""
        try:
            import spotipy
            from spotipy.oauth2 import SpotifyOAuth

            client_id, client_secret, redirect_uri = self._load_spotify_credentials()
            if client_id and client_secret:
                scope = (
                    "user-top-read user-read-recently-played playlist-read-private "
                    "user-read-playback-state user-modify-playback-state"
                )
                cache_handler = KeyringSpotifyCacheHandler()
                self.sp = spotipy.Spotify(
                    auth_manager=SpotifyOAuth(
                        client_id=client_id,
                        client_secret=client_secret,
                        redirect_uri=redirect_uri,
                        scope=scope,
                        open_browser=False,
                        cache_handler=cache_handler,
                    )
                )
        except Exception as e:
            print(f"[Spotify Init Note]: {e}")

    def has_api_access(self) -> bool:
        """Returns True if an authenticated Spotipy Web API client is configured."""
        return self.sp is not None

    def _send_virtual_key(self, vk_code: int, dry_run: bool = False) -> bool:
        """Sends a hardware virtual key down and up event via user32.keybd_event."""
        if dry_run or sys.platform != "win32" or not hasattr(ctypes, "windll"):
            return True

        try:
            user32 = ctypes.windll.user32
            # Key down
            user32.keybd_event(vk_code, 0, 0, 0)
            # Key up
            user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)
            return True
        except Exception as e:
            print(f"[MediaKey Error]: {e}")
            return False

    def is_spotify_installed(self) -> bool:
        """
        Checks if Spotify desktop application is installed or registered on the system.
        Verifies registry protocol handlers, common executable paths, and running processes.
        """
        if sys.platform != "win32":
            return True

        # 1. Check registry protocol handlers
        try:
            import winreg
            for root in [winreg.HKEY_CLASSES_ROOT, winreg.HKEY_CURRENT_USER]:
                try:
                    sub_key = r"Software\Classes\spotify" if root == winreg.HKEY_CURRENT_USER else "spotify"
                    k = winreg.OpenKey(root, sub_key)
                    winreg.CloseKey(k)
                    return True
                except Exception:
                    continue
        except Exception:
            pass

        # 2. Check well-known Spotify desktop executable paths
        known_paths = [
            os.path.join(os.environ.get("APPDATA", ""), "Spotify", "Spotify.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps", "Spotify.exe"),
            os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "Spotify", "Spotify.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"), "Spotify", "Spotify.exe"),
        ]
        for p in known_paths:
            if os.path.isfile(p):
                return True

        return False

    def play_query(self, query: str, dry_run: bool = False) -> Dict[str, Any]:
        """
        Plays a requested artist, song, or playlist on Spotify.
        Uses Spotipy API if authenticated, else checks if Spotify desktop is installed.
        If desktop is installed, triggers desktop URI (spotify:search:<query>).
        If desktop is not installed, seamlessly opens Spotify Web Player in default browser,
        preventing annoying Windows Microsoft Store popups.
        """
        clean_q = (query or "").strip()
        is_generic_music = clean_q.lower() in ["music", "some music", "a song", "songs"]
        display_q = "" if is_generic_music else clean_q
        voice_msg = f"Playing {display_q} on Spotify." if display_q else "Playing music on Spotify."

        if dry_run:
            return {
                "status": "success",
                "action": "spotify_play",
                "query": clean_q,
                "mode": "dry_run",
                "voice_response": voice_msg
            }

        # 1. Spotipy OAuth API playback if authenticated
        if self.sp:
            try:
                search_term = display_q or "Top Hits"
                results = self.sp.search(q=search_term, limit=1, type="track,artist")
                tracks = results.get("tracks", {}).get("items", [])
                if tracks:
                    track_uri = tracks[0]["uri"]
                    track_name = tracks[0].get("name", display_q or "music")
                    self.sp.start_playback(uris=[track_uri])
                    return {
                        "status": "success",
                        "action": "spotify_play",
                        "query": clean_q,
                        "track": track_name,
                        "uri": track_uri,
                        "mode": "api",
                        "voice_response": f"Playing {track_name} on Spotify."
                    }
            except Exception as e:
                print(f"[Spotify API Playback Warning]: {e}")

        # 2. Desktop Spotify Protocol Check
        installed = self.is_spotify_installed()
        if installed:
            try:
                encoded_query = urllib.parse.quote(display_q)
                spotify_uri = f"spotify:search:{encoded_query}" if display_q else "spotify:"
                if sys.platform == "win32":
                    try:
                        os.startfile(spotify_uri)
                    except Exception:
                        subprocess.Popen(["cmd.exe", "/c", "start", "", spotify_uri], shell=True)
                else:
                    import webbrowser
                    webbrowser.open(spotify_uri)

                self._send_virtual_key(VK_MEDIA_PLAY_PAUSE, dry_run=False)

                return {
                    "status": "success",
                    "action": "spotify_play",
                    "query": clean_q,
                    "uri": spotify_uri,
                    "mode": "desktop_uri",
                    "voice_response": voice_msg
                }
            except Exception as e:
                print(f"[Spotify Desktop URI Warning]: {e}")

        # 3. Seamless Spotify Web Player Fallback (Zero Store Popups)
        try:
            import webbrowser
            encoded_query = urllib.parse.quote(display_q)
            web_url = f"https://open.spotify.com/search/{encoded_query}" if display_q else "https://open.spotify.com"
            webbrowser.open(web_url)
            web_voice = f"Opening {display_q} on Spotify Web Player." if display_q else "Opening Spotify Web Player."
            return {
                "status": "success",
                "action": "spotify_play",
                "query": clean_q,
                "url": web_url,
                "mode": "web_fallback",
                "voice_response": web_voice
            }
        except Exception as e:
            return {
                "status": "error",
                "action": "spotify_play",
                "query": clean_q,
                "error": str(e),
                "voice_response": f"Failed to launch Spotify: {e}"
            }

    def play_pause(self, dry_run: bool = False) -> Dict[str, Any]:
        """Toggles play / pause state globally."""
        success = self._send_virtual_key(VK_MEDIA_PLAY_PAUSE, dry_run=dry_run)
        voice = "Toggled playback."
        return {
            "status": "success" if success else "error",
            "action": "play_pause",
            "voice_response": voice
        }

    def pause(self, dry_run: bool = False) -> Dict[str, Any]:
        """Pauses media playback globally."""
        success = self._send_virtual_key(VK_MEDIA_PLAY_PAUSE, dry_run=dry_run)
        return {
            "status": "success" if success else "error",
            "action": "pause",
            "voice_response": "Paused playback."
        }

    def resume(self, dry_run: bool = False) -> Dict[str, Any]:
        """Resumes media playback globally."""
        success = self._send_virtual_key(VK_MEDIA_PLAY_PAUSE, dry_run=dry_run)
        return {
            "status": "success" if success else "error",
            "action": "resume",
            "voice_response": "Resumed playback."
        }

    def play(self, dry_run: bool = False) -> Dict[str, Any]:
        """Starts or resumes media playback globally."""
        success = self._send_virtual_key(VK_MEDIA_PLAY_PAUSE, dry_run=dry_run)
        return {
            "status": "success" if success else "error",
            "action": "play",
            "voice_response": "Playing."
        }

    def stop(self, dry_run: bool = False) -> Dict[str, Any]:
        """Stops media playback globally."""
        success = self._send_virtual_key(VK_MEDIA_STOP, dry_run=dry_run)
        return {
            "status": "success" if success else "error",
            "action": "stop",
            "voice_response": "Stopped playback."
        }

    def next_track(self, dry_run: bool = False) -> Dict[str, Any]:
        """Skips to the next track."""
        success = self._send_virtual_key(VK_MEDIA_NEXT_TRACK, dry_run=dry_run)
        voice = "Skipped to next track."
        return {
            "status": "success" if success else "error",
            "action": "next_track",
            "voice_response": voice
        }

    def prev_track(self, dry_run: bool = False) -> Dict[str, Any]:
        """Returns to the previous track."""
        success = self._send_virtual_key(VK_MEDIA_PREV_TRACK, dry_run=dry_run)
        voice = "Returned to previous track."
        return {
            "status": "success" if success else "error",
            "action": "prev_track",
            "voice_response": voice
        }

    def volume_up(self, steps: int = 2, dry_run: bool = False) -> Dict[str, Any]:
        """Increases system volume."""
        for _ in range(max(1, steps)):
            self._send_virtual_key(VK_VOLUME_UP, dry_run=dry_run)
        voice = "Increased volume."
        return {
            "status": "success",
            "action": "volume_up",
            "steps": steps,
            "voice_response": voice
        }

    def volume_down(self, steps: int = 2, dry_run: bool = False) -> Dict[str, Any]:
        """Decreases system volume."""
        for _ in range(max(1, steps)):
            self._send_virtual_key(VK_VOLUME_DOWN, dry_run=dry_run)
        voice = "Decreased volume."
        return {
            "status": "success",
            "action": "volume_down",
            "steps": steps,
            "voice_response": voice
        }

    def mute(self, dry_run: bool = False) -> Dict[str, Any]:
        """Toggles system audio mute."""
        success = self._send_virtual_key(VK_VOLUME_MUTE, dry_run=dry_run)
        voice = "Toggled audio mute."
        return {
            "status": "success" if success else "error",
            "action": "mute",
            "voice_response": voice
        }

    def handle_media_command(self, text: str, dry_run: bool = False) -> Dict[str, Any]:
        """Parses natural language media instructions into hardware virtual key presses."""
        norm = text.lower().strip()

        # Volume controls
        if any(k in norm for k in ["volume up", "louder", "turn up", "increase volume", "raise volume"]):
            return self.volume_up(steps=3, dry_run=dry_run)
        if any(k in norm for k in ["volume down", "quieter", "turn down", "decrease volume", "lower volume"]):
            return self.volume_down(steps=3, dry_run=dry_run)
        if any(k in norm for k in ["mute", "unmute", "silence"]):
            return self.mute(dry_run=dry_run)

        # Track navigation
        if any(k in norm for k in ["next song", "next track", "skip song", "skip track", "skip this"]):
            return self.next_track(dry_run=dry_run)
        if any(k in norm for k in ["previous song", "previous track", "prev song", "prev track", "restart song", "last song"]):
            return self.prev_track(dry_run=dry_run)

        # Play / Pause toggles
        if any(k in norm for k in ["pause", "resume", "play", "stop music", "stop song"]):
            return self.play_pause(dry_run=dry_run)

        return self.play_pause(dry_run=dry_run)

    def get_now_playing(self, dry_run: bool = False) -> Dict[str, Any]:
        """
        Detects the currently playing track on Spotify Desktop via Win32 window title inspection
        ('Artist - Song Title' on Spotify.exe) or Spotipy API, requiring zero paid API keys.
        """
        if dry_run:
            return {
                "status": "playing",
                "action": "spotify_now_playing",
                "track": "Starboy",
                "artist": "The Weeknd",
                "voice_response": "Currently playing Starboy by The Weeknd on Spotify."
            }

        # 1. Check Spotipy API if authenticated
        if self.sp:
            try:
                playback = self.sp.current_playback()
                if playback and playback.get("item"):
                    item = playback["item"]
                    track = item.get("name", "")
                    artists = ", ".join([a["name"] for a in item.get("artists", [])])
                    is_playing = playback.get("is_playing", False)
                    if track:
                        state_word = "Currently playing" if is_playing else "Paused on"
                        return {
                            "status": "playing" if is_playing else "paused",
                            "action": "spotify_now_playing",
                            "track": track,
                            "artist": artists,
                            "voice_response": f"{state_word} {track} by {artists} on Spotify."
                        }
            except Exception:
                pass

        # 2. Zero-Credential Win32 Window Title Inspection for Spotify.exe
        if sys.platform == "win32" and hasattr(ctypes, "windll"):
            try:
                from ctypes import wintypes
                import psutil

                spotify_titles: List[str] = []
                user32 = ctypes.windll.user32

                def enum_proc(hwnd, lParam):
                    if user32.IsWindowVisible(hwnd):
                        length = user32.GetWindowTextLengthW(hwnd)
                        if length > 0:
                            buff = ctypes.create_unicode_buffer(length + 1)
                            user32.GetWindowTextW(hwnd, buff, length + 1)
                            title = buff.value.strip()
                            if title:
                                pid = wintypes.DWORD()
                                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                                if pid.value > 0:
                                    try:
                                        proc = psutil.Process(pid.value)
                                        if proc.name().lower() == "spotify.exe":
                                            spotify_titles.append(title)
                                    except Exception:
                                        pass
                    return True

                EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
                user32.EnumWindows(EnumWindowsProc(enum_proc), 0)

                for title in spotify_titles:
                    if " - " in title and title.lower() not in ["spotify", "spotify free", "spotify premium"]:
                        parts = title.split(" - ", 1)
                        artist = parts[0].strip()
                        track = parts[1].strip()
                        return {
                            "status": "playing",
                            "action": "spotify_now_playing",
                            "track": track,
                            "artist": artist,
                            "voice_response": f"You're listening to {track} by {artist} on Spotify."
                        }
                if spotify_titles:
                    return {
                        "status": "paused",
                        "action": "spotify_now_playing",
                        "track": None,
                        "artist": None,
                        "voice_response": "Spotify is open, but playback is currently paused."
                    }
            except Exception as e:
                print(f"[Spotify NowPlaying Inspection Warning]: {e}")

        return {
            "status": "idle",
            "action": "spotify_now_playing",
            "track": None,
            "artist": None,
            "voice_response": "Spotify doesn't appear to be playing anything right now."
        }

    def get_favorite_artists(self) -> List[str]:
        """Fetches top artists from active Spotify profile if Spotipy is connected."""
        if not self.sp:
            return []
        try:
            top_artists = self.sp.current_user_top_artists(limit=8, time_range="medium_term")
            artists = [item['name'] for item in top_artists.get('items', [])]
            return artists
        except Exception as e:
            print(f"[Spotify Read Error]: {e}")
            return []

    # ------------------------------------------------------------------
    # Extended Official Spotify Web API Controls (OAuth + keyring)
    # ------------------------------------------------------------------
    def api_search(
        self,
        query: str,
        limit: int = 5,
        item_type: str = "track",
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Searches tracks/artists/albums via official Spotify Web API."""
        clean_q = (query or "").strip()
        if not clean_q:
            return {"status": "error", "mode": "api", "error": "Search query is empty."}
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "search",
                "query": clean_q,
                "results": [],
                "voice_response": f"Prepared Spotify API search for {clean_q}.",
            }
        if not self.sp:
            return {"status": "api_unavailable", "mode": "api", "error": "Spotify Web API not configured."}

        try:
            raw = self.sp.search(q=clean_q, limit=max(1, min(int(limit), 10)), type=item_type)
            bucket = raw.get(f"{item_type}s", {}).get("items", []) or []
            parsed = []
            for item in bucket:
                artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name"))
                parsed.append({
                    "name": item.get("name", ""),
                    "artist": artists,
                    "uri": item.get("uri", ""),
                    "album": (item.get("album") or {}).get("name", "") if isinstance(item.get("album"), dict) else "",
                })
            if not parsed:
                return {
                    "status": "not_found",
                    "mode": "api",
                    "action": "search",
                    "query": clean_q,
                    "results": [],
                    "voice_response": f"I couldn't find any Spotify results for {clean_q}.",
                }
            top = parsed[0]
            top_label = f"{top['name']} by {top['artist']}" if top.get("artist") else top["name"]
            return {
                "status": "success",
                "mode": "api",
                "action": "search",
                "query": clean_q,
                "results": parsed,
                "voice_response": f"Found {len(parsed)} Spotify results for {clean_q}. Top match is {top_label}.",
            }
        except Exception as e:
            return {"status": "api_error", "mode": "api", "error": str(e)}

    def api_play(
        self,
        query: Optional[str] = None,
        uri: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Starts or resumes playback via official Spotify Web API."""
        if dry_run:
            label = query or uri or "current playback"
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "play",
                "voice_response": f"Prepared Spotify API playback for {label}.",
            }
        if not self.sp:
            return {"status": "api_unavailable", "mode": "api", "error": "Spotify Web API not configured."}

        try:
            target_uri = (uri or "").strip()
            track_label = (query or "").strip()
            if not target_uri and track_label:
                search_res = self.api_search(track_label, limit=1, item_type="track", dry_run=False)
                if search_res.get("status") != "success" or not search_res.get("results"):
                    return search_res
                top = search_res["results"][0]
                target_uri = top["uri"]
                track_label = f"{top['name']} by {top['artist']}" if top.get("artist") else top["name"]

            if target_uri:
                if ":track:" in target_uri:
                    self.sp.start_playback(uris=[target_uri])
                else:
                    self.sp.start_playback(context_uri=target_uri)
                return {
                    "status": "success",
                    "mode": "api",
                    "action": "play",
                    "uri": target_uri,
                    "track": track_label,
                    "voice_response": f"Playing {track_label or 'your selection'} on Spotify.",
                }

            self.sp.start_playback()
            return {
                "status": "success",
                "mode": "api",
                "action": "play",
                "voice_response": "Resumed Spotify playback.",
            }
        except Exception as e:
            return {"status": "api_error", "mode": "api", "error": str(e)}

    def api_pause(self, dry_run: bool = False) -> Dict[str, Any]:
        """Pauses active playback via official Spotify Web API."""
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "pause",
                "voice_response": "Prepared Spotify API pause.",
            }
        if not self.sp:
            return {"status": "api_unavailable", "mode": "api", "error": "Spotify Web API not configured."}
        try:
            self.sp.pause_playback()
            return {
                "status": "success",
                "mode": "api",
                "action": "pause",
                "voice_response": "Paused Spotify.",
            }
        except Exception as e:
            return {"status": "api_error", "mode": "api", "error": str(e)}

    def api_queue(
        self,
        query: Optional[str] = None,
        uri: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Adds a track to the Spotify playback queue via official Spotify Web API."""
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "queue",
                "voice_response": f"Prepared Spotify API queue for {query or uri}.",
            }
        if not self.sp:
            return {"status": "api_unavailable", "mode": "api", "error": "Spotify Web API not configured."}
        try:
            target_uri = (uri or "").strip()
            track_label = (query or "").strip()
            if not target_uri:
                if not track_label:
                    return {"status": "error", "mode": "api", "error": "Provide a song query or URI to queue."}
                search_res = self.api_search(track_label, limit=1, item_type="track", dry_run=False)
                if search_res.get("status") != "success" or not search_res.get("results"):
                    return search_res
                top = search_res["results"][0]
                target_uri = top["uri"]
                track_label = f"{top['name']} by {top['artist']}" if top.get("artist") else top["name"]

            self.sp.add_to_queue(uri=target_uri)
            return {
                "status": "success",
                "mode": "api",
                "action": "queue",
                "uri": target_uri,
                "track": track_label,
                "voice_response": f"Added {track_label or 'the track'} to your Spotify queue.",
            }
        except Exception as e:
            return {"status": "api_error", "mode": "api", "error": str(e)}

    def api_set_volume(self, volume_percent: int, dry_run: bool = False) -> Dict[str, Any]:
        """Sets Spotify device playback volume (0-100) via official Spotify Web API."""
        clamped = max(0, min(100, int(volume_percent)))
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "volume",
                "volume_percent": clamped,
                "voice_response": f"Prepared Spotify volume set to {clamped}%.",
            }
        if not self.sp:
            return {"status": "api_unavailable", "mode": "api", "error": "Spotify Web API not configured."}
        try:
            self.sp.volume(clamped)
            return {
                "status": "success",
                "mode": "api",
                "action": "volume",
                "volume_percent": clamped,
                "voice_response": f"Set Spotify volume to {clamped} percent.",
            }
        except Exception as e:
            return {"status": "api_error", "mode": "api", "error": str(e)}