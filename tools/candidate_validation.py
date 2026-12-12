"""Measure a reviewed candidate without changing the running service."""
import time

import cv2
import numpy as np
import psutil

from tools import convert_model as cm, model_candidates as store
from vision.yolo_engine import YoloEngine, is_bpu_available


def board_ready():
    return cm.ON_BOARD and is_bpu_available()


def validation_images(gate):
    for directory in (cm._abs_dir(gate['regression_dir']), cm._abs_dir(gate['hard_cases_dir']),
                      *cm.default_image_dirs()[1:]):
        images = [store.Path(p) for p in cm.list_images(directory)
                  if '_latest' not in store.Path(p).parts]
        if images:
            return [str(p) for p in sorted(images, key=lambda p: p.stat().st_mtime, reverse=True)[:10]]
    return []


def benchmark(engine, images):
    frames = [f for p in images if (f := cv2.imread(p)) is not None]
    if not frames:
        raise store.CandidateError(409, '没有可读取的验证图像')
    proc = psutil.Process()
    samples, peak = [], proc.memory_info().rss
    for i in range(100):
        store.require_write()
        start = time.perf_counter()
        engine.infer(frames[i % len(frames)])
        samples.append((time.perf_counter() - start) * 1000)
        peak = max(peak, proc.memory_info().rss)
    mean = float(np.mean(samples))
    return {'frames': len(samples), 'mean_ms': mean, 'p95_ms': float(np.percentile(samples, 95)),
            'fps': 1000 / mean, 'peak_rss_bytes': peak}


def validate_candidate(cid, *, force=False):
    with store.mutation():
        path = store.candidate(cid)
        state = store.read(path / 'state.json')
        if state['stage'] not in ('approved', 'validated') or not state.get('approved_at') or not state.get('approved_by'):
            raise store.CandidateError(409, '请先完成类别审批')
        if not (path / 'model.bin').is_file():
            raise store.CandidateError(409, '缺少 .bin，请完整转换或导入候选包')
        if not board_ready():
            raise store.CandidateError(409, '需在 RDK X5 上运行')
        if state.get('approved_sha') != store.digest(path / 'classes.proposed.json'):
            raise store.CandidateError(409, '类别内容已变更，请重新审批')
        files = store.fingerprint(path)
        names = store.read(path / 'meta.json')['names']
        store.validate_classes(store.read(path / 'classes.proposed.json')['classes'], names)
        gate = cm.load_gate_cfg()
        report = store.read(path / 'report.json')
        state = store.transition(state, 'approved', validated_files=None, validated_report_sha=None)
        store.write(path / 'state.json', state)
        report.update(board_validation='not_run', validation_error=None, consistency=None,
                      bpu_ms=None, performance=None, regression=None)
        store.write(path / 'report.json', report)
        binary, onnx = str(path / 'model.bin'), str(path / 'model.onnx')
        try:
            cm.step(1, '选择板端验证图像')
            images = validation_images(gate)
            if not images:
                raise ValueError('缺少验证图像，请先采集回归图或难例图')
            cm.step(2, '对比 BPU 与 ONNX')
            from vision.config import load_vision_config
            model_cfg = load_vision_config().model
            profile = {'conf_thresh': float(model_cfg.get('conf', 0.4)),
                       'iou_thresh': float(model_cfg.get('iou', 0.5)),
                       'max_det': int(model_cfg.get('max_det', 40)),
                       'class_conf': model_cfg.get('class_conf') or {}}
            report['inference_profile'] = profile
            comparison, error = cm.verify_bin(binary, onnx, names, images, profile=profile)
            if comparison is None:
                raise ValueError(error)
            total, hit, ms = comparison
            if not total:
                raise ValueError('验证图中没有检测框，无法计算一致率')
            consistency = hit / total
            report.update(consistency=consistency, bpu_ms=ms, board_comparison={'matched': hit, 'total': total})
            decision = cm.decide({**gate, 'require_board_validation': True}, {
                'has_bin': True, 'bpu_load_ok': True, 'consistency': consistency,
                'force': force, 'cosine': None})
            if not decision.deploy:
                raise ValueError('；'.join(decision.reasons))
            cm.step(3, '连续推理 100 帧')
            engine = YoloEngine(model_path=binary, class_names=names, backend='bpu', **profile)
            if not engine.is_ready:
                raise ValueError(f'BPU 加载失败: {engine.last_error}')
            report['performance'] = benchmark(engine, images)
            cm.step(4, '评估独立回归集的检测框和类别')
            from tools.model_dataset import evaluate_regression, regression_failure, regression_passes
            report['regression'] = evaluate_regression(
                engine, cm._abs_dir(gate['regression_dir']), names)
            if not regression_passes(report['regression'], gate):
                raise ValueError(regression_failure(report['regression'], gate))
            if store.fingerprint(path) != files:
                raise ValueError('验证期间候选文件变更，请重新审批')
            store.require_write()
        except Exception as exc:
            # A new competition lock must also stop publishing evaluation results.
            store.require_write()
            store.write(path / 'report.json', {**report, 'board_validation': 'failed', 'validation_error': str(exc)})
            print(f'板端验证不通过：{exc}', flush=True)
            return False
        report.update(board_validation='passed', validated_at=store.now(), force_consistency=bool(force))
        store.write(path / 'report.json', report)
        store.write(path / 'state.json', store.transition(
            state, 'validated', validated_files=files,
            validated_report_sha=store.digest(path / 'report.json')))
        print(f'板端验证通过，一致率 {consistency:.3f}，下一步：上线', flush=True)
        return True
