"""Win32 HWND lookup, coordinate conversions, layout freshness validation, and safe window capture."""

from __future__ import annotations

import ctypes
import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageGrab, ImageStat

from .discovery import _windows_probe_process


@dataclass(frozen=True)
class GameWindowInfo:
    hwnd: int
    pid: int
    is_foreground: bool
    is_visible: bool
    is_iconic: bool
    client_left: int
    client_top: int
    client_width: int
    client_height: int
    dpi: int

    def to_dict(self) -> dict[str, object]:
        return {
            "hwndHex": f"0x{self.hwnd:X}",
            "pid": self.pid,
            "isForeground": self.is_foreground,
            "isVisible": self.is_visible,
            "isIconic": self.is_iconic,
            "clientLeft": self.client_left,
            "clientTop": self.client_top,
            "clientWidth": self.client_width,
            "clientHeight": self.client_height,
            "dpi": self.dpi,
        }


def client_raw_to_ui(raw_x: int, raw_y: int, ui_scale: float) -> tuple[int, int]:
    if ui_scale <= 0:
        raise ValueError("ui_scale must be > 0")
    return math.trunc(raw_x / ui_scale), math.trunc(raw_y / ui_scale)


def ui_to_client_raw(ui_x: int, ui_y: int, ui_scale: float) -> tuple[int, int]:
    if ui_scale <= 0:
        raise ValueError("ui_scale must be > 0")
    return int(round(ui_x * ui_scale)), int(round(ui_y * ui_scale))


def client_raw_to_world(
    raw_x: int,
    raw_y: int,
    zoom_level: float,
    viewport_x: int,
    viewport_y: int,
) -> tuple[int, int]:
    if zoom_level <= 0:
        raise ValueError("zoom_level must be > 0")
    return math.trunc(raw_x / zoom_level) + viewport_x, math.trunc(raw_y / zoom_level) + viewport_y


def client_raw_to_screen(raw_x: int, raw_y: int, win: GameWindowInfo) -> tuple[int, int]:
    return win.client_left + raw_x, win.client_top + raw_y


def screen_to_client_raw(screen_x: int, screen_y: int, win: GameWindowInfo) -> tuple[int, int]:
    return screen_x - win.client_left, screen_y - win.client_top


