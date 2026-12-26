# UI/screen_grid.py
# -*- coding: utf-8 -*-
"""4×7 智能分拣大屏数据模型与 PIL 渲染器（纯 Python + PIL，不依赖 cv2/numpy）。

版式与配色以 webui/pages.py::_RUN_JS + webui/static/app.css 为唯一规范：
- 顶部蓝条：左「智能分拣」；右「总计 N 件」+ 状态徽标
- 4 行 × 7 列：第 1 列为行头「序号 / 名称 / 图片 / 数量」，第 2–7 列为 1–6 号储物盒
- 高亮规则：仅当 state == "running" 时高亮 active_slot 整列
"""

from __future__ import annotations

import functools
import threading
from typing import Dict, Optional, Tuple

STATE_TEXT: Dict[str, str] = {
    "standby": "待机",
    "running": "运行中",
    "finished": "已完成",
    "error": "异常",
}

# 与 webui/static/app.css 一致的颜色定义
_CLR_LINE = (42, 52, 68)          # --line #2a3444
_CLR_BORDER = (30, 75, 133)       # #1e4b85
_CLR_HDR_BG = (14, 111, 216)      # #0e6fd8
_CLR_HDR_PILL = (58, 137, 223)    # rgba(255,255,255,.18) over #0e6fd8
_CLR_ROW_HDR_BG = (24, 35, 52)    # #182334
_CLR_ROW_HDR_FG = (159, 182, 214) # #9fb6d6
_CLR_CELL_BG = (17, 25, 38)       # #111926
_CLR_IMG_BG = (10, 16, 25)        # #0a1019
_CLR_FG = (221, 227, 238)         # --fg #dde3ee
_CLR_MUTED = (138, 151, 171)      # --muted #8a97ab
_CLR_SEQ = (156, 199, 255)        # #9cc7ff
_CLR_ACTIVE_BG = (22, 42, 71)     # #162a47
_CLR_ACTIVE_BOX = (59, 130, 246)  # #3b82f6
_CLR_QTY_HAS_BG = (16, 42, 29)    # #102a1d
_CLR_OK = (53, 196, 107)          # --ok #35c46b
_CLR_WHITE = (255, 255, 255)


