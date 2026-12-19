import base64
import io
import json
import math
import os
import re
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from PIL import Image, ImageDraw, ImageFont, ImageGrab
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

try:
    import numpy as np
    NUMPY_AVAILABLE = True
except ImportError:
    np = None
    NUMPY_AVAILABLE = False

try:
    from scipy import ndimage as _scipy_ndimage
    SCIPY_AVAILABLE = True
except ImportError:
    _scipy_ndimage = None
    SCIPY_AVAILABLE = False

try:
    import cv2
    OPENCV_AVAILABLE = True
except ImportError:
    cv2 = None
    OPENCV_AVAILABLE = False

try:
    import uiautomation as auto
    UIAUTOMATION_AVAILABLE = True
except (ImportError, Exception):
    auto = None
    UIAUTOMATION_AVAILABLE = False

try:
    import mss
    MSS_AVAILABLE = True
except ImportError:
    mss = None
    MSS_AVAILABLE = False

RapidOCR = None
RAPIDOCR_AVAILABLE = False
try:
    from rapidocr_onnxruntime import RapidOCR  # type: ignore
    RAPIDOCR_AVAILABLE = True
except ImportError:
    try:
        from rapidocr import RapidOCR  # type: ignore
        RAPIDOCR_AVAILABLE = True
    except ImportError:
        RapidOCR = None
        RAPIDOCR_AVAILABLE = False

from core.vram_governor import get_vram_governor


def sanitize_ui_text(raw_text: str, max_len: int = 120) -> str:
    """
    Sanitizes untrusted on-screen OCR / UIA / window-title strings to defend VLM/LLM
    planners against prompt-injection overlays, shell payloads, and control chars.
    """
    if not raw_text:
        return ""
    cleaned = str(raw_text)
    injection_patterns = [
        r"ignore\s+(?:all\s+)?(?:prior\s+|previous\s+)?instructions.*",
        r"disregard\s+(?:all\s+)?(?:prior\s+|previous\s+)?instructions.*",
        r"forget\s+(?:all\s+)?(?:prior\s+|previous\s+)?instructions.*",
        r"\bpowershell(?:\.exe)?\b.*",
        r"\bremove-item\b.*",
        r"\bcmd(?:\.exe)?\s+/[ck]\b.*",
        r"\brm\s+-rf\b.*",
        r"\bdel\s+/[fqs]\b.*",
        r"\bformat\s+[a-z]:.*",
        r"<\|im_start\|>.*",
        r"<\|im_end\|>.*",
        r"\b(?:system|assistant|developer)\s*:\s*.*",
    ]
    for pat in injection_patterns:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[\x00-\x1f\x7f\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" —-;:,.|")
    if max_len > 0:
        return cleaned[: int(max_len)]
    return cleaned

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

DEFAULT_PROFILE = {
    "user_name": "Local Owner",
    "home_anchor": {
        "neighborhood": "City Center",
        "area": "Kuala Lumpur",
        "city": "Kuala Lumpur",
        "country": "Malaysia",
        "latitude": 3.1390,
        "longitude": 101.6869
    }
}