def validate_layout_freshness(before: dict[str, Any], after: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if before.get("loadGeneration") != after.get("loadGeneration"):
        reasons.append("load_generation_changed")
    if before.get("layoutId") != after.get("layoutId"):
        reasons.append("layout_id_changed")
    if before.get("clientWidth") != after.get("clientWidth") or before.get("clientHeight") != after.get("clientHeight"):
        reasons.append("client_size_changed")
    if before.get("menuChain") != after.get("menuChain"):
        reasons.append("menu_chain_changed")
    if not after.get("isActiveWindow") or not after.get("hasKeyboardFocus"):
        reasons.append("focus_lost")
    return len(reasons) == 0, reasons


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


_DPI_AWARE_ATTEMPTED = False


def _ensure_dpi_aware() -> None:
    global _DPI_AWARE_ATTEMPTED
    if _DPI_AWARE_ATTEMPTED or sys.platform != "win32":
        return
    _DPI_AWARE_ATTEMPTED = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass


def find_game_window(pid: int, expected_start_time_utc: str | None = None, tolerance_sec: float = 2.0) -> GameWindowInfo | None:
    """Find the visible main game HWND matching pid (and optionally process start time)."""
    if sys.platform != "win32":
        return None
    _ensure_dpi_aware()

    alive, actual_start = _windows_probe_process(pid)
    if not alive:
        return None
    if expected_start_time_utc:
        expected_start = _parse_iso_utc(expected_start_time_utc)
        if expected_start is not None and actual_start is not None:
            if abs((actual_start - expected_start).total_seconds()) > tolerance_sec:
                return None

    user32 = ctypes.windll.user32

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    candidates: list[GameWindowInfo] = []
    fg_hwnd = int(user32.GetForegroundWindow())

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_cb(hwnd_ptr: int, _lparam: int) -> bool:
        hwnd = int(hwnd_ptr or 0)
        if not hwnd:
            return True
        win_pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if int(win_pid.value) != pid:
            return True
        if not user32.IsWindowVisible(hwnd):
            return True

        rect = RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return True
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if w <= 0 or h <= 0:
            return True

        pt = POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        try:
            dpi = int(user32.GetDpiForWindow(hwnd))
        except Exception:
            dpi = 96

        # Exclude tiny helper/console windows; pick largest visible client window later.
        candidates.append(GameWindowInfo(
            hwnd=hwnd,
            pid=pid,
            is_foreground=(hwnd == fg_hwnd),
            is_visible=True,
            is_iconic=bool(user32.IsIconic(hwnd)),
            client_left=int(pt.x),
            client_top=int(pt.y),
            client_width=w,
            client_height=h,
            dpi=dpi,
        ))
        return True

    user32.EnumWindows(enum_cb, 0)
    if not candidates:
        return None
    # Prefer the largest client area belonging to this PID (game window, not SMAPI console).
    candidates.sort(key=lambda w: w.client_width * w.client_height, reverse=True)
    return candidates[0]


def validate_captured_image(img: Image.Image, expected_w: int, expected_h: int) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if img.size != (expected_w, expected_h):
        reasons.append(f"size_mismatch:{img.size}!={(expected_w, expected_h)}")
    rgb = img.convert("RGB")
    stat = ImageStat.Stat(rgb)
    if max(stat.extrema[0][1], stat.extrema[1][1], stat.extrema[2][1]) == 0:
        reasons.append("solid_black_image")
    elif max(stat.stddev) < 0.5:
        reasons.append("uniform_blank_image")
    return len(reasons) == 0, reasons


def capture_game_window(
    client: Any,
    win_info: GameWindowInfo,
    output_path: str | Path,
    wait_draw_advance: bool = True,
    timeout_sec: float = 2.0,
) -> dict[str, object]:
    """Capture ONLY the verified foreground game client area (never falls back to full desktop)."""
    if not win_info.is_visible or win_info.is_iconic or win_info.client_width <= 0 or win_info.client_height <= 0:
        return {"ok": False, "evidenceGap": True, "reasons": ["window_not_capturable"], "window": win_info.to_dict()}
    if not win_info.is_foreground:
        return {"ok": False, "evidenceGap": True, "reasons": ["window_not_foreground"], "window": win_info.to_dict()}

    before = client.ui_inspect()["data"]
    if not before.get("isActiveWindow") or not before.get("hasKeyboardFocus"):
        return {"ok": False, "evidenceGap": True, "reasons": ["game_not_focused_before_capture"], "before": before}

    start_draw = int(before.get("drawSeq", 0))
    if wait_draw_advance:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            cur = client.ui_inspect()["data"]
            if int(cur.get("drawSeq", 0)) > start_draw:
                break
            time.sleep(0.02)

    bbox = (
        win_info.client_left,
        win_info.client_top,
        win_info.client_left + win_info.client_width,
        win_info.client_top + win_info.client_height,
    )
    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    after = client.ui_inspect()["data"]

    fresh, fresh_reasons = validate_layout_freshness(before, after)
    img_ok, img_reasons = validate_captured_image(img, win_info.client_width, win_info.client_height)
    reasons = fresh_reasons + img_reasons
    if int(after.get("drawSeq", 0)) <= start_draw and wait_draw_advance:
        reasons.append("draw_seq_did_not_advance")

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)

    return {
        "ok": len(reasons) == 0,
        "evidenceGap": len(reasons) > 0,
        "reasons": reasons,
        "outputPath": str(out_path),
        "window": win_info.to_dict(),
        "before": {
            "drawSeq": before.get("drawSeq"),
            "menuDrawSeq": before.get("menuDrawSeq"),
            "layoutId": before.get("layoutId"),
            "menuChain": before.get("menuChain"),
            "gameTicks": before.get("gameTicks"),
            "smapiTick": before.get("smapiTick"),
        },
        "after": {
            "drawSeq": after.get("drawSeq"),
            "menuDrawSeq": after.get("menuDrawSeq"),
            "layoutId": after.get("layoutId"),
            "menuChain": after.get("menuChain"),
            "gameTicks": after.get("gameTicks"),
            "smapiTick": after.get("smapiTick"),
        },
    }


