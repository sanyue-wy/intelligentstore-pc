#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 与命令行专用的模型管理薄 CLI。

约定：
- 除 `convert` 子命令外，所有子命令只在 stdout 输出单个 JSON 对象：
  成功为 {"ok": true, ...}，失败为 {"ok": false, "error": "..."}（CandidateError 附 "code"）。
- 底层函数的普通 print 输出与子进程进度统一重定向至 stderr，避免污染 stdout JSON。
- 退出码：0=成功，1=业务/运行失败，2=参数错误（argparse 默认），3=validate 门禁未通过；
  `convert` 子命令原样透传 tools/convert_model.py 的输出与退出码。
- 比赛锁仍完全由底层 tools/model_candidates.py::require_write()/mutation() 强制执行。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONVERT_PY = ROOT / "tools" / "convert_model.py"
CONVERT_CFG = ROOT / "tools" / "convert_config.json"


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")


def _load_convert_config() -> dict:
    if not CONVERT_CFG.is_file():
        return {}
    try:
        data = json.loads(CONVERT_CFG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _board_ready() -> bool:
    try:
        from tools import candidate_validation
        return bool(candidate_validation.board_ready())
    except Exception:
        return False


def _cmd_status(_args) -> tuple[int, dict]:
    from tools import model_candidates as store, model_dataset

    cfg = _load_convert_config()
    remote_keys = ("remote", "remote_type", "wsl_distro", "remote_dir", "remote_init", "ssh_port")
    remote = {k: cfg.get(k) for k in remote_keys if k in cfg}
    models_dir = Path(store.MODELS)
    active_models = []
    if models_dir.is_dir():
        for p in sorted(models_dir.iterdir(), key=lambda x: x.name):
            if p.is_file() and not p.name.startswith("."):
                active_models.append({"name": p.name, "size": p.stat().st_size})
    active_path = models_dir / store.ACTIVE
    active_info = store.read(active_path) if active_path.is_file() else None
    return 0, {
        "ok": True,
        "active": active_info,
        "active_models": active_models,
        "backups": store.backups(),
        "candidates": store.summaries(),
        "dataset": model_dataset.stats(),
        "convert_config": {
            "remote": remote,
            "compiler": cfg.get("compiler"),
            "env_override": os.environ.get("IS_COMPILE_HOST", ""),
        },
        "competition_lock": bool(Path(store.COMPETITION_LOCK).exists()),
        "board_ready": _board_ready(),
    }


def _cmd_import(args) -> tuple[int, dict]:
    from tools import candidate_import, model_candidates as store

    package = Path(args.zip_path)
    if not package.is_file() or not 0 < package.stat().st_size <= candidate_import.MAX_ZIP:
        raise store.CandidateError(400, "候选 ZIP 不存在或大小超出限制")
    dest = candidate_import.import_candidate(package)
    stage = store.read(dest / "state.json")["stage"]
    return 0, {"ok": True, "id": dest.name, "stage": stage}


def _cmd_inspect(args) -> tuple[int, dict]:
    from tools import model_candidates as store

    return 0, {"ok": True, "id": args.cid, **store.details(args.cid)}


def _cmd_approve(args) -> tuple[int, dict]:
    from tools import model_candidates as store

    if args.classes_json:
        cpath = Path(args.classes_json)
        if not cpath.is_file():
            raise store.CandidateError(400, f"类别文件不存在: {cpath}")
        raw = json.loads(cpath.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            rows = raw.get("classes")
        elif isinstance(raw, list):
            rows = raw
        else:
            raise store.CandidateError(400, "类别文件必须是 JSON 数组或包含 classes 键的对象")
        store.review(args.cid, rows)
    revision = store.details(args.cid)["revision"]
    result = store.review(args.cid, approve=True, reviewer=args.reviewer, revision=revision)
    return 0, {"ok": True, "id": args.cid, **result}


def _cmd_validate(args) -> tuple[int, dict]:
    from tools import model_candidates as store

    cmd = [sys.executable, "-u", str(CONVERT_PY), "--validate", args.cid]
    if args.force:
        cmd.append("--force")
    proc = subprocess.run(cmd, stdout=sys.stderr, stderr=sys.stderr, check=False)
    if proc.returncode == 0:
        report = store.read(store.candidate(args.cid) / "report.json")
        return 0, {
            "ok": True,
            "id": args.cid,
            "consistency": report.get("consistency"),
            "performance": report.get("performance"),
            "regression": report.get("regression"),
        }
    if proc.returncode == 3:
        err = "板端验证门禁未通过"
        try:
            report = store.read(store.candidate(args.cid) / "report.json")
            err = report.get("validation_error") or err
        except Exception:
            pass
        return 3, {"ok": False, "id": args.cid, "error": err}
    rc = proc.returncode if proc.returncode > 0 else 1
    return rc, {"ok": False, "id": args.cid, "error": f"validate 子进程失败（退出码 {proc.returncode}）"}


def _cmd_promote(args) -> tuple[int, dict]:
    from tools import model_candidates as store

    res = store.promote_candidate(store.candidate(args.cid))
    return 0, {"ok": True, "id": args.cid, **res}


def _cmd_rollback(args) -> tuple[int, dict]:
    from tools import model_candidates as store

    res = store.rollback(args.backup_id)
    return 0, {"ok": True, **res}


def _cmd_delete(args) -> tuple[int, dict]:
    from tools import model_candidates as store

    store.delete(args.cid)
    return 0, {"ok": True, "id": args.cid}


def _cmd_dataset_stats(_args) -> tuple[int, dict]:
    from tools import model_dataset

    return 0, {
        "ok": True,
        "stats": model_dataset.stats(),
        "recordings": [p.name for p in model_dataset.recordings()],
    }


def _cmd_dataset_capture(args) -> tuple[int, dict]:
    import cv2
    from tools import model_candidates as store, model_dataset
    from vision.yolo_engine import YoloEngine

    if args.recording:
        path = next((p for p in model_dataset.recordings() if p.name == args.recording), None)
        if path is None:
            raise store.CandidateError(404, f"记录不存在: {args.recording}")
    else:
        path = Path(args.image)
        if not path.is_file():
            raise store.CandidateError(404, f"图像文件不存在: {path}")
    frame = cv2.imread(str(path))
    if frame is None:
        raise store.CandidateError(400, f"图像无法读取: {path}")

    if args.candidate:
        cand_dir = store.candidate(args.candidate)
        names = store.read(cand_dir / "meta.json")["names"]
        engine = YoloEngine(model_path=str(cand_dir / "model.onnx"), class_names=names, backend="onnx")
    else:
        from vision.config import load_vision_config
        model_cfg = load_vision_config().model
        live_names = [r.get("name", "") for r in store.live_classes()["classes"]]
        engine = YoloEngine(
            model_path=None,
            class_names=live_names,
            conf_thresh=float(model_cfg.get("conf", 0.4)),
            iou_thresh=float(model_cfg.get("iou", 0.5)),
            max_det=int(model_cfg.get("max_det", 40)),
            class_conf=model_cfg.get("class_conf") or {},
        )

    jpg, preview = model_dataset.preview(frame, engine)
    if args.labels is None:
        return 0, {
            "ok": True,
            "saved": False,
            "source": path.name,
            "names": preview["names"],
            "targets": preview["targets"],
        }

    try:
        labels = json.loads(args.labels)
    except ValueError as exc:
        raise store.CandidateError(400, f"--labels 不是合法 JSON: {exc}") from exc
    if not isinstance(labels, list):
        raise store.CandidateError(400, "--labels 必须是 JSON 字符串数组")
    filename = model_dataset.save(args.kind, jpg, preview["names"], preview["targets"], labels)
    return 0, {
        "ok": True,
        "saved": True,
        "kind": args.kind,
        "file": filename,
        "names": preview["names"],
        "targets": preview["targets"],
        "labels": labels,
    }


def _cmd_convert(rest: list[str]) -> int:
    if rest and rest[0] == "--":
        rest = rest[1:]
    env = dict(os.environ)
    env["IS_SSH_BATCH"] = "1"
    proc = subprocess.run([sys.executable, str(CONVERT_PY), *rest], env=env, check=False)
    return proc.returncode


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="AI 专用模型管理 CLI（除 convert 外均向 stdout 输出单个 JSON 对象）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="只读汇总现役模型、备份、候选、数据集统计、编译配置、比赛锁与板端环境")
    p.set_defaults(func=_cmd_status)

    p = sub.add_parser("import", help="校验并导入外部候选 ZIP 包")
    p.add_argument("zip_path", help="候选 ZIP 文件路径")
    p.set_defaults(func=_cmd_import)

    p = sub.add_parser("inspect", help="查看候选类别、差异 diff、revision 与状态")
    p.add_argument("cid", help="8 位十六进制候选 ID")
    p.set_defaults(func=_cmd_inspect)

    p = sub.add_parser("approve", help="确认差异并批准候选类别（可同时保存 classes JSON）")
    p.add_argument("cid", help="8 位十六进制候选 ID")
    p.add_argument("--confirm-diff", action="store_true", required=True, help="必填：确认已核对类别差异")
    p.add_argument("--classes-json", default="", help="可选：待保存的类别 JSON 文件路径")
    p.add_argument("--reviewer", default="AI助手", help="审批人名称（默认 AI助手）")
    p.set_defaults(func=_cmd_approve)

    p = sub.add_parser("validate", help="通过 convert_model.py --validate 执行板端验证（门禁失败退出码 3）")
    p.add_argument("cid", help="8 位十六进制候选 ID")
    p.add_argument("--force", action="store_true", help="透传 --force（仅跳过 cosine/consistency 门禁，不可跳过回归集）")
    p.set_defaults(func=_cmd_validate)

    p = sub.add_parser("promote", help="原子上线已验证候选并备份现役模型（无 --force）")
    p.add_argument("cid", help="8 位十六进制候选 ID")
    p.set_defaults(func=_cmd_promote)

    p = sub.add_parser("rollback", help="回滚到指定备份 ID")
    p.add_argument("backup_id", help="备份 ID（如 20261220-035923）")
    p.set_defaults(func=_cmd_rollback)

    p = sub.add_parser("delete", help="删除未上线候选")
    p.add_argument("cid", help="8 位十六进制候选 ID")
    p.set_defaults(func=_cmd_delete)

    ds_p = sub.add_parser("dataset", help="回归集与难例集管理")
    ds_sub = ds_p.add_subparsers(dest="dataset_cmd", required=True)
    p = ds_sub.add_parser("stats", help="查看回归集/难例集统计与可用扫描记录文件名")
    p.set_defaults(func=_cmd_dataset_stats)

    p = ds_sub.add_parser("capture", help="从记录或本地图像推理预览并可选保存 YOLO 标注（不连接相机）")
    p.add_argument("--kind", required=True, choices=("regression", "hard_cases"), help="目标数据集")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--recording", help="dataset/recordings 或扫描记录中的文件名")
    src.add_argument("--image", help="本地图像文件路径")
    p.add_argument("--labels", default=None, help="JSON 字符串数组，长度须等于检测框数量；不传则仅预览")
    p.add_argument("--candidate", default="", help="可选：使用指定候选的 model.onnx 预览")
    p.set_defaults(func=_cmd_dataset_capture)

    p = sub.add_parser(
        "convert",
        help="透传参数执行 tools/convert_model.py（唯一不输出 JSON 的子命令，自动设置 IS_SSH_BATCH=1）",
        description="唯一不输出 JSON 的子命令：原样透传 tools/convert_model.py 的输出与退出码，并设置 IS_SSH_BATCH=1。",
    )
    p.add_argument("convert_args", nargs=argparse.REMAINDER, help="透传给 tools/convert_model.py 的参数（可前置 --）")

    return ap


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "convert" and raw_argv[1:] not in (["-h"], ["--help"]):
        return _cmd_convert(raw_argv[1:])

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.cmd == "convert":
        return _cmd_convert(args.convert_args)

    from tools import model_candidates as store

    try:
        with contextlib.redirect_stdout(sys.stderr):
            rc, payload = args.func(args)
    except store.CandidateError as exc:
        _emit({"ok": False, "code": exc.code, "error": str(exc)})
        return 1
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    _emit(payload)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
