"""Regression and hard-case captures, with YOLO labels and named sidecars."""
import base64
from collections import Counter
from pathlib import Path
import uuid

import cv2

from tools import convert_model as cm, model_candidates as store


# Version 2 counts only images with annotated objects toward box_images.
REGRESSION_SCHEMA_VERSION = 2


def dataset_dir(kind):
    if kind not in ('regression', 'hard_cases'):
        raise store.CandidateError(400, '数据集类型无效')
    return Path(cm._abs_dir(cm.load_gate_cfg()[kind + '_dir']))


def images(directory):
    return [Path(p) for p in cm.list_images(str(directory)) if '_latest' not in Path(p).parts]


def recordings():
    paths = {p for d in cm.default_image_dirs()[1:] for p in images(d)}
    return sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True)[:30]


def targets(path, names=()):
    sidecar = path.with_suffix('.json')
    labels = path.with_suffix('.txt')
    if sidecar.is_file():
        doc = store.read(sidecar)
        if isinstance(doc.get('classes'), list):
            names = doc['classes']
        elif 'targets' in doc:
            return [{'name': row.get('model_class') or row.get('class_name') or row.get('shape')
                     or row.get('label', '')} for row in doc['targets']]
    if not labels.is_file():
        return [{'name': path.parent.name}] if path.parent.name in names else None
    rows = []
    for line in labels.read_text(encoding='utf-8').splitlines():
        cid, *box = line.split()
        i = int(cid)
        if not 0 <= i < len(names):
            raise ValueError(f'{labels.name} 的类别 ID 超出范围')
        coordinates = [float(value) for value in box]
        check_box(coordinates)
        rows.append({'name': names[i], 'box': coordinates})
    return rows


def check_box(box):
    if (not isinstance(box, list) or len(box) != 4
            or any(type(x) not in (int, float) or not 0 <= x <= 1 for x in box)):
        raise store.CandidateError(400, 'YOLO 框必须为 4 个 0–1 范围内的数字')
    x, y, w, h = box
    if not (0 < w and 0 < h and w / 2 - 1e-6 <= x <= 1 - w / 2 + 1e-6
            and h / 2 - 1e-6 <= y <= 1 - h / 2 + 1e-6):
        raise store.CandidateError(400, 'YOLO 框位置或尺寸无效')


def detection_rows(frame, detections):
    height, width = frame.shape[:2]
    rows = []
    for d in detections:
        x1, x2 = max(0, d.x1) / width, min(width, d.x2) / width
        y1, y2 = max(0, d.y1) / height, min(height, d.y2) / height
        if x2 > x1 and y2 > y1:
            rows.append({'name': d.name, 'conf': float(d.conf),
                         'box': [float(v) for v in ((x1+x2)/2, (y1+y2)/2, x2-x1, y2-y1)]})
    return rows


