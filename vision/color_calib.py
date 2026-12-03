"""
颜色标定: 由现场采样点自动生成 classes.json 的 hsv 区间 (网页调试台「颜色」页使用)。

用法: 在调试台上点击某种颜色的货物 (每种 5 个点以上, 不同位置/朝向), 选颜色名, 点「生成」。
    彩色 (红/橙/黄/绿/浅蓝/蓝/紫...): 按色相中心排序, 相邻两色的中点作为分界 -> hue_bins
    白/黑/灰:                         按采样的 S/V 生成 white_s_max / white_v_min / black_v_max
    浅蓝与蓝色相接近时:                用饱和度区分 -> light_blue_s_max

增量补录: 每次「生成」只重算本次采到的颜色, 其余颜色沿用 classes.json 里已有的 hue_bins。
    先标红 -> 生成; 之后只采蓝 -> 生成: 红色区间保留, 只新增/更新蓝色。
    要修改某个颜色, 重新采它再生成即可。
换场地灯光后 1 分钟重标即可; 也是模型只认形状、颜色交给 HSV 的方案能应对决赛换颜色的原因。
"""
from __future__ import annotations

import copy
from typing import Dict, List, Tuple

import numpy as np

ACHROMATIC = ("white", "black", "gray")


def sample_hsv(bgr: np.ndarray, u: float, v: float, r: int = 4) -> Dict[str, int]:
    import cv2
    h, w = bgr.shape[:2]
    x, y = int(round(u)), int(round(v))
    patch = bgr[max(0, y - r):min(h, y + r + 1), max(0, x - r):min(w, x + r + 1)]
    if patch.size == 0:
        return {}
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV).reshape(-1, 3).astype(float)
    # 色相按圆周取中值 (红色跨 0/180)
    ang = hsv[:, 0] * np.pi / 90.0
    hue = (np.degrees(np.arctan2(np.sin(ang).mean(), np.cos(ang).mean())) / 2.0) % 180
    return {"h": int(round(hue)) % 180, "s": int(np.median(hsv[:, 1])), "v": int(np.median(hsv[:, 2]))}


def _circ_mean(hs: List[int]) -> float:
    ang = np.array(hs, float) * np.pi / 90.0
    return (np.degrees(np.arctan2(np.sin(ang).mean(), np.cos(ang).mean())) / 2.0) % 180


def _bin_centers(bins, stored=None) -> Dict[str, float]:
    """反推每种颜色的色相中心。

    优先用上次生成时写进 classes.json 的 `_centers` (那是真实采样中心),
    只有旧配置没有 `_centers` 时才按 hue_bins 的弧长加权圆均值估算。
    用于增量生成: 本次没采到的颜色没有新采样点, 就沿用它的中心,
    这样新增一种颜色时不会把它从 hue_bins 里删掉, 也不会让中心逐次漂移。
    """
    centers: Dict[str, float] = {}
    for name, c in (stored or {}).items():
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if 0 <= c < 180:
            centers[str(name)] = c
    arcs: Dict[str, List[Tuple[int, int]]] = {}
    for item in bins or []:
        try:
            name, lo, hi = item
        except (TypeError, ValueError):
            continue
        try:
            lo, hi = int(lo), int(hi)
        except (TypeError, ValueError):
            continue
        if 0 <= lo <= hi <= 179:
            arcs.setdefault(str(name), []).append((lo, hi))
    for name, segs in arcs.items():
        if name in centers:
            continue
        vx = vy = 0.0
        for lo, hi in segs:
            w = hi - lo + 1
            a = ((lo + hi) / 2.0) * np.pi / 90.0
            vx += w * np.cos(a)
            vy += w * np.sin(a)
        if abs(vx) < 1e-9 and abs(vy) < 1e-9:
            continue
        centers[name] = (np.degrees(np.arctan2(vy, vx)) / 2.0) % 180
    return centers


