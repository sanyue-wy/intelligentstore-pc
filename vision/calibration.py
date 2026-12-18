"""
STM32 智能分拣系统 - 视觉标定模块 (Pixel -> Robot Coordinate Calibration)

相对旧版的定位精度改进:
  1. 支持 >=4 个点, 用 findHomography(最小二乘 / RANSAC) 拟合。
     旧版只能 4 点 getPerspectiveTransform, 任何一个点点歪都会整体偏;
     建议在托盘内均匀取 9 点 (3x3) 标定, 误差可降到 1mm 左右。
  2. 可选镜头畸变校正: calib_config.json 里给出 camera_matrix / dist_coeffs
     (用 tools/calib_intrinsics.py 棋盘格标定得到), 先 undistortPoints 再做单应。
     广角 USB 摄像头边缘畸变常有 3~8 像素, 不校正时托盘边缘工件会抓偏。
  3. 视差(高度)校正: 单应矩阵只对"标定平面"(托盘底面) 成立。工件有高度,
     从斜上方看, 顶面会沿径向向外偏。给出相机光心像素 (cx,cy) 与
     cam_height_mm —— **镜头光心到托盘底面的垂直高度 (mm)**, 量的是竖直距离,
     不是到托盘边缘的斜距, 也不是到货物顶面的距离 —— 后, 按
         p_plane = c + (p_img - c) * (H - h) / H
     把识别点拉回托盘平面。40mm 高工件、相机高 300mm 时, 偏离中心 150px
     的工件可修正约 20px (≈ 数毫米)。cam_height_mm=0 表示关闭。

配置文件 vision/calib_config.json 示例:
{
  "src_pixels":   [[u,v], ... >=4 个],
  "dst_robot_mm": [[x,y], ... 与上面一一对应],
  "camera_matrix": [[fx,0,cx],[0,fy,cy],[0,0,1]],   // 可选
  "dist_coeffs":   [k1,k2,p1,p2,k3],                 // 可选
  "cam_height_mm": 300.0,                            // 可选, 0 关闭视差校正
  "principal_px":  [320, 240],                       // 可选, 缺省取 camera_matrix 或画面中心
  "tray": {...}                                      // 可选, 托盘坐标系模式, 见 vision/tray.py
}

托盘模式 (tray.enabled=true 且填了内框尺寸, 推荐):
    像素 -> 去畸变 -> 高度视差 -> 托盘四角单应 -> 托盘坐标 mm
         -> 刚体 (axes + 参考点) -> 残差多项式 -> 机械臂坐标
    托盘四角每次 scan 自动重新检测 (update_tray), 相机动了也不用重新标定。
固定托盘模式 (tray.fixed_px 填了托盘内框在画面里的像素位置):
    不再自动检测, 直接用给定的内框四角 -> 托盘坐标 mm; tray.origin_mm 可给出托盘原点
    在输出坐标系里的位置 (没有参考点时 输出 = origin_mm + axes(托盘坐标))。
    src_pixels/dst_robot_mm 此时只是托盘四角的展示值。
    相机斜看时托盘在画面里是梯形: fixed_px 要给四角 corners (网页托盘页「点四角」), 矩形 {x,y,w,h}
    只适合相机正对托盘。

透视 / 高度视差 (tray.perspective="auto", 默认):
    托盘四角单应 + 焦距 -> 相机位姿 R,t (tray.estimate_pose)。高度 h 处的点按真实三维几何
    投回托盘坐标: 像素 = K[r1 r2 t + h*n] [x y 1]^T (height_homography)。相机斜看时,
    旧公式「绕光心径向缩放」的前提 (光轴垂直托盘) 不成立, 会偏好几毫米; 新方法与倾角无关。
    焦距: tray.focal_px > 棋盘格完整标定 > cam_height_mm 反推 > 托盘四角自估 (倾角 >=12°)。
    求不出位姿 (相机正对且没填镜头高) 时退回旧公式。
"""

from __future__ import annotations

import functools
import json
import logging
import os
import threading
import time
from typing import List, Optional, Tuple

import cv2
import numpy as np

from .interfaces import VisionCalibrator
from . import tray as traymod
from . import limits as limitsmod          # A2: 发送前越界拦截 (唯一检查函数)
from . import gates as gatesmod            # A3: 参考点指纹 / 门禁阈值

logger = logging.getLogger(__name__)


def _locked(fn):
    """标定状态读写串行化: 托盘矩阵/刚体/残差要么全旧要么全新, 机械臂不会拿到半更新的坐标。"""
    @functools.wraps(fn)
    def wrap(self, *a, **kw):
        with self._lock:
            return fn(self, *a, **kw)
    return wrap


