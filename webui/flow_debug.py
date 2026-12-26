# -*- coding: utf-8 -*-
"""比赛流程调试 / 完整过程调试后端。

单步驱动: 扫描一次 / 规划一次 / 执行一件 / 抖料 —— 直接调用 SorterPlanner 与
CompetitionController 的现成方法, 不重写比赛状态机 (UI/run_competition.py 的 run_round
逻辑保持不动)。完整过程调试只是把同样的单步动作在一个线程里循环, 用 MockSTM32 + 合成
相机即可离线联调。
"""
from __future__ import annotations

import copy
import threading
import time

DEFAULT_HINT = "默认用 MockSTM32 + 合成相机离线联调; 接真机前先在通讯调试页连接。"
OFFICIAL_HINT = "启动方式: ./is.sh web --arm（自动连接下位机与相机；本页即正式比赛执行界面）"
OFFICIAL_NO_MOCK_ERR = "下位机未连接（正式模式不使用 Mock），请检查串口后在通讯调试页重连，或重启 ./is.sh web --arm"


class FlowDebug:
    def __init__(self, svc, client=None, target_to_dict=None, controller_timeout=12.0,
                 screen_client=None, allow_mock=True):
        # 12s 与比赛控制器默认 SORT_TIMEOUT_S=12.0 对齐; 该值会编码成 MOVE 帧的 timeout_ms。
        self.svc = svc
        self.client = client
        self.t2d = target_to_dict or (lambda t: {"label": getattr(t, "label", "")})
        self.controller_timeout = float(controller_timeout)
        self.allow_mock = bool(allow_mock)
        self.default_hint = DEFAULT_HINT if self.allow_mock else OFFICIAL_HINT
        # 物理屏大屏客户端 (x5_remote :8756); 由调用方注入, 未注入时不影响调试台本身
        self.screen = screen_client
        self.screen_image_path = ""
        self.last_frame_png = None
        self.slot_images = {}
        self._run_id = 0
        self._shot_n = 0
        from UI.planner import SorterPlanner
        self.planner = SorterPlanner()
        self.targets = []
        self.scan_stat = None
        self.last_result = None
        self.events = []
        self._t0 = time.time()
        self.scan_n = 0
        self._scan_snaps = []
        self._targets_snap_id = 0
        self.items = []
        self.total_done = 0
        self.elapsed_s = 0.0
        self.state = "standby"
        self.hint = self.default_hint
        self.precheck = []
        self.precheck_ok = True
        self.precheck_summary = ""
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._restart_lock = threading.Lock()
        self._controller = None
        self._virtual_gate = None
        self._virtual_client = None
        self._stop = False
        self._full_active = False
        self._run_t0 = None
        self._run_thread = None

    # ---------------------------------------------------------------- 内部
    def _ev(self, msg, level="info"):
        with self._lock:
            self.events.append({"t": round(time.time() - self._t0, 1),
                                "level": level, "msg": str(msg)})
            if len(self.events) > 240:
                self.events = self.events[-240:]

    def _screen_push_grid(self, seq, name, total, image_path="", stage="分拣中", color="", wait=False):
        """渲染 4×7 整帧 PNG（存 last_frame_png）并推给物理屏 (:8756)；旧替身无 show_frame 时退回 show()。"""
        import io as _io
        if image_path:
            with self._lock:
                self.screen_image_path = image_path
        with self._lock:
            st = self.state
            run_id = self._run_id
            total_done = self.total_done
            items = list(self.items)
            slot_images = {k: dict(v) for k, v in self.slot_images.items()}
        slots = {}
        try:
            slots = self.planner.slots_summary()
        except Exception:
            slots = {}
        active_slot = None
        if st == "running":
            for it in reversed(items):
                if it and it.get("result") == "ok":
                    try:
                        sl = int(it.get("slot"))
                    except (TypeError, ValueError):
                        continue
                    if 1 <= sl <= 6:
                        active_slot = sl
                        break
        snap = {
            "run_id": run_id,
            "total_done": total_done,
            "state": st,
            "slots": slots,
            "slot_images": {str(k): v["ver"] for k, v in slot_images.items()},
            "active_slot": active_slot,
        }
        image_paths = {k: v["path"] for k, v in slot_images.items()}
        png = None
        try:
            from UI.screen_grid import render_grid
            buf = _io.BytesIO()
            render_grid(snap, image_paths).save(buf, "PNG")
            png = buf.getvalue()
            self.last_frame_png = png
        except Exception:
            png = None

        client = self.screen
        if client is None:
            return False
        try:
            if hasattr(client, "show_frame") and png is not None:
                client.show_frame(png, seq=seq, name=name, total=total, stage=stage)
            else:
                client.show(seq=seq, name=name, total=total,
                            image_path=image_path, stage=stage, color=color)
            if wait:
                client.flush(1.0)
            return True
        except Exception:
            return False

    def _save_shot(self, target, idx):
        """裁剪货物图片, 供物理屏分拣成功页显示 (与 UI/run_competition.py 的 _save_crop 一致)。"""
        try:
            import cv2
            frame = self.svc.get_latest_raw_frame()
            if frame is None:
                return ""
            h, w = frame.shape[:2]
            bbox = getattr(target, "bbox", None)
            if bbox:
                x1, y1, x2, y2 = [int(v) for v in bbox]
            else:
                cx = int(getattr(target, "u_pixel", 0))
                cy = int(getattr(target, "v_pixel", 0))
                x1, y1, x2, y2 = cx - 60, cy - 60, cx + 60, cy + 60
            pad = 20
            x1, y1 = max(0, x1 - pad), max(0, y1 - pad)
            x2, y2 = min(w, x2 + pad), min(h, y2 + pad)
            if x2 <= x1 or y2 <= y1:
                return ""
            path = "/tmp/x5_goods_%03d.jpg" % int(idx)
            cv2.imwrite(path, frame[y1:y2, x1:x2])
            return path
        except Exception:
            return ""

    def _ctrl(self):
        if self._controller is None and self.client is not None:
            from UI.controller import CompetitionController
            self._controller = CompetitionController(self.client, timeout_s=self.controller_timeout)
        return self._controller

    def _ensure_client(self):
        c = self.client
        if c is None:
            return False
        if getattr(c, "is_connected", False):
            return True
        if not self.allow_mock:
            return False
        try:
            if c.connect_mock():
                self._ev("下位机未连接, 已自动用 MockSTM32 模拟 (真机请在通讯调试页连接)")
                self._controller = None
                return True
        except Exception as e:
            self._ev("Mock 连接失败: %s" % e, "error")
        return False

    @staticmethod
    def _encode_jpg(frame, quality=80):
        if frame is None:
            return None
        try:
            import cv2
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
            return bytes(buf.tobytes()) if ok else None
        except Exception:
            return None

    def _t2d_bbox(self, t):
        d = dict(self.t2d(t) or {})
        if "bbox" not in d:
            bb = getattr(t, "bbox", None)
            if bb is not None and len(bb) == 4:
                try:
                    d["bbox"] = [round(float(x), 1) for x in bb]
                except (TypeError, ValueError):
                    d["bbox"] = None
            else:
                d["bbox"] = None
        return d

    def _extract_roi(self):
        roi_mode = ""
        roi_poly = []
        try:
            det = getattr(self.svc, "detector", None)
            if det is not None:
                roi_mode = str(getattr(det, "roi_test", "") or "")
                poly = (getattr(det, "_live_tray_roi", None)
                        if roi_mode == "conservative"
                        else getattr(det, "roi", None))
                if poly is not None:
                    raw = poly.tolist() if hasattr(poly, "tolist") else list(poly)
                    roi_poly = [[float(p[0]), float(p[1])] for p in raw if len(p) >= 2]
        except Exception:
            roi_poly = []
        return roi_poly, roi_mode

    def get_scan_image(self, scan_id=None, kind="annotated"):
        if kind not in ("annotated", "raw", "infer"):
            return None
        with self._lock:
            if not self._scan_snaps:
                return None
            if scan_id is None:
                sn = self._scan_snaps[-1]
            else:
                if type(scan_id) is not int or scan_id <= 0:
                    return None
                sn = next((s for s in self._scan_snaps if s["id"] == scan_id), None)
                if sn is None:
                    return None
            if kind == "annotated":
                return sn.get("ann_jpg") or sn.get("raw_jpg")
            if kind == "raw":
                return sn.get("raw_jpg")
            return sn.get("infer_jpg")

    def get_slot_image(self, slot):
        if type(slot) is not int or not (1 <= slot <= 6):
            return None
        with self._lock:
            entry = self.slot_images.get(slot)
            path = entry.get("path") if isinstance(entry, dict) else None
        if not path or not isinstance(path, str):
            return None
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except Exception:
            return None

    def _pick_authority(self):
        """Use the simulation gate only for the mock device connection."""
        from UI.virtual_stm import virtual_stm_enabled
        client = self.client
        if client is None and self._controller is not None:
            client = self._controller.client
        same_scan_client = self._virtual_client is None or client is self._virtual_client
        if (virtual_stm_enabled() and self._virtual_gate is not None and same_scan_client and
                getattr(client, "is_mock", False) is True):
            return self._virtual_gate
        return self.svc

    @staticmethod
    def _allow_all(targets):
        """Authorize only simulator copies; never change detector diagnostics."""
        out = []
        for t in targets or []:
            if not getattr(t, "auto_pick_allowed", True) or getattr(t, "auto_pick_reason", ""):
                t = copy.copy(t)
                t.auto_pick_allowed = True
                t.auto_pick_reason = ""
            out.append(t)
        return out

    # ---------------------------------------------------------------- 单步
    def scan(self):
        ts, aux = self.svc.scan()
        from UI.virtual_stm import VirtualPickGate, virtual_stm_enabled
        client = self.client
        if client is None and self._controller is not None:
            client = self._controller.client
        if virtual_stm_enabled() and getattr(client, "is_mock", False) is True:
            self._virtual_gate = VirtualPickGate()
            self._virtual_client = client
            self.targets = self._virtual_gate.authorize_targets(list(ts or []))
            if self.targets:
                self._ev("IS_VIRTUAL_STM=1: 已为 %d 个检测结果启用模拟抓取授权 (仅 MockSTM32)" % len(self.targets))
        else:
            self._virtual_gate = None
            self._virtual_client = None
            self.targets = list(ts or [])
        self.targets = self._allow_all(self.targets) if self._virtual_gate is not None else self.targets
        if self._virtual_gate is None and virtual_stm_enabled() and any(not getattr(t, "auto_pick_allowed", True) for t in self.targets):
            self._ev("仅 MockSTM32 支持模拟抓取授权；当前保持真实视觉授权检查")
        stat = getattr(self.svc, "last_scan", None)
        if not isinstance(stat, dict):
            stat = aux if isinstance(aux, dict) else None
        frames = None
        try:
            getter = getattr(self.svc, "get_last_scan_frames", None)
            frames = getter() if callable(getter) else None
        except Exception:
            frames = None
        frames_dict = frames if isinstance(frames, dict) else {}
        ref_frame = frames_dict.get("ref")
        if ref_frame is None and aux is not None and not isinstance(aux, dict):
            ref_frame = aux
        ann_frame = frames_dict.get("ann")
        infer_frame = frames_dict.get("infer")
        w, h = 0, 0
        shape = getattr(ref_frame, "shape", None)
        if shape is not None and len(shape) >= 2:
            try:
                h, w = int(shape[0]), int(shape[1])
            except (TypeError, ValueError):
                w, h = 0, 0
        raw_jpg = self._encode_jpg(ref_frame)
        ann_jpg = self._encode_jpg(ann_frame)
        try:
            from vision.config import race_mode as _race_mode
            racing = bool(_race_mode())
        except Exception:
            racing = False
        infer_on = bool(getattr(self.svc, "_infer_preview_enabled", False))
        encode_infer = (not racing) and (
            infer_on if (self._full_active or hasattr(self.svc, "_infer_preview_enabled")) else True
        )
        infer_jpg = self._encode_jpg(infer_frame) if (encode_infer and infer_frame is not None) else None
        raw_det_rej = getattr(self.svc, "last_scan_det_rejects", None)
        det_rejects = copy.deepcopy(list(raw_det_rej)) if isinstance(raw_det_rej, (list, tuple)) else []
        raw_lim_rej = getattr(self.svc, "last_scan_rejects", None)
        limit_rejects = copy.deepcopy(list(raw_lim_rej)) if isinstance(raw_lim_rej, (list, tuple)) else []
        roi_poly, roi_mode = self._extract_roi()
        snap_stat = copy.deepcopy(stat) if isinstance(stat, dict) else stat
        snap_time = time.strftime("%H:%M:%S", time.localtime())
        with self._lock:
            self.scan_stat = stat
            self.scan_n += 1
            snap_id = self.scan_n
            snap = {
                "id": snap_id,
                "time": snap_time,
                "width": w,
                "height": h,
                "ann_jpg": ann_jpg,
                "raw_jpg": raw_jpg,
                "infer_jpg": infer_jpg,
                "targets": [self._t2d_bbox(t) for t in self.targets],
                "det_rejects": det_rejects,
                "limit_rejects": limit_rejects,
                "roi_poly": roi_poly,
                "roi_mode": roi_mode,
                "chosen_id": None,
                "planned_slot": None,
                "slot_assigned": False,
                "done_ids": [],
                "scan_stat": snap_stat,
            }
            self._scan_snaps.append(snap)
            if len(self._scan_snaps) > 6:
                self._scan_snaps = self._scan_snaps[-6:]
            self._targets_snap_id = snap_id
        self._ev("扫描: %d 件" % len(self.targets))
        return {"ok": True, "targets": [self.t2d(t) for t in self.targets], "stat": stat}

    def plan(self):
        chosen = None
        try:
            chosen = self.planner.pick_next(self.targets)
        except Exception as e:
            self._ev("规划异常: %s" % e)
        if chosen is not None:
            reason = self.planner.assess(chosen, self.targets)
            tid = getattr(chosen, "target_id", None)
            planned_slot, assigned = None, False
            try:
                key = self.planner.key_of(chosen)
                slot_of = self.planner.slot_of
                s = slot_of.get(key)
                if s is not None:
                    planned_slot, assigned = int(s) + 1, True
                else:
                    used = set(slot_of.values())
                    free = [i for i in range(self.planner.max_slots) if i not in used]
                    planned_slot, assigned = (free[0] + 1 if free else None), False
            except Exception:
                planned_slot, assigned = None, False
            with self._lock:
                target_snap_id = self._targets_snap_id
                for sn in self._scan_snaps:
                    if sn["id"] == target_snap_id:
                        sn["chosen_id"] = tid
                        sn["planned_slot"] = planned_slot
                        sn["slot_assigned"] = assigned
                        break
        else:
            pending = [t for t in self.targets if not getattr(t, "auto_pick_allowed", True)]
            if self.targets and len(pending) == len(self.targets):
                causes = sorted({getattr(t, "auto_pick_reason", "") or "待确认" for t in pending})
                reason = "待确认候选禁止自动抓取: " + ", ".join(causes)
            else:
                reason = "无目标"
        out = {
            "ok": chosen is not None,
            "chosen": self.t2d(chosen) if chosen is not None else None,
            "reason": reason,
            "slots": self.planner.slots_summary(),
            "warnings": list(getattr(self.planner, "warnings", []) or []),
        }
        label = (out["chosen"] or {}).get("label", "无")
        self._ev("规划: 选中 %s (原因: %s)" % (label, reason))
        return out

    def _pick_exec_target(self):
        try:
            chosen = self.planner.pick_next(self.targets)
        except Exception as e:
            return None, "选件异常: %s" % e
        if chosen is None:
            if any(not getattr(t, "auto_pick_allowed", True) for t in self.targets):
                return None, "无可抓目标，待确认候选禁止自动抓取"
            return None, "无可抓目标 (可能都不可达/重叠)"
        return chosen, ""

    def exec_one(self, body=None):
        body = body or {}
        strict = bool(body.get("strict"))
        if not self._ensure_client():
            return {"ok": False, "error": (
                OFFICIAL_NO_MOCK_ERR if not self.allow_mock
                else "未连接下位机 (先在通讯调试页连接, 或直接点执行自动用 Mock)")}
        if (self._virtual_gate is None or self._virtual_client is not self.client) and getattr(
                self.client, "is_mock", False) is True and getattr(self.client, "is_connected", False):
            self.scan()
        if not self.targets:
            return {"ok": False, "error": "没有目标, 先扫描一次"}
        chosen, err = self._pick_exec_target()
        if chosen is None:
            return {"ok": False, "error": err}
        from communication.client import AutoPickAuthorization
        if getattr(self.client, "is_mock", False) is True:
            authority = self._pick_authority()
        else:
            # Re-check even if an asynchronous mock fallback changed the client.
            self.scan()
            chosen, err = self._pick_exec_target()
            if chosen is None:
                self._ev("拒绝执行：%s" % err, "warn")
                return {"ok": False, "error": err}
            authority = self.svc
        allowed, reason = authority.validate_auto_pick(chosen)
        if not allowed and reason == "tray_authorization_expired":
            # 单步操作时扫描与执行可能间隔数秒, 授权随扫描帧过期; 执行前重扫取得新授权。
            self._ev("视觉授权已过期，执行前重新扫描确认", "warn")
            self.scan()
            chosen, err = self._pick_exec_target()
            if chosen is None:
                self._ev("拒绝执行：%s" % err, "warn")
                return {"ok": False, "error": err}
            authority = self._pick_authority()
            allowed, reason = authority.validate_auto_pick(chosen)
        if not allowed:
            self._ev("拒绝执行：%s" % reason, "warn")
            return {"ok": False, "error": reason}
        reason = self.planner.assess(chosen, self.targets)
        if reason:
            if strict:
                self._ev("拒绝执行：%s" % reason, "warn")
                return {"ok": False, "error": reason}
            self._ev("提示：%s（已放行继续执行）" % reason, "warn")
        # 所有可能重扫的分支都已走完，此时捕获 snap_id 与 tid 以落在最终快照上。
        with self._lock:
            snap_id = self._targets_snap_id
        tid = getattr(chosen, "target_id", None)
        x, y = chosen.x_mm, chosen.y_mm
        self.client.motion_calib_path = getattr(self.svc.calibrator, "config_path", None)
        slot_ok = False
        try:
            slot = int(self.planner.slot_for(chosen))
            slot_ok = True
        except Exception:
            slot = 0
        self._ev("执行: %s -> %d 号盒 (%.1f, %.1f)" % (getattr(chosen, "label", ""), slot + 1, x, y))
        hold = getattr(self.svc, "begin_preview_hold", None)
        release = getattr(self.svc, "end_preview_hold", None)
        try:
            if callable(hold):
                hold()
            res = self._ctrl().sort_one(x, y, slot, auto_pick=AutoPickAuthorization(authority, chosen))
        except Exception as e:
            self._ev("动作异常: %s" % e, "error")
            return {"ok": False, "error": "动作异常: %s" % e}
        finally:
            if callable(release):
                release()
        d = {
            "ok": bool(getattr(res, "success", False)),
            "success": bool(getattr(res, "success", False)),
            "fatal": bool(getattr(res, "fatal", False)),
            "grip_fail": bool(getattr(res, "grip_fail", False)),
            "slot_fail": bool(getattr(res, "slot_fail", False)),
            "elapsed_s": round(float(getattr(res, "elapsed_s", 0) or 0), 2),
            "message": getattr(res, "message", ""),
        }
        if d["success"]:
            try:
                self.planner.mark_done(chosen)
            except Exception:
                pass
            self.targets = [t for t in self.targets if t is not chosen]
            with self._lock:
                for sn in self._scan_snaps:
                    if sn["id"] == snap_id:
                        if tid is not None and tid not in sn["done_ids"]:
                            sn["done_ids"].append(tid)
                        sn["chosen_id"] = tid
                        if slot_ok:
                            sn["planned_slot"] = slot + 1
                            sn["slot_assigned"] = True
                        break
        if self._full_active:
            try:
                conf = round(float(getattr(chosen, "confidence", 0) or 0), 3)
            except (TypeError, ValueError):
                conf = 0.0
            with self._lock:
                if d["success"]:
                    self.total_done += 1
                item = {
                    "seq": self.total_done if d["success"] else None,
                    "label": getattr(chosen, "label", "") or getattr(chosen, "color", ""),
                    "category": getattr(chosen, "category", ""),
                    "conf": conf,
                    "slot": slot + 1,
                    "result": ("ok" if d["success"] else "estop" if d["fatal"]
                               else "grip_fail" if d["grip_fail"] else "fail"),
                    "elapsed_s": d["elapsed_s"],
                    "message": d["message"],
                    "u": getattr(chosen, "u_pixel", None),
                    "v": getattr(chosen, "v_pixel", None),
                    "x_mm": getattr(chosen, "x_mm", None),
                    "y_mm": getattr(chosen, "y_mm", None),
                }
                self.items.append(item)
                if len(self.items) > 120:
                    self.items = self.items[-120:]
        if d["success"]:
            seq = self.total_done if self._full_active else self.total_done + 1
            name = getattr(chosen, "label", "") or getattr(chosen, "color", "")
            shot = self._save_shot(chosen, seq)
            if shot and slot_ok and 0 <= slot <= 5:
                with self._lock:
                    self._shot_n += 1
                    self.slot_images[slot + 1] = {"path": shot, "ver": self._shot_n}
            self._screen_push_grid(seq, name, seq, shot, stage="分拣中",
                                   color=getattr(chosen, "color", ""), wait=True)
        self.last_result = d
        level = "info" if d["success"] else ("error" if d["fatal"] else "warn")
        self._ev("结果: %s %s" % ("成功" if d["success"] else "失败", d["message"]), level)
        return d

    def shake(self):
        if not self._ensure_client():
            return {"ok": False, "error": (
                OFFICIAL_NO_MOCK_ERR if not self.allow_mock else "未连接下位机")}
        try:
            self._ctrl().shake_tray()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        self._ev("抖料")
        return {"ok": True}

    def reset(self):
        from UI.planner import SorterPlanner
        with self._lock:
            self.planner = SorterPlanner()
            self.targets = []
            self.scan_stat = None
            self.last_result = None
            self.events = []
            self.items = []
            self.total_done = 0
            self.elapsed_s = 0.0
            self.scan_n = 0
            self._scan_snaps = []
            self._targets_snap_id = 0
            self.state = "standby"
            self.hint = self.default_hint
            self.precheck = []
            self.precheck_ok = True
            self.precheck_summary = ""
            self.slot_images = {}
            self._virtual_gate = None
            self._virtual_client = None
            self._t0 = time.time()
            self._run_t0 = None
            self._run_id += 1
            self._stop = True
            self._full_active = False
            self.screen_image_path = ""
            self._ev("已重置")
        self._screen_push_grid(0, "等待开始", 0, stage="待机")
        return {"ok": True}

    # ---------------------------------------------------------------- 完整流程
    def _start_full_locked(self, body=None):
        body = body or {}
        if self.running():
            return {"ok": False, "error": "完整流程已在运行"}
        if not self._ensure_client():
            return {"ok": False, "error": (
                OFFICIAL_NO_MOCK_ERR if not self.allow_mock else "未连接下位机")}
        try:
            max_items = int(body.get("max_items") or 20)
        except (TypeError, ValueError):
            max_items = 20
        max_items = max(1, min(max_items, 999))
        with self._lock:
            self._stop = False
            self._full_active = True
            done = self.total_done
            self._run_t0 = time.time() - self.elapsed_s
            self.state = "running"
            if done == 0:
                self.hint = "完整流程运行中 (最多 %d 件)" % max_items
                self._ev("===== 开始完整流程 (最多 %d 件) =====" % max_items)
            else:
                self.hint = "完整流程继续运行中 (已完成 %d 件, 本次最多再分 %d 件)" % (done, max_items)
                self._ev("===== 继续完整流程 (已完成 %d 件, 本次最多再分 %d 件) =====" % (done, max_items))
            self.last_result = None
            scr_img = self.screen_image_path
        self._screen_push_grid(done, "开始分拣" if done == 0 else "继续分拣", done,
                               scr_img, stage="分拣中")
        t = threading.Thread(target=self._full_loop, args=(max_items,),
                             name="FlowFull", daemon=True)
        self._run_thread = t
        t.start()
        return {"ok": True}

    def start_full(self, body=None):
        with self._start_lock:
            return self._start_full_locked(body)

    def restart_full(self, body=None):
        if not self._restart_lock.acquire(blocking=False):
            return {"ok": False, "error": "正在重新开始，请勿重复点击"}
        try:
            if not self.allow_mock and not (
                    self.client is not None and getattr(self.client, "is_connected", False)):
                return {"ok": False, "error": OFFICIAL_NO_MOCK_ERR}
            with self._lock:
                old_thread = self._run_thread
                is_alive = bool(old_thread is not None and old_thread.is_alive())
                if is_alive:
                    self._stop = True
            if is_alive:
                timeout = min(self.controller_timeout + 2.0, 15.0)
                old_thread.join(timeout=timeout)
                if old_thread.is_alive():
                    return {"ok": False, "error": "上一轮机械臂动作尚未结束，请稍后再试或先点击急停"}
            with self._start_lock:
                if self.running():
                    return {"ok": False, "error": "上一轮机械臂动作尚未结束，请稍后再试或先点击急停"}
                from UI.planner import SorterPlanner
                with self._lock:
                    self.planner = SorterPlanner()
                    self.targets = []
                    self.scan_stat = None
                    self.last_result = None
                    self.events = []
                    self.items = []
                    self.total_done = 0
                    self.elapsed_s = 0.0
                    self.scan_n = 0
                    self._scan_snaps = []
                    self._targets_snap_id = 0
                    self.precheck = []
                    self.precheck_ok = True
                    self.precheck_summary = ""
                    self.slot_images = {}
                    self.screen_image_path = ""
                    self._virtual_gate = None
                    self._virtual_client = None
                    self._t0 = time.time()
                    self._run_t0 = None
                    self._run_id += 1
                    self.state = "standby"
                    self.hint = self.default_hint
                    self._ev("已执行刷新重新开始：缓存、计数、大屏状态与告警已清零（无需重启 ./is.sh web --arm）")
                return self._start_full_locked(body)
        finally:
            self._restart_lock.release()

    def _full_loop(self, max_items):
        result = "完成"
        error = None
        try:
            try:
                self.refresh_precheck()
            except Exception as e:
                self._ev("自检异常: %s" % e, "warn")
            for _ in range(max_items):
                if self._stop:
                    result = "已停止"
                    break
                self.scan()
                if not self.targets:
                    result = "无目标"
                    self._ev("无目标, 结束", "warn")
                    break
                r = self.exec_one({"strict": True})
                if not r.get("ok"):
                    if r.get("fatal"):
                        result = "急停/致命错误"
                        self._ev("急停/致命错误, 结束", "error")
                        break
                    if r.get("error"):
                        self._ev("本件失败: %s" % r["error"], "warn")
            else:
                result = "已停止" if self._stop else "达到件数上限"
            self._ev("===== 完整流程结束 (%s) =====" % result)
        except Exception as e:
            error = e
            self._ev("完整流程异常: %s" % e, "error")
        finally:
            with self._lock:
                self._full_active = False
                if self._run_t0 is not None:
                    self.elapsed_s = round(time.time() - self._run_t0, 1)
                self.state = "error" if error is not None else "finished"
                self.hint = ("完整流程异常: %s" % error if error is not None else
                             "完整流程结束: %s (%d 件, %.1fs)" % (
                                 result, self.total_done, self.elapsed_s))
            _scr_name = "全部完成" if result in ("完成", "达到件数上限") else ("本轮" + result)
            self._screen_push_grid(self.total_done, _scr_name, self.total_done,
                                   self.screen_image_path, stage="已完成")

    def stop_full(self):
        with self._lock:
            self._stop = True
            was_running = self.running()
        if was_running:
            self._ev("已请求停止完整流程", "warn")
        return {"ok": True}

    def running(self):
        return bool(self._run_thread is not None and self._run_thread.is_alive())

    def refresh_precheck(self):
        try:
            from UI.precheck import run_precheck, summarize
            items = list(run_precheck(vision=self.svc, client=self.client) or [])
            for idx, item in enumerate(items):
                if (item.get("name") == "下位机" and not item.get("ok")
                        and not str(item.get("detail", "")).strip()):
                    item = dict(item)
                    item["detail"] = "未连接 (开始完整流程时自动使用 MockSTM32; 真机请先在通讯调试页连接)"
                    if item.get("level") == "error":
                        item["level"] = "warn"
                    items[idx] = item
            summary = summarize(items) if items else ""
        except Exception as e:
            items = [{"name": "自检", "ok": False, "detail": str(e), "level": "error"}]
            summary = "未通过: 自检"
        bad = [i for i in items if i.get("level") == "error"]
        with self._lock:
            self.precheck = items
            self.precheck_ok = not bad
            self.precheck_summary = summary
        return {"ok": True, "precheck": list(items), "precheck_ok": not bad,
                "precheck_summary": summary}

    # ---------------------------------------------------------------- 快照
    def snapshot(self):
        with self._lock:
            elapsed = self.elapsed_s
            if self.state == "running" and self._run_t0 is not None:
                elapsed = round(time.time() - self._run_t0, 1)
            snaps_summary = []
            for sn in self._scan_snaps:
                summary = {k: v for k, v in sn.items() if k not in ("ann_jpg", "raw_jpg", "infer_jpg")}
                summary["done_ids"] = list(sn.get("done_ids") or [])
                summary["has_ann"] = bool(sn.get("ann_jpg"))
                summary["has_raw"] = bool(sn.get("raw_jpg"))
                summary["has_infer"] = bool(sn.get("infer_jpg"))
                snaps_summary.append(summary)
            latest_scan_id = self._scan_snaps[-1]["id"] if self._scan_snaps else 0
            return {
                "targets": [self.t2d(t) for t in self.targets],
                "scan_stat": self.scan_stat,
                "slots": self.planner.slots_summary(),
                "warnings": list(getattr(self.planner, "warnings", []) or []),
                "last_result": self.last_result,
                "events": list(self.events[-80:]),
                "connected": bool(self.client and getattr(self.client, "is_connected", False)),
                "mock": bool(self.client and getattr(self.client, "is_mock", False)),
                "allow_mock": self.allow_mock,
                "running": self.running(),
                "state": self.state,
                "hint": self.hint,
                "elapsed_s": elapsed,
                "total_done": self.total_done,
                "items": list(self.items[-40:]),
                "slot_images": {str(k): v["ver"] for k, v in self.slot_images.items()},
                "run_id": self._run_id,
                "precheck": list(self.precheck),
                "precheck_ok": self.precheck_ok,
                "precheck_summary": self.precheck_summary,
                "scan_n": self.scan_n,
                "latest_scan_id": latest_scan_id,
                "targets_snap_id": self._targets_snap_id,
                "scan_snapshots": snaps_summary,
            }