def solve_hsv(samples: List[dict], base: dict) -> dict:
    """增量生成 HSV 区间。

    samples: [{"color": "red", "h":.., "s":.., "v":..}, ...]
    base:    现有 classes.json 的 hsv

    规则:
      - 本次采到的彩色: 用本次采样点重算中心/区间 (覆盖旧值)
      - 本次没采到的彩色: 沿用 base.hue_bins 里该颜色的中心, 区间边界只在相邻处调整
      - 白/黑: 只有本次采到才重算; 没采到保持 base 原值
    """
    if not samples:
        raise ValueError("没有采样点")
    out = copy.deepcopy(base or {})
    by: Dict[str, List[dict]] = {}
    for s in samples:
        by.setdefault(s["color"], []).append(s)
    chrom = {c: v for c, v in by.items() if c not in ACHROMATIC}
    for c, v in chrom.items():
        low = [p for p in v if p["s"] < 40]
        if low:
            raise ValueError(f"{c} 有 {len(low)} 个采样点饱和度很低 (S<40), 像是点到了背景/反光, 请清空重采")

    sampled = {c: _circ_mean([p["h"] for p in v]) for c, v in chrom.items()}
    kept = {n: c for n, c in _bin_centers(out.get("hue_bins"), out.get("_centers")).items()
            if n not in sampled}

    if not chrom:
        # 只采到白/黑/灰: 只更新黑白阈值, 已有色相区间原样保留 (不重算边界)
        if "white" in by:
            out["white_s_max"] = int(np.clip(max(p["s"] for p in by["white"]) + 15, 15, 120))
            out["white_v_min"] = int(np.clip(min(p["v"] for p in by["white"]) - 25, 80, 230))
        if "black" in by:
            out["black_v_max"] = int(np.clip(max(p["v"] for p in by["black"]) + 15, 20, 120))
        names = sorted(set(by) & set(ACHROMATIC))
        out["_标定"] = f"本次 {len(samples)} 点; 更新: {', '.join(names) or '-'}; 色相区间保持不变"
        out["_updated"] = names
        return out

    # 浅蓝/蓝 色相太近时: 浅蓝不单独占色相段, 用饱和度区分 (只在两种都采到时才能算)
    if "light_blue" in sampled and "blue" in sampled:
        d = abs(sampled["light_blue"] - sampled["blue"])
        s_lb = np.median([p["s"] for p in chrom["light_blue"]])
        s_b = np.median([p["s"] for p in chrom["blue"]])
        out["light_blue_s_max"] = int(round((s_lb + s_b) / 2))
        if min(d, 180 - d) < 10:
            sampled.pop("light_blue", None)
            kept.pop("light_blue", None)

    centers = {**kept, **sampled}
    if not centers:
        raise ValueError("至少需要 1 种彩色, 或采到白/黑来更新黑白阈值")
    # 色相中心取整: 圆均值会给出 59.99999999999999 这类浮点值,
    # 跨 0 拆段时上下取整会差 1 使两段在同一个色相重叠, 必须先用整数值再算分界
    centers = {n: int(round(c)) % 180 for n, c in centers.items()}
    # 记下每种颜色真实的色相中心: 下次补采别的颜色时, 没采到的颜色用它算边界,
    # 不会因为从 hue_bins 反推而逐次漂移
    out["_centers"] = dict(centers)
    order = sorted(centers.items(), key=lambda kv: kv[1])
    for (n1, c1), (n2, c2) in zip(order, order[1:] + order[:1]):
        d = (c2 - c1) % 180
        if n1 != n2 and min(d, 180 - d) < 5:
            raise ValueError(f"{n1} 与 {n2} 的色相几乎相同 ({c1:.0f} / {c2:.0f}), 相机无法区分, 检查白平衡或采样")
    bins = []
    n = len(order)
    for i, (name, c) in enumerate(order):
        prev_c = order[i - 1][1] - (180 if i == 0 else 0)
        next_c = order[(i + 1) % n][1] + (180 if i == n - 1 else 0)
        lo = int(np.floor((prev_c + c) / 2.0)) + 1
        hi = int(np.floor((c + next_c) / 2.0))
        if lo < 0:                                   # 跨 0: 拆成两段
            bins.append([name, lo + 180, 179])
            bins.append([name, 0, hi])
        elif hi > 179:
            bins.append([name, lo, 179])
            bins.append([name, 0, hi - 180])
        else:
            bins.append([name, lo, hi])
    out["hue_bins"] = sorted(bins, key=lambda b: b[1])

    if "white" in by:
        out["white_s_max"] = int(np.clip(max(p["s"] for p in by["white"]) + 15, 15, 120))
        out["white_v_min"] = int(np.clip(min(p["v"] for p in by["white"]) - 25, 80, 230))
        # 白色不能吃到彩色: 只用本次采到的彩色 S 做上限, 没采到彩色就不动旧值
        if chrom:
            min_chrom_s = min(p["s"] for v in chrom.values() for p in v)
            out["white_s_max"] = int(min(out["white_s_max"], max(10, min_chrom_s - 8)))
    if "black" in by:
        out["black_v_max"] = int(np.clip(max(p["v"] for p in by["black"]) + 15, 20, 120))

    updated = sorted(set(chrom) | {k for k in ("white", "black") if k in by})
    kept_names = sorted(set(kept) - set(sampled))
    out["_标定"] = (f"本次 {len(samples)} 点; 更新: {', '.join(updated) or '-'}; "
                    f"沿用: {', '.join(kept_names) or '-'}")
    out["_updated"] = updated
    return out