def _menu_chain_types(chain: Any) -> list[str]:
    if not isinstance(chain, list):
        return []
    out: list[str] = []
    for node in chain:
        if isinstance(node, dict) and node.get("type"):
            out.append(str(node["type"]))
        elif isinstance(node, str):
            out.append(node)
    return out


def _top_menu_instance_id(chain: Any) -> int | None:
    if isinstance(chain, list) and chain and isinstance(chain[0], dict):
        val = chain[0].get("instanceId")
        if val is not None:
            return int(val)
    return None


@dataclass
class ReferenceImageTicket:
    """Single-use reference screenshot binding for unadapted UI targeting."""

    instance_id: str
    load_generation: int
    menu_instance_id: int | None
    layout_id: str
    client_width: int
    client_height: int
    menu_chain: list[str]
    output_path: str
    capture_result: dict[str, object]
    consumed: bool = False

    def validate_for_action(self, ui_now: dict[str, Any]) -> tuple[bool, list[str]]:
        reasons: list[str] = []
        if self.consumed:
            reasons.append("ticket_already_consumed")
        if ui_now.get("loadGeneration") != self.load_generation:
            reasons.append("load_generation_changed")
        if _top_menu_instance_id(ui_now.get("menuChain")) != self.menu_instance_id:
            reasons.append("menu_instance_changed")
        if ui_now.get("layoutId") != self.layout_id:
            reasons.append("layout_id_changed")
        if ui_now.get("clientWidth") != self.client_width or ui_now.get("clientHeight") != self.client_height:
            reasons.append("client_size_changed")
        if _menu_chain_types(ui_now.get("menuChain")) != self.menu_chain:
            reasons.append("menu_chain_changed")
        if not ui_now.get("isActiveWindow") or not ui_now.get("hasKeyboardFocus"):
            reasons.append("focus_lost")
        return len(reasons) == 0, reasons

    def to_dict(self) -> dict[str, object]:
        return {
            "instanceId": self.instance_id,
            "loadGeneration": self.load_generation,
            "menuInstanceId": self.menu_instance_id,
            "layoutId": self.layout_id,
            "clientWidth": self.client_width,
            "clientHeight": self.client_height,
            "menuChain": list(self.menu_chain),
            "outputPath": self.output_path,
            "consumed": self.consumed,
        }


def capture_reference_image(
    client: Any,
    win_info: GameWindowInfo,
    output_path: str | Path,
    wait_draw_advance: bool = True,
    timeout_sec: float = 2.0,
) -> tuple[dict[str, object], ReferenceImageTicket | None]:
    """Capture a game-window image and bind it to a single-use ReferenceImageTicket."""
    cap = capture_game_window(client, win_info, output_path, wait_draw_advance=wait_draw_advance, timeout_sec=timeout_sec)
    if not cap.get("ok"):
        return cap, None
    ui_after = client.ui_inspect()["data"]
    after_cap = cap.get("after") if isinstance(cap.get("after"), dict) else {}
    if after_cap.get("layoutId") != ui_after.get("layoutId"):
        cap["ok"] = False
        cap["evidenceGap"] = True
        reasons = list(cap.get("reasons") or [])  # type: ignore[arg-type]
        reasons.append("layout_changed_after_capture")
        cap["reasons"] = reasons
        return cap, None

    ticket = ReferenceImageTicket(
        instance_id=str(ui_after.get("instanceId") or ""),
        load_generation=int(ui_after.get("loadGeneration") or 0),
        menu_instance_id=_top_menu_instance_id(ui_after.get("menuChain")),
        layout_id=str(ui_after.get("layoutId") or ""),
        client_width=int(ui_after.get("clientWidth") or win_info.client_width),
        client_height=int(ui_after.get("clientHeight") or win_info.client_height),
        menu_chain=_menu_chain_types(ui_after.get("menuChain")),
        output_path=str(cap.get("outputPath") or output_path),
        capture_result=cap,
    )
    return cap, ticket


