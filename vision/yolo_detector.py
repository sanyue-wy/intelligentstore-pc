"""
YOLOv8 工件检测器 —— 识别(形状/类别) + 颜色判定 + 精确定位 + 多帧融合

流程 (单帧):
    YoloEngine.infer  ->  每个框:
        1. GrabCut 前景分割 (框内)  -> 掩膜质心作为抓取点 (比框中心准, 三角/锥体尤甚)
                                    -> minAreaRect 角度
        2. 颜色: 类别自带颜色则用之, 否则对前景像素做 HSV 投票 (红/橙/黄/绿/浅蓝/蓝/紫/黑/白/灰)
        3. 信息: 类别 info + (可选) 二维码解码
        4. 视差校正 + 畸变校正 + 单应 -> x_mm / y_mm
多帧融合 detect_multi(frames):
    对 N 帧分别推理, 按中心距离聚类; 类别按置信度加权投票, 位置取中位数,
    出现帧数 < min_hits 的丢弃 (过滤偶发误检), 最后在最新一帧上做精定位。
过滤 (vision_config.json -> detect): 托盘 ROI / 面积上下限 / 贴边截断 / 按类阈值。
    这是提高"识别率"最便宜的手段: 单帧 95% 的识别率, 5 帧投票后通常 >99%。

------------------------------------------------------------------------------
解耦要点
------------------------------------------------------------------------------
    * 只依赖 interfaces.InferenceEngineBase, **不** import 任何具体引擎:
      换 BPU / ONNX / TensorRT / 厂商 SDK 时, 传 ``engine=MyEngine()`` 即可;
      engine 为空时才按配置 (vision_config.json -> model) 构造 YoloEngine。
    * 引擎只产出 Detection (像素框); 颜色 / 信息 / 物理坐标 / 多帧融合全部在这里,
      因此换引擎不会影响识别语义。
    * 继承 HSV WorkpieceDetector, 以便 color_ranges / get_color_mask /
      update_color_range 等调试界面契约继续可用; 引擎不可用时自动退回 HSV, 程序不会崩。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from .interfaces import VisionTarget
from .detector import WorkpieceDetector
from .interfaces import Detection, InferenceEngineBase, VisionCalibrator
from .yolo_engine import YoloEngine, load_class_names

logger = logging.getLogger(__name__)
CUR_DIR = os.path.dirname(os.path.abspath(__file__))

_DRAW = {"red": (0, 0, 255), "orange": (0, 140, 255), "yellow": (0, 230, 255),
         "green": (0, 200, 0), "light_blue": (255, 220, 120), "blue": (255, 90, 0),
         "purple": (200, 0, 160), "black": (40, 40, 40), "white": (240, 240, 240),
         "gray": (150, 150, 150)}

# classes.json 的 color_names 允许留空 (现役 23 类就有 red/yellow/green/blue/white/gray
# 是空串)。纯形状模式下 label 要用中文色名, 因此内置一份回退表; 现场自定义的非空值优先。
DEFAULT_COLOR_CN = {"red": "红色", "orange": "橙色", "yellow": "黄色", "green": "绿色",
                    "light_blue": "浅蓝", "blue": "蓝色", "purple": "紫色",
                    "black": "黑色", "white": "白色", "gray": "灰色"}

# 纯形状模型只有英文类名 (tetrahedron/hemisphere/...), 大屏 label 需要中文形状名。
# 条目里若写了 shape_display_cn 则优先; 这里只是内置回退, 防止英文泄露到大屏。
SHAPE_DISPLAY_CN = {
    "tetrahedron": "四面体", "hollow_cube": "镂空立方体", "cylinder": "圆柱",
    "regular_hexagonal_prism": "正六棱柱", "triangular_prism": "三棱柱",
    "tri_prism": "三棱柱", "triangular_pyramid": "三棱锥",
    "hemisphere": "半球", "cone": "圆锥", "penta_prism": "五棱柱",
    "cube": "正方体", "sphere": "球体", "circle": "圆形",
    "triangle": "三角形", "rectangle": "长方体",
}


def _color_display(color: str, color_cn: Optional[dict]) -> str:
    """颜色中文名: 现场非空自定义 > 内置回退 > 原始键 (最后手段)。"""
    cn = color_cn or {}
    return str(cn.get(color) or DEFAULT_COLOR_CN.get(color) or color or "")


def display_label_for(meta: Optional[dict], color: str,
                      color_cn: Optional[dict] = None, shape: str = "") -> str:
    """确定性 label 规则 (detector 与 service 冲突仲裁共用)。

    * 条目含 model_color 键 (旧 23 类) -> 直接用 name, 保持旧显示名不变、不叠色;
    * 否则 (纯形状 8 类) -> 中文色名 + 中文形状名, 如 "红色半球"。
    """
    meta = meta or {}
    name = meta.get("name")
    if "model_color" in meta and name:
        return str(name)
    shape_key = meta.get("shape_cn") or shape
    shape_disp = (meta.get("shape_display_cn")
                  or SHAPE_DISPLAY_CN.get(str(shape_key))
                  or shape_key or "")
    return _color_display(color, color_cn) + str(shape_disp)


class YoloWorkpieceDetector(WorkpieceDetector):

    def __init__(self, calibrator: Optional[VisionCalibrator] = None,
                 engine: Optional[InferenceEngineBase] = None,
                 meta_path: Optional[str] = None,
                 refine: Optional[bool] = None,
                 config=None):
        super().__init__(calibrator)
        from .config import load_vision_config
        self.cfg = config or load_vision_config()
        det_cfg, mdl = self.cfg.detect, self.cfg.model
        self.meta_path = meta_path or os.path.join(CUR_DIR, "classes.json")
        from tools.model_candidates import production_lock, unfinished_transaction
        with production_lock():
            if unfinished_transaction():
                raise RuntimeError('模型事务尚未完成，请先恢复对应备份')
            self.meta = self._load_meta(self.meta_path)
            self.engine: InferenceEngineBase = engine or YoloEngine(
                model_path=mdl.get("path") or None, backend=mdl.get("backend") or None,
                class_names=load_class_names(self.meta_path),
                conf_thresh=float(mdl.get("conf", 0.4)), iou_thresh=float(mdl.get("iou", 0.5)),
                max_det=int(mdl.get("max_det", 40)), class_conf=mdl.get("class_conf") or {})
        # 色名: 内置中文回退 + 现场非空自定义 (空串视为未配置, 不能让 label 丢颜色)。
        self.color_cn: Dict[str, str] = dict(DEFAULT_COLOR_CN)
        for k, v in (self.meta.get("color_names") or {}).items():
            if v:
                self.color_cn[str(k)] = str(v)
        self.shape_display_cn: Dict[str, str] = dict(SHAPE_DISPLAY_CN)
        self.hsv_cfg: dict = self.meta.get("hsv", {})
        # classes.json 的条目用 id 对应模型类别序号, 但上层一律按类名查 (d.name / engine.class_names),
        # 所以这里以「模型类名」为键: 条目里的 name 优先, 否则用模型第 id 个类名。
        # (旧实现直接拿 id 当键, 字符串查整数键永远查不到 -> 元数据全部失效)
        _names = list(getattr(self.engine, "class_names", []) or [])
        self.class_meta: Dict[str, dict] = {}
        for c in self.meta.get("classes", []):
            i = c.get("id")
            name = c.get("name") or (_names[i] if isinstance(i, int) and 0 <= i < len(_names) else None)
            if name:
                self.class_meta[name] = c
        self._class_ids: Dict[str, int] = {str(n): i for i, n in enumerate(_names)}
        for c in self.meta.get("classes", []):
            name, cid = c.get("name"), c.get("id")
            if name and isinstance(cid, int) and str(name) not in self._class_ids:
                self._class_ids[str(name)] = cid
        self.class_aliases: Dict[str, str] = {}
        raw_aliases = self.meta.get("class_aliases")
        if isinstance(raw_aliases, dict):
            for src, dst in raw_aliases.items():
                src, dst = str(src), str(dst)
                if not src or not dst or src == dst:
                    continue
                if src not in self.class_meta or dst not in self.class_meta:
                    logger.warning("class_aliases 忽略无效映射 %s -> %s (源/目标不在 classes.json 类别中)",
                                   src, dst)
                    continue
                self.class_aliases[src] = dst
        self.refine = bool(det_cfg.get("refine", True)) if refine is None else refine
        self.decode_qr_enabled = bool(det_cfg.get("decode_qr", True))
        # A4 信息维度: require_info=true 时 info 解不出必须是 "unknown" 并压置信度触发抖料
        self.require_info = bool(getattr(self.cfg, "require_info", False))
        self.require_info_conf = float(det_cfg.get("require_info_conf", 0.43) or 0.43)
        # A4 QR 时间预算: detect.qr_budget_ms 按「整次 scan」计 (detect()/detect_multi() 入口重置)
        self.qr_budget_ms = float(det_cfg.get("qr_budget_ms", 500) or 0)
        self._qr_budget_left = self.qr_budget_ms
        self._qr_used_ms = 0.0
        self._qr_exhausted = self.qr_budget_ms <= 0
        # A1 颜色来源: hsv(默认, HSV 投票为权威) | model(应急: 直接用类名颜色)
        _col_cfg = getattr(self.cfg, "color", {}) or {}
        self.color_source = str(_col_cfg.get("source", "hsv")).lower()
        # A6 托盘白基准归一化 (默认关): 增益只作用于「颜色投票前的裁剪图」, 送模型的那张图不动
        self.wb_enabled = bool(_col_cfg.get("tray_white_balance", False))
        self.wb_gain_min = float(_col_cfg.get("wb_gain_min", 0.7) or 0.7)
        self.wb_gain_max = float(_col_cfg.get("wb_gain_max", 1.4) or 1.4)
        self.wb_min_pixels = max(1, int(float(_col_cfg.get("wb_min_pixels", 200) or 0)))
        saturation_max = _col_cfg.get("wb_saturation_max", 70)
        brightness_min = _col_cfg.get("wb_brightness_min", 150)
        self.wb_saturation_max = int(float(70 if saturation_max is None else saturation_max))
        self.wb_brightness_min = int(float(150 if brightness_min is None else brightness_min))
        self._wb_gain: Optional[np.ndarray] = None
        self._wb_info: dict = {"reason": "disabled" if not self.wb_enabled else "not_run",
                               "pixels": 0, "gain": None, "means": None}
        self.parallax_factor = float(det_cfg.get("parallax_factor", 0.6))
        # A8: 薄壁件 (classes.json thin_wall) 专用视差系数; 默认 null = 同 parallax_factor
        _thin = det_cfg.get("parallax_factor_thin", None)
        self.parallax_factor_thin = None if _thin in (None, "") else float(_thin)
        self.min_area_px = float(det_cfg.get("min_area_px", 0) or 0)
        self.max_area_px = float(det_cfg.get("max_area_px", 0) or 0)
        self.edge_margin_px = float(det_cfg.get("edge_margin_px", 0) or 0)
        self.set_roi(det_cfg.get("roi") or [])
        self.rejected: Dict[str, int] = {}          # 最近一次过滤掉的原因统计 (调试用)
        # ---- 跨边软硬双闸 (向后兼容默认值: 全部关闭 = 与基线逐字段一致)
        # mask_outside_roi: 有掩膜多边形(或 ROI)时, 只把副本里多边形外部涂黑/均值再送模型
        self.mask_outside_roi = bool(det_cfg.get("mask_outside_roi", False))
        self.roi_mask_inset_px = max(0, int(float(det_cfg.get("roi_mask_inset_px", 0) or 0)))
        self.roi_mask_fill = str(det_cfg.get("roi_mask_fill", "black") or "black").strip().lower()
        if self.roi_mask_fill not in ("black", "tray_mean"):
            logger.warning("detect.roi_mask_fill=%r 无效 (只能是 black|tray_mean), 改为 black",
                           self.roi_mask_fill)
            self.roi_mask_fill = "black"
        # 硬丢: 框面积落在多边形内比例 < hard_drop_roi_overlap 时在 _keep 丢弃; 0 = 关闭
        self.hard_drop_roi_overlap = float(det_cfg.get("hard_drop_roi_overlap", 0.0) or 0.0)
        # 软闸: [hard, soft) 的目标在多帧融合后压置信度, 交给 UI 抖料重扫; 0 = 关闭
        self.soft_roi_overlap = float(det_cfg.get("soft_roi_overlap", 0.0) or 0.0)
        # soft_conf_cap 必须 < UI 的 COMMIT_CONF (默认 0.45), 否则压了也不会触发抖料
        self.soft_conf_cap = float(det_cfg.get("soft_conf_cap", 0.40) or 0.40)
        if self.soft_conf_cap >= 0.45:
            logger.warning("detect.soft_conf_cap=%.2f >= COMMIT_CONF(0.45): 软闸压置信度后不会触发抖料",
                           self.soft_conf_cap)
        # 0 = 只记录 diagnostics["aspect_ratio"]; 显式配置 (如 4.0) 才在 _keep 拦截 bad_aspect
        self.max_aspect_ratio = float(det_cfg.get("max_aspect_ratio", 0.0) or 0.0)
        self._infer_mask_poly: Optional[np.ndarray] = None
        self._mask_version = 0
        self._mask_cache: Optional[Tuple[tuple, np.ndarray]] = None
        self.det_rejects: List[Dict] = []          # 本次 scan 累积的门禁明细
        self.last_frame_rejects: List[Dict] = []    # 只画最后一帧, 不叠加多帧旧框
        self.show_rejected = False                 # 调试显示开关, 不改变识别/抓取
        self.roi_test = str(det_cfg.get("roi_test", "conservative"))
        if self.roi_test not in ("conservative", "center_px", "tray_mm"):
            raise ValueError("detect.roi_test must be conservative, center_px or tray_mm")
        self.center_ratio = float(det_cfg.get("center_ratio", 0.5))
        self.keep_margin_mm = float(det_cfg.get("keep_margin_mm", 5.0))
        if not np.isfinite(self.center_ratio) or not 0 <= self.center_ratio <= 1:
            raise ValueError("detect.center_ratio must be finite and within [0, 1]")
        if not np.isfinite(self.keep_margin_mm) or self.keep_margin_mm < 0:
            raise ValueError("detect.keep_margin_mm must be finite and nonnegative")
        self._tray_test = None
        self._tray_test_ready = None
        self._live_tray_roi = None
        self.save_infer_preview = False            # service 在非比赛模式 + 开关打开时置 True
        self.last_infer_frame: Optional[np.ndarray] = None   # 按引用保存, 不复制
        self._qr = None
        missing = [n for n in getattr(self.engine, "class_names", []) if n not in self.class_meta]
        if missing:
            logger.warning("classes.json 缺少模型类别 %s 的元数据 (中文名/高度), 将按类别名显示", missing)
        if not self._engine_ready():
            logger.warning("YOLO 不可用 (%s), 退回 HSV 颜色检测", self._engine_error())

    def model_color_of(self, class_name: str) -> Optional[str]:
        """该类在 classes.json 里记录的"训练时颜色" (只读)。

        只用于与 HSV 投票做冲突检测/界面提示, **不参与 category** —— 否则换颜色就得重训。
        """
        return (self.class_meta.get(class_name, {}) or {}).get("model_color")

    def set_roi(self, polygon):
        """设置托盘 ROI 多边形 (像素)。空列表 = 不限制。"""
        self.roi = np.array(polygon, dtype=np.float32).reshape(-1, 2) if polygon else None
        self._invalidate_mask()

    def set_live_tray_roi(self, polygon):
        """使用当前定位的未外扩内框判断候选能否自动抓取。"""
        poly = np.asarray(polygon, dtype=np.float32).reshape(-1, 2)
        self._live_tray_roi = poly if len(poly) >= 3 and np.isfinite(poly).all() else None

    def set_infer_mask_poly(self, polygon):
        """设置推理副本掩膜多边形 (像素)。与中心点判定 self.roi 相互独立。

        空/不足 3 点时清空; 掩膜使用时回退 self.roi。多边形内容不变时不刷新缓存。
        """
        poly = None
        if polygon is not None and len(polygon) >= 3:
            poly = np.array(polygon, dtype=np.float32).reshape(-1, 2)
        old = self._infer_mask_poly
        if poly is None and old is None:
            return
        if poly is not None and old is not None and poly.shape == old.shape and np.allclose(poly, old):
            return
        self._infer_mask_poly = poly
        self._invalidate_mask()

    def _invalidate_mask(self):
        self._mask_version = int(getattr(self, "_mask_version", 0)) + 1
        self._mask_cache = None

    def _active_mask_polygon(self) -> Optional[np.ndarray]:
        """当前掩膜多边形: 优先托盘推理掩膜, 无位姿时回退 ROI。

        是否真的把副本外部涂黑由 mask_outside_roi 决定; 重叠比例门禁只用多边形本身,
        这样关掉涂黑也不会连带关掉已经配置的软/硬闸。
        """
        if self._infer_mask_poly is not None and len(self._infer_mask_poly) >= 3:
            return self._infer_mask_poly
        if self.roi is not None and len(self.roi) >= 3:
            return self.roi
        return None

    def _mask_for(self, h: int, w: int) -> Optional[np.ndarray]:
        """二值掩膜 (255=保留), 按 (h, w, 多边形版本) 缓存。"""
        poly = self._active_mask_polygon()
        if poly is None:
            return None
        key = (int(h), int(w), int(self._mask_version))
        if self._mask_cache is not None and self._mask_cache[0] == key:
            return self._mask_cache[1]
        mask = np.zeros((h, w), np.uint8)
        cv2.fillPoly(mask, [np.round(poly).astype(np.int32)], 255)
        if self.roi_mask_inset_px > 0:
            k = 2 * self.roi_mask_inset_px + 1
            er = cv2.erode(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
            if er.any():
                mask = er
            else:
                logger.warning("roi_mask_inset_px=%d 内缩后掩膜全空, 回退未内缩掩膜",
                               self.roi_mask_inset_px)
        self._mask_cache = (key, mask)
        return mask

    @staticmethod
    def _aspect_of(d: Detection) -> float:
        lo = min(max(0.0, d.w), max(0.0, d.h))
        return float(max(d.w, d.h) / lo) if lo > 0 else 0.0

    @staticmethod
    def _overlap_of(mask: np.ndarray, d: Detection) -> float:
        """框面积落在掩膜内的比例 (0~1); 框完全在画面外时为 0。"""
        h, w = mask.shape[:2]
        x1 = int(max(0, min(w - 1, np.floor(d.x1))))
        y1 = int(max(0, min(h - 1, np.floor(d.y1))))
        x2 = int(max(1, min(w, np.ceil(d.x2))))
        y2 = int(max(1, min(h, np.ceil(d.y2))))
        area = max(1.0, float(x2 - x1) * float(y2 - y1))
        inside = cv2.countNonZero(mask[y1:y2, x1:x2])
        return float(inside) / area

    def _paint_mask(self, img: np.ndarray, mask: np.ndarray):
        """把掩膜外涂成黑色或托盘均值 (只作用于推理副本)。"""
        outside = mask == 0
        if not outside.any():
            return
        inside = ~outside
        if self.roi_mask_fill == "tray_mean":
            if img.ndim == 2:
                fill = float(img[inside].mean()) if inside.any() else 0.0
            else:
                fill = (img[inside].mean(axis=0) if inside.any()
                        else np.zeros(img.shape[2], np.float32))
        else:
            fill = 0
        img[outside] = fill

    def max_class_height_mm(self) -> Optional[float]:
        """classes.json 里所有类别 height_mm 的最大值 (推理掩膜默认高度)。"""
        hs = []
        for c in self.meta.get("classes", []) or []:
            try:
                hs.append(float(c.get("height_mm") or 0))
            except (TypeError, ValueError):
                pass
        hs = [x for x in hs if np.isfinite(x) and x > 0]
        return max(hs) if hs else None

    def set_tray_test(self, fn, ready=None):
        """注入 fn(u, v, height_mm) -> {inside, x_mm, y_mm}。

        ready() 返回当前不可用原因 (空串=可用), 每次检测动态检查位姿, 不缓存旧标定。
        """
        self._tray_test, self._tray_test_ready = fn, ready

    def _class_height(self, name):
        try:
            h = float(self.class_meta.get(name, {}).get("height_mm"))
            return h if np.isfinite(h) and h > 0 else None
        except (TypeError, ValueError):
            return None

    def roi_test_status(self) -> dict:
        reason = ""
        if self.roi_test == "conservative" and self._live_tray_roi is None:
            reason = "roi_unavailable: candidates_only"
        if self.roi_test == "tray_mm":
            if self._tray_test is None:
                reason = "tray_test_not_bound"
            elif self._tray_test_ready is not None:
                try:
                    reason = self._tray_test_ready() or ""
                except Exception as exc:
                    reason = "tray_test_unavailable: " + str(exc)
            missing = [n for n in getattr(self.engine, "class_names", [])
                       if self._class_height(n) is None]
            if missing:
                reason = "; ".join(filter(None, [reason, "missing_height: " + ", ".join(missing)]))
        return {"mode": self.roi_test, "available": not bool(reason),
                "fallback_reason": reason, "center_ratio": self.center_ratio,
                "keep_margin_mm": self.keep_margin_mm}

    def _box_within_roi(self, d: Detection) -> bool:
        """只证明框在像素 ROI 内，不声称测得接触点。接触边界也算待确认。

        四角在内还不够：凹多边形可能穿过框，逐段排除与闭矩形相交的边。
        """
        poly = self._live_tray_roi
        if poly is None or not np.isfinite([d.x1, d.y1, d.x2, d.y2]).all():
            return False
        if d.x2 <= d.x1 or d.y2 <= d.y1:
            return False
        corners = [(d.x1, d.y1), (d.x2, d.y1), (d.x2, d.y2), (d.x1, d.y2)]
        if any(cv2.pointPolygonTest(poly, (float(x), float(y)), False) <= 0
               for x, y in corners):
            return False
        points = poly
        for a, b in zip(points, np.roll(points, -1, axis=0)):
            t0, t1 = 0.0, 1.0
            for start, delta, low, high in ((a[0], b[0] - a[0], d.x1, d.x2),
                                           (a[1], b[1] - a[1], d.y1, d.y2)):
                if abs(float(delta)) < 1e-12:
                    if start < low or start > high:
                        break
                else:
                    near, far = sorted(((low - start) / delta, (high - start) / delta))
                    t0, t1 = max(t0, near), min(t1, far)
                    if t0 > t1:
                        break
            else:
                return False
        return True

    def _roi_result(self, d: Detection) -> dict:
        """保守模式不按高度猜落点；高度补偿模式仍只是可调近似。"""
        if self.roi_test == "conservative":
            interior = self._box_within_roi(d)
            reason = "" if interior else ("roi_unavailable" if self._live_tray_roi is None
                                           else "tray_membership_uncertain")
            # 未知高度下，连完全在投影外的框也不能仅凭二维位置断言托盘外。
            return {"requested": self.roi_test, "mode": "conservative", "inside": True,
                    "state": "interior" if interior else "boundary_candidate",
                    "auto_pick_allowed": interior, "auto_pick_reason": reason}
        result = {"requested": self.roi_test, "mode": "center_px"}
        if self.roi_test == "tray_mm":
            try:
                if self._tray_test is None:
                    raise ValueError("tray_test_not_bound")
                reason = self._tray_test_ready() if self._tray_test_ready else ""
                if reason:
                    raise ValueError(reason)
                height = self._class_height(d.name)
                if height is None:
                    raise ValueError("missing_height: " + d.name)
                hc = height * self.center_ratio
                projected = self._tray_test(float(d.cx), float(d.cy), hc)
                x, y = float(projected["x_mm"]), float(projected["y_mm"])
                if not np.isfinite([x, y]).all():
                    raise ValueError("nonfinite_tray_point")
                return {"requested": self.roi_test, "mode": "tray_mm",
                        "inside": bool(projected["inside"]), "x_mm": x, "y_mm": y,
                        "height_mm": hc, "keep_margin_mm": self.keep_margin_mm}
            except Exception as exc:
                result["fallback_reason"] = str(exc)
        result["inside"] = (self.roi is None or cv2.pointPolygonTest(
            self.roi, (float(d.cx), float(d.cy)), False) >= 0)
        return result

    def _keep(self, d: Detection, w: int, h: int) -> Optional[str]:
        """返回 None 表示保留, 否则返回丢弃原因。"""
        area = max(0.0, d.w) * max(0.0, d.h)
        if self.min_area_px and area < self.min_area_px:
            return "too_small"
        if self.max_area_px and area > self.max_area_px:
            return "too_large"
        m = self.edge_margin_px
        if m and (d.x1 < m or d.y1 < m or d.x2 > w - m or d.y2 > h - m):
            return "at_edge"
        roi_result = self._roi_result(d)
        if self.roi_test != "center_px":
            try:
                d.roi_test_result = roi_result
            except AttributeError:  # 第三方只读 Detection 仍可过滤, 仅不附加诊断
                pass
        if not roi_result["inside"]:
            return "outside_tray_mm" if roi_result["mode"] == "tray_mm" else "outside_roi"
        overlap = getattr(d, "roi_overlap", None)
        if self.roi_test != "conservative" and self.hard_drop_roi_overlap > 0 and overlap is not None \
                and overlap < self.hard_drop_roi_overlap:
            return "outside_roi_overlap"
        aspect = getattr(d, "aspect_ratio", self._aspect_of(d))
        if self.max_aspect_ratio > 0 and aspect > self.max_aspect_ratio:
            return "bad_aspect"
        return None

    @staticmethod
    def _load_meta(path: str) -> dict:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning("读取 %s 失败: %s", path, e)
            return {}

    # ================================================================== 引擎契约
    def _engine_ready(self) -> bool:
        """
        引擎是否可用。

        契约要求 is_ready 是普通属性, 但第三方引擎可能只提供 is_ready/is_loaded
        之一, 甚至构造失败后根本没赋值 —— 这里统一兜底为 False (退回 HSV),
        绝不让一个不完整的引擎实现把整条识别链路带崩。
        """
        return bool(getattr(self.engine, "is_ready", False))

    def _engine_error(self) -> str:
        return str(getattr(self.engine, "last_error", "") or "引擎未就绪")

    # ================================================================== 对外
    @property
    def using_yolo(self) -> bool:
        return self._engine_ready()

    def _apply_class_alias(self, d: Detection) -> Detection:
        """classes.json class_aliases: 把模型原始类别归并到目标类别 (保留模型索引)。"""
        target = self.class_aliases.get(d.name)
        if not target or target == d.name:
            return d
        target_id = self._class_ids.get(target)
        try:
            d.name = target
            if target_id is not None:
                d.cls_id = int(target_id)
            return d
        except AttributeError:
            return Detection(int(target_id) if target_id is not None else d.cls_id,
                             target, d.conf, d.x1, d.y1, d.x2, d.y2)

    def _infer(self, frame: np.ndarray) -> List[Detection]:
        """
        调用引擎并兜底异常。

        契约要求 infer() 不抛异常, 但接入第三方引擎时未必守约 —— 这里把异常
        降级为 "本帧无目标", 保证一次推理失败不会让采集线程或整轮比赛挂掉。

        掩膜只作用于**原尺寸副本** infer_frame: 原 frame (调试画面/GrabCut/HSV)
        永远不被修改; 无掩膜时直接把原帧交给引擎 (与基线一致)。
        """
        self.last_frame_rejects = []
        h, w = frame.shape[:2]
        mask = self._mask_for(h, w)
        if mask is not None and self.mask_outside_roi:
            infer_frame = frame.copy()
            self._paint_mask(infer_frame, mask)
        else:
            infer_frame = frame
        if self.save_infer_preview:
            try:
                from .config import race_mode
                self.last_infer_frame = None if race_mode() else infer_frame
            except Exception:
                self.last_infer_frame = None
        try:
            dets = list(self.engine.infer(infer_frame) or [])
        except Exception as e:
            logger.error("推理引擎异常, 本帧按无目标处理: %s", e, exc_info=True)
            return []
        dets = [self._apply_class_alias(d) for d in dets]
        kept, rej = [], {}
        for d in dets:
            # 契约是 Detection (普通 dataclass); 对第三方只读对象兜底, 不让附加诊断把推理带崩
            try:
                d.roi_overlap = self._overlap_of(mask, d) if mask is not None else None
                d.aspect_ratio = self._aspect_of(d)
            except AttributeError:
                pass
            why = self._keep(d, w, h)
            if why is None:
                kept.append(d)
            else:
                rej[why] = rej.get(why, 0) + 1
                ov = getattr(d, "roi_overlap", None)
                asp = float(getattr(d, "aspect_ratio", self._aspect_of(d)))
                detail = {
                    "reason": why,
                    "class_name": d.name,
                    "bbox": [round(float(d.x1), 1), round(float(d.y1), 1),
                             round(float(d.x2), 1), round(float(d.y2), 1)],
                    "overlap": (None if ov is None else round(float(ov), 4)),
                    "aspect_ratio": round(asp, 3),
                }
                if getattr(d, "roi_test_result", None):
                    detail["roi_test"] = dict(d.roi_test_result)
                self.det_rejects.append(detail)
                self.last_frame_rejects.append(detail)
        self.rejected = rej
        return kept

    def detect(self, bgr_frame: np.ndarray) -> List[VisionTarget]:
        self.det_rejects = []          # 无图/HSV 回退时也不能残留上轮明细
        self.last_frame_rejects = []
        if bgr_frame is None or bgr_frame.size == 0:
            return []
        if not self._engine_ready():
            return self._hsv_fallback(bgr_frame)
        self._reset_qr_budget()
        dets = self._infer(bgr_frame)
        # A6: 单帧路径也按当前帧 + 检测框重算一次白基准增益
        self._update_tray_wb(bgr_frame, [(d.x1, d.y1, d.x2, d.y2) for d in dets])
        # A4.1: 先按"配了 decode_qr 的类 + 置信度从高到低"规划扫码, 再按原顺序出目标
        plan = self._qr_plan(bgr_frame, dets)
        return [self._build_target(bgr_frame, d, i + 1, refine=self.refine, qr_override=plan[i])
                for i, d in enumerate(dets)]

    def detect_fast(self, bgr_frame: np.ndarray) -> List[VisionTarget]:
        """只推理不精定位 (实时预览用)。"""
        self.det_rejects = []
        self.last_frame_rejects = []
        if bgr_frame is None or bgr_frame.size == 0:
            return []
        if not self._engine_ready():
            return self._hsv_fallback(bgr_frame)
        dets = self._infer(bgr_frame)
        # 空间回调在_vote_color逐帧验证；关闭空间地图时保留旧预览全局缓存行为。
        return [self._build_target(bgr_frame, d, i + 1, refine=False)
                for i, d in enumerate(dets)]

    def _match_radius(self, det: Detection, match_px: float) -> float:
        """多帧融合的匹配半径 (A5)。

        半径 = ``max(scan.match_px_min, scan.match_ratio × min(框宽, 框高))`` —— 按目标自身
        大小自适应: 小件用 match_px_min 兜底 (默认 12px), 大件按比例放宽, 不会被别的目标
        尺寸带偏。``match_ratio <= 0`` 时退回旧的固定 ``match_px`` (``service.scan()`` 仍在传,
        作为旧参数兜底)。
        """
        scn = getattr(self.cfg, "scan", None) or {}
        ratio = float(scn.get("match_ratio", 0.35) or 0)
        if ratio <= 0:
            return float(match_px)
        px_min = float(scn.get("match_px_min", 12) or 0)
        return max(px_min, ratio * min(float(det.w), float(det.h)))

    def detect_multi(self, frames: Sequence[np.ndarray], min_hits: Optional[int] = None,
                     match_px: float = 25.0, min_hit_ratio: float = 0.5
                     ) -> Tuple[List[VisionTarget], Optional[np.ndarray]]:
        """多帧融合。返回 (目标列表, 用于精定位/截图的那一帧)。

        匹配**与类别无关** (同一个框跨帧被认成不同类名也照合, 类别按加权投票取多数);
        「同类优先」只在**距离并列**时做 tie-breaker, 不作硬过滤。``min_hits`` 语义不变。
        """
        self.det_rejects = []          # 无图/HSV 回退时也不能残留上轮明细
        self.last_frame_rejects = []
        frames = [f for f in frames if f is not None and f.size]
        if not frames:
            return [], None
        if not self._engine_ready():
            return self._hsv_fallback(frames[-1]), frames[-1]
        self._reset_qr_budget()
        n = len(frames)
        min_hits = min_hits or max(1, int(np.ceil(n * min_hit_ratio)))

        tracks: List[dict] = []
        boxes_by_frame: Dict[int, list] = {}
        for fi, f in enumerate(frames):
            dets_f = self._infer(f)
            boxes_by_frame[fi] = [(d.x1, d.y1, d.x2, d.y2) for d in dets_f]
            for d in dets_f:
                # A5: 半径按本目标大小自适应 (不再是固定 25px)
                radius = self._match_radius(d, match_px)
                cands = []
                for t in tracks:
                    if t["last"] == fi:
                        continue
                    dist = float(np.hypot(t["cx"][-1] - d.cx, t["cy"][-1] - d.cy))
                    if dist < radius:
                        cands.append((dist, t))
                best = None
                if cands:
                    dmin = min(c[0] for c in cands)
                    near = [c for c in cands if c[0] <= dmin + 1e-6]   # 距离并列
                    same = [c for c in near if d.cls_id in c[1]["votes"]]
                    best = (same or near)[0][1]                        # 并列时同类优先 (tie-breaker)
                if best is None:
                    best = {"cx": [], "cy": [], "dets": [], "votes": {}, "last": -1}
                    tracks.append(best)
                best["cx"].append(d.cx)
                best["cy"].append(d.cy)
                best["dets"].append((fi, d))
                best["votes"][d.cls_id] = best["votes"].get(d.cls_id, 0.0) + d.conf
                best["last"] = fi

        ref_idx = n - 1
        ref = frames[ref_idx]
        # A6: 每次 scan 用参考帧 + 该帧检测框重算一次白基准增益 (增益按整次 scan 用)
        self._update_tray_wb(ref, boxes_by_frame.get(ref_idx, []))
        finals: List[Tuple[Detection, int]] = []
        for t in tracks:
            hits = len(t["dets"])
            if hits < min_hits:
                continue
            cls_id = max(t["votes"], key=t["votes"].get)
            same = [d for _, d in t["dets"] if d.cls_id == cls_id]
            conf = float(np.mean([d.conf for d in same])) * min(1.0, hits / n + 0.2)
            # 用中位框做精定位 (抗单帧抖动)
            box = np.median(np.array([[d.x1, d.y1, d.x2, d.y2] for d in same]), axis=0)
            fused = Detection(cls_id, same[0].name, conf, *box.tolist())
            if self.roi_test == "tray_mm":
                # 融合框是新的像素估计, 按最终类别高度再检查一次。
                result = self._roi_result(fused)
                fused.roi_test_result = result
                if not result["inside"]:
                    self.det_rejects.append({
                        "reason": "outside_tray_mm" if result["mode"] == "tray_mm" else "outside_roi",
                        "phase": "fusion", "class_name": fused.name,
                        "bbox": [round(float(v), 1) for v in box],
                        "overlap": None, "aspect_ratio": round(self._aspect_of(fused), 3),
                        "roi_test": result,
                    })
                    continue
            finals.append((fused, hits, t["dets"]))
        # A4.1: 定稿后按置信度从高到低规划扫码 (预算整次 scan 共享、命中即停), 结果按原顺序写回
        plan = self._qr_plan(ref, [d for d, _, _ in finals])
        targets: List[VisionTarget] = []
        for i, (d, hits, members) in enumerate(finals):
            tgt = self._build_target(ref, d, i + 1, refine=True, qr_override=plan[i])
            if self.roi_test == "conservative" and tgt.auto_pick_allowed:
                # A median box can hide a crossing. The latest image must also
                # contain the candidate whose coordinates are being refined.
                unsafe = any(not self._box_within_roi(member) for _, member in members)
                absent = members[-1][0] != ref_idx
                if unsafe or absent:
                    reason = "tray_membership_uncertain" if unsafe else "tray_target_missing_in_reference"
                    tgt.auto_pick_allowed = False
                    tgt.auto_pick_reason = reason
                    tgt.diagnostics["roi_test"].update(
                        auto_pick_allowed=False, auto_pick_reason=reason, state="boundary_candidate",
                    )
            tgt.hits = hits
            targets.append(tgt)
        return targets, ref

    def _hsv_fallback(self, frame) -> List[VisionTarget]:
        """无模型时的 HSV 检测, 补齐 label/category 以便规划与大屏使用。"""
        ts = super().detect(frame)
        for t in ts:
            t.label = _color_display(t.color, self.color_cn) + "货物"
            # A4.1: require_info=true 而模型不可用时, 既没有声明也没有解码 -> 信息只能是 unknown,
            #        category 仍三段, 置信度压到 require_info_conf 以下触发抖料 (否则模型挂掉时
            #        require_info 形同虚设)。require_info=false 时与旧行为逐步一致。
            if getattr(self, "require_info", False):
                cap = float(getattr(self, "require_info_conf", 0.43) or 0.43)
                t.info = "unknown"
                t.category = f"{t.shape}|{t.color}|unknown"
                t.confidence = round(min(float(t.confidence), cap), 3)
                t.diagnostics.update({"category_core": f"{t.shape}|{t.color}|",
                                      "info_missing": True})
            else:
                t.category = f"{t.shape}|{t.color}|"
                # A4: category_core (形状|颜色|) 每个目标都要有, 与 YOLO 路径一致
                t.diagnostics.update({"category_core": f"{t.shape}|{t.color}|"})
        return ts

    def _qr_plan(self, frame: np.ndarray,
                 dets: Sequence[Detection]) -> List[Optional[dict]]:
        """A4.1 扫码优先级: 只有 classes.json 里配了 ``decode_qr`` 的类才参与解码。

        按**置信度从高到低**依次解码, 预算整次 scan 共享、命中即停 —— 避免推理顺序里
        排在前面但置信度低的目标先把预算吃掉、让高置信度目标 ``attempted=False``。
        返回与 ``dets`` 等长的列表: 不参与解码的位置是 ``None``; 参与的位置即使因为预算
        耗尽没真解, 也给显式结果 (attempted=False / exhausted=True), 让 diagnostics 如实上报。
        """
        out: List[Optional[dict]] = [None] * len(dets)
        if not self.decode_qr_enabled or not dets:
            return out
        cands: List[Tuple[int, Detection]] = []
        for i, d in enumerate(dets):
            _decl, want_qr, _tpl = self._parse_info(self.class_meta.get(d.name, {}))
            if want_qr:
                cands.append((i, d))
        cands.sort(key=lambda it: (-float(it[1].conf), it[0]))
        for i, d in cands:
            if getattr(self, "_qr_exhausted", True):
                out[i] = {"text": "", "ms": 0.0, "decoder": "none",
                          "attempted": False, "exhausted": True}
                continue
            out[i] = self._decode_qr(frame, int(d.x1), int(d.y1),
                                     int(np.ceil(d.x2)), int(np.ceil(d.y2)))
        return out

    # ================================================================== 单目标
    def _parse_info(self, meta: dict) -> Tuple[str, bool, Optional[str]]:
        """解析 classes.json 的信息声明 (A4)。返回 (声明值, 是否尝试扫码, template_set)。

        info 可以是字符串 (旧用法, 直接当声明值), 也可以是
        ``{"qr": ..., "text": ..., "template_set": ..., "decode_qr": bool}``。
        ``decode_qr``: info.decode_qr 优先, 否则回退**旧的顶层** decode_qr 字段; 两者都没有
        就不尝试解码 —— 与 A1 及以前的行为完全一致 (require_info 默认 false 时逐步不变)。
        """
        raw = meta.get("info")
        text, template_set, flag = "", None, None
        if isinstance(raw, dict):
            text = str(raw.get("text") or raw.get("qr") or "").strip()
            template_set = raw.get("template_set") or None
            if "decode_qr" in raw:
                flag = bool(raw.get("decode_qr"))
        elif raw:
            text = str(raw).strip()
        if flag is None and "decode_qr" in meta:
            flag = bool(meta.get("decode_qr"))
        return text, bool(flag), template_set

    def _reset_qr_budget(self) -> None:
        """每次 scan 重置 QR 时间预算 (detect.qr_budget_ms 按整次 scan 计, 不是每件)。"""
        self._qr_budget_left = self.qr_budget_ms
        self._qr_used_ms = 0.0
        self._qr_exhausted = self.qr_budget_ms <= 0

    def _build_target(self, frame: np.ndarray, d: Detection, idx: int, refine: bool,
                      qr_override: Optional[dict] = None) -> VisionTarget:
        meta = self.class_meta.get(d.name, {})
        h_img, w_img = frame.shape[:2]
        x1, y1, x2, y2 = int(d.x1), int(d.y1), int(np.ceil(d.x2)), int(np.ceil(d.y2))
        u, v, angle = d.cx, d.cy, 0.0
        mask = None
        thin = bool(meta.get("thin_wall"))
        if refine:
            u, v, angle, mask = self._refine(frame, x1, y1, x2, y2, (d.cx, d.cy), thin=thin)

        # A1 颜色三态: 人为强制(color 非 null) > color.source=model(应急) > HSV 投票(默认权威)。
        # hsv_color 总是算出来, 用于与 model_color 做冲突检测 (diagnostics)。
        model_color = meta.get("model_color")
        hsv_color = self._vote_color(frame, x1, y1, x2, y2, mask, thin=thin)
        if meta.get("color"):
            color = meta["color"]
        elif self.color_source == "model" and model_color:
            color = model_color
        else:
            color = hsv_color
        # A4 信息维度: 声明值来自 classes.json 的 info; 「是否解码」只由声明决定 (没声明就不解),
        # 保证 require_info 默认 false 时与 A1 行为逐步一致。
        info_decl, want_qr, template_set = self._parse_info(meta)
        info = info_decl
        qr = {"text": "", "ms": 0.0, "decoder": "none", "attempted": False,
              "exhausted": bool(self._qr_exhausted)}
        if refine and self.decode_qr_enabled and want_qr:
            # A4.1: detect()/detect_multi() 会先做扫码优先级规划再传结果 (qr_override);
            #        直接单目标调用 (预览/测试) 没传时沿用即时解码。
            qr = self._decode_qr(frame, x1, y1, x2, y2) if qr_override is None else qr_override
            if qr["text"]:
                info = f"{info}:{qr['text']}" if info else qr["text"]
        if self.require_info and not info:
            info = "unknown"      # A4: 解不出必须是 unknown (不许空串, 更不许猜)

        # A1: classes.json 只有 shape_cn; 旧代码 `meta.get("shape", d.name)` 会把「带颜色的
        # 中文类名」当形状 (现场: 新类别 蓝色半球|red|), category 第一段随模型颜色变化。
        shape = meta.get("shape_cn") or meta.get("shape") or d.name
        height = float(meta.get("height_mm", 0) or 0)
        # A8: pixel_to_robot(u, v, h) 里的 h 是**投影平面高度**, 即该物件被抓取时要对齐的
        #     那个水平面相对托盘/相机基准的高度 —— 不是下潜深度, 也不是夹持高度:
        #       - classes.json 填了 proj_h_mm 就直接用它 (现场逐类实测最准);
        #       - 否则 height_mm × 视差系数 (0.6 是经验值, 约等于"上表面的高度带", [现场待验证]);
        #       - 薄壁件 (thin_wall) 若配了 parallax_factor_thin 就用它 (薄壁件几何中心在空腔里,
        #         填洞后质心≈实体件, 所以两个系数通常差别不大, 别指望它救回大偏差)。
        cal = self.calibrator
        proj_h_raw = meta.get("proj_h_mm", None)
        factor = None
        if proj_h_raw is None:
            factor = getattr(self, "parallax_factor_thin", None)
            if not thin or factor is None:
                factor = getattr(self, "parallax_factor", 0.6)
            if hasattr(cal, "projection_height_mm"):
                proj_h = cal.projection_height_mm(d.name, meta, factor=float(factor), factor_thin=None)
            else:
                proj_h = height * float(factor)
        else:
            proj_h = float(proj_h_raw or 0)
        # 未标定画面尺寸 (principal_px 缺省) 时按当前帧中心兜底, 只影响视差项。
        if cal.cam_height_mm > 0 and cal.principal_px is None and cal.camera_matrix is None:
            cal.principal_px = (w_img / 2.0, h_img / 2.0)
        x_mm, y_mm = cal.pixel_to_robot(u, v, float(proj_h))

        label = display_label_for(meta, color, self.color_cn, shape)
        if info and not meta.get("name"):
            label += f"({info})"
        # A4: require_info 但信息解不出 -> 压到 COMMIT_CONF(0.45) 以下, 交给 uncertain 抖料重扫
        conf = float(d.conf)
        info_missing = bool(self.require_info and info == "unknown")
        if info_missing:
            conf = min(conf, self.require_info_conf)
        # 跨边软闸: 多帧融合**之后**再压置信度 (避免被融合平均拉回/被 class_conf 误杀)。
        # 只压 confidence, 不改框/融合结果; hard_drop 之下的目标已在 _keep 硬丢。
        mask_poly_active = self._active_mask_polygon() is not None
        overlap = getattr(d, "roi_overlap", None)
        aspect = getattr(d, "aspect_ratio", None)
        if self.roi_test != "center_px":
            tgt_roi_result = self._roi_result(d)  # 融合框/多数类可能变化，重新判定/记录
        else:
            tgt_roi_result = None
        if mask_poly_active:
            if overlap is None:
                mask = self._mask_for(h_img, w_img)
                overlap = self._overlap_of(mask, d) if mask is not None else None
            if aspect is None:
                aspect = self._aspect_of(d)
        soft_depressed = False
        if self.roi_test != "conservative" and mask_poly_active and self.soft_roi_overlap > 0 and overlap is not None \
                and self.hard_drop_roi_overlap <= overlap < self.soft_roi_overlap:
            conf = min(conf, self.soft_conf_cap)
            soft_depressed = True
        tgt = VisionTarget(
            target_id=idx, color=color, shape=shape, confidence=round(float(conf), 3),
            u_pixel=round(float(u), 1), v_pixel=round(float(v), 1), x_mm=x_mm, y_mm=y_mm,
            class_name=d.name, label=label, info=info,
            category=f"{shape}|{color}|{info}", bbox=(x1, y1, x2, y2),
            angle_deg=round(float(angle), 1))
        # A1 旁路数据: 模型类名颜色 vs HSV 投票, 由 service 做冲突仲裁 (不影响对外字段)
        # A4 追加: category_core + QR 解码器/耗时/预算标记。svc-gate 的 A2 也会往同一 dict 写,
        #          所以统一用 update() 合并, 不整键覆盖。
        tgt.diagnostics.update({
            "model_color": model_color, "hsv_color": hsv_color,
            "color_source": self.color_source,
            "category_core": f"{shape}|{color}|",
            "proj_h_mm": round(float(proj_h), 3),           # A8: 实际用于 pixel_to_robot 的投影平面高度
            "parallax_factor": (None if factor is None else round(float(factor), 4)),
            "qr_decoder": qr["decoder"], "qr_ms": round(float(qr["ms"]), 1),
            "qr_attempted": bool(qr["attempted"]),
            "qr_budget_exhausted": bool(qr["exhausted"] or self._qr_exhausted),
        })
        if tgt_roi_result is not None:
            tgt.diagnostics["roi_test"] = tgt_roi_result
            tgt.auto_pick_allowed = tgt_roi_result.get("auto_pick_allowed", True)
            tgt.auto_pick_reason = tgt_roi_result.get("auto_pick_reason", "")
        if mask_poly_active:
            # 仅在掩膜/ROI 生效时写, 保证「未配置时与基线逐字段一致」
            if overlap is not None:
                tgt.diagnostics["border_overlap"] = round(float(overlap), 4)
            if aspect is not None:
                tgt.diagnostics["aspect_ratio"] = round(float(aspect), 3)
        if soft_depressed:
            tgt.diagnostics["border_soft_depressed"] = True
        if template_set:
            tgt.diagnostics["template_set"] = template_set
        if info_missing:
            tgt.diagnostics["info_missing"] = True
        if self._spatial_enabled():
            info = getattr(self, "_spatial_last_info", {})
            tgt.diagnostics.update({"wb_mode": info.get("mode", "identity"),
                                    "wb_map_id": info.get("map_id"), "wb_reason": info.get("reason", "not_run")})
        elif self.wb_enabled:
            # A6: 白基准状态 (关闭时不写任何键 -> 关掉后 diagnostics 也逐字段不变)
            tgt.diagnostics.update({"wb_reason": self._wb_info.get("reason"),
                                    "wb_pixels": self._wb_info.get("pixels", 0),
                                    "wb_gain": self._wb_info.get("gain")})
        return tgt

    def _refine(self, frame, x1, y1, x2, y2, fallback, thin: bool = False):
        """
        GrabCut 分割框内前景, 返回 (u, v, angle, mask_in_box)。失败退回框中心。
        thin=True (薄壁/空心件, classes.json 里 thin_wall): 前景只是一圈壁, 中间露出托盘,
            抓取点取外轮廓填实后的质心; 颜色只用壁上的像素 (返回的 mask 是环)。
        """
        h, w = frame.shape[:2]
        pad = max(6, int(0.15 * max(x2 - x1, y2 - y1)))
        cx1, cy1, cx2, cy2 = max(0, x1 - pad), max(0, y1 - pad), min(w, x2 + pad), min(h, y2 + pad)
        crop = frame[cy1:cy2, cx1:cx2]
        rw, rh = x2 - x1, y2 - y1
        if crop.size == 0 or rw < 8 or rh < 8:
            return fallback[0], fallback[1], 0.0, None
        try:
            # GrabCut 耗时与面积成正比: 大框先缩到 ~128px 再分割, 掩膜放大回原尺寸
            k_s = min(1.0, 128.0 / max(rw, rh))
            small = crop if k_s >= 1.0 else cv2.resize(crop, None, fx=k_s, fy=k_s, interpolation=cv2.INTER_AREA)
            rect = (int((x1 - cx1) * k_s), int((y1 - cy1) * k_s),
                    max(2, int(rw * k_s)), max(2, int(rh * k_s)))
            gc = np.zeros(small.shape[:2], np.uint8)
            bgd, fgd = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
            cv2.grabCut(small, gc, rect, bgd, fgd, 2, cv2.GC_INIT_WITH_RECT)
            m = np.where((gc == cv2.GC_FGD) | (gc == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
            if k_s < 1.0:
                m = cv2.resize(m, (crop.shape[1], crop.shape[0]), interpolation=cv2.INTER_NEAREST)
            m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            n, lab, stats, cents = cv2.connectedComponentsWithStats(m)
            if n <= 1:
                raise ValueError("无前景")
            k = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            ratio = stats[k, cv2.CC_STAT_AREA] / float(rw * rh)
            if not (0.05 if thin else 0.2) <= ratio <= 0.98:
                raise ValueError(f"前景占比异常 {ratio:.2f}")
            m = (lab == k).astype(np.uint8) * 255
            cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            outer = max(cnts, key=cv2.contourArea) if cnts else None
            angle = cv2.minAreaRect(outer)[2] if outer is not None else 0.0
            u, v = cents[k][0] + cx1, cents[k][1] + cy1
            if thin and outer is not None:
                mo = cv2.moments(outer)          # 外轮廓填实后的质心 = 空心件几何中心
                if mo["m00"] > 0:
                    u, v = mo["m10"] / mo["m00"] + cx1, mo["m01"] / mo["m00"] + cy1
            box_mask = m[y1 - cy1:y2 - cy1, x1 - cx1:x2 - cx1]
            return float(u), float(v), float(angle), box_mask
        except Exception as e:
            logger.debug("精定位退回框中心: %s", e)
            return fallback[0], fallback[1], 0.0, None

    # ============================================================== A6 托盘白基准
    def wb_info(self) -> dict:
        """只读白基准状态 (调试台显示当前增益用; 不修改任何状态)。"""
        g = getattr(self, "_wb_gain", None)
        info = getattr(self, "_wb_info", {}) or {}
        return {"enabled": bool(getattr(self, "wb_enabled", False)),
                "gain": [round(float(x), 3) for x in g] if g is not None else None,
                "gain_min": float(getattr(self, "wb_gain_min", 0.7)),
                "gain_max": float(getattr(self, "wb_gain_max", 1.4)),
                "min_pixels": int(getattr(self, "wb_min_pixels", 200)),
                "saturation_max": int(getattr(self, "wb_saturation_max", 70)),
                "brightness_min": int(getattr(self, "wb_brightness_min", 150)),
                "reason": info.get("reason"),
                "pixels": info.get("pixels", 0),
                "means": info.get("means")}

    def _tray_region(self) -> Optional[np.ndarray]:
        """A6: 白基准取样区域 (Nx2 像素外轮廓)。取不到返回 None -> 跳过归一化。

        优先托盘内框: (1) 自动检测的四角 ``calibrator.tray_tracker.stable``;
        (2) 固定托盘 ``tray.fixed_px`` 四角; (3) 手动/自动 ROI (``detect.roi`` -> ``set_roi()``)。
        """
        cal = self.calibrator
        if cal is not None:
            st = getattr(getattr(cal, "tray_tracker", None), "stable", None)
            if st is not None:
                p = np.asarray(st, dtype=np.float32).reshape(-1, 2)
                if len(p) >= 3:
                    return p
            try:
                from . import tray as traymod
                fx = traymod.fixed_corners_px(getattr(cal, "tray_cfg", None) or {})
                if fx is not None:
                    p = np.asarray(fx, dtype=np.float32).reshape(-1, 2)
                    if len(p) >= 3:
                        return p
            except Exception:
                logger.debug("托盘固定四角读取失败, 回退 ROI", exc_info=True)
        if self.roi is not None and len(self.roi) >= 3:
            return self.roi
        return None

    def _update_tray_wb(self, frame: np.ndarray, boxes) -> None:
        """A6: 白斑法自算三通道增益 (每次 scan 一次; 自实现, 不用 scipy/新依赖)。

        取样 = 托盘内框内 & S <= wb_saturation_max & V >= wb_brightness_min
        & 不在任何检测框内。取样门限独立于类别颜色阈值, 以适配略偏暖的浅色托盘。
        增益 = 目标白亮度 (参考样本三通道均值, 把光照偏色拉回中性) /
        该通道均值, 限幅 [wb_gain_min, wb_gain_max] 后缓存。纯中性白斑 -> 增益恒为 1.0。
        像素不足 ``wb_min_pixels`` -> **沿用上次增益**。
        只写 self._wb_gain, 不动任何图像; 应用点在 _vote_color 的裁剪图。
        """
        if self._spatial_enabled():
            return  # 空间模式冻结map，绝不日常重采或重复叠加旧全局增益。
        if not getattr(self, "wb_enabled", False) or frame is None or getattr(frame, "size", 0) == 0:
            return
        poly = self._tray_region()
        if poly is None:
            self._wb_gain = None
            self._wb_info.update({"reason": "no_tray", "pixels": 0, "means": None})
            logger.debug("托盘白基准: 拿不到托盘内框/ROI, 跳过归一化")
            return
        h, w = frame.shape[:2]
        region = np.zeros((h, w), np.uint8)
        cv2.fillPoly(region, [np.round(poly).astype(np.int32)], 1)
        for (x1, y1, x2, y2) in (boxes or []):
            pad = max(2, int(0.05 * max(float(x2) - float(x1), float(y2) - float(y1))))
            cv2.rectangle(region, (int(x1) - pad, int(y1) - pad),
                          (int(x2) + pad, int(y2) + pad), 0, -1)
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        sel = ((region > 0)
               & (hsv[:, :, 1] <= self.wb_saturation_max)
               & (hsv[:, :, 2] >= self.wb_brightness_min) & (hsv[:, :, 2] <= 245))  # Reject clipped highlights.
        n = int(np.count_nonzero(sel))
        means = ([float(frame[:, :, i][sel].mean()) for i in range(3)] if n else None)
        if n < self.wb_min_pixels or means is None:
            self._wb_info.update({"reason": "too_few_pixels", "pixels": n,
                                  "min_pixels": self.wb_min_pixels, "means": means})
            logger.debug("托盘白基准像素不足 (%d < %d), 沿用上次增益", n, self.wb_min_pixels)
            return
        target = float(np.mean(means)) or 1.0
        gain = np.array([min(self.wb_gain_max, max(self.wb_gain_min, target / (m or 1.0)))
                         for m in means], dtype=np.float32)
        self._wb_gain = gain
        self._wb_info.update({"reason": "ok", "pixels": n,
                              "means": [round(m, 1) for m in means],
                              "gain": [round(float(g), 3) for g in gain],
                              "target": round(target, 1)})
        logger.info("托盘白基准增益 BGR=%s (白斑 %d px)", [round(float(g), 3) for g in gain], n)

    def _spatial_enabled(self):
        return bool(getattr(getattr(self, "cfg", None), "color", {}).get("wb_spatial", {}).get("enabled", False))

    def _apply_wb(self, crop: np.ndarray, origin=(0, 0), image_shape=None) -> np.ndarray:
        """颜色域唯一入口；crop位置属于原始整帧，不改变模型/几何/精定位输入。"""
        if self._spatial_enabled():
            corrector = getattr(self, "_spatial_color_corrector", None)
            if corrector is None:
                self._spatial_last_info = {"mode": "identity", "map_id": None, "reason": "map_service_unavailable"}
                return crop.copy()
            corrected, metadata = corrector(crop, origin=origin, image_shape=image_shape or crop.shape)
            self._spatial_last_info = metadata
            return corrected
        gain = getattr(self, "_wb_gain", None)
        if not getattr(self, "wb_enabled", False) or gain is None or crop.size == 0:
            return crop
        out = crop.astype(np.float32) * gain.reshape(1, 1, 3)
        return np.clip(out, 0.0, 255.0).astype(np.uint8)

    def _vote_color(self, frame, x1, y1, x2, y2, mask, thin: bool = False) -> str:
        # A6: 白基准增益只作用在这张「颜色投票用的裁剪图」上; 送模型/精定位用的仍是原图
        roi = self._apply_wb(frame[y1:y2, x1:x2], origin=(x1, y1), image_shape=frame.shape)
        if roi.size == 0:
            return "unknown"
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        hh, ww = hsv.shape[:2]
        if mask is not None and mask.shape == hsv.shape[:2] and mask.any():
            px = hsv[mask > 0]
        elif thin:  # 空心件无掩膜: 取框内 8%~30% 的环带 (壁), 避开中间露出的托盘和框外背景
            ring = np.zeros((hh, ww), np.uint8)
            cv2.rectangle(ring, (int(ww * .08), int(hh * .08)), (int(ww * .92), int(hh * .92)), 255, -1)
            cv2.rectangle(ring, (int(ww * .30), int(hh * .30)), (int(ww * .70), int(hh * .70)), 0, -1)
            px = hsv[ring > 0]
        else:  # 无掩膜时取框中心 50% 区域, 尽量避开背景
            px = hsv[hh // 4: hh * 3 // 4 + 1, ww // 4: ww * 3 // 4 + 1].reshape(-1, 3)
        if px.size == 0:
            return "unknown"
        cfg = self.hsv_cfg
        H, S, V = px[:, 0].astype(int), px[:, 1].astype(int), px[:, 2].astype(int)
        black = V <= cfg.get("black_v_max", 60)
        achrom = (~black) & (S <= cfg.get("white_s_max", 45))
        white = achrom & (V >= cfg.get("white_v_min", 150))
        gray = achrom & ~white
        chrom = ~(black | achrom)
        counts = {"black": int(black.sum()), "white": int(white.sum()), "gray": int(gray.sum())}
        hc = H[chrom]
        for name, lo, hi in cfg.get("hue_bins", []):
            counts[name] = counts.get(name, 0) + int(((hc >= lo) & (hc <= hi)).sum())
        color = max(counts, key=counts.get)
        if counts[color] == 0:
            return "unknown"      # 彩色像素全落在 hue_bins 空隙: 宁可 unknown 也不误判成 black
        if color == "blue" and chrom.any():
            s_med = float(np.median(S[chrom][(hc >= 85) & (hc <= 129)])) if ((hc >= 85) & (hc <= 129)).any() else 255
            if s_med < cfg.get("light_blue_s_max", 150):
                color = "light_blue"
        return color

    # A4: 多尺度 × 多预处理 (命中即停)
    _QR_SCALES = (1, 2, 3)

    def _qr_detector(self) -> Tuple[str, object]:
        """惰性构造 QR 解码器 (A4)。

        主路径 ``cv2.QRCodeDetectorAruco``, 不存在才回退 ``cv2.QRCodeDetector``。
        **禁止**用 ``cv2.wechat_qrcode_WeChatQRCode()`` (属 opencv-contrib, 板上只有
        opencv-python 4.11, 调它只会抛异常) —— 也不做静默降级: 实际用哪个解码器由调用方
        写进 ``diagnostics["qr_decoder"]`` ("aruco"/"qrcode"/"none")。
        """
        if self._qr is None:
            det, kind = None, "none"
            cls = getattr(cv2, "QRCodeDetectorAruco", None)
            if cls is not None:
                try:
                    det, kind = cls(), "aruco"
                except Exception as e:            # 构造失败才回退, 不吞掉事实
                    logger.warning("QRCodeDetectorAruco 构造失败 (%s), 回退 QRCodeDetector", e)
            if det is None:
                try:
                    det, kind = cv2.QRCodeDetector(), "qrcode"
                except Exception as e:
                    logger.warning("QRCodeDetector 也不可用 (%s): 本次运行不做二维码解码", e)
                    det, kind = None, "none"
            self._qr = (kind, det)
            logger.info("QR 解码器: %s", kind)
        return self._qr

    def _qr_images(self, crop):
        """裁剪图 × {1×,2×,3×} × {原图, OTSU, 自适应阈值, CLAHE}, 命中即停 (A4)。"""
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        clahe = None
        for s in self._QR_SCALES:
            img = gray if s == 1 else cv2.resize(gray, None, fx=s, fy=s,
                                                 interpolation=cv2.INTER_CUBIC)
            yield img                                  # 1) 原图 (最便宜, 先试)
            try:
                _t, otsu = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                yield otsu                             # 2) OTSU 二值
                yield cv2.adaptiveThreshold(img, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                            cv2.THRESH_BINARY, 31, 5)     # 3) 自适应阈值
                if clahe is None:
                    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
                yield clahe.apply(img)                 # 4) CLAHE
            except Exception as e:
                logger.debug("QR 预处理失败 (scale=%s): %s", s, e)

    def _decode_qr(self, frame, x1, y1, x2, y2) -> Dict[str, object]:
        """框内裁剪 → 多尺度 × 多预处理, 命中即停。返回解码结果字典 (A4)。

        ``detect.qr_budget_ms`` 是**整次 scan** 的预算 (detect()/detect_multi() 入口由
        ``_reset_qr_budget()`` 重置), 预算耗尽后本次 scan 内不再尝试解码。
        返回 ``{text, ms, decoder, attempted, exhausted}``; 调用方把 decoder/ms/attempted/
        exhausted 如实写进 ``diagnostics``。
        """
        out: Dict[str, object] = {"text": "", "ms": 0.0, "decoder": "none",
                                  "attempted": False, "exhausted": bool(self._qr_exhausted)}
        if self._qr_budget_left <= 0:            # 预算已耗尽 (含 qr_budget_ms=0)
            self._qr_exhausted = True
            out["exhausted"] = True
            return out
        h, w = frame.shape[:2]
        pad = 10
        crop = frame[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
        if crop.size == 0 or min(crop.shape[:2]) < 16:
            return out
        kind, det = self._qr_detector()
        out["decoder"] = kind
        if det is None:                          # 没有可用解码器: 本次 scan 不再白试
            self._qr_exhausted = True
            out["exhausted"] = True
            return out
        out["attempted"] = True
        t0 = time.perf_counter()
        budget = self.qr_budget_ms if self.qr_budget_ms > 0 else self._qr_budget_left
        for img in self._qr_images(crop):
            used_ms = (time.perf_counter() - t0) * 1000.0
            if used_ms >= budget or used_ms >= self._qr_budget_left:
                out["exhausted"] = True
                break
            try:
                data = det.detectAndDecode(img)[0]
            except Exception as e:
                logger.debug("QR 解码异常 (%s): %s", kind, e)
                data = ""
            if data:
                out["text"] = str(data).strip()
                break
        out["ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        self._qr_budget_left = max(0.0, self._qr_budget_left - float(out["ms"]))
        if out["exhausted"] or self._qr_budget_left <= 0:
            self._qr_exhausted = True
            out["exhausted"] = True
        return out

    # ================================================================== 绘制
    def annotate(self, bgr_frame: np.ndarray, targets: List[VisionTarget]) -> np.ndarray:
        if not self._engine_ready():
            return super().annotate(bgr_frame, targets)
        vis = bgr_frame.copy()
        roi = self._live_tray_roi if self.roi_test == "conservative" else self.roi
        if roi is not None:
            cv2.polylines(vis, [roi.astype(np.int32)], True, (0, 200, 255), 1)
        if self.show_rejected:
            poly = self._active_mask_polygon()
            if poly is not None:
                # 虚线=模型输入掩膜; 实线=旧像素中心判定 ROI, 两者语义不同。
                pts = np.asarray(poly, dtype=float).reshape(-1, 2)
                for a, b in zip(pts, np.roll(pts, -1, axis=0)):
                    length = float(np.linalg.norm(b - a))
                    for start in np.arange(0, length, 12):
                        p = a + (b - a) * start / max(length, 1)
                        q = a + (b - a) * min(start + 6, length) / max(length, 1)
                        cv2.line(vis, tuple(p.astype(int)), tuple(q.astype(int)), (255, 200, 0), 1)
            for reject in self.last_frame_rejects:
                x1, y1, x2, y2 = map(int, reject["bbox"])
                cv2.rectangle(vis, (x1, y1), (x2, y2), (130, 130, 130), 2)
                txt = reject["reason"]
                point = reject.get("roi_test", {})
                if point.get("mode") == "tray_mm":
                    txt += f" ({point['x_mm']:.1f},{point['y_mm']:.1f})mm"
                cv2.putText(vis, txt, (max(0, x1), max(12, y1 - 5)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 0, 255), 1)
        for t in targets:
            # A1: 颜色冲突目标用洋红醒目色 + 文字标「冲突」, 调试台一眼能看到仲裁对象
            _cf = bool((getattr(t, "diagnostics", None) or {}).get("color_conflict"))
            pending = not getattr(t, "auto_pick_allowed", True)
            c = (0, 180, 255) if pending else ((255, 0, 255) if _cf else _DRAW.get(t.color, (255, 255, 255)))
            if t.bbox:
                x1, y1, x2, y2 = [int(v) for v in t.bbox]
                cv2.rectangle(vis, (x1, y1), (x2, y2), c, 2)
            else:
                x1, y1 = int(t.u_pixel) - 20, int(t.v_pixel) - 20
            u, v = int(t.u_pixel), int(t.v_pixel)
            cv2.drawMarker(vis, (u, v), (255, 255, 255), cv2.MARKER_CROSS, 14, 2)
            coords = "ROI PENDING - NO AUTO PICK" if pending else f"({t.x_mm:.1f},{t.y_mm:.1f})"
            txt = f"#{t.target_id} {t.class_name}/{t.color} {t.confidence:.2f} {coords}"
            if _cf:
                _d = t.diagnostics or {}
                txt += f" 冲突 HSV={_d.get('hsv_color')} 类名={_d.get('model_color')}"
            cv2.putText(vis, txt, (x1, max(12, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 0, 0), 3)
            cv2.putText(vis, txt, (x1, max(12, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.42, c, 1)
        cv2.putText(vis, self.engine.describe(), (6, vis.shape[0] - 8),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 255, 120), 1)
        return vis