class GridModel:
    """线程安全的 4×7 大屏状态模型（不含 slots，slots 每次由调用方传入唯一真值）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._run_id: int = 0
        self._total_done: int = 0
        self._state: str = "standby"
        self._state_text: str = ""
        self._slot_images: Dict[int, Tuple[str, int]] = {}
        self._active_slot: Optional[int] = None
        self._ver: int = 0

    def reset(self, state: str = "standby") -> None:
        with self._lock:
            self._run_id += 1
            self._state = str(state or "standby")
            self._state_text = ""
            self._total_done = 0
            self._slot_images = {}
            self._active_slot = None
            self._ver += 1

    def record_success(self, slot: int, image_path: str) -> None:
        if isinstance(slot, bool) or not isinstance(slot, int) or not (1 <= slot <= 6):
            return
        with self._lock:
            self._ver += 1
            self._slot_images[slot] = (str(image_path or ""), self._ver)
            self._active_slot = slot

    def set_state(self, state: str) -> None:
        with self._lock:
            self._state = str(state or "standby")
            self._state_text = ""
            self._ver += 1

    def set_state_text(self, text: Optional[str]) -> None:
        val = str(text) if text else ""
        with self._lock:
            if val != self._state_text:
                self._state_text = val
                self._ver += 1

    def set_total(self, n: int) -> None:
        with self._lock:
            self._total_done = int(n)
            self._ver += 1

    def snapshot(self, slots: Optional[dict]) -> dict:
        with self._lock:
            st = self._state
            text = self._state_text or STATE_TEXT.get(st, st)
            active = self._active_slot if st == "running" else None
            return {
                "run_id": self._run_id,
                "total_done": self._total_done,
                "state": st,
                "state_text": text,
                "slots": dict(slots or {}),
                "slot_images": {str(k): v[1] for k, v in self._slot_images.items()},
                "active_slot": active,
            }

    @property
    def ver(self) -> int:
        with self._lock:
            return self._ver

    def image_path(self, slot: int) -> str:
        with self._lock:
            rec = self._slot_images.get(slot)
            return rec[0] if rec else ""

    def image_paths(self) -> Dict[int, str]:
        with self._lock:
            return {k: v[0] for k, v in self._slot_images.items()}


@functools.lru_cache(maxsize=64)
def _get_font(size: int):
    from UI.display_ui import _font
    return _font(max(8, int(round(size))))


def _text_w(draw, text: str, font) -> float:
    try:
        return float(draw.textlength(text, font=font))
    except Exception:
        bbox = draw.textbbox((0, 0), text, font=font)
        return float(bbox[2] - bbox[0])


def _draw_centered(draw, box, text: str, font, fill) -> None:
    x0, y0, x1, y1 = box
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0
    try:
        draw.text((cx, cy), text, font=font, fill=fill, anchor="mm")
    except Exception:
        tw = _text_w(draw, text, font)
        draw.text((cx - tw / 2.0, cy - getattr(font, "size", 12) * 0.6),
                  text, font=font, fill=fill)


def _truncate_line(draw, text: str, font, max_w: float) -> str:
    if _text_w(draw, text, font) <= max_w:
        return text
    ell = "…"
    out = ""
    for ch in text:
        if _text_w(draw, out + ch + ell, font) > max_w:
            break
        out += ch
    return (out + ell) if out else ell


def _wrap_two_lines(draw, text: str, font, max_w: float):
    if _text_w(draw, text, font) <= max_w:
        return [text]
    line1 = ""
    idx = 0
    for i, ch in enumerate(text):
        if line1 and _text_w(draw, line1 + ch, font) > max_w:
            break
        line1 += ch
        idx = i + 1
    rest = text[idx:]
    if not rest:
        return [line1]
    line2 = _truncate_line(draw, rest, font, max_w)
    return [line1, line2]


def _pick_name_layout(draw, text: str, max_w: float, start_px: int, min_px: int):
    for sz in range(start_px, min_px - 1, -1):
        f = _get_font(sz)
        if _text_w(draw, text, f) <= max_w:
            return f, [text]
    f = _get_font(min_px)
    return f, _wrap_two_lines(draw, text, f, max_w)


def _normalize_active_slot(snap: dict) -> Optional[int]:
    if (snap.get("state") or "standby") != "running":
        return None
    raw = snap.get("active_slot")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        sl = int(raw)
    except (TypeError, ValueError):
        return None
    return sl if 1 <= sl <= 6 else None


def render_grid(snap: Optional[dict], image_paths: Optional[dict],
                W: int = 800, H: int = 480):
    """渲染 4×7 智能分拣大屏为 PIL.Image（RGB, W×H）。"""
    from PIL import Image, ImageDraw

    W = max(160, int(W))
    H = max(120, int(H))
    snap = dict(snap or {})
    image_paths = dict(image_paths or {})
    slots = snap.get("slots") or {}
    st = str(snap.get("state") or "standby")
    badge = str(snap.get("state_text") or STATE_TEXT.get(st, st))
    total_done = int(snap.get("total_done") or 0)
    active_slot = _normalize_active_slot(snap)

    img = Image.new("RGB", (W, H), _CLR_LINE)
    d = ImageDraw.Draw(img)

    sx = W / 800.0
    sy = H / 480.0
    sf = min(sx, sy)

    # 顶部蓝条
    hdr_h = max(28, int(round(56 * sy)))
    d.rectangle([0, 0, W - 1, hdr_h - 1], fill=_CLR_HDR_BG)

    hdr_font = _get_font(max(12, int(round(28 * sf))))
    badge_font = _get_font(max(11, int(round(24 * sf))))
    pad_x = max(8, int(round(16 * sx)))

    try:
        d.text((pad_x, hdr_h / 2.0), "智能分拣", font=hdr_font, fill=_CLR_WHITE, anchor="lm")
    except Exception:
        d.text((pad_x, max(2, hdr_h // 4)), "智能分拣", font=hdr_font, fill=_CLR_WHITE)

    pill_pad_x = max(6, int(round(14 * sx)))
    pill_pad_y = max(3, int(round(5 * sy)))
    bw = _text_w(d, badge, badge_font)
    pill_w = bw + pill_pad_x * 2
    pill_h = min(hdr_h - 8, int(round(getattr(badge_font, "size", 20) + pill_pad_y * 2 + 2)))
    px1 = W - pad_x
    px0 = px1 - pill_w
    py0 = (hdr_h - pill_h) / 2.0
    py1 = py0 + pill_h
    try:
        d.rounded_rectangle([px0, py0, px1, py1], radius=max(6, pill_h / 2.0), fill=_CLR_HDR_PILL)
    except Exception:
        d.rectangle([px0, py0, px1, py1], fill=_CLR_HDR_PILL)
    _draw_centered(d, (px0, py0, px1, py1), badge, badge_font, _CLR_WHITE)

    total_text = f"总计 {total_done} 件"
    gap_meta = max(8, int(round(14 * sx)))
    try:
        d.text((px0 - gap_meta, hdr_h / 2.0), total_text, font=hdr_font,
               fill=_CLR_WHITE, anchor="rm")
    except Exception:
        tw = _text_w(d, total_text, hdr_font)
        d.text((px0 - gap_meta - tw, max(2, hdr_h // 4)), total_text,
               font=hdr_font, fill=_CLR_WHITE)

    # 行高比例沿用 app.css 40 : 58 : 1fr : 52，图片行吃剩余高度
    grid_y0 = hdr_h
    usable_h = max(4, (H - grid_y0) - 3)  # 3 条 1px 内分隔线
    r_seq_h = max(16, int(round(64 * sy)))
    r_name_h = max(24, int(round(93 * sy)))
    r_qty_h = max(20, int(round(83 * sy)))
    if r_seq_h + r_name_h + r_qty_h >= usable_h - 16:
        scale_r = (usable_h * 0.6) / max(1, r_seq_h + r_name_h + r_qty_h)
        r_seq_h = max(8, int(r_seq_h * scale_r))
        r_name_h = max(10, int(r_name_h * scale_r))
        r_qty_h = max(8, int(r_qty_h * scale_r))
    r_img_h = max(8, usable_h - r_seq_h - r_name_h - r_qty_h)
    row_heights = [r_seq_h, r_name_h, r_img_h, r_qty_h]

    row_ys = []
    cy = grid_y0
    for rh in row_heights:
        row_ys.append((cy, cy + rh - 1))
        cy += rh + 1

    # 列宽：行头 62px 等比，其余 6 列均分（6 条 1px 内分隔线）
    usable_w = max(7, W - 6)
    row_hdr_w = max(36, int(round(62 * sx)))
    if row_hdr_w > usable_w // 3:
        row_hdr_w = max(12, usable_w // 3)
    rem_w = usable_w - row_hdr_w
    base_col_w = rem_w // 6
    extra_w = rem_w - base_col_w * 6

    col_xs = [(0, row_hdr_w - 1)]
    cx = row_hdr_w + 1
    for i in range(6):
        cw = base_col_w + (extra_w if i == 5 else 0)
        col_xs.append((cx, cx + cw - 1))
        cx += cw + 1

    # 字体大小（物理屏可读性：28 / 20 / 26 / 24→16 / 34）
    row_hdr_font = _get_font(max(10, int(round(20 * sf))))
    seq_font = _get_font(max(11, int(round(26 * sf))))
    name_start_px = max(10, int(round(24 * sf)))
    name_min_px = max(9, int(round(16 * sf)))
    no_img_font = _get_font(max(10, int(round(18 * sf))))
    qty_font = _get_font(max(12, int(round(34 * sf))))

    # 第 1 列：行头
    row_labels = ("序号", "名称", "图片", "数量")
    for r, label in enumerate(row_labels):
        x0, x1 = col_xs[0]
        y0, y1 = row_ys[r]
        d.rectangle([x0, y0, x1, y1], fill=_CLR_ROW_HDR_BG)
        _draw_centered(d, (x0, y0, x1, y1), label, row_hdr_font, _CLR_ROW_HDR_FG)

    # 第 2–7 列：1–6 号储物盒
    for s in range(1, 7):
        k = str(s)
        info = slots.get(k)
        if not isinstance(info, dict):
            info = None
        is_active = (active_slot == s)
        x0, x1 = col_xs[s]
        cw = x1 - x0 + 1

        # 序号行
        ry0, ry1 = row_ys[0]
        d.rectangle([x0, ry0, x1, ry1], fill=_CLR_ACTIVE_BG if is_active else _CLR_CELL_BG)
        seq_txt = k if info else "-"
        _draw_centered(d, (x0, ry0, x1, ry1), seq_txt, seq_font,
                       _CLR_SEQ if info else _CLR_MUTED)
        if is_active:
            d.rectangle([x0, ry0, x1, ry1], outline=_CLR_ACTIVE_BOX, width=2)

        # 名称行
        ry0, ry1 = row_ys[1]
        d.rectangle([x0, ry0, x1, ry1], fill=_CLR_ACTIVE_BG if is_active else _CLR_CELL_BG)
        label_txt = str(info.get("label") or "").strip() if info else ""
        if label_txt:
            nf, lines = _pick_name_layout(d, label_txt, max(10.0, cw - 10.0),
                                          name_start_px, name_min_px)
            name_fill = _CLR_FG
        else:
            nf, lines = _get_font(name_start_px), ["空"]
            name_fill = _CLR_MUTED
        if len(lines) == 1:
            _draw_centered(d, (x0, ry0, x1, ry1), lines[0], nf, name_fill)
        else:
            lh = max(10.0, getattr(nf, "size", 16) * 1.25)
            mid_y = (ry0 + ry1) / 2.0
            _draw_centered(d, (x0, mid_y - lh, x1, mid_y), lines[0], nf, name_fill)
            _draw_centered(d, (x0, mid_y, x1, mid_y + lh), lines[1], nf, name_fill)
        if is_active:
            d.rectangle([x0, ry0, x1, ry1], outline=_CLR_ACTIVE_BOX, width=2)

        # 图片行
        ry0, ry1 = row_ys[2]
        d.rectangle([x0, ry0, x1, ry1], fill=_CLR_ACTIVE_BG if is_active else _CLR_IMG_BG)
        img_path = image_paths.get(s) or image_paths.get(k) or ""
        shown = False
        if img_path:
            try:
                from PIL import Image as _PILImage
                with _PILImage.open(img_path) as pic_raw:
                    pic = pic_raw.convert("RGB")
                pad = max(4, int(round(6 * sf)))
                max_iw = max(1, (x1 - x0 + 1) - pad * 2)
                max_ih = max(1, (ry1 - ry0 + 1) - pad * 2)
                pic.thumbnail((max_iw, max_ih))
                px = x0 + ((x1 - x0 + 1) - pic.width) // 2
                py = ry0 + ((ry1 - ry0 + 1) - pic.height) // 2
                img.paste(pic, (px, py))
                shown = True
            except Exception:
                shown = False
        if not shown:
            _draw_centered(d, (x0, ry0, x1, ry1), "无图", no_img_font, _CLR_MUTED)
        if is_active:
            d.rectangle([x0, ry0, x1, ry1], outline=_CLR_ACTIVE_BOX, width=2)

        # 数量行
        ry0, ry1 = row_ys[3]
        try:
            cnt = int(info.get("count") or 0) if info else 0
        except (TypeError, ValueError):
            cnt = 0
        if cnt > 0:
            qbg, qfg = _CLR_QTY_HAS_BG, _CLR_OK
        else:
            qbg, qfg = (_CLR_ACTIVE_BG if is_active else _CLR_CELL_BG), _CLR_MUTED
        d.rectangle([x0, ry0, x1, ry1], fill=qbg)
        _draw_centered(d, (x0, ry0, x1, ry1), str(cnt), qty_font, qfg)
        if is_active:
            d.rectangle([x0, ry0, x1, ry1], outline=_CLR_ACTIVE_BOX, width=2)

    # 外框细线
    d.rectangle([0, 0, W - 1, H - 1], outline=_CLR_BORDER, width=1)
    return img
