# -*- coding: utf-8 -*-
"""精简版设置页后端：仅列出板上已转换 .bin 模型并委托 rollback() 切换。"""
from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
import re

from tools import model_candidates as store

log = logging.getLogger("webui.settings")
BACKUP_ID_RE = re.compile(r"^\d{8}-\d{6}(-\d{3})?$")
RESTART_NOTE = f"{store.RESTART}；同时重启 :8090 调试台（./is.sh web）以加载新模型（无热重载）"


class SwitchError(Exception):
    """带 HTTP 状态码的设置页异常。"""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = int(code)


def _read_json(path: Path):
    if not path.is_file():
        return None
    try:
        return store.read(path)
    except Exception:
        return None


def _class_count(path: Path):
    doc = _read_json(path)
    if isinstance(doc, dict) and isinstance(doc.get("classes"), list):
        return len(doc["classes"])
    return None


def _sha8(path: Path):
    if not path.is_file() or path.is_symlink():
        return None
    try:
        return store.digest(path)[:8]
    except OSError:
        return None


def _fmt_mtime(ts: float) -> str:
    try:
        return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


class ModelSwitch:
    """只读汇总板上 .bin 模型，并通过 model_candidates.rollback() 执行切换。"""

    def __init__(self, models_dir=None, classes_json=None, candidates_dir=None):
        self.models_dir = Path(models_dir) if models_dir is not None else Path(store.MODELS)
        self.classes_json = Path(classes_json) if classes_json is not None else Path(store.CLASSES_JSON)
        self.candidates_dir = Path(candidates_dir) if candidates_dir is not None else Path(store.CANDIDATES)

    def _loaded_path(self):
        if self.models_dir == Path(store.MODELS):
            try:
                from vision.yolo_engine import resolve_model_path
                return resolve_model_path()
            except Exception:
                return None
        for name in ("model.bin", "model.onnx"):
            candidate = self.models_dir / name
            if candidate.is_file():
                return str(candidate)
        return None

    def _candidate_rows(self) -> list[dict]:
        if self.candidates_dir == Path(store.CANDIDATES):
            raw = store.summaries()
        else:
            raw = []
            for path in sorted(self.candidates_dir.glob("????????")):
                if not re.fullmatch(r"[a-f0-9]{8}", path.name) or path.is_symlink() or not path.is_dir():
                    continue
                try:
                    meta, report, state = (store.read(path / f) for f in ("meta.json", "report.json", "state.json"))
                except FileNotFoundError:
                    continue
                raw.append({
                    "id": path.name,
                    "class_count": len(meta["names"]),
                    "stage": state["stage"],
                    "has_bin": (path / "model.bin").is_file(),
                    **report,
                })
            raw.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        rows = []
        for item in raw:
            if not item.get("has_bin"):
                continue
            rows.append({
                "id": item["id"],
                "stage": item.get("stage", ""),
                "class_count": item.get("class_count"),
                "created_at": item.get("created_at", ""),
                "hint": f"上线请用 python3 tools/model_cli.py promote {item['id']}",
            })
        return rows

    def _backup_rows(self, active_sha8: str | None) -> list[dict]:
        rows = []
        old_root = self.models_dir / "old"
        for item in store.backups(self.models_dir):
            bid = item["id"]
            bdir = old_root / bid
            bin_path = bdir / "model.bin"
            has_bin = bin_path.is_file() and not bin_path.is_symlink()
            sha8 = _sha8(bin_path) if has_bin else None
            active_doc = _read_json(bdir / store.ACTIVE)
            model_id = active_doc.get("id") if isinstance(active_doc, dict) else None
            rows.append({
                "id": bid,
                "created_at": item.get("created_at", ""),
                "model_id": model_id,
                "class_count": _class_count(bdir / store.CLASSES),
                "size": bin_path.stat().st_size if has_bin else None,
                "sha8": sha8,
                "has_bin": has_bin,
                "switchable": has_bin,
                "same_as_active": bool(active_sha8 and sha8 and sha8 == active_sha8),
                "note": "" if has_bin else "无 .bin，不可切换",
            })
        return rows

    def _legacy_files(self) -> list[dict]:
        old_root = self.models_dir / "old"
        if not old_root.is_dir():
            return []
        files = []
        for entry in old_root.iterdir():
            if entry.is_file() and not entry.name.startswith("."):
                st = entry.stat()
                files.append({"name": entry.name, "size": st.st_size, "mtime": _fmt_mtime(st.st_mtime)})
        files.sort(key=lambda r: r["mtime"], reverse=True)
        return files

    def list(self) -> dict:
        active_doc = _read_json(self.models_dir / store.ACTIVE)
        active_bin = self.models_dir / "model.bin"
        active_has_bin = active_bin.is_file() and not active_bin.is_symlink()
        active_sha8 = _sha8(active_bin) if active_has_bin else None
        active = {
            "id": active_doc.get("id") if isinstance(active_doc, dict) else None,
            "sha8": active_sha8,
            "has_bin": active_has_bin,
            "promoted_at": active_doc.get("promoted_at") if isinstance(active_doc, dict) else None,
            "backup_id": active_doc.get("backup_id") if isinstance(active_doc, dict) else None,
            "class_count": _class_count(self.classes_json),
            "loaded_path": self._loaded_path(),
            "pending_transaction": (self.models_dir / ".staging" / "transaction.json").is_file(),
        }
        backups = self._backup_rows(active_sha8)
        candidates = self._candidate_rows()
        legacy = self._legacy_files()
        active_count = 1 if active_has_bin else 0
        switchable_distinct = sum(1 for b in backups if b["has_bin"] and not b["same_as_active"])
        candidate_count = len(candidates)
        return {
            "ok": True,
            "summary": {
                "total": active_count + switchable_distinct + candidate_count,
                "active": active_count,
                "backups": switchable_distinct,
                "candidates": candidate_count,
            },
            "active": active,
            "backups": backups,
            "candidates": candidates,
            "legacy_files": legacy,
            "competition_lock": bool(Path(store.COMPETITION_LOCK).exists()),
            "restart_hint": RESTART_NOTE,
        }

    def switch(self, body) -> dict:
        if not isinstance(body, dict):
            raise SwitchError(400, "请求体必须是 JSON 对象")
        if body.get("confirm") is not True:
            raise SwitchError(400, "请先确认切换操作 (confirm=true)")
        backup_id = body.get("backup_id")
        if not isinstance(backup_id, str) or not BACKUP_ID_RE.fullmatch(backup_id):
            raise SwitchError(400, "备份 ID 无效")
        try:
            store.require_write()
            source = self.models_dir / "old" / backup_id
            if source.is_symlink() or not (source / "backup_manifest.json").is_file():
                raise SwitchError(404, "备份不存在")
            bin_path = source / "model.bin"
            if bin_path.is_symlink() or not bin_path.is_file():
                raise SwitchError(409, "该备份没有 .bin，不能在板上切换")
            result = store.rollback(backup_id, models_dir=self.models_dir, classes_json=self.classes_json)
        except store.CandidateError as exc:
            raise SwitchError(exc.code, str(exc)) from exc
        except SwitchError:
            raise
        except Exception:
            log.exception("模型切换异常")
            raise
        return {
            "ok": True,
            "switched_to": backup_id,
            "new_backup_id": result["backup_id"],
            "restart_hint": RESTART_NOTE,
        }
