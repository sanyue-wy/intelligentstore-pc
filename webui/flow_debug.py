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
class FlowDebug:
    def __init__(self, svc, client=None, target_to_dict=None, controller_timeout=12.0):
        # 12s 与比赛控制器默认 SORT_TIMEOUT_S=12.0 对齐; 该值会编码成 MOVE 帧的 timeout_ms。
        self.svc = svc
        self.client = client
        self.t2d = target_to_dict or (lambda t: {"label": getattr(t, "label", "")})
        self.controller_timeout = float(controller_timeout)
        from UI.planner import SorterPlanner
        self.planner = SorterPlanner()
        self.targets = []
        self.scan_stat = None
        self.last_result = None
        self.events = []
        self._controller = None
        self._virtual_gate = None
        self._virtual_client = None
        self._stop = False
        self._run_thread = None

    # ---------------------------------------------------------------- 内部
    def _ev(self, msg):
        self.events.append({"t": time.time(), "msg": str(msg)})
        if len(self.events) > 240:
            self.events = self.events[-240:]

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
        try:
            if c.connect_mock():
                self._ev("下位机未连接, 已自动用 MockSTM32 模拟 (真机请在通讯调试页连接)")
                self._controller = None
                return True
        except Exception as e:
            self._ev("Mock 连接失败: %s" % e)
        return False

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
        self.scan_stat = stat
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
            return {"ok": False, "error": "未连接下位机 (先在通讯调试页连接, 或直接点执行自动用 Mock)"}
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
                self._ev("拒绝执行：%s" % err)
                return {"ok": False, "error": err}
            authority = self.svc
        allowed, reason = authority.validate_auto_pick(chosen)
        if not allowed and reason == "tray_authorization_expired":
            # 单步操作时扫描与执行可能间隔数秒, 授权随扫描帧过期; 执行前重扫取得新授权。
            self._ev("视觉授权已过期，执行前重新扫描确认")
            self.scan()
            chosen, err = self._pick_exec_target()
            if chosen is None:
                self._ev("拒绝执行：%s" % err)
                return {"ok": False, "error": err}
            authority = self._pick_authority()
            allowed, reason = authority.validate_auto_pick(chosen)
        if not allowed:
            self._ev("拒绝执行：%s" % reason)
            return {"ok": False, "error": reason}
        reason = self.planner.assess(chosen, self.targets)
        if reason:
            if strict:
                self._ev("拒绝执行：%s" % reason)
                return {"ok": False, "error": reason}
            self._ev("提示：%s（已放行继续执行）" % reason)
        x, y = chosen.x_mm, chosen.y_mm
        self.client.motion_calib_path = getattr(self.svc.calibrator, "config_path", None)
        try:
            slot = int(self.planner.slot_for(chosen))
        except Exception:
            slot = 0
        self._ev("执行: %s -> %d 号盒 (%.1f, %.1f)" % (getattr(chosen, "label", ""), slot, x, y))
        hold = getattr(self.svc, "begin_preview_hold", None)
        release = getattr(self.svc, "end_preview_hold", None)
        try:
            if callable(hold):
                hold()
            res = self._ctrl().sort_one(x, y, slot, auto_pick=AutoPickAuthorization(authority, chosen))
        except Exception as e:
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
        self.last_result = d
        self._ev("结果: %s %s" % ("成功" if d["success"] else "失败", d["message"]))
        return d

    def shake(self):
        if not self._ensure_client():
            return {"ok": False, "error": "未连接下位机"}
        try:
            self._ctrl().shake_tray()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        self._ev("抖料")
        return {"ok": True}

    def reset(self):
        from UI.planner import SorterPlanner
        self.planner = SorterPlanner()
        self.targets = []
        self.last_result = None
        self.events = []
        self._stop = True
        self._ev("已重置")
        return {"ok": True}

    # ---------------------------------------------------------------- 完整流程
    def start_full(self, body=None):
        body = body or {}
        if self._run_thread is not None and self._run_thread.is_alive():
            return {"ok": False, "error": "完整流程已在运行"}
        if not self._ensure_client():
            return {"ok": False, "error": "未连接下位机"}
        self._stop = False
        max_items = int(body.get("max_items") or 20)
        self._ev("===== 开始完整流程 (最多 %d 件) =====" % max_items)
        self._run_thread = threading.Thread(target=self._full_loop, args=(max_items,),
                                             name="FlowFull", daemon=True)
        self._run_thread.start()
        return {"ok": True}

    def _full_loop(self, max_items):
        for _ in range(max_items):
            if self._stop:
                break
            self.scan()
            if not self.targets:
                self._ev("无目标, 结束")
                break
            r = self.exec_one({"strict": True})
            if not r.get("ok"):
                if r.get("fatal"):
                    self._ev("急停/致命错误, 结束")
                    break
                if r.get("error"):
                    self._ev("本件失败: %s" % r["error"])
        self._ev("===== 完整流程结束 =====")

    def stop_full(self):
        self._stop = True
        return {"ok": True}

    def running(self):
        return bool(self._run_thread is not None and self._run_thread.is_alive())

    # ---------------------------------------------------------------- 快照
    def snapshot(self):
        return {
            "targets": [self.t2d(t) for t in self.targets],
            "scan_stat": self.scan_stat,
            "slots": self.planner.slots_summary(),
            "warnings": list(getattr(self.planner, "warnings", []) or []),
            "last_result": self.last_result,
            "events": self.events[-80:],
            "connected": bool(self.client and getattr(self.client, "is_connected", False)),
            "running": self.running(),
        }