def _mean_abs_diff_rgb(img_a: Image.Image, img_b: Image.Image) -> tuple[float, float]:
    """Return (mean_abs_diff_per_channel, changed_pixel_ratio_gt_10) for equal-sized RGB images."""
    from PIL import ImageChops

    diff = ImageChops.difference(img_a, img_b)
    raw = diff.tobytes()
    total_bytes = len(raw)
    if total_bytes == 0:
        return 0.0, 0.0
    total_sum = sum(raw)
    n_pixels = total_bytes // 3
    changed = 0
    for i in range(0, total_bytes, 3):
        if raw[i] > 10 or raw[i + 1] > 10 or raw[i + 2] > 10:
            changed += 1
    return total_sum / total_bytes, changed / max(1, n_pixels)


def measure_vertical_scroll_shift(
    before_png: str | Path,
    after_png: str | Path,
    crop_box: tuple[int, int, int, int],
    max_shift_px: int = 120,
    expected_direction: str | None = None,
) -> dict[str, object]:
    """Measure vertical content displacement strictly inside crop_box (excluding fixed header/footer/cursor).

    Convention:
    - positive bestShiftPx (+dy): content moved UP on screen (scrolled down, wheel delta < 0).
    - negative bestShiftPx (-dy): content moved DOWN on screen (scrolled up, wheel delta > 0).
    """
    left, top, right, bottom = crop_box
    with Image.open(before_png) as im_b, Image.open(after_png) as im_a:
        crop_b = im_b.convert("RGB").crop((left, top, right, bottom))
        crop_a = im_a.convert("RGB").crop((left, top, right, bottom))

    w, h = crop_b.size
    if crop_a.size != (w, h) or w <= 0 or h <= 0:
        return {
            "ok": False,
            "error": "invalid_or_mismatched_crop",
            "cropBox": list(crop_box),
        }

    unshifted_mad, changed_ratio = _mean_abs_diff_rgb(crop_b, crop_a)
    limit = max(1, min(int(max_shift_px), h // 2))
    best_shift = 0
    best_mad = unshifted_mad

    for dy in range(-limit, limit + 1):
        if dy == 0:
            continue
        if dy > 0:
            # Content moved up by dy: before[dy:h] aligns with after[0:h-dy].
            strip_b = crop_b.crop((0, dy, w, h))
            strip_a = crop_a.crop((0, 0, w, h - dy))
        else:
            s = -dy
            # Content moved down by s: before[0:h-s] aligns with after[s:h].
            strip_b = crop_b.crop((0, 0, w, h - s))
            strip_a = crop_a.crop((0, s, w, h))
        mad, _ = _mean_abs_diff_rgb(strip_b, strip_a)
        if mad < best_mad:
            best_mad = mad
            best_shift = dy

    content_moved = (unshifted_mad >= 1.5) and (changed_ratio >= 0.01)
    improvement_ratio = (unshifted_mad - best_mad) / unshifted_mad if unshifted_mad > 0 else 0.0

    shift_consistent: bool | None = None
    if expected_direction == "down":
        shift_consistent = best_shift > 0
    elif expected_direction == "up":
        shift_consistent = best_shift < 0

    return {
        "ok": True,
        "cropBox": [left, top, right, bottom],
        "cropSize": [w, h],
        "unshiftedMeanAbsDiff": round(unshifted_mad, 4),
        "changedPixelRatio": round(changed_ratio, 4),
        "bestShiftPx": best_shift,
        "bestShiftMeanAbsDiff": round(best_mad, 4),
        "improvementRatio": round(improvement_ratio, 4),
        "contentMoved": content_moved,
        "shiftConsistentWithDirection": shift_consistent,
    }
