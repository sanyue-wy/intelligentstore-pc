"""White-reference HTTP adapter and color-sampling domain guards.

No camera/file access here: only VisionService owns map acquisition and storage.
"""
from __future__ import annotations

import json
import threading


SETTING_KEYS = frozenset((
    "enabled", "rows", "cols", "frames", "strength", "s_max", "v_min", "v_max",
    "min_pixels", "min_fraction", "min_valid_fraction", "gain_min", "gain_max",
    "min_frame_fraction", "max_temporal_cv",
))


class WhiteMapHTTP:
    """Serialize map mutations without blocking the HTTP server's other threads."""
    def __init__(self, svc):
        self.svc = svc
        self._lock = threading.Lock()
        self._busy = ""
        self._snapshot = {}

    def status(self):
        if self._busy:
            return {**self._snapshot, "ok": True, "busy": self._busy}, 200
        try:
            fn = getattr(self.svc, "white_map_status", None)
            if not callable(fn):
                return {"ok": False, "reason": "当前视觉服务不支持空间地图，请更新并重启调试台"}, 503
            result = dict(fn())
            result.setdefault("ok", True)
            result["busy"] = ""
            self._snapshot = result
            return result, 200
        except (RuntimeError, ValueError, OSError) as e:
            return {"ok": False, "reason": str(e)}, 503

    def post(self, action, body):
        if not isinstance(body, dict):
            return {"ok": False, "reason": "请求体必须是 JSON 对象"}, 400
        allowed = {"config": SETTING_KEYS | {"save"}, "build": {"empty_confirmed"}, "load": set()}
        if action not in allowed:
            return {"ok": False, "reason": "未知地图操作"}, 404
        extra = set(body) - allowed[action]
        if extra:
            return {"ok": False, "reason": "不支持的参数: " + ", ".join(sorted(extra))}, 400
        if action == "config" and "save" in body and not isinstance(body["save"], bool):
            return {"ok": False, "reason": "save 必须是布尔值"}, 400
        if action == "build" and body.get("empty_confirmed") is not True:
            return {"ok": False, "reason": "先清空白托盘并勾选空盘确认，再建立地图"}, 400
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "reason": "空间地图操作正在进行，请等待完成后再试", "busy": self._busy}, 409
        self._busy = action
        try:
            fn = getattr(self.svc, "white_map_" + action, None)
            if not callable(fn):
                return {"ok": False, "reason": "当前视觉服务不支持空间地图，请更新并重启调试台"}, 503
            result = dict(fn() if action == "load" else fn(dict(body)))
            result.setdefault("ok", True)
            result["busy"] = ""
            if result["ok"]:
                self._snapshot = result
            return result, 200 if result["ok"] else 409
        except ValueError as e:
            return {"ok": False, "reason": str(e)}, 400
        except RuntimeError as e:
            return {"ok": False, "reason": str(e)}, 409
        except OSError as e:
            return {"ok": False, "reason": "地图存取失败，请检查配置目录与权限: " + str(e)}, 503
        finally:
            self._busy = ""
            self._lock.release()


def correction_frame(svc, frame):
    """Return the real classifier-domain frame, never label invalid identity as corrected."""
    if frame is None:
        raise RuntimeError("没有相机图像，请先检查相机连接")
    fn = getattr(svc, "color_correct_frame", None)
    if not callable(fn):
        raise RuntimeError("视觉服务缺少统一颜色校正接口，请更新并重启调试台")
    corrected, meta = fn(frame)
    meta = dict(meta or {})
    mode = meta.get("mode")
    if not mode:
        raise RuntimeError("颜色校正未返回采样域，已阻止采样；请更新视觉服务")
    status_fn = getattr(svc, "white_map_status", None)
    status = status_fn() if callable(status_fn) else {}
    settings = status.get("settings") or {}
    invalid = meta.get("valid") is False or "invalid" in str(mode).lower()
    if settings.get("enabled") and (not status.get("active") or mode != "spatial"):
        invalid = True
    if invalid or corrected is None:
        reason = meta.get("reason") or status.get("reason") or "空间地图未生效"
        raise RuntimeError(str(reason) + "；请锁定成像并建立/读取匹配地图，或关闭空间地图后重新采样")
    # Samples must not be combined across maps, strength, gain limits, or camera settings.
    # Only the service decides which correction actually ran; status alone never proves it.
    domain = {
        "mode": mode, "map_id": meta.get("map_id"),
        "settings": settings,
        "camera": dict(getattr(svc, "_cam_cfg", {}) or {}),
        "global": {k: getattr(getattr(svc, "detector", None), k, None) for k in (
            "wb_enabled", "wb_saturation_max", "wb_brightness_min", "wb_min_pixels", "wb_gain_min", "wb_gain_max")},
        "signature": meta.get("signature", meta.get("fingerprint")),
    }
    # Paths and enable/save bookkeeping don't change the numerical color domain.
    domain["settings"] = {k: v for k, v in settings.items() if k != "path"}
    from vision.gates import color_domain_from_white_map_status
    meta["color_domain"] = color_domain_from_white_map_status(status)
    if meta["color_domain"] is not None and meta["color_domain"]["map_id"] != meta.get("map_id"):
        raise RuntimeError("采样过程中地图已改变，请等待操作完成后重新采样")
    key = json.dumps(domain, ensure_ascii=False, sort_keys=True, default=str)
    return corrected, meta, key


def sample_color(svc, frame, u, v):
    from vision.color_calib import sample_hsv
    corrected, meta, key = correction_frame(svc, frame)
    sample = sample_hsv(corrected, float(u), float(v))
    if not sample:
        return {}
    raw = sample_hsv(frame, float(u), float(v))
    return {**sample, "raw_hsv": raw, "corrected_hsv": dict(sample),
            "domain": meta["mode"], "map_id": meta.get("map_id"), "domain_key": key}


def validate_samples(svc, samples):
    if not samples:
        return None
    _, meta, key = correction_frame(svc, svc.get_latest_raw_frame())
    if any(s.get("domain_key") != key for s in samples):
        raise RuntimeError("采样时的地图、补偿强度或相机参数已改变；请清空旧采样并在当前颜色域重新采样")
    return {"domain": meta["mode"], "map_id": meta.get("map_id"), "domain_key": key,
            "color_domain": meta.get("color_domain")}


def validate_base_domain(base, samples, domain):
    """Never re-stamp untouched old thresholds as though sampled on a new spatial map."""
    current = (domain or {}).get("color_domain")
    previous = base.get("color_domain")
    if current == previous or (current is None and previous is None):
        return
    required = set()
    for item in base.get("hue_bins") or []:
        if isinstance(item, (list, tuple)) and len(item) == 3:
            required.add(str(item[0]))
    required.update(str(k) for k in (base.get("_centers") or {}))
    if "white_s_max" in base or "white_v_min" in base:
        required.add("white")
    if "black_v_max" in base:
        required.add("black")
    if "light_blue_s_max" in base:
        required.add("light_blue")
        required.add("blue")
    sampled = {s.get("color") for s in samples}
    missing = sorted(required - sampled)
    if missing:
        raise RuntimeError("颜色补偿域已变化，不能沿用旧颜色阈值；请在当前域补采这些颜色后再生成: " + ", ".join(missing))
