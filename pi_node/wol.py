"""
Project Libra — Raspberry Pi 4 Wake-on-LAN & Local Speaker Confirmation (Phase 2, Day 9).

Builds and sends standard 102-byte IEEE Wake-on-LAN magic packets to wake the
Main PC's 2.5GbE NIC, and speaks a concise local confirmation aloud via the Pi 4
speaker (with non-blocking timeouts and guaranteed socket/audio cleanup in `finally`).
"""

from __future__ import annotations

import logging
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


def set_alsa_volume(percent: int, *, control: str = "Master", timeout_sec: float = 3.0) -> bool:
    """Sets Pi 4 ALSA playback volume (0-100%) safely via `amixer` without shell=True."""
    amixer_bin = shutil.which("amixer")
    if not amixer_bin:
        return False
    clamped = max(0, min(100, int(percent)))
    controls = [control] if control else []
    for fb in ("Master", "PCM", "Speaker"):
        if fb not in controls:
            controls.append(fb)
    for ctl in controls:
        try:
            proc = subprocess.run(
                [amixer_bin, "-q", "sset", ctl, f"{clamped}%"],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            if proc.returncode == 0:
                logger.info(f"[PiSpeaker] Set ALSA {ctl} volume to {clamped}%")
                return True
        except Exception as exc:
            logger.warning(f"[PiSpeaker] amixer {ctl} failed: {exc}")
    return False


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
            return True
    except Exception as exc:
        logger.warning(f"[PiSpeaker] Piper HTTP TTS failed: {exc}")
    return False


def _speak_via_piper_cli(text: str, piper_model: str, *, timeout_sec: float = 15.0) -> bool:
    """Synthesizes natural speech locally via Piper CLI (`piper --model ... --output-raw`) -> `aplay`."""
    piper_bin = shutil.which("piper")
    aplay_bin = shutil.which("aplay")
    if not (piper_bin and aplay_bin and piper_model):
        return False
    try:
        synth = subprocess.run(
            [piper_bin, "--model", str(piper_model), "--output_file", "-"],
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
            return True
    except Exception as exc:
        logger.warning(f"[PiSpeaker] Local Piper CLI failed: {exc}")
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
      2. Local Piper TTS CLI (`piper_model`, e.g. `en_US-amy-medium` / `en_US-lessac-medium`)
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