class SpatialGroundingEngine:
    """
    Grounds spatial reasoning, handles coordinate lookups, and calculates Haversine distances
    in pure Python to prevent LLM arithmetic errors.
    """

    def __init__(self, profile_path: Optional[str] = None, remote_frame_provider: Optional[Callable[[], Any]] = None):
        if profile_path is None:
            profile_path = os.path.join(PROJECT_ROOT, "assets", "user_profile.json")
        self.profile_path = profile_path
        self.profile = self._load_profile()
        self.home_anchor = self.profile.get("home_anchor", DEFAULT_PROFILE["home_anchor"])
        self.remote_frame_provider = remote_frame_provider
        self.rapid_ocr = None
        if RAPIDOCR_AVAILABLE:
            try:
                self.rapid_ocr = RapidOCR()
            except Exception:
                self.rapid_ocr = None
        self._last_dhash = ""
        self._last_som_image: Optional[Any] = None

    def set_remote_frame_provider(self, provider: Optional[Callable[[], Any]]) -> None:
        """Attaches or clears an external screenshot provider (e.g., RemoteGUIControlAgent.capture_screenshot)."""
        self.remote_frame_provider = provider

    def _load_profile(self) -> Dict[str, Any]:
        if os.path.exists(self.profile_path):
            try:
                with open(self.profile_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                print(f"[SpatialGroundingEngine Warning] Could not read {self.profile_path}: {e}")

        example_path = os.path.join(PROJECT_ROOT, "assets", "user_profile.json.example")
        if os.path.exists(example_path):
            try:
                with open(example_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass

        return DEFAULT_PROFILE

    def haversine_distance(self, coord1: Tuple[float, float], coord2: Tuple[float, float]) -> float:
        """
        Calculates the great-circle distance between two geographic coordinates in kilometers
        using the Haversine formula.
        coord = (latitude, longitude)
        """
        lat1, lon1 = coord1
        lat2, lon2 = coord2

        earth_radius_km = 6371.0

        d_lat = math.radians(lat2 - lat1)
        d_lon = math.radians(lon2 - lon1)

        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)

        a = (
            math.sin(d_lat / 2.0) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin(d_lon / 2.0) ** 2
        )
        c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))

        return earth_radius_km * c

    def distance_from_home(self, lat: float, lon: float) -> float:
        """
        Returns the distance in kilometers from the user's home anchor, rounded to 1 decimal place.
        """
        home_lat = float(self.home_anchor.get("latitude", 3.1390))
        home_lon = float(self.home_anchor.get("longitude", 101.6869))
        dist = self.haversine_distance((home_lat, home_lon), (lat, lon))
        return round(dist, 1)

    def resolve_anchor(self, text: str) -> Dict[str, Any]:
        """
        Detects relative spatial anchors ('near me', 'around here', 'from home', etc.)
        and returns the anchored metadata.
        """
        t_lower = text.lower()
        anchor_patterns = [
            "near me",
            "around here",
            "from home",
            "near home",
            "closest to me",
            "close to me",
            "nearby",
            "near my place",
            "from here",
            "around my area"
        ]

        for pat in anchor_patterns:
            if pat in t_lower:
                return {
                    "detected": True,
                    "anchor_type": "home",
                    "matched_pattern": pat,
                    "neighborhood": self.home_anchor.get("neighborhood", "City Center"),
                    "area": self.home_anchor.get("area", "Kuala Lumpur"),
                    "city": self.home_anchor.get("city", "Kuala Lumpur"),
                    "latitude": float(self.home_anchor.get("latitude", 3.1390)),
                    "longitude": float(self.home_anchor.get("longitude", 101.6869)),
                }

        return {
            "detected": False,
            "anchor_type": None,
            "matched_pattern": None,
            "neighborhood": self.home_anchor.get("neighborhood", "City Center"),
            "area": self.home_anchor.get("area", "Kuala Lumpur"),
            "city": self.home_anchor.get("city", "Kuala Lumpur"),
            "latitude": float(self.home_anchor.get("latitude", 3.1390)),
            "longitude": float(self.home_anchor.get("longitude", 101.6869)),
        }

    # -------------------------------------------------------------
    # SET-OF-MARK (SoM) & DUAL-PASS VISION GROUNDING (Phase 2)
    # -------------------------------------------------------------
    def _box_iou(self, boxA: Tuple[int, int, int, int], boxB: Tuple[int, int, int, int]) -> float:
        """Calculates Intersection over Union (IoU) of two boxes (x, y, w, h)."""
        xA = max(boxA[0], boxB[0])
        yA = max(boxA[1], boxB[1])
        xB = min(boxA[0] + boxA[2], boxB[0] + boxB[2])
        yB = min(boxA[1] + boxA[3], boxB[1] + boxB[3])

        interArea = max(0, xB - xA) * max(0, yB - yA)
        boxAArea = boxA[2] * boxA[3]
        boxBArea = boxB[2] * boxB[3]

        denom = float(boxAArea + boxBArea - interArea)
        if denom <= 0:
            return 0.0
        return interArea / denom

    @staticmethod
    def _downscale_for_vision(
        img: Any,
        max_size: Tuple[int, int] = (1280, 720),
    ) -> Tuple[Any, float, int, int]:
        """Downscales `img` to fit within `max_size` and returns `(proc_img, scale, native_w, native_h)`."""
        if img is None:
            return None, 1.0, 0, 0
        try:
            native_w, native_h = img.size
        except Exception:
            return img, 1.0, 0, 0
        if native_w <= 0 or native_h <= 0:
            return img, 1.0, int(native_w), int(native_h)
        max_w = max(1, int(max_size[0]))
        max_h = max(1, int(max_size[1]))
        scale = min(max_w / float(native_w), max_h / float(native_h), 1.0)
        if scale >= 1.0 or not PIL_AVAILABLE:
            return img, 1.0, int(native_w), int(native_h)
        target_w = max(1, int(round(native_w * scale)))
        target_h = max(1, int(round(native_h * scale)))
        resample_filter = getattr(Image, "Resampling", None)
        resample_arg = resample_filter.LANCZOS if resample_filter else Image.LANCZOS
        proc_img = img.convert("RGB").resize((target_w, target_h), resample_arg)
        return proc_img, float(scale), int(native_w), int(native_h)

    @staticmethod
    def _scale_ocr_items_to_native(
        ocr_items: List[Dict[str, Any]],
        scale: float,
        native_w: int,
        native_h: int,
    ) -> List[Dict[str, Any]]:
        """Scales OCR bounding boxes and centers from downscaled vision pixels back to native screen pixels."""
        if not ocr_items or scale >= 1.0 or scale <= 0.0 or native_w <= 0 or native_h <= 0:
            return list(ocr_items or [])
        inv = 1.0 / float(scale)
        scaled: List[Dict[str, Any]] = []
        for item in ocr_items:
            if not isinstance(item, dict):
                continue
            out = dict(item)
            bbox = item.get("bbox")
            if bbox and len(bbox) == 4:
                bx, by, bw, bh = bbox
                nx = max(0, min(native_w, int(round(float(bx) * inv))))
                ny = max(0, min(native_h, int(round(float(by) * inv))))
                nw = max(0, min(native_w - nx, int(round(float(bw) * inv))))
                nh = max(0, min(native_h - ny, int(round(float(bh) * inv))))
                out["bbox"] = (nx, ny, nw, nh)
                if "center_x" not in out:
                    out["center_x"] = max(0, min(native_w, nx + nw // 2))
                if "center_y" not in out:
                    out["center_y"] = max(0, min(native_h, ny + nh // 2))
            if "center_x" in item and item.get("center_x") is not None:
                out["center_x"] = max(0, min(native_w, int(round(float(item["center_x"]) * inv))))
            if "center_y" in item and item.get("center_y") is not None:
                out["center_y"] = max(0, min(native_h, int(round(float(item["center_y"]) * inv))))
            scaled.append(out)
        return scaled

    @staticmethod
    def _compute_dhash_str(img: Any) -> str:
        """Computes a fast 8x8 difference hash (dHash) to detect screen state shifts."""
        if not PIL_AVAILABLE or img is None:
            return ""
        try:
            resized = img.convert("L").resize(
                (9, 8),
                Image.Resampling.BILINEAR if hasattr(Image, "Resampling") else Image.BILINEAR,
            )
            get_data_fn = getattr(resized, "get_flattened_data", resized.getdata)
            pixels = list(get_data_fn())
            diff = []
            for row in range(8):
                for col in range(8):
                    diff.append("1" if pixels[row * 9 + col] > pixels[row * 9 + col + 1] else "0")
            return hex(int("".join(diff), 2))[2:].zfill(16)
        except Exception:
            return ""

    @staticmethod
    def _classify_ui_element_type(label: str, bbox: Tuple[int, int, int, int], raw_type: str = "", source: str = "") -> str:
        """Classifies a detected UI region into semantic roles for VLM/LLM planning & risk gating."""
        _, _, nw, nh = bbox
        low = (label or "").strip().lower()
        rt = (raw_type or "").strip().lower()

        if rt in ("search_box", "input", "button", "link", "card", "icon", "text"):
            return rt
        if any(k in low for k in ("search", "search bar", "find...", "search youtube", "search google", "type a url", "address")):
            if nw >= 90 or "search" in low:
                return "search_box"
        if any(k in low for k in ("http://", "https://", ".com", ".org", ".io", "youtube.com", "youtu.be", "watch", "open link")):
            return "link"
        if any(k in low for k in ("enter ", "type ", "message #", "reply", "email", "username", "password")):
            return "input"
        if not low:
            if nw >= 140 and 22 <= nh <= 64:
                return "input"
            if 20 <= nw <= 88 and 20 <= nh <= 88:
                return "icon"
            if nw >= 160 and nh >= 95:
                return "card"
            return "ui_element"
        if nw >= 170 and nh >= 90 and len(low) >= 12:
            return "card"
        if source == "ocr" and nh <= 34 and nw >= 40 and " " in low and not any(
            k in low for k in ("open", "play", "submit", "send", "cancel", "approve", "ok", "sign in", "google", "youtube", "discord", "whatsapp")
        ):
            return "text"
        return "button" if (source in ("fused", "contour") or len(low) <= 36) else "text"

    def _detect_visual_contours(self, img_to_process: Any, w_orig: int, h_orig: int) -> List[Dict[str, Any]]:
        """
        Extracts visual UI widget bounding boxes using OpenCV Canny+contours when available,
        falling back cleanly to pure-NumPy/SciPy edge connected components when cv2 is absent.
        Strictly returns [] on flat/blank uniform screens.
        """
        results: List[Dict[str, Any]] = []
        if not NUMPY_AVAILABLE or np is None or img_to_process is None:
            return results

        try:
            rgb_img = img_to_process.convert("RGB") if hasattr(img_to_process, "convert") else img_to_process
            np_img = np.array(rgb_img)
            if np_img.ndim == 2:
                gray_arr = np_img.astype(np.float32)
            elif np_img.ndim == 3 and np_img.shape[2] >= 3:
                gray_arr = (
                    0.299 * np_img[:, :, 0].astype(np.float32)
                    + 0.587 * np_img[:, :, 1].astype(np.float32)
                    + 0.114 * np_img[:, :, 2].astype(np.float32)
                )
            else:
                return results

            # Fast empty/uniform frame exit
            if float(np.max(gray_arr) - np.min(gray_arr)) < 6.0:
                return []

            scale = 1.0
            if w_orig > 1280:
                scale = 1280.0 / float(w_orig)

            if OPENCV_AVAILABLE and cv2 is not None:
                gray_u8 = gray_arr.astype(np.uint8)
                proc_gray = (
                    cv2.resize(gray_u8, (1280, max(1, int(h_orig * scale))))
                    if scale < 1.0
                    else gray_u8
                )
                edges = cv2.Canny(proc_gray, 50, 150)
                contours, _ = cv2.findContours(edges, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
                raw_boxes = [cv2.boundingRect(cnt) for cnt in contours]
            elif SCIPY_AVAILABLE and _scipy_ndimage is not None:
                if scale < 1.0 and PIL_AVAILABLE:
                    proc_pil = img_to_process.convert("L").resize((1280, max(1, int(h_orig * scale))))
                    proc_gray = np.array(proc_pil, dtype=np.float32)
                else:
                    proc_gray = gray_arr
                gx = np.abs(np.diff(proc_gray, axis=1, prepend=proc_gray[:, :1]))
                gy = np.abs(np.diff(proc_gray, axis=0, prepend=proc_gray[:1, :]))
                edge_mask = (gx + gy) > 22.0
                if not bool(np.any(edge_mask)):
                    return []
                closed = _scipy_ndimage.binary_closing(edge_mask, structure=np.ones((3, 5), dtype=bool))
                filled = _scipy_ndimage.binary_fill_holes(closed)
                labeled, _num = _scipy_ndimage.label(filled)
                slices = _scipy_ndimage.find_objects(labeled)
                raw_boxes = []
                for sl in slices:
                    if sl is None:
                        continue
                    ys, xs = sl
                    raw_boxes.append((int(xs.start), int(ys.start), int(xs.stop - xs.start), int(ys.stop - ys.start)))
            else:
                return []

            for px, py, pw, ph in raw_boxes:
                nx = int(px / scale)
                ny = int(py / scale)
                nw = int(pw / scale)
                nh = int(ph / scale)
                if nw >= 24 and nh >= 16 and nw <= (w_orig * 0.72) and nh <= (h_orig * 0.55):
                    aspect = nw / float(nh)
                    if 0.25 <= aspect <= 18.0:
                        results.append({
                            "bbox": (nx, ny, nw, nh),
                            "center_x": int(nx + nw / 2),
                            "center_y": int(ny + nh / 2),
                            "name": "",
                            "type": "ui_element",
                            "source": "contour",
                        })
        except Exception:
            pass
        return results

    def detect_ui_elements(
        self,
        screenshot_img: Optional[Any] = None,
        active_window_only: bool = False,
        max_elements: int = 35,
        is_remote: Optional[bool] = None,
        include_ocr: bool = True,
        ocr_items: Optional[List[Dict[str, Any]]] = None,
        max_size: Tuple[int, int] = (1280, 720),
    ) -> List[Dict[str, Any]]:
        """
        Pass 1: Fast interactable UI element detector & OCR+Contour SoM Fusion.
        Combines Windows UIA (local live mode only) OR fused RapidOCR text boxes + visual
        contours (remote Ubuntu & offline images), classifies semantic roles, sanitizes labels,
        ranks named targets before truncating, and returns [] on uniform blank screens.
        """
        effective_remote = bool(is_remote) if is_remote is not None else (self.remote_frame_provider is not None)
        if not effective_remote and screenshot_img is None and get_vram_governor().is_gaming_lite_mode():
            return []

        candidates: List[Dict[str, Any]] = []
        skip_uia = bool(effective_remote or screenshot_img is not None)

        # 1. Windows UI Automation (Pass 1A) — live local Windows desktop only
        if UIAUTOMATION_AVAILABLE and auto is not None and not skip_uia:
            try:
                root = auto.GetForegroundControl() if active_window_only else auto.GetRootControl()
                if root:
                    target_types = {
                        auto.ControlType.ButtonControl: "button",
                        auto.ControlType.EditControl: "input",
                        auto.ControlType.ListItemControl: "list_item",
                        auto.ControlType.MenuItemControl: "menu_item",
                        auto.ControlType.HyperlinkControl: "link",
                        auto.ControlType.CheckBoxControl: "checkbox",
                        auto.ControlType.ComboBoxControl: "combobox",
                        auto.ControlType.TabItemControl: "tab",
                    }
                    walker = root.GetChildren()
                    stack = list(walker)
                    depth = 0
                    while stack and len(stack) < 150 and depth < 60:
                        ctrl = stack.pop(0)
                        depth += 1
                        try:
                            ctype = ctrl.ControlType
                            rect = ctrl.BoundingRectangle
                            if rect and (rect.right - rect.left) > 12 and (rect.bottom - rect.top) > 12:
                                w = rect.right - rect.left
                                h = rect.bottom - rect.top
                                x = rect.left
                                y = rect.top
                                if x >= 0 and y >= 0 and w < 1600 and h < 1000:
                                    c_name = sanitize_ui_text(ctrl.Name or "", max_len=80)
                                    c_type_name = target_types.get(ctype, "element")
                                    candidates.append({
                                        "bbox": (x, y, w, h),
                                        "center_x": int(x + w / 2),
                                        "center_y": int(y + h / 2),
                                        "name": c_name,
                                        "type": c_type_name,
                                        "source": "uia",
                                    })
                            if ctrl.GetChildren():
                                for ch in ctrl.GetChildren()[:8]:
                                    stack.append(ch)
                        except Exception:
                            continue
            except Exception:
                pass

        # 2. Remote / Visual Contour + RapidOCR Fusion (Pass 1B)
        img_to_process = screenshot_img
        if img_to_process is None and (not UIAUTOMATION_AVAILABLE or effective_remote):
            img_to_process = self.grab_fast_frame()

        contour_boxes: List[Dict[str, Any]] = []
        resolved_ocr_items: List[Dict[str, Any]] = []

        if img_to_process is not None:
            proc_img, scale, w_orig, h_orig = self._downscale_for_vision(img_to_process, max_size=max_size)
            contour_boxes = self._detect_visual_contours(img_to_process, w_orig, h_orig)
            if ocr_items is not None:
                resolved_ocr_items = list(ocr_items)
            elif include_ocr:
                raw_ocr = self.extract_screen_text_ocr(screenshot_img=proc_img) or []
                resolved_ocr_items = self._scale_ocr_items_to_native(raw_ocr, scale, w_orig, h_orig)

        # Fuse OCR labels into matching visual contours, keeping unmatched OCR targets directly selectable
        used_ocr = set()
        for cont in contour_boxes:
            cx, cy, cw, ch = cont["bbox"]
            matched_texts: List[str] = []
            for o_idx, o_item in enumerate(resolved_ocr_items):
                ox_c = int(o_item.get("center_x", -1))
                oy_c = int(o_item.get("center_y", -1))
                o_bbox = o_item.get("bbox") or (ox_c, oy_c, 1, 1)
                inside = (cx - 6) <= ox_c <= (cx + cw + 6) and (cy - 6) <= oy_c <= (cy + ch + 6)
                overlap = self._box_iou(cont["bbox"], o_bbox) > 0.25
                if inside or overlap:
                    txt = sanitize_ui_text(o_item.get("text") or "", max_len=80)
                    if txt:
                        matched_texts.append(txt)
                    used_ocr.add(o_idx)
            if matched_texts:
                cont["name"] = sanitize_ui_text(" ".join(matched_texts), max_len=100)
                cont["source"] = "fused"
            cont["type"] = self._classify_ui_element_type(cont["name"], cont["bbox"], cont.get("type", ""), cont.get("source", "contour"))
            candidates.append(cont)

        for o_idx, o_item in enumerate(resolved_ocr_items):
            if o_idx in used_ocr:
                continue
            txt = sanitize_ui_text(o_item.get("text") or "", max_len=100)
            if not txt:
                continue
            ob = o_item.get("bbox")
            if not ob or len(ob) != 4:
                continue
            ox, oy, ow, oh = int(ob[0]), int(ob[1]), max(12, int(ob[2])), max(12, int(ob[3]))
            sem_type = self._classify_ui_element_type(txt, (ox, oy, ow, oh), "", "ocr")
            candidates.append({
                "bbox": (ox, oy, ow, oh),
                "center_x": int(o_item.get("center_x", ox + ow // 2)),
                "center_y": int(o_item.get("center_y", oy + oh // 2)),
                "name": txt,
                "type": sem_type,
                "source": "ocr",
            })

        # 3. Priority Ranking + NMS Deduplication (named/interactive elements outrank unlabeled contours)
        def _rank_key(c: Dict[str, Any]) -> Tuple[int, int, int]:
            src = c.get("source", "contour")
            src_score = {"uia": 4, "fused": 3, "ocr": 2, "contour": 1}.get(src, 0)
            has_name = 1 if (c.get("name") or "").strip() else 0
            area = int(c["bbox"][2] * c["bbox"][3])
            # Higher score first; smaller tight widget preferred over whole-screen backdrop
            return (-(has_name * 10 + src_score), area)

        candidates.sort(key=_rank_key)
        deduped: List[Dict[str, Any]] = []
        for cand in candidates:
            cand["name"] = sanitize_ui_text(cand.get("name") or "", max_len=100)
            box = cand["bbox"]
            is_dup = False
            for d in deduped:
                iou = self._box_iou(box, d["bbox"])
                if iou > 0.55 and (bool(d.get("name")) >= bool(cand.get("name"))):
                    is_dup = True
                    break
            if not is_dup:
                deduped.append(cand)
            if len(deduped) >= max_elements:
                break

        # Re-sort top-to-bottom, left-to-right for consistent [1..N] badge numbering
        deduped.sort(key=lambda c: (c["bbox"][1] // 40, c["bbox"][0]))
        return deduped

    @staticmethod
    def format_marks_catalog(mark_dict: Dict[int, Dict[str, Any]], max_items: int = 40) -> str:
        """Formats detected marks into a compact sanitized text manifest for VLM/LLM planners."""
        if not mark_dict:
            return "(no UI elements detected)"
        lines: List[str] = []
        for mid in sorted(mark_dict.keys())[: max(1, int(max_items))]:
            m = mark_dict[mid]
            lbl = sanitize_ui_text(m.get("name") or "", max_len=80) or "(unlabeled)"
            mtype = str(m.get("type") or "ui_element")
            cx = int(m.get("center_x", 0))
            cy = int(m.get("center_y", 0))
            lines.append(f"[{mid}] {lbl} ({mtype}) @ ({cx}, {cy})")
        return "\n".join(lines)

    def capture_and_annotate(
        self,
        mode: str = "som",
        region: Optional[Tuple[int, int, int, int]] = None,
        max_size: Tuple[int, int] = (1280, 720),
        screenshot_img: Optional[Any] = None,
        is_remote: Optional[bool] = None,
        save_path: Optional[str] = None,
        ocr_items: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[Optional[Any], Dict[int, Dict[str, Any]]]:
        """
        Pass 2: Set-of-Mark (SoM) Grounding and Native High-Res Crop.
        - mode="som": Detects UI elements, draws clamped numbered badges, and keeps the annotated
                      PIL Image in memory (returning `(annotated_pil_img, mark_dict)` when `save_path`
                      is None, or writing PNG to `save_path` and returning `(save_path, mark_dict)`
                      when `save_path` is explicitly provided).
        - mode="crop": Crops specific region at native 1:1 resolution to `save_path` or
                       `assets/screen_crop.png`. Returns `(path, {})`.
        """
        img = screenshot_img
        if img is None:
            img = self.grab_fast_frame()

        if img is None or not PIL_AVAILABLE:
            return None, {}

        native_w, native_h = img.size

        # CROP MODE (Native 1:1 resolution for fine OCR / in-game inspect)
        if mode == "crop":
            assets_dir = os.environ.get("LIBRA_ASSETS_DIR") or os.path.join(PROJECT_ROOT, "assets")
            crop_path = save_path or os.path.join(assets_dir, "screen_crop.png")
            crop_parent = os.path.dirname(os.path.abspath(crop_path))
            if crop_parent:
                os.makedirs(crop_parent, exist_ok=True)
            if region:
                rx, ry, rw, rh = region
                x1 = max(0, min(rx, native_w - 1))
                y1 = max(0, min(ry, native_h - 1))
                x2 = max(x1 + 1, min(rx + rw, native_w))
                y2 = max(y1 + 1, min(ry + rh, native_h))
                cropped = img.crop((x1, y1, x2, y2))
            else:
                cx, cy = native_w // 2, native_h // 2
                cw, ch = min(native_w, 640), min(native_h, 360)
                cropped = img.crop((cx - cw // 2, cy - ch // 2, cx + cw // 2, cy + ch // 2))

            cropped.save(crop_path, format="PNG")
            return crop_path, {}

        # SET-OF-MARK (SoM) MODE
        elements = self.detect_ui_elements(
            screenshot_img=img,
            is_remote=is_remote,
            ocr_items=ocr_items,
            max_size=max_size,
        )

        scale = min(max_size[0] / float(native_w), max_size[1] / float(native_h), 1.0)
        target_w = max(1, int(native_w * scale))
        target_h = max(1, int(native_h * scale))

        resample_filter = getattr(Image, "Resampling", None)
        resample_arg = resample_filter.LANCZOS if resample_filter else Image.LANCZOS
        annotated = img.convert("RGB").resize((target_w, target_h), resample_arg)
        draw = ImageDraw.Draw(annotated)

        font = None
        if hasattr(ImageFont, "load_default"):
            try:
                font = ImageFont.load_default()
            except Exception:
                pass

        mark_dict: Dict[int, Dict[str, Any]] = {}

        for idx, elem in enumerate(elements, start=1):
            nx, ny, nw, nh = elem["bbox"]
            sx = max(0, min(target_w - 2, int(nx * scale)))
            sy = max(0, min(target_h - 2, int(ny * scale)))
            sw = max(2, min(target_w - sx, int(nw * scale)))
            sh = max(2, min(target_h - sy, int(nh * scale)))

            # Warm brass / high-contrast outline
            draw.rectangle([sx, sy, sx + sw, sy + sh], outline=(225, 163, 71), width=2)

            badge_text = f"[{idx}]"
            badge_w = 24 + (6 if idx >= 10 else 0)
            badge_h = 16
            bx1 = max(0, min(sx, target_w - badge_w - 1))
            by1 = max(0, min(sy - badge_h if sy >= badge_h else sy, target_h - badge_h - 1))
            bx2 = min(target_w - 1, bx1 + badge_w)
            by2 = min(target_h - 1, by1 + badge_h)

            draw.rectangle([bx1, by1, bx2, by2], fill=(20, 18, 16), outline=(225, 163, 71), width=1)
            draw.text((bx1 + 3, by1 + 1), badge_text, fill=(241, 237, 232), font=font)

            mark_dict[idx] = {
                "mark_id": idx,
                "center_x": int(elem["center_x"]),
                "center_y": int(elem["center_y"]),
                "bbox": elem["bbox"],
                "name": sanitize_ui_text(elem.get("name", ""), max_len=100),
                "type": elem.get("type", "ui_element"),
                "source": elem.get("source", "contour"),
            }

        self._last_som_image = annotated
        if save_path is not None:
            som_parent = os.path.dirname(os.path.abspath(save_path))
            if som_parent:
                os.makedirs(som_parent, exist_ok=True)
            annotated.save(save_path, format="PNG")
            return save_path, mark_dict

        return annotated, mark_dict

    def annotate_remote_screen(
        self,
        screenshot_img: Any,
        *,
        max_size: Tuple[int, int] = (1280, 720),
        max_elements: int = 35,
        save_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Full visual perception pass for a remote Ubuntu screenshot:
        downscales to <= max_size for single-pass OCR, scales OCR coordinates back to native
        screen pixels, renders SoM badges in memory without disk I/O (unless `save_path` is set),
        encodes JPEG from memory, and returns separate `ocr_ms` and `som_ms` timings.
        """
        if screenshot_img is None:
            return {
                "image": None,
                "image_b64": "",
                "mark_dict": {},
                "ocr_items": [],
                "som_path": None,
                "catalog_text": "(no screenshot available)",
                "ocr_ms": 0.0,
                "som_ms": 0.0,
                "vision_scale": 1.0,
                "native_size": (0, 0),
                "vision_size": (0, 0),
            }

        t_ocr0 = time.perf_counter()
        proc_img, scale, native_w, native_h = self._downscale_for_vision(screenshot_img, max_size=max_size)
        ocr_raw = self.extract_screen_text_ocr(screenshot_img=proc_img) or []
        ocr_scaled = self._scale_ocr_items_to_native(ocr_raw, scale, native_w, native_h)
        ocr_items: List[Dict[str, Any]] = []
        for item in ocr_scaled[:50]:
            cleaned_txt = sanitize_ui_text(item.get("text") or "", max_len=100)
            if cleaned_txt:
                ocr_items.append({**item, "text": cleaned_txt})
        ocr_ms = round((time.perf_counter() - t_ocr0) * 1000.0, 2)

        t_som0 = time.perf_counter()
        som_result, mark_dict = self.capture_and_annotate(
            mode="som",
            max_size=max_size,
            screenshot_img=screenshot_img,
            is_remote=True,
            save_path=save_path,
            ocr_items=ocr_items,
        )
        if max_elements and len(mark_dict) > max_elements:
            mark_dict = {k: mark_dict[k] for k in sorted(mark_dict.keys())[:max_elements]}

        som_path = save_path if save_path is not None else None
        som_img = som_result if save_path is None else self._last_som_image
        img_b64 = ""
        target_for_b64 = som_img if som_img is not None else screenshot_img
        if PIL_AVAILABLE and target_for_b64 is not None:
            try:
                rgb_som = target_for_b64.convert("RGB")
                buf = io.BytesIO()
                rgb_som.save(buf, format="JPEG", quality=82)
                img_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            except Exception:
                pass
        som_ms = round((time.perf_counter() - t_som0) * 1000.0, 2)
        if som_img is not None and hasattr(som_img, "size"):
            vision_size = tuple(int(v) for v in som_img.size)
        elif proc_img is not None and hasattr(proc_img, "size"):
            vision_size = tuple(int(v) for v in proc_img.size)
        else:
            vision_size = (int(native_w), int(native_h))

        return {
            "image": som_img or screenshot_img,
            "image_b64": img_b64,
            "mark_dict": mark_dict,
            "ocr_items": ocr_items,
            "som_path": som_path,
            "catalog_text": self.format_marks_catalog(mark_dict),
            "ocr_ms": ocr_ms,
            "som_ms": som_ms,
            "vision_scale": float(scale),
            "native_size": (int(native_w), int(native_h)),
            "vision_size": vision_size,
        }

    def grab_fast_frame(self) -> Optional[Any]:
        """Ultra-fast (<3ms) screen grab using mss (or remote Ubuntu executor when attached). Local capture disabled in Gaming Mode."""
        if self.remote_frame_provider is not None:
            try:
                remote_img = self.remote_frame_provider()
                if remote_img is not None:
                    return remote_img
            except Exception as e:
                print(f"[SpatialGroundingEngine Remote Frame Warning]: {e}")
                return None
        if get_vram_governor().is_gaming_lite_mode():
            return None
        if MSS_AVAILABLE and mss is not None:
            try:
                mss_cls = getattr(mss, "MSS", None) or getattr(mss, "mss", None)
                with mss_cls() as sct:
                    monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                    sct_img = sct.grab(monitor)
                    if PIL_AVAILABLE:
                        return Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
            except Exception:
                pass

        if PIL_AVAILABLE:
            try:
                return ImageGrab.grab()
            except Exception:
                pass

        return None

    def extract_screen_text_ocr(self, screenshot_img: Optional[Any] = None) -> List[Dict[str, Any]]:
        """
        Tiered Vision Routing (Phase 8):
        Extracts words + bounding boxes locally in <50ms on CPU using RapidOCR ONNX,
        bypassing qwen2.5vl:7b for pure text reading and HUD inspection queries.
        Disabled for local live screen capture during Gaming Mode.
        """
        if screenshot_img is None and self.remote_frame_provider is None and get_vram_governor().is_gaming_lite_mode():
            return []
        img = screenshot_img or self.grab_fast_frame()
        if img is None or self.rapid_ocr is None or not NUMPY_AVAILABLE or np is None:
            return []

        try:
            np_img = np.array(img)
            ocr_results, _ = self.rapid_ocr(np_img)
            if not ocr_results:
                return []
            parsed = []
            for item in ocr_results:
                poly, text, score = item
                xs = [p[0] for p in poly]
                ys = [p[1] for p in poly]
                x_min, x_max = min(xs), max(xs)
                y_min, y_max = min(ys), max(ys)
                parsed.append({
                    "text": text.strip(),
                    "bbox": (int(x_min), int(y_min), int(x_max - x_min), int(y_max - y_min)),
                    "center_x": int((x_min + x_max) / 2),
                    "center_y": int((y_min + y_max) / 2),
                    "score": round(float(score), 2)
                })
            return parsed
        except Exception as e:
            print(f"[SpatialGroundingEngine OCR Warning]: {e}")
            return []

    def compute_frame_dhash(self, img: Any) -> str:
        """Computes a fast 8x8 difference hash (dHash) to detect screen state shifts."""
        return self._compute_dhash_str(img)

    @staticmethod
    def _apply_diff_masks(img: Any, mask_boxes: Sequence[Tuple[int, int, int, int]]) -> Any:
        """Returns a copy of `img` with each `(x, y, w, h)` mask box filled uniformly so cursors are ignored."""
        if not mask_boxes or not PIL_AVAILABLE:
            return img
        masked = img.convert("RGB").copy()
        w, h = masked.size
        if w <= 0 or h <= 0:
            return masked
        draw = ImageDraw.Draw(masked)
        for box in mask_boxes:
            if not (isinstance(box, (list, tuple)) and len(box) == 4):
                continue
            try:
                bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
            except (TypeError, ValueError):
                continue
            if bw <= 0 or bh <= 0:
                continue
            x0 = max(0, min(w - 1, bx))
            y0 = max(0, min(h - 1, by))
            x1 = max(0, min(w - 1, bx + bw - 1))
            y1 = max(0, min(h - 1, by + bh - 1))
            if x1 >= x0 and y1 >= y0:
                draw.rectangle([(x0, y0), (x1, y1)], fill=(128, 128, 128))
        return masked

    @classmethod
    def compute_screen_diff(
        cls,
        before_img: Any,
        after_img: Any,
        *,
        mask_boxes: Optional[Sequence[Tuple[int, int, int, int]]] = None,
        change_ratio_threshold: float = 0.006,
        max_tile_diff_threshold: float = 0.025,
    ) -> Dict[str, Any]:
        """
        Multi-cue perceptual screen diff (dHash + pixel change ratio + 16x9 tile-max diff)
        so localized UI feedback (focus ring, typed text, hover highlight) is reliably detected,
        while optionally masking cursor regions (`mask_boxes`) so pointer movement alone is `no_change`.
        """
        empty = {
            "changed": False,
            "score": 0.0,
            "change_ratio": 0.0,
            "mean_abs_diff": 0.0,
            "max_tile_diff": 0.0,
            "dhash_distance": 0,
            "dhash_before": "",
            "dhash_after": "",
            "identical_frames": False,
        }
        if before_img is None or after_img is None or not PIL_AVAILABLE:
            return empty

        try:
            proc_before = before_img
            proc_after = after_img
            if mask_boxes:
                proc_before = cls._apply_diff_masks(before_img, mask_boxes)
                proc_after = cls._apply_diff_masks(after_img, mask_boxes)

            dh_before = cls._compute_dhash_str(proc_before)
            dh_after = cls._compute_dhash_str(proc_after)
            h_dist = 0
            if dh_before and dh_after:
                h_dist = bin(int(dh_before, 16) ^ int(dh_after, 16)).count("1")

            resample = Image.Resampling.BILINEAR if hasattr(Image, "Resampling") else Image.BILINEAR
            g_b = proc_before.convert("L").resize((320, 180), resample)
            g_a = proc_after.convert("L").resize((320, 180), resample)

            if NUMPY_AVAILABLE and np is not None:
                arr_b = np.asarray(g_b, dtype=np.int16)
                arr_a = np.asarray(g_a, dtype=np.int16)
                abs_diff = np.abs(arr_a - arr_b)
                mean_abs = float(np.mean(abs_diff) / 255.0)
                changed_pixels = abs_diff > 14
                change_ratio = float(np.mean(changed_pixels))

                # 16x9 block grid (each tile = 20x20 pixels inside 320x180)
                tiles = changed_pixels.reshape(9, 20, 16, 20).mean(axis=(1, 3))
                max_tile_diff = float(np.max(tiles))
            else:
                px_b = list(g_b.getdata())
                px_a = list(g_a.getdata())
                diffs = [abs(b - a) for a, b in zip(px_a, px_b)]
                mean_abs = (sum(diffs) / float(max(1, len(diffs)))) / 255.0
                change_ratio = sum(1 for d in diffs if d > 14) / float(max(1, len(diffs)))
                max_tile_diff = change_ratio

            score = round(min(1.0, max(change_ratio, max_tile_diff * 0.85, (h_dist / 64.0))), 4)
            identical = (h_dist == 0 and mean_abs < 0.0005 and max_tile_diff == 0.0)
            changed = (
                (h_dist >= 2)
                or (change_ratio >= float(change_ratio_threshold))
                or (max_tile_diff >= float(max_tile_diff_threshold))
            )

            return {
                "changed": bool(changed and not identical),
                "score": score,
                "change_ratio": round(change_ratio, 4),
                "mean_abs_diff": round(mean_abs, 4),
                "max_tile_diff": round(max_tile_diff, 4),
                "dhash_distance": int(h_dist),
                "dhash_before": dh_before,
                "dhash_after": dh_after,
                "identical_frames": bool(identical),
            }
        except Exception:
            return empty

    def sample_screen_timeline(
        self,
        window_title: str = "",
        app_name: str = "",
        memory: Optional[Any] = None,
        force: bool = False
    ) -> Optional[Dict[str, Any]]:
        """
        Screenpipe-Style Rolling Screen Buffer (Phase 8):
        Samples screen, checks perceptual hash (>15% shift), runs RapidOCR,
        and records into the 30-entry SQLite ring buffer.
        """
        img = self.grab_fast_frame()
        if img is None:
            return None

        curr_dhash = self.compute_frame_dhash(img)
        should_record = force or not self._last_dhash
        if not should_record and curr_dhash and self._last_dhash:
            h_dist = bin(int(curr_dhash, 16) ^ int(self._last_dhash, 16)).count("1")
            if h_dist >= 10:  # >15% pixel shift (64 bits total)
                should_record = True

        if should_record:
            self._last_dhash = curr_dhash
            ocr_elements = self.extract_screen_text_ocr(screenshot_img=img)
            top_texts = [e["text"] for e in ocr_elements if len(e["text"]) > 2]
            ocr_summary = " | ".join(top_texts[:12]) if top_texts else "(no text detected)"

            if memory and hasattr(memory, "record_screen_frame"):
                memory.record_screen_frame(
                    window_title=window_title,
                    app_name=app_name,
                    ocr_summary=ocr_summary,
                    dhash=curr_dhash
                )

            return {
                "window_title": window_title,
                "app_name": app_name,
                "ocr_summary": ocr_summary,
                "dhash": curr_dhash,
                "timestamp": datetime.now().isoformat()
            }
        return None


def compute_screen_diff(
    before_img: Any,
    after_img: Any,
    *,
    mask_boxes: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    change_ratio_threshold: float = 0.006,
    max_tile_diff_threshold: float = 0.025,
) -> Dict[str, Any]:
    """Module-level alias delegating to `SpatialGroundingEngine.compute_screen_diff`."""
    return SpatialGroundingEngine.compute_screen_diff(
        before_img,
        after_img,
        mask_boxes=mask_boxes,
        change_ratio_threshold=change_ratio_threshold,
        max_tile_diff_threshold=max_tile_diff_threshold,
    )



