# -*- coding: utf-8 -*-
"""Explicit virtual-lower-device integration support.

Enabled only by ``IS_VIRTUAL_STM=1`` (alias: ``VIRTUAL_STM=1``).  It is meant
for offline integration with the built-in ``MockSTM32`` when there is no real
serial device.  It replaces ONLY the tray/live-frame authorization proof so a
real upper-layer detector result can reach the planner/controller/client and
the 32-byte protocol frames.  Detection, confidence/overlap risk checks and
motion-limit checks remain active.

Production and real-serial paths never call this module.
"""
from __future__ import annotations

import copy
import os
import threading
from contextlib import contextmanager

_ENV_KEYS = ("IS_VIRTUAL_STM", "VIRTUAL_STM")


def virtual_stm_enabled() -> bool:
    return any(
        os.environ.get(key, "").strip().lower() in ("1", "true", "yes", "on")
        for key in _ENV_KEYS
    )


class VirtualPickGate:
    """Simulation-only pick authorization bound to the current scan batch.

    ``authorize_targets`` returns shallow copies with ``auto_pick_allowed`` set
    so the existing planner can select them without changing production vision
    results.  Coordinates, labels, confidence, bboxes and diagnostics are kept.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._authorized_ids = set()

    def authorize_targets(self, targets):
        out = []
        ids = set()
        for target in targets or []:
            copied = copy.copy(target)
            if getattr(copied, "diagnostics", None) is not None:
                copied.diagnostics = dict(copied.diagnostics)
            original_reason = getattr(target, "auto_pick_reason", "")
            if original_reason:
                if getattr(copied, "diagnostics", None) is None:
                    copied.diagnostics = {}
                copied.diagnostics["virtual_stm_original_reason"] = original_reason
            copied.auto_pick_allowed = True
            copied.auto_pick_reason = ""
            ids.add(id(copied))
            out.append(copied)
        with self._lock:
            self._authorized_ids = ids
        return out

    def validate_auto_pick(self, target):
        with self._lock:
            allowed = id(target) in self._authorized_ids
        return (True, "") if allowed else (False, "virtual_target_not_authorized")

    @contextmanager
    def auto_pick_write_guard(self, target, *, permit=False):
        allowed, reason = self.validate_auto_pick(target)
        if allowed:
            yield True, "virtual_stm"
        else:
            yield False, reason
