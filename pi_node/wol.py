"""
Project Libra — Raspberry Pi 4 Wake-on-LAN & Local Speaker Confirmation (Phase 2, Day 9).

Builds and sends standard 102-byte IEEE Wake-on-LAN magic packets to wake the
Main PC's 2.5GbE NIC, and speaks a concise local confirmation aloud via the Pi 4
speaker (with non-blocking timeouts and guaranteed socket/audio cleanup in `finally`).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger("libra.pi_wol")

_MAC_HEX_RE = re.compile(r"^[0-9a-fA-F]{12}$")


@dataclass(frozen=True)
class WolResult:
    ok: bool
    mac: str
    broadcast: str
    port: int
    packets_sent: int
    error: str = ""


def normalize_mac(mac_address: str) -> str:
    """
    Validates and normalizes a MAC address into uppercase colon-separated form
    (`AA:BB:CC:DD:EE:FF`). Raises `ValueError` on empty, placeholder, or malformed input.
    """
    raw = str(mac_address or "").strip()
    if not raw or raw.upper().startswith(("YOUR_", "REDACTED", "REPLACE_")):
        raise ValueError("PC MAC address is not configured.")
    cleaned = re.sub(r"[:\-\.\s]", "", raw)
    if not _MAC_HEX_RE.match(cleaned):
        raise ValueError(f"Invalid MAC address format: {mac_address!r}")
    upper = cleaned.upper()
    return ":".join(upper[i:i + 2] for i in range(0, 12, 2))


def build_magic_packet(mac_address: str) -> bytes:
    """Builds the 102-byte Wake-on-LAN magic packet (6x 0xFF + 16x 6-byte MAC)."""
    norm = normalize_mac(mac_address)
    mac_bytes = bytes.fromhex(norm.replace(":", ""))
    packet = (b"\xff" * 6) + (mac_bytes * 16)
    assert len(packet) == 102
    return packet


def send_wol_packet(
    mac_address: str,
    *,
    broadcast: str = "255.255.255.255",
    port: int = 9,
    repeat_count: int = 3,
    socket_factory: Optional[Callable[[], Any]] = None,
) -> WolResult:
    """
    Sends `repeat_count` idempotent UDP Wake-on-LAN magic packets to `(broadcast, port)`.
    Fail-closed: returns `WolResult(ok=False, error=...)` on invalid MAC/port or socket error.
    Always closes the UDP socket in `finally`.
    """
    try:
        norm_mac = normalize_mac(mac_address)
        packet = build_magic_packet(norm_mac)
    except ValueError as exc:
        return WolResult(
            ok=False,
            mac="",
            broadcast=str(broadcast or ""),
            port=int(port or 9),
            packets_sent=0,
            error=str(exc),
        )

    bcast = str(broadcast or "255.255.255.255").strip()
    if not bcast:
        bcast = "255.255.255.255"
    try:
        udp_port = int(port)
        if not (1 <= udp_port <= 65535):
            raise ValueError("port out of range")
    except (TypeError, ValueError):
        return WolResult(
            ok=False,
            mac=norm_mac,
            broadcast=bcast,
            port=9,
            packets_sent=0,
            error=f"Invalid UDP port: {port!r}",
        )

    count = max(1, min(10, int(repeat_count or 1)))
    sock = None
    sent = 0
    try:
        sock = (
            socket_factory()
            if callable(socket_factory)
            else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        )
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(2.0)
        for _ in range(count):
            sock.sendto(packet, (bcast, udp_port))
            sent += 1
        logger.info(f"[PiWoL] Sent {sent} magic packet(s) to {norm_mac} via {bcast}:{udp_port}")
        return WolResult(
            ok=True,
            mac=norm_mac,
            broadcast=bcast,
            port=udp_port,
            packets_sent=sent,
        )
    except Exception as exc:
        logger.warning(f"[PiWoL] Failed to send WoL packet to {norm_mac}: {exc}")
        return WolResult(
            ok=False,
            mac=norm_mac,
            broadcast=bcast,
            port=udp_port,
            packets_sent=sent,
            error=str(exc),
        )
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


_CAPTURE_CONTROL_RE = re.compile(
    r"(?:\bmic\w*|\bcapture\w*|\badc\w*|internal\s+mic|\binput\w*|\brec\d*\b|\brecord\w*)",
    re.IGNORECASE,
)
_SCONTROL_NAME_RE = re.compile(r"Simple mixer control '([^']+)'")
_PLAYBACK_CONTROL_PRIORITY = ("PCM", "Speaker", "Headphone", "Master")

_VOLUME_EXCLUDE_RE = re.compile(r"\b(?:timer|alarm|reminder|weather|temperature|degrees|minute|minutes|second|seconds|hour|hours)\b", re.IGNORECASE)
_MUTE_SPEAKER_RE = re.compile(
    r"\b(?:mute(?:\s+(?:the|my|pi))?\s+(?:speaker|volume|audio|sound)|(?:speaker|volume)\s+mute)\b",
    re.IGNORECASE,
)
_VOLUME_SET_RE = re.compile(
    r"(?:\b(?:set|change|turn|adjust|put|make|keep)\b.{0,30}\b(?:volume|speaker)\b.{0,20}?\b(\d{1,3})\s*(?:%|percent)?\b)"
    r"|(?:\b(?:speaker\s+volume|volume\s+speaker|volume)\b(?:\s+(?:to|at|level))?\s+(\d{1,3})\s*(?:%|percent)?\b)",
    re.IGNORECASE,
)


def parse_speaker_volume_command(transcript: str) -> Optional[int]:
    """
    Deterministically parses natural Pi speaker volume commands without calling an LLM.
    Examples:
      - 'set speaker volume to 25%' -> 25
      - 'change the volume speaker to 30%' -> 30
      - 'change volume to 20 percent' -> 20
      - 'speaker volume 15%' -> 15
      - 'volume 35' -> 35
      - 'mute speaker' -> 0
    Clamps 0/'mute' to 0, 1..4 to 5, and >100 to 100. Returns None if not a volume command.
    """
    clean = str(transcript or "").strip()
    if not clean or _VOLUME_EXCLUDE_RE.search(clean):
        return None
    if _MUTE_SPEAKER_RE.search(clean):
        return 0
    m = _VOLUME_SET_RE.search(clean)
    if not m:
        return None
    raw_num = m.group(1) or m.group(2)
    if raw_num is None:
        return None
    try:
        val = int(raw_num)
    except ValueError:
        return None
    if val <= 0:
        return 0
    if val < 5:
        return 5
    return min(100, val)


def _is_capture_control(name: str) -> bool:
    clean = str(name or "").strip()
    if not clean:
        return True
    return bool(_CAPTURE_CONTROL_RE.search(clean))


def _discover_alsa_playback_controls(
    amixer_bin: str,
    card: str,
    *,
    timeout_sec: float = 3.0,
) -> list[str]:
    """Queries `amixer -c <card> scontrols` and returns non-capture playback controls."""
    cmd = [amixer_bin, "-c", str(card), "scontrols"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if proc.returncode != 0:
            logger.warning(
                "[PiSpeaker] ALSA control discovery failed (rc=%s): %s | stderr=%s",
                proc.returncode,
                " ".join(cmd),
                (proc.stderr or "").strip(),
            )
            return []
        found = _SCONTROL_NAME_RE.findall(proc.stdout or "")
        playback: list[str] = []
        seen_low: set[str] = set()
        for name in found:
            clean = name.strip()
            low = clean.lower()
            if not clean or low in seen_low or _is_capture_control(clean):
                continue
            seen_low.add(low)
            playback.append(clean)
        logger.info("[PiSpeaker] %s -> discovered playback controls=%s", " ".join(cmd), playback)
        return playback
    except Exception as exc:
        logger.warning("[PiSpeaker] ALSA control discovery error: %s | err=%s", " ".join(cmd), exc)
        return []


def set_alsa_volume(
    percent: int,
    *,
    control: str = "Master",
    card: str = "S2816",
    timeout_sec: float = 3.0,
) -> bool:
    """
    Sets Pi 4 ALSA playback volume (0-100%) safely via `amixer` without shell=True.
    Dynamically inspects `amixer -c <card> scontrols` (excluding capture/mic controls)
    and falls back through PCM/Speaker/Headphone/Master on the target card and default card.
    """
    clamped = max(0, min(100, int(percent)))
    amixer_bin = shutil.which("amixer")
    if not amixer_bin:
        logger.warning("[PiSpeaker] amixer not found; cannot set ALSA volume to %d%%", clamped)
        return False

    clean_card = str(card or "").strip()
    clean_control = str(control or "").strip()
    attempts: list[tuple[tuple[str, ...], str]] = []
    seen_attempts: set[tuple[tuple[str, ...], str]] = set()

    def _add_attempt(card_args: tuple[str, ...], ctl_name: str) -> None:
        if not ctl_name or _is_capture_control(ctl_name):
            return
        key = (card_args, ctl_name)
        if key not in seen_attempts:
            seen_attempts.add(key)
            attempts.append(key)

    if clean_card:
        card_args = ("-c", clean_card)
        discovered = _discover_alsa_playback_controls(amixer_bin, clean_card, timeout_sec=timeout_sec)
        if discovered:
            disc_by_low = {c.lower(): c for c in discovered}
            if clean_control and not _is_capture_control(clean_control):
                matched = disc_by_low.get(clean_control.lower())
                if matched:
                    _add_attempt(card_args, matched)
            for prio in _PLAYBACK_CONTROL_PRIORITY:
                matched = disc_by_low.get(prio.lower())
                if matched:
                    _add_attempt(card_args, matched)
            for rem in discovered:
                _add_attempt(card_args, rem)
        for fb in _PLAYBACK_CONTROL_PRIORITY:
            _add_attempt(card_args, fb)

    default_args: tuple[str, ...] = ()
    if clean_control and not _is_capture_control(clean_control):
        _add_attempt(default_args, clean_control)
    for fb in _PLAYBACK_CONTROL_PRIORITY:
        _add_attempt(default_args, fb)

    for card_args, ctl in attempts:
        cmd = [amixer_bin, *card_args, "-q", "sset", ctl, f"{clamped}%"]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            if proc.returncode == 0:
                logger.info("[PiSpeaker] ALSA volume command succeeded: %s (volume=%d%%)", " ".join(cmd), clamped)
                return True
            logger.warning(
                "[PiSpeaker] ALSA volume command failed (rc=%s): %s | stderr=%s",
                proc.returncode,
                " ".join(cmd),
                (proc.stderr or "").strip(),
            )
        except Exception as exc:
            logger.warning("[PiSpeaker] ALSA volume command error: %s | err=%s", " ".join(cmd), exc)
    return False


def resolve_piper_model_path(piper_model: str, *, home_dir: Optional[str] = None) -> str:
    """
    Resolves a relative Piper voice model name (e.g. `en_US-amy-medium`) to a full
    `.onnx` file path (checking `~/.local/share/piper/<model>.onnx`, nested dirs,
    `/usr/share/piper-voices/`, and cwd) before passing it to the `piper` CLI.
    """
    clean = str(piper_model or "").strip()
    if not clean:
        return ""
    expanded = os.path.expanduser(clean)
    if os.path.isfile(expanded):
        return expanded

    fname = clean if clean.lower().endswith(".onnx") else f"{clean}.onnx"
    stem = fname[:-5] if fname.lower().endswith(".onnx") else clean
    base_home = os.path.expanduser(home_dir) if home_dir else os.path.expanduser("~")
    candidates = [
        os.path.join(base_home, ".local", "share", "piper", fname),
        os.path.join(base_home, ".local", "share", "piper", stem, fname),
        os.path.join("/usr/share/piper-voices", fname),
        os.path.join(os.getcwd(), fname),
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return expanded


def _speak_via_piper_http(text: str, piper_http_url: str, *, timeout_sec: float = 8.0) -> bool:
    """Requests WAV audio from an optional Piper HTTP endpoint (e.g. on chenserver) and plays via aplay."""
    clean_url = str(piper_http_url or "").strip()
    if not clean_url:
        return False
    aplay_bin = shutil.which("aplay")
    if not aplay_bin:
        return False
    try:
        import requests

        resp = requests.post(clean_url, json={"text": text}, timeout=timeout_sec)
        if resp.status_code == 200 and resp.content:
            subprocess.run(
                [aplay_bin, "-q", "-"],
                input=resp.content,
                check=True,
                timeout=max(30.0, timeout_sec + 15.0),
            )
            logger.info("[PiSpeaker] TTS playback succeeded via backend=piper (http=%s)", clean_url)
            return True
    except Exception as exc:
        logger.warning(f"[PiSpeaker] Piper HTTP TTS failed: {exc}")
    return False


def _speak_via_piper_cli(text: str, piper_model: str, *, timeout_sec: float = 15.0) -> bool:
    """Synthesizes natural speech locally via Piper CLI (`piper --model <resolved.onnx> --output_file -`) -> `aplay`."""
    piper_bin = shutil.which("piper")
    aplay_bin = shutil.which("aplay")
    if not (piper_bin and aplay_bin and piper_model):
        return False
    resolved_model = resolve_piper_model_path(piper_model)
    try:
        synth = subprocess.run(
            [piper_bin, "--model", resolved_model, "--output_file", "-"],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=timeout_sec,
            check=True,
        )
        if synth.stdout:
            subprocess.run(
                [aplay_bin, "-q", "-"],
                input=synth.stdout,
                check=True,
                timeout=max(30.0, timeout_sec + 15.0),
            )
            logger.info("[PiSpeaker] TTS playback succeeded via backend=piper (model=%s)", resolved_model)
            return True
    except Exception as exc:
        logger.warning(f"[PiSpeaker] Local Piper CLI failed (model={resolved_model}): {exc}")
    return False


def speak_local(
    text: str,
    *,
    tts_command: str = "espeak-ng",
    piper_model: str = "en_US-amy-medium",
    piper_http_url: str = "",
    timeout_sec: float = 8.0,
    fallback_tone: bool = True,
    output_device_index: Optional[int] = None,
) -> bool:
    """
    Speaks text aloud on the Pi 4 speaker using a natural-voice priority chain:
      1. Optional Piper HTTP TTS endpoint (`piper_http_url`, e.g. chenserver)
      2. Local Piper TTS CLI (`piper_model`, resolving `~/.local/share/piper/<model>.onnx`)
      3. Last-resort `espeak-ng` / `espeak` (never `shell=True`)
      4. Short speaker chime fallback via `pi_node.audio_check.play_speaker_test_tone`
    """
    clean = str(text or "").strip()
    if not clean:
        return False

    # 1. Optional Piper HTTP TTS (e.g. chenserver)
    if piper_http_url and _speak_via_piper_http(clean, piper_http_url, timeout_sec=timeout_sec):
        return True

    # 2. Local Piper TTS CLI
    if piper_model and _speak_via_piper_cli(clean, piper_model, timeout_sec=max(timeout_sec, 12.0)):
        return True

    # 3. Last-resort espeak-ng / espeak fallback
    candidates = [tts_command] if tts_command else []
    for fallback_bin in ("espeak-ng", "espeak"):
        if fallback_bin not in candidates:
            candidates.append(fallback_bin)

    for binary in candidates:
        resolved = shutil.which(binary)
        if not resolved:
            continue
        try:
            proc = subprocess.run(
                [resolved, "-s", "165", clean],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            if proc.returncode == 0:
                logger.info("[PiSpeaker] TTS playback succeeded via backend=espeak-ng (bin=%s)", binary)
                return True
        except Exception as exc:
            logger.warning(f"[PiSpeaker] TTS '{binary}' failed: {exc}")

    # 4. Speaker chime fallback
    if fallback_tone:
        try:
            from pi_node.audio_check import play_speaker_test_tone

            return bool(
                play_speaker_test_tone(
                    freq_hz=660.0,
                    duration_sec=0.25,
                    output_device_index=output_device_index,
                )
            )
        except Exception as exc:
            logger.warning(f"[PiSpeaker] Fallback tone failed: {exc}")
    return False