class CoordinateCalibrator(VisionCalibrator):

    def __init__(self, config_path: Optional[str] = None):
        self._lock = threading.RLock()
        # 与物理写入同步的短锁；图像处理和标定计算不持有此锁。
        self.tray_authorization_lock = threading.RLock()
        self.tray_authorization_revision = 0
        # 标定文件路径优先级: 显式参数 > IS_CALIB_CONFIG > vision/calib_config.json
        # (IS_CALIB_CONFIG 供现场用另一份标定/验收配置跑, 不动仓库现场文件)
        self.config_path = config_path or os.environ.get("IS_CALIB_CONFIG") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "calib_config.json")
        self.transform_matrix: Optional[np.ndarray] = None
        self.inverse_matrix: Optional[np.ndarray] = None
        self.reproj_error_mm: float = 0.0

        self.src_pixels = np.float32([[160, 120], [480, 120], [480, 360], [160, 360]])
        self.dst_robot_mm = np.float32([[20, 30], [60, 30], [60, -30], [20, -30]])

        self.camera_matrix: Optional[np.ndarray] = None
        self.dist_coeffs: Optional[np.ndarray] = None
        self.cam_height_mm: float = float(os.environ.get("IS_CAM_HEIGHT_MM", 0) or 0)
        self.principal_px: Optional[Tuple[float, float]] = None
        self.image_size: Optional[Tuple[int, int]] = None   # 标定时的画面 (宽, 高)
        self.is_calibrated: bool = False                    # 是否来自真实标定文件

        # ---- A2/A3: 限位 + 门禁输入 (calib_config.json 顶层; 现场值原样保留, 这里的默认不改文件)
        self.raw_config: dict = {}                          # 原始标定文件 (门禁要读 gates/robot_limits_mm/ref_points_fp)
        self.robot_limits_mm: Optional[dict] = None         # {x_min,x_max,y_min,y_max} | None=不检查 (唯一硬拦截项)
        self.tray_margin_mm: Optional[float] = None         # 托盘内框外扩 mm | None=不检查
        self.tray_margin_action: str = "warn"               # warn=只提示 / drop=也拦截
        self.gates_cfg: dict = {}                           # A3: {"<门禁id>": "off|warn|fail"}
        self.ref_points_fp: Optional[str] = None            # A3: 参考点指纹 (只比指纹, 不比时间)
        self.ref_points_verified_at: Optional[str] = None   # A3: 只作展示 (板子可能没有 RTC)

        # ---- 托盘坐标系模式
        self.tray_cfg: dict = traymod.merge_cfg(None)
        self.tray_tracker: Optional[traymod.TrayTracker] = None
        self.tray_H: Optional[np.ndarray] = None            # 去畸变+视差后像素 -> 托盘 mm
        self.tray_rigid: Optional[dict] = None
        self.tray_residual: Optional[dict] = None
        self.tray_status: dict = {"enabled": False}
        self.tray_pose: Optional[dict] = None               # 相机位姿 (透视/高度视差), 见 tray.estimate_pose
        self.focal_trusted: Optional[float] = None          # 棋盘格完整标定得到的焦距 (一键校正的焦距是经验值, 不算)
        self._tray_frame_n = 0

        self.compute_matrix()
        if not self.load_config():
            logger.warning("未找到标定文件 %s, 使用默认占位标定 (坐标不可信!)", self.config_path)

    # ------------------------------------------------------------------ 拟合
    def check_frame_size(self, w: int, h: int) -> Optional[str]:
        """画面尺寸与标定时不一致 -> 返回告警文本 (换分辨率/换相机后必须重新标定)。"""
        if self.image_size and tuple(self.image_size) != (int(w), int(h)):
            return (f"当前画面 {w}x{h} 与标定时 {self.image_size[0]}x{self.image_size[1]} 不一致, "
                    f"坐标不可信, 请重新标定")
        return None

    @_locked
    def compute_matrix(self):
        src = self._undistort(self.src_pixels.reshape(-1, 2))
        dst = self.dst_robot_mm.reshape(-1, 2).astype(np.float32)
        if len(src) == 4:
            H = cv2.getPerspectiveTransform(src.astype(np.float32), dst)
        else:
            H, _ = cv2.findHomography(src, dst, cv2.RANSAC if len(src) >= 8 else 0, 2.0)
            if H is None:
                raise ValueError("标定点退化 (共线?), 无法求解单应矩阵")
        self.transform_matrix = H
        self.inverse_matrix = np.linalg.inv(H)
        proj = cv2.perspectiveTransform(src.reshape(-1, 1, 2).astype(np.float32), H).reshape(-1, 2)
        self.reproj_error_mm = float(np.sqrt(((proj - dst) ** 2).sum(1)).mean())
        if len(src) > 4:
            logger.info("标定完成: %d 点, 平均重投影误差 %.2f mm", len(src), self.reproj_error_mm)

    @_locked
    def set_calibration_points(self, src_pts: List[Tuple[float, float]],
                               dst_pts: List[Tuple[float, float]]):
        if len(src_pts) < 4 or len(src_pts) != len(dst_pts):
            raise ValueError("标定至少需要 4 组一一对应的点")
        self.src_pixels = np.float32(src_pts)
        self.dst_robot_mm = np.float32(dst_pts)
        self.compute_matrix()
        self.is_calibrated = True

    # ------------------------------------------------------------------ 校正
    def _undistort(self, pts: np.ndarray) -> np.ndarray:
        pts = np.asarray(pts, dtype=np.float32).reshape(-1, 1, 2)
        if self.camera_matrix is None or self.dist_coeffs is None:
            return pts.reshape(-1, 2)
        return cv2.undistortPoints(pts, self.camera_matrix, self.dist_coeffs,
                                   P=self.camera_matrix).reshape(-1, 2)

    def _principal(self) -> Optional[Tuple[float, float]]:
        if self.principal_px is not None:
            return self.principal_px
        if self.camera_matrix is not None:
            return float(self.camera_matrix[0, 2]), float(self.camera_matrix[1, 2])
        wh = self._frame_wh()
        if wh:
            # 没有内参时按画面中心当光心。固定托盘(fixed_px)模式以前这里返回 None,
            # 结果 correct_parallax 静默变成空操作 —— 畸变/位姿都求不出时, 高度视差就完全没做。
            return wh[0] / 2.0, wh[1] / 2.0
        return None

    def correct_parallax(self, u: float, v: float, height_mm: float) -> Tuple[float, float]:
        """把高度为 height_mm 处的像点投回托盘平面 (需 cam_height_mm 与光心)。"""
        H = self.cam_height_mm
        c = self._principal()
        if H <= 0 or height_mm <= 0 or c is None or height_mm >= H:
            return u, v
        k = (H - height_mm) / H
        return c[0] + (u - c[0]) * k, c[1] + (v - c[1]) * k

    # ------------------------------------------------------------------ 映射
    @_locked
    def pixel_to_robot(self, u: float, v: float, height_mm: float = 0.0) -> Tuple[float, float]:
        if self.transform_matrix is None:
            self.compute_matrix()
        p = self._undistort(np.array([[u, v]], dtype=np.float32))[0]
        if self.tray_mode and self.tray_pose is not None and self.tray_H is not None:
            xt, yt = self._img_to_tray(p, height_mm)
            r = self.tray_rigid
            x, y = (r["R"] @ np.float64([xt, yt]) + r["t"]).tolist()
            x, y = traymod.apply_residual(self.tray_residual, x, y)
            return round(x, 2), round(y, 2)
        pu, pv = self.correct_parallax(float(p[0]), float(p[1]), height_mm)
        dst = cv2.perspectiveTransform(np.array([[[pu, pv]]], dtype=np.float32), self.transform_matrix)
        x, y = float(dst[0, 0, 0]), float(dst[0, 0, 1])
        if self.tray_mode:
            x, y = traymod.apply_residual(self.tray_residual, x, y)
        return round(x, 2), round(y, 2)

    @_locked
    def robot_to_pixel(self, x_mm: float, y_mm: float) -> Tuple[float, float]:
        if self.inverse_matrix is None:
            self.compute_matrix()
        dst = cv2.perspectiveTransform(np.array([[[x_mm, y_mm]]], dtype=np.float32), self.inverse_matrix)
        u, v = float(dst[0, 0, 0]), float(dst[0, 0, 1])
        if self.camera_matrix is not None and self.dist_coeffs is not None:
            # 无畸变像素 -> 实际像素
            K = self.camera_matrix
            n = np.array([[(u - K[0, 2]) / K[0, 0], (v - K[1, 2]) / K[1, 1], 1.0]], dtype=np.float64)
            img, _ = cv2.projectPoints(n, np.zeros(3), np.zeros(3), K, self.dist_coeffs)
            u, v = float(img[0, 0, 0]), float(img[0, 0, 1])
        return round(u, 1), round(v, 1)

    # ------------------------------------------------------------------ 发送前限位 (A2)
    def limit_cfg(self):
        """当前生效的限位配置 (calib_config.json 顶层 + IS_* 覆盖)。"""
        return self.robot_limits_mm, self.tray_margin_mm, self.tray_margin_action

    def check_robot_xy(self, x_mm: float, y_mm: float):
        """
        MOVE 类入口 (网页「点哪去哪」/ `/comm` 手动 MOVE) 发指令之前调用。
        返回 limits.LimitVerdict: ok=False 就**不要发送**。
        """
        lim, margin, action = self.limit_cfg()
        return limitsmod.check_robot_xy(x_mm, y_mm, limits=lim, tray_margin_mm=margin,
                                        tray_margin_action=action, calibrator=self, source="move")

    def check_target(self, target, height_mm: float = 0.0):
        """scan 的识别目标 -> 越界判定 (像素/托盘坐标由本标定器换算, 机械臂坐标用目标自带值)。"""
        lim, margin, action = self.limit_cfg()
        return limitsmod.check_target(target, calibrator=self, limits=lim, tray_margin_mm=margin,
                                      tray_margin_action=action, height_mm=height_mm)

    def limit_notes(self) -> List[str]:
        """自检用的"限位"提示 (A2): 未配置要报 WARN, 但不能报 error (会影响 UI/precheck.py 退出码)。"""
        notes = []
        if self.robot_limits_mm is None:
            notes.append("限位未配置 (robot_limits_mm=null): 发送前不拦截越界坐标, "
                         "只在发送后由下位机报参数超限; 比赛前建议填 {x_min,x_max,y_min,y_max} "
                         "(IS_ROBOT_LIMITS=\"x_min,x_max,y_min,y_max\" 可临时覆盖)")
        elif self.raw_config.get("robot_limits_mm") is None:
            notes.append("限位来自环境变量 IS_ROBOT_LIMITS (文件里没写): 确认这是现场要用的范围")
        if self.tray_margin_mm is None:
            notes.append("托盘边距未配置 (tray_margin_mm=null): 不做托盘外拦截 (自动 ROI 已挡住大部分)")
        return notes

    # ------------------------------------------------------------------ 参考点指纹 (A3/D1)
    def current_ref_points_fp(self) -> str:
        """当前配置应带的参考点指纹 (只看映射依赖的六项, 不看时间)。"""
        return gatesmod.ref_points_fp(self.raw_config)

    def seal_ref_points(self, stamp: Optional[str] = None, persist: bool = True) -> dict:
        """
        现场确认参考点: 把当前指纹写进 calib_config.json (只改 ref_points_fp /
        ref_points_verified_at, 其它键原样保留)。改四角/内参/分辨率/高度/axes/origin 后
        指纹就对不上 -> ref_points 门禁判过期, 必须重新确认。
        """
        fp = self.current_ref_points_fp()
        self.ref_points_fp = fp
        if stamp is not None:
            self.ref_points_verified_at = stamp
        if persist:
            data = {}
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}
            data["ref_points_fp"] = fp
            if stamp is not None:
                data["ref_points_verified_at"] = stamp
            tmp = self.config_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.write("\n")
            os.replace(tmp, self.config_path)
            self.raw_config = data
        return {"ok": True, "ref_points_fp": fp, "path": self.config_path,
                "at": self.ref_points_verified_at}

    # ------------------------------------------------------------------ 持久化
    @_locked
    def save_config(self):
        data = {}
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        if self.tray_mode:
            t = dict(data.get("tray") or {})
            t.update({k: self.tray_cfg[k] for k in ("enabled", "inner_w_mm", "inner_h_mm", "rim_mm",
                                                    "rim_height_mm", "axes", "ref_points",
                                                    "fixed_px", "origin_mm", "fixed_z_mm",
                                                    "perspective", "focal_px",
                                                    "verify_px", "jump_px")})
            if self.tray_fixed:
                t.pop("corners_px", None)
            elif self.tray_tracker is not None and self.tray_tracker.stable is not None:
                t["corners_px"] = np.round(self.tray_tracker.stable, 2).tolist()
            data["tray"] = t
            # 托盘模式下这三个顶层字段只是「四角 + 参考点」的派生展示值, 加载时走托盘分支不会读回,
            # 不再写入, 并顺手清掉历史残留 (它们和 tray.fixed_px.corners 重复, 容易看混)
            for k in ("src_pixels", "dst_robot_mm", "reproj_error_mm"):
                data.pop(k, None)
        else:
            data.update({"src_pixels": self.src_pixels.tolist(),
                         "dst_robot_mm": self.dst_robot_mm.tolist(),
                         "reproj_error_mm": round(self.reproj_error_mm, 3)})
        if self.image_size:
            data["image_size"] = list(self.image_size)
        if self.cam_height_mm:
            data["cam_height_mm"] = self.cam_height_mm
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error("保存标定失败: %s", e)

    @_locked
    @_locked
    def load_config(self) -> bool:
        if not os.path.exists(self.config_path):
            return False
        self.invalidate_tray_authorization("tray_calibration_changed")
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            # A2/A3: 顶层新增键 (现场值不在 save_config 的已知键里, 因此不会被写回时冲掉;
            # 这里只是把它们读进内存供 scan 拦截 / 门禁使用)
            self.raw_config = data
            self.robot_limits_mm, self.tray_margin_mm, self.tray_margin_action = \
                limitsmod.limits_from_config(data)
            self.gates_cfg = dict(data.get("gates") or {})
            self.ref_points_fp = data.get("ref_points_fp")
            self.ref_points_verified_at = data.get("ref_points_verified_at")
            if data.get("camera_matrix") is not None:
                self.camera_matrix = np.array(data["camera_matrix"], dtype=np.float64)
                self.dist_coeffs = np.array(data.get("dist_coeffs", [0, 0, 0, 0, 0]), dtype=np.float64)
            if "cam_height_mm" in data and not os.environ.get("IS_CAM_HEIGHT_MM"):
                self.cam_height_mm = float(data["cam_height_mm"] or 0)
            if data.get("principal_px"):
                self.principal_px = tuple(float(x) for x in data["principal_px"])
            if data.get("image_size"):
                self.image_size = tuple(int(x) for x in data["image_size"])
            self.focal_trusted = None
            if self.camera_matrix is not None and str(data.get("intrinsics_source", "")).startswith("chessboard"):
                self.focal_trusted = float((self.camera_matrix[0, 0] + self.camera_matrix[1, 1]) / 2)
            self.tray_cfg = traymod.merge_cfg(data.get("tray"))
            if traymod.tray_ready(self.tray_cfg):
                self.tray_tracker = traymod.TrayTracker(self.tray_cfg)
                self.tray_status = {"enabled": True, "ok": False, "msg": "等待第一帧画面检测托盘"}
                if self.tray_fixed:
                    self._apply_fixed_tray()
                elif self.tray_tracker.stable is not None:
                    self._compute_tray_matrix()
                return True
            self.src_pixels = np.float32(data["src_pixels"])
            self.dst_robot_mm = np.float32(data["dst_robot_mm"])
            self.compute_matrix()
            self.is_calibrated = True
            return True
        except Exception as e:
            logger.error("标定文件解析失败: %s", e)
            return False

    # ================================================================== 托盘模式
    @property
    def tray_mode(self) -> bool:
        return self.tray_tracker is not None

    @property
    def tray_fixed(self) -> bool:
        return self.tray_mode and traymod.fixed_corners_px(self.tray_cfg) is not None

    def _apply_fixed_tray(self, frame_wh=None) -> bool:
        """固定托盘: 用 fixed_px 给的内框四角 (原始像素) 直接建立映射。"""
        frame_wh = frame_wh or self.image_size
        q = traymod.fixed_corners_px(self.tray_cfg, frame_wh)
        if q is None:
            return False
        tr = self.tray_tracker
        tr.stable = self._undistort(q).astype(np.float32)
        tr.hist.clear()
        tr.pending.clear()
        tr.fails = 0
        tr.locked_live = False
        tr.event = ""
        self._fixed_wh = frame_wh
        self._compute_tray_matrix()
        self._set_tray_verification(False, "tray_fixed_reference_only")
        self.tray_status.update({"enabled": True, "ok": True, "detect_ok": False,
                                 "fixed": True, "fails": 0,
                                 "msg": "已加载 fixed_px，等待核对实时托盘位置"})
        f = self.tray_cfg.get("fixed_px") or {}
        if not f.get("corners"):
            self.tray_status["fixed_hint"] = ("fixed_px 是矩形, 只适合相机正对托盘; 托盘在画面里是梯形 (相机斜看) 时"
                                              "请在托盘页「点四角」或 set_tray_fixed.py --corners")
        else:
            self.tray_status.pop("fixed_hint", None)
        return True

    def _plane_px(self, pts: np.ndarray, height_mm: float) -> np.ndarray:
        """去畸变像素 -> 视差校正到托盘底面 (逐点)。"""
        pts = np.asarray(pts, np.float32).reshape(-1, 2)
        if height_mm <= 0:
            return pts
        return np.float32([self.correct_parallax(float(u), float(v), height_mm) for u, v in pts])

    def _set_tray_verification(self, verified: bool, reason: str):
        with self.tray_authorization_lock:
            if not verified and self.tray_status.get("verified"):
                self.tray_authorization_revision += 1
            self.tray_status.update(verified=verified, live=verified, authorization_reason=reason)

    def invalidate_tray_authorization(self, reason: str):
        with self.tray_authorization_lock:
            self.tray_authorization_revision += 1
            self._set_tray_verification(False, reason)

    def _fixed_observation_reference(self):
        """fixed_px 为内框，实时白色轮廓为外沿。投影至同一个外沿高度再比较。"""
        cfg = self.tray_cfg
        verify = cfg.get("verify_px")
        if verify:
            try:
                q = np.float32(verify).reshape(4, 2)
                if np.isfinite(q).all():
                    return q
            except Exception:
                logger.warning("tray.verify_px 格式错误: %r", verify)
        if str(cfg.get("locator", "white_region")).strip().lower() in {
            "hsv_black_line", "black_line", "black_lines",
        }:
            # 黑线在托盘上的位置与 fixed_px 手工内框不是同一个几何边界，
            # 不能把内框投影后当作黑线核验基准；必须用当前画面确认 verify_px。
            return None
        z_fixed = float(cfg.get("fixed_z_mm") or 0)
        z_rim = float(cfg.get("rim_height_mm") or 0)
        outer = traymod.outer_tray_pts(cfg)
        if self.tray_pose is not None:
            plane = traymod.height_homography(self.tray_pose, z_rim)
        elif z_fixed == z_rim:
            if not cfg.get("rim_mm"):
                return self.tray_tracker.stable
            plane = cv2.getPerspectiveTransform(traymod.inner_tray_pts(cfg), self.tray_tracker.stable)
        else:
            # 只有不同高度的手点，且无可信的高度投影，无法比较。
            return None
        return cv2.perspectiveTransform(outer.reshape(-1, 1, 2), plane).reshape(4, 2)

    @_locked
    def update_tray(self, frame: Optional[np.ndarray], force: bool = False) -> dict:
        """
        在每个送检的画面中观察托盘。保留 force 参数兼容原调用方。
        托盘位置变化才重算映射。返回 tray_status。
        """
        if not self.tray_mode:
            return self.tray_status
        if frame is None or frame.size == 0:
            self._set_tray_verification(False, "tray_observation_missing")
            return self.tray_status
        h, w = frame.shape[:2]
        wh = (w, h)
        if self.image_size is None:
            self.image_size = wh
        fixed = self.tray_fixed
        if fixed and (self.tray_H is None or getattr(self, "_fixed_wh", None) != wh):
            self._apply_fixed_tray(wh)
        if self.cam_height_mm > 0 and self.principal_px is None and self.camera_matrix is None:
            self.principal_px = (w / 2.0, h / 2.0)
        tr = self.tray_tracker
        undist = self._undistort if self.camera_matrix is not None else None
        # Fixed reference already captures perspective distortion, including steep tilt.
        res = traymod.detect_tray(frame, self.tray_cfg, undist, check_aspect=False) if fixed else (
            traymod.detect_tray(frame, self.tray_cfg, undist))
        reference = self._fixed_observation_reference() if fixed else tr.reference
        measured = traymod.observation_reliable(res)
        ref_wh = (self.tray_cfg.get("fixed_px") or {}).get("image_size") if fixed else None
        tolerance = float(self.tray_cfg.get("jump_px", 4.0))
        if wh != tuple(ref_wh or self.image_size) or wh != self.image_size:
            reason = "tray_resolution_mismatch"
        elif not measured:
            reason = "tray_observation_unreliable" if res.ok else "tray_observation_lost"
        elif reference is None or not np.isfinite(tolerance) or tolerance <= 0:
            reason = "tray_observation_reference_missing"
        else:
            deltas = np.linalg.norm(np.float32(res.corners).reshape(4, 2) -
                                    np.float32(reference).reshape(4, 2), axis=1)
            if fixed:
                # 固定托盘: 白色工件贴着托盘边沿时, 白色轮廓可能单角畸变;
                # 仅当至少 3 个角同时偏离参考时才判为托盘位移。
                if int(np.sum(deltas > tolerance)) >= 3:
                    reason = "tray_position_mismatch"
                else:
                    reason = ""
            elif traymod.corners_delta_px(res.corners, reference) > tolerance:
                reason = "tray_position_mismatch"
            else:
                reason = ""
        if reason:
            self._set_tray_verification(False, reason)
        if fixed:
            tr.fails = 0 if measured else tr.fails + 1
        elif tr.update(res):
            if self.tray_status.get("verified"):
                self.invalidate_tray_authorization("tray_mapping_changed")
            self._compute_tray_matrix()
        if not fixed and not reason and (tr.pending or tr.event or not tr.locked_live):
            reason = "tray_tracking_pending"
        if not reason and self.tray_H is None:
            reason = "tray_mapping_unavailable"
        self._set_tray_verification(not reason, reason)
        st = self.tray_status
        st.update({"enabled": True, "fixed": fixed, "ok": self.tray_H is not None,
                   "detect_ok": measured, "msg": res.msg or reason,
                   "aspect_err": res.aspect_err, "area_ratio": res.area_ratio,
                   "method": res.method, "quality": dict(res.quality), "fails": tr.fails})
        if tr.event:
            st["event"] = tr.event
        return st

    def _compute_tray_matrix(self):
        cfg = self.tray_cfg
        raw = np.float32(self.tray_tracker.stable).reshape(4, 2)
        if self.tray_fixed:
            z0 = float(cfg.get("fixed_z_mm") or 0)                         # 点的是底面内角 (默认) 或壁顶
            tray_pts = traymod.inner_tray_pts(cfg)
        else:
            z0 = float(cfg.get("rim_height_mm") or 0)                      # 白色外边界在壁顶
            tray_pts = traymod.outer_tray_pts(cfg)
        self.tray_pose = self._solve_pose(raw, tray_pts, z0)
        if self.tray_pose is not None:
            G0 = traymod.height_homography(self.tray_pose, 0.0)           # 托盘底面 -> 像素
            self.tray_H = np.linalg.inv(G0)
            self.tray_H /= self.tray_H[2, 2]
            corners = cv2.perspectiveTransform(tray_pts.reshape(-1, 1, 2).astype(np.float32), G0).reshape(4, 2)
        else:
            corners = raw if z0 <= 0 else self._plane_px(raw, z0)
            self.tray_H = cv2.getPerspectiveTransform(corners.astype(np.float32), tray_pts)
        refs = [r for r in cfg.get("ref_points") or [] if r.get("tray_mm") and r.get("robot_mm")]
        P = np.float64([r["tray_mm"] for r in refs]).reshape(-1, 2)
        Q = np.float64([r["robot_mm"] for r in refs]).reshape(-1, 2)
        try:
            rig = traymod.solve_rigid(P, Q, cfg.get("axes"))
        except ValueError as e:
            logger.error("托盘标定: %s", e)
            rig = traymod.solve_rigid(P[:0], Q[:0], None)
        origin = cfg.get("origin_mm")
        if len(P) == 0 and origin is not None:
            rig["t"] = np.float64(origin).reshape(2)
        self.tray_rigid = rig
        A = np.eye(3)
        A[:2, :2], A[:2, 2] = rig["R"], rig["t"]
        pred = (P @ rig["R"].T + rig["t"]) if len(P) else P
        res = traymod.fit_residual(pred, Q, cfg.get("residual", "auto")) if len(P) else None
        # A3 residual_poly: 残差多项式要真的把平均误差做小才留着; 反而变大就自动停用
        # (停用 = self.tray_residual 置 None, 后面 pixel_to_robot 的 apply_residual 变成空操作),
        # 门禁 residual_poly 只负责把这件事报出来。
        self.tray_residual = res
        after = []
        if len(P):
            before = [float(np.hypot(float(p[0]) - q[0], float(p[1]) - q[1])) for p, q in zip(pred, Q)]
            for p, q in zip(pred, Q):
                x, y = traymod.apply_residual(res, float(p[0]), float(p[1]))
                after.append(float(np.hypot(x - q[0], y - q[1])))
            min_gain = float(gatesmod.THRESHOLD_DEFAULTS["residual_min_gain_mm"])
            try:
                min_gain = float(gatesmod.thresholds_from(self.raw_config)["residual_min_gain_mm"])
            except Exception:
                pass
            eff = {"order": int((res or {}).get("order", 0)),
                   "without_mm": round(float(np.mean(before)), 3),
                   "with_mm": round(float(np.mean(after)), 3),
                   "applied": res is not None, "min_gain_mm": min_gain}
            if res is not None and (eff["without_mm"] - eff["with_mm"]) < min_gain:
                eff["applied"] = False
                eff["reason"] = (f"开残差后平均误差 {eff['with_mm']}mm 未比不开的 "
                                 f"{eff['without_mm']}mm 低 {min_gain}mm, 已自动停用")
                self.tray_residual = res = None
                after = before
                logger.warning("残差多项式无收益, 已自动停用: %.3fmm -> %.3fmm (阈值 %.3fmm)",
                               eff["without_mm"], eff["with_mm"], min_gain)
            self.tray_status["residual_effect"] = eff
        self.transform_matrix = A @ self.tray_H
        self.inverse_matrix = np.linalg.inv(self.transform_matrix)
        self.src_pixels = corners.astype(np.float32)
        self.dst_robot_mm = (tray_pts.astype(np.float64) @ rig["R"].T + rig["t"]).astype(np.float32)
        after = []
        for p, q in zip(pred, Q):
            x, y = traymod.apply_residual(self.tray_residual, float(p[0]), float(p[1]))
            after.append(float(np.hypot(x - q[0], y - q[1])))
        self.reproj_error_mm = float(np.mean(after)) if after else 0.0
        self.is_calibrated = len(P) >= 1 or origin is not None
        self.tray_status.update({
            "ref_points": len(P), "rigid_rms_mm": round(rig["rms"], 2), "angle_deg": rig.get("angle_deg"),
            "mirror": rig.get("mirror"), "scale": round(rig.get("scale", 1.0), 4),
            "residual": (self.tray_residual or {}).get("order", 0),
            "per_point_mm": [round(e, 2) for e in after]})
        if len(P) >= 2 and abs(rig.get("scale", 1.0) - 1) > 0.03:
            self.tray_status["warn"] = (f"参考点间距与托盘尺寸不符 (比例 {rig['scale']:.3f}), "
                                        f"检查 inner_w/h_mm、rim_mm 或参考点坐标")

    def _frame_wh(self) -> Optional[Tuple[int, int]]:
        return getattr(self, "_fixed_wh", None) or self.image_size

    def projection_height_mm(self, shape: str, meta: Optional[dict] = None, *,
                             factor: float = 0.6, factor_thin: Optional[float] = None) -> float:
        """Return the effective projection height shared by detector backends."""
        meta = meta or {}
        explicit = meta.get("proj_h_mm")
        if explicit is not None:
            return max(0.0, float(explicit or 0.0))
        height = max(0.0, float(meta.get("height_mm") or 0.0))
        selected = factor_thin if meta.get("thin_wall") and factor_thin is not None else factor
        return height * float(selected or 0.0)

    def _solve_pose(self, corners_px: np.ndarray, tray_pts: np.ndarray, z0: float) -> Optional[dict]:
        """托盘四角 (去畸变像素, 高度 z0) -> 相机位姿; 求不出返回 None (退回旧视差公式)。"""
        cfg = self.tray_cfg
        if str(cfg.get("perspective", "auto")).lower() == "off":
            self.tray_status["perspective"] = {"method": "radial", "ok": None,
                                              "msg": "已关闭透视位姿 (perspective=off)"}
            return None
        wh = self._frame_wh()
        c = self._principal() or ((wh[0] / 2.0, wh[1] / 2.0) if wh else None)
        if c is None or wh is None:
            return None
        G = cv2.getPerspectiveTransform(np.float32(tray_pts), np.float32(corners_px)).astype(np.float64)
        focal = cfg.get("focal_px") or self.focal_trusted
        try:
            pose = traymod.estimate_pose(G, c, wh, focal=focal, z0=z0, cam_height_mm=self.cam_height_mm)
        except Exception as e:                                             # 退化四边形等
            pose = {"ok": False, "msg": f"位姿求解失败: {e}"}
        info = {k: pose.get(k) for k in ("tilt_deg", "height_mm", "source", "msg")}
        # A3 pose 门禁: 明确记下位姿是否求解成功 (None=没启用位姿, 不拦截)
        info["ok"] = bool(pose.get("ok"))
        if pose.get("ok"):
            info.update(method="pose", f_px=round(pose["f"], 1))
            warnings = []
            x_scale = cfg.get("focal_px")
            if x_scale and self.camera_matrix is not None:
                matrix_f = float((self.camera_matrix[0, 0] + self.camera_matrix[1, 1]) / 2.0)
                if matrix_f > 0 and abs(float(x_scale) - matrix_f) > 0.05 * matrix_f:
                    warnings.append(f"tray.focal_px={float(x_scale):.1f} 与相机矩阵焦距 {matrix_f:.1f} 不一致; "
                                    f"当前优先使用 tray.focal_px，高度投影会受影响")
            if self.cam_height_mm and pose.get("source") != "cam_height" \
                    and abs(pose["height_mm"] - self.cam_height_mm) > 0.05 * self.cam_height_mm:
                warnings.append(f"估计镜头高 {pose['height_mm']} mm 与填写的 {self.cam_height_mm} mm 相差超过 5%, "
                                f"检查托盘尺寸/四角和相机焦距")
            if warnings:
                info["warn"] = "; ".join(warnings)
            self.tray_status["perspective"] = info
            return pose
        info["method"] = "radial" if self.cam_height_mm > 0 else "none"
        self.tray_status["perspective"] = info
        return None

    def _img_to_tray(self, p_undist, height_mm: float) -> Tuple[float, float]:
        """去畸变像素 + 该点离托盘底面的高度 -> 托盘坐标 mm (透视位姿)。"""
        G = traymod.height_homography(self.tray_pose, max(0.0, float(height_mm)))
        d = cv2.perspectiveTransform(np.array([[[float(p_undist[0]), float(p_undist[1])]]], np.float64),
                                     np.linalg.inv(G))
        return float(d[0, 0, 0]), float(d[0, 0, 1])

    @_locked
    def pixel_to_tray(self, u: float, v: float, height_mm: float = 0.0) -> Tuple[float, float]:
        """像素 -> 托盘坐标 mm (托盘模式)。"""
        if self.tray_H is None:
            raise RuntimeError("托盘尚未定位")
        p = self._undistort(np.array([[u, v]], dtype=np.float32))[0]
        if self.tray_pose is not None:
            return self._img_to_tray(p, height_mm)
        pu, pv = self.correct_parallax(float(p[0]), float(p[1]), height_mm)
        d = cv2.perspectiveTransform(np.array([[[pu, pv]]], np.float32), self.tray_H)
        return float(d[0, 0, 0]), float(d[0, 0, 1])

    def _distort_px(self, p_undist) -> np.ndarray:
        """去畸变像素 -> 原始图像像素 (与 tray_to_pixel 的畸变步骤完全一致)。"""
        p = np.asarray(p_undist, np.float64).reshape(-1, 2)
        if p.size == 0 or self.camera_matrix is None or self.dist_coeffs is None:
            return p.astype(np.float32)
        K = self.camera_matrix
        n = np.stack([(p[:, 0] - K[0, 2]) / K[0, 0], (p[:, 1] - K[1, 2]) / K[1, 1],
                      np.ones(len(p))], 1)
        q, _ = cv2.projectPoints(n.astype(np.float64), np.zeros(3), np.zeros(3), K, self.dist_coeffs)
        return q.reshape(-1, 2).astype(np.float32)

    @_locked
    def tray_to_pixel(self, pts_mm) -> np.ndarray:
        """托盘坐标 (底面) -> 原始图像像素 (含畸变), 画叠加层/生成 ROI 用。"""
        if self.tray_H is None:
            return np.empty((0, 2), np.float32)
        pts_mm = np.float32(pts_mm).reshape(-1, 1, 2)
        if len(pts_mm) == 0:
            return np.empty((0, 2), np.float32)
        p = cv2.perspectiveTransform(pts_mm, np.linalg.inv(self.tray_H)).reshape(-1, 2)
        return self._distort_px(p)

    def _tray_to_pixel_at(self, pts_mm, height_mm: float) -> Optional[np.ndarray]:
        """托盘坐标 (x, y, height_mm) -> 原始图像像素 (含畸变); 无位姿返回 None。"""
        if self.tray_pose is None:
            return None
        G = traymod.height_homography(self.tray_pose, max(0.0, float(height_mm)))
        p = cv2.perspectiveTransform(np.float32(pts_mm).reshape(-1, 1, 2), G).reshape(-1, 2)
        return self._distort_px(p)

    @_locked
    def infer_mask_poly_px(self, class_max_height_mm: Optional[float] = None) -> List[List[float]]:
        """推理前掩膜多边形 (原始图像像素, 凸包)。

        「内框(z=0)」与「内框外扩 tray.mask_margin_mm 后在 z=mask_height_mm 平面」都投影到
        原图, 取凸包: 保留贴壁货物顶部, 同时把托盘壁顶一圈含进来 (预期边界, 见任务说明)。
        mask_height_mm=None 时用 classes.json 里最大的 height_mm + 5mm, 并打印来源。
        位姿求解失败 (perspective=off / 退化四角) 时返回 [] —— 调用方应回退 detector.roi。
        """
        if self.tray_H is None or self.tray_pose is None:
            return []
        cfg = self.tray_cfg
        m = float(cfg.get("mask_margin_mm", 5.0) or 0.0)
        h_raw = cfg.get("mask_height_mm", None)
        if h_raw in (None, ""):
            h = float(class_max_height_mm or 0.0)
            h = h + 5.0 if h > 0 else 0.0
            src = "classes.json 最大 height_mm + 5mm"
        else:
            h = float(h_raw or 0.0)
            src = "tray.mask_height_mm"
        if not np.isfinite([h, m]).all() or h < 0 or m < 0:
            logger.warning("推理掩膜高度/外扩无效, 回退像素 ROI")
            return []
        if h >= float(self.tray_pose["height_mm"]):
            logger.warning("推理掩膜高度不能达到或超过镜头高度, 回退像素 ROI")
            return []
        info = {"h_mm": round(h, 2), "margin_mm": round(m, 2), "source": src}
        if getattr(self, "_infer_mask_info", None) != info:
            self._infer_mask_info = info
            logger.info("推理掩膜: 高度 %.1f mm (来源: %s), 外扩 %.1f mm", h, src, m)
        base = traymod.mask_box_pts(cfg, m)            # 地面也外扩, 保留近壁件底部
        grown = traymod.mask_box_pts(cfg, m)           # 高度平面同样外扩
        pts = [self.tray_to_pixel(base)]
        at_h = self._tray_to_pixel_at(grown, h)
        if at_h is not None:
            pts.append(at_h)
        allp = np.vstack([p for p in pts if p is not None and len(p)])
        if len(allp) < 3:
            return []
        hull = cv2.convexHull(np.float32(allp).reshape(-1, 1, 2)).reshape(-1, 2)
        if len(hull) < 3:
            return []
        return hull.round(1).tolist()

    @_locked
    def tray_roi_px(self, *, expand: bool = True) -> List[List[float]]:
        """内框像素多边形，旧模式默认外扩 roi_margin_mm。"""
        if self.tray_H is None:
            return []
        W, H = float(self.tray_cfg["inner_w_mm"]), float(self.tray_cfg["inner_h_mm"])
        m = float(self.tray_cfg.get("roi_margin_mm", 6)) if expand else 0.0
        cs = [(-m, -m), (W + m, -m), (W + m, H + m), (-m, H + m)]
        pts = []
        for i in range(4):
            a, b = np.array(cs[i]), np.array(cs[(i + 1) % 4])
            for t in np.linspace(0, 1, 6, endpoint=False):
                pts.append(a + (b - a) * t)
        return self.tray_to_pixel(pts).round(1).tolist()

    @_locked
    def set_tray_ref_points(self, pixel_pts: List[Tuple[float, float]], robot_pts: List[Tuple[float, float]],
                            keep_manual: bool = True) -> dict:
        """网页标定: 点击像素 + 机械臂真实坐标 -> 换算成托盘坐标存为参考点 (相机再动也有效)。"""
        refs = [r for r in self.tray_cfg.get("ref_points") or [] if keep_manual and r.get("src") != "click"]
        for (u, v), (x, y) in zip(pixel_pts, robot_pts):
            xt, yt = self.pixel_to_tray(u, v)
            refs.append({"tray_mm": [round(xt, 2), round(yt, 2)], "robot_mm": [float(x), float(y)], "src": "click"})
        self.tray_cfg["ref_points"] = refs
        self._compute_tray_matrix()
        # A3: 人刚点完参考点 -> 用当前四角/内参/分辨率重新盖章 (之后改任一项都会判过期)
        try:
            self.seal_ref_points(stamp=time.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception as e:
            logger.warning("参考点指纹写入失败 (不影响标定): %s", e)
        return self.tray_status

    @_locked
    def configure_tray(self, updates: dict) -> dict:
        """网页调试台修改托盘参数 (尺寸/壁厚/axes/参考点/开关), 立即生效; 调用方再 save_config()。"""
        self.invalidate_tray_authorization("tray_calibration_changed")
        old_corners = self.tray_tracker.stable if self.tray_tracker is not None else None
        updates = dict(updates or {})
        geometry = ("fixed_px", "fixed_z_mm", "inner_w_mm", "inner_h_mm", "rim_mm", "rim_height_mm")
        rebase = any(k in updates for k in geometry)
        if "verify_px" not in updates and rebase:
            self.tray_cfg["verify_px"] = []
        self.tray_cfg = traymod.merge_cfg({**self.tray_cfg, **updates})
        if rebase:
            self.tray_cfg["verify_px"] = []
        if not traymod.tray_ready(self.tray_cfg):
            self.tray_tracker = None
            self.tray_H = None
            self.tray_pose = None
            self.tray_status = {"enabled": False, "msg": "托盘模式关闭 (或内框尺寸未填)"}
            try:
                self.compute_matrix()
            except Exception:
                pass
            return self.tray_status
        if self.tray_tracker is None:
            self.tray_tracker = traymod.TrayTracker(self.tray_cfg)
            if old_corners is not None:
                self.tray_tracker.stable = old_corners
            self.tray_status = {"enabled": True, "ok": False, "msg": "等待画面检测托盘"}
        else:
            self.tray_tracker.cfg = self.tray_cfg
        if self.tray_fixed:
            self._apply_fixed_tray()
        elif self.tray_tracker.stable is not None:
            if self.tray_status.pop("fixed", None):      # 刚取消固定: 角点是内框, 不能当外框用, 等实时检测
                self.tray_tracker.stable = None
                self.tray_tracker.locked_live = False
                self.tray_H = None
                self.tray_pose = None
                self.is_calibrated = False
                self.tray_status.update(ok=False, live=False, msg="已取消固定托盘, 等待画面检测托盘")
            else:
                self._compute_tray_matrix()
        return self.tray_status

    @_locked
    def tray_overlay_px(self) -> dict:
        """画面叠加: 白色外边界、内框、原点和 +x/+y 方向 (原始像素)。"""
        if self.tray_H is None:
            return {}
        W, H = float(self.tray_cfg["inner_w_mm"]), float(self.tray_cfg["inner_h_mm"])
        L = min(W, H) * 0.25
        return {"outer": self.tray_to_pixel(traymod.outer_tray_pts(self.tray_cfg)).tolist(),
                "inner": self.tray_to_pixel([[0, 0], [W, 0], [W, H], [0, H]]).tolist(),
                "axes": self.tray_to_pixel([[0, 0], [L, 0], [0, L]]).tolist(),
                "refs": self.tray_to_pixel([r["tray_mm"] for r in self.tray_cfg.get("ref_points") or []]
                                           or np.empty((0, 2))).tolist()}

    @_locked
    def set_intrinsics(self, camera_matrix, dist_coeffs, persist: bool = False, source: str = ""):
        """更新内参/畸变 (棋盘格或托盘直边估计), 托盘需在新的去畸变坐标下重新锁定。
        source 以 "chessboard" 开头 = 完整棋盘格标定, 焦距可信, 透视位姿直接用它。"""
        self.invalidate_tray_authorization("tray_calibration_changed")
        self.camera_matrix = None if camera_matrix is None else np.array(camera_matrix, np.float64)
        self.dist_coeffs = None if dist_coeffs is None else np.array(dist_coeffs, np.float64).reshape(-1)
        self.focal_trusted = (float((self.camera_matrix[0, 0] + self.camera_matrix[1, 1]) / 2)
                              if self.camera_matrix is not None and str(source).startswith("chessboard") else None)
        if self.tray_tracker is not None:
            self.tray_tracker.hist.clear()
            self.tray_tracker.pending.clear()
            self.tray_tracker.stable = None
            self.tray_tracker.reference = None
            self.tray_tracker.locked_live = False
            self.tray_H = None
            self.tray_pose = None
            self.is_calibrated = False
            self.tray_status.update(ok=False, msg="内参已更新, 等待重新检测托盘")
            if self.tray_fixed:
                self._apply_fixed_tray()
        else:
            self.compute_matrix()
        if persist:
            data = {}
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}
            if self.camera_matrix is None:
                data.pop("camera_matrix", None)
                data.pop("dist_coeffs", None)
            else:
                data["camera_matrix"] = self.camera_matrix.tolist()
                data["dist_coeffs"] = self.dist_coeffs.tolist()
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