def box_iou(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    w = max(0, min(ax+aw/2, bx+bw/2) - max(ax-aw/2, bx-bw/2))
    h = max(0, min(ay+ah/2, by+bh/2) - max(ay-ah/2, by-bh/2))
    return w*h / (aw*ah + bw*bh - w*h)


def compare(expected, detected, iou_threshold=0.5):
    """Match labeled boxes once each by IoU, or compare names for legacy labels."""
    if not expected or 'box' not in expected[0]:
        old = Counter(r['name'] for r in expected)
        new = Counter(r['name'] for r in detected)
        return sum((old & new).values()), old == new
    matches = sorted(((box_iou(a['box'], b['box']), i, j) for i, a in enumerate(expected)
                      for j, b in enumerate(detected)), reverse=True)
    used_old, used_new = set(), set()
    hit = 0
    for iou, i, j in matches:
        if iou < iou_threshold:
            break
        if i not in used_old and j not in used_new:
            used_old.add(i)
            used_new.add(j)
            hit += expected[i]['name'] == detected[j]['name']
    return hit, hit == len(expected) == len(detected)


def evaluate_regression(engine, directory, names, iou_threshold=0.5):
    """Score class and box detections against labeled regression images."""
    directory = Path(directory)
    names = tuple(names)
    files = images(directory)
    per_class = {}

    def counts(name):
        return per_class.setdefault(name, {'box_images': 0, 'targets': 0, 'tp': 0, 'fp': 0, 'fn': 0})

    for name in names:
        counts(name)
    failed_samples = []
    result = {'schema_version': REGRESSION_SCHEMA_VERSION,
              'status': 'no_dataset' if not files else 'no_box_labels',
              'images': 0, 'labeled_images': 0, 'box_images': 0, 'negative_images': 0,
              'class_only_images': 0, 'skipped': 0, 'matched': 0,
              'false_positives': 0, 'false_negatives': 0,
              'precision': None, 'recall': None, 'f1': None, 'mean_iou': None,
              'per_class': per_class, 'missing_classes': list(names),
              'failed_samples': failed_samples}
    true_positives = false_positives = false_negatives = 0
    iou_total = 0.0
    for path in files:
        store.require_write()
        sample = path.relative_to(directory).as_posix()
        expected = targets(path, names)
        frame = cv2.imread(str(path))
        if expected is None or frame is None:
            result['skipped'] += 1
            reason = 'unreadable_image' if frame is None else 'missing_labels'
            failed_samples.append({'sample': sample, 'reason': reason})
            continue
        result['labeled_images'] += 1
        if not all('box' in row for row in expected):
            result['class_only_images'] += 1
            failed_samples.append({'sample': sample, 'reason': 'class_only_labels'})
            continue

        # Empty annotation files are negative samples. Their detections count as
        # false positives, but the samples cannot satisfy the boxed-image minimum.
        result['box_images' if expected else 'negative_images'] += 1
        for name, sample_targets in Counter(row['name'] for row in expected).items():
            stats = counts(name)
            stats['box_images'] += 1
            stats['targets'] += sample_targets
            stats['fn'] += sample_targets
        detected = detection_rows(frame, engine.infer(frame))
        for row in detected:
            counts(row['name'])['fp'] += 1
        pairs = sorted(
            ((box_iou(old['box'], new['box']), i, j)
             for i, old in enumerate(expected)
             for j, new in enumerate(detected)),
            reverse=True)
        used_expected, used_detected = set(), set()
        image_hits = 0
        for iou, i, j in pairs:
            if iou < iou_threshold:
                break
            if i in used_expected or j in used_detected:
                continue
            used_expected.add(i)
            used_detected.add(j)
            if expected[i]['name'] == detected[j]['name']:
                image_hits += 1
                iou_total += iou
                stats = per_class[expected[i]['name']]
                stats['tp'] += 1
                stats['fp'] -= 1
                stats['fn'] -= 1

        fp = len(detected) - image_hits
        fn = len(expected) - image_hits
        true_positives += image_hits
        false_positives += fp
        false_negatives += fn
        if fp or fn:
            failed_samples.append({'sample': sample, 'reason': 'detection_mismatch', 'fp': fp, 'fn': fn})

    scored_images = result['box_images'] + result['negative_images']
    result.update(matched=true_positives,
                  false_positives=false_positives,
                  false_negatives=false_negatives,
                  images=scored_images,
                  missing_classes=[name for name in names if not per_class[name]['targets']])
    if result['box_images']:
        precision_denominator = true_positives + false_positives
        recall_denominator = true_positives + false_negatives
        precision = true_positives / precision_denominator if precision_denominator else 1.0
        recall = true_positives / recall_denominator if recall_denominator else 1.0
        result.update(status='evaluated', precision=precision, recall=recall,
                      f1=(2 * precision * recall / (precision + recall)
                          if precision + recall else 0.0),
                      mean_iou=iou_total / true_positives if true_positives else 0.0)
    return result


def regression_passes(result, gate):
    if not isinstance(result, dict) or result.get('status') != 'evaluated':
        return False
    return (result.get('box_images', 0) >= gate['regression_min_images']
            and result.get('precision') is not None
            and result['precision'] >= gate['regression_precision_min']
            and result.get('recall') is not None
            and result['recall'] >= gate['regression_recall_min']
            and result.get('mean_iou') is not None
            and result['mean_iou'] >= gate['regression_iou_min'])


def regression_failure(result, gate):
    if not isinstance(result, dict) or result.get('status') == 'no_dataset':
        return '缺少回归数据集，不能通过候选模型验收'
    if result.get('box_images', 0) < gate['regression_min_images']:
        return (f"带目标框的回归图片不足 {gate['regression_min_images']} 张 "
                f"(当前 {result.get('box_images', 0)} 张)")
    if result.get('precision') is None or result.get('recall') is None:
        return '回归集没有可计分的目标框标注'
    if result['precision'] < gate['regression_precision_min']:
        return (f"回归精确率 {result['precision']:.3f} "
                f"低于门槛 {gate['regression_precision_min']:.3f}")
    if result['recall'] < gate['regression_recall_min']:
        return (f"回归召回率 {result['recall']:.3f} "
                f"低于门槛 {gate['regression_recall_min']:.3f}")
    if result['mean_iou'] < gate['regression_iou_min']:
        return (f"回归平均 IoU {result['mean_iou']:.3f} "
                f"低于门槛 {gate['regression_iou_min']:.3f}")
    return '回归数据未满足验收门槛'


def stats():
    result = {}
    live_names = [r.get('name', '') for r in store.live_classes()['classes']]
    for kind in ('regression', 'hard_cases'):
        folder = dataset_dir(kind)
        files = images(folder)
        counts = Counter()
        for path in files:
            try:
                entries = targets(path, live_names)
            except (ValueError, OSError, store.CandidateError):
                continue
            counts.update({r['name'] for r in entries or [] if r['name']})
        result[kind] = {'images': len(files), 'coverage': dict(counts)}
    return result


def preview(frame, engine):
    if frame is None:
        raise store.CandidateError(409, '当前没有可用图像')
    if engine is None or not engine.is_ready:
        raise store.CandidateError(409, '现役检测模型不可用')
    ok, encoded = cv2.imencode('.jpg', frame)
    if not ok:
        raise store.CandidateError(500, '图像编码失败')
    jpg = encoded.tobytes()
    return jpg, {'image': base64.b64encode(jpg).decode('ascii'),
                 'names': list(engine.class_names), 'targets': detection_rows(frame, engine.infer(frame))}


def save(kind, jpg, names, detected, labels):
    if not isinstance(labels, list) or len(labels) != len(detected):
        raise store.CandidateError(400, '请逐个确认检测目标的类别')
    if any(not isinstance(name, str) or name not in names for name in labels):
        raise store.CandidateError(400, '标注类别不在现役模型中')
    folder = dataset_dir(kind)
    stem = store.dt.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
    path = folder / (stem + '.jpg')
    with store.mutation():
        folder.mkdir(parents=True, exist_ok=True)
        txt, meta = path.with_suffix('.txt'), path.with_suffix('.json')
        try:
            lines = [' '.join([str(names.index(label)), *(f'{v:.8f}' for v in row['box'])])
                     for label, row in zip(labels, detected)]
            txt.write_text(''.join(line + '\n' for line in lines), encoding='utf-8')
            store.write(meta, {'classes': names})
            store.require_write()
            path.write_bytes(jpg)
        except BaseException:
            for p in (path, txt, meta):
                p.unlink(missing_ok=True)
            raise
    return path.name
