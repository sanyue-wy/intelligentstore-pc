"""Regression evaluation and candidate promotion guards with synthetic images."""
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

from tools import convert_model as cm, model_candidates as store, model_dataset


BOX_LABEL = '0 0.5 0.5 0.4 0.4\n'


def detection(name='cube', x1=30, y1=30, x2=70, y2=70):
    return SimpleNamespace(name=name, conf=0.99, x1=x1, y1=y1, x2=x2, y2=y2)


class RegressionEvaluationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dataset = self.root / 'regression'
        self.dataset.mkdir()
        self.names = ['cube', 'cone', 'cylinder']
        self.gate = cm.load_gate_cfg()
        lock = patch.object(store, 'COMPETITION_LOCK', self.root / 'absent-competition-lock')
        lock.start()
        self.addCleanup(lock.stop)

    def image(self, name, label=None, *, image_ok=True):
        path = self.dataset / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if image_ok:
            ok, data = cv2.imencode('.jpg', np.zeros((100, 100, 3), dtype=np.uint8))
            self.assertTrue(ok)
            path.write_bytes(data.tobytes())
        else:
            path.write_bytes(b'unreadable synthetic fixture')
        if label is not None:
            path.with_suffix('.txt').write_text(label, encoding='utf-8')
        return path

    def evaluate(self, predictions=None):
        rows = iter(predictions) if predictions is not None else None
        engine = SimpleNamespace(infer=lambda frame: next(rows) if rows is not None else [detection()])
        return model_dataset.evaluate_regression(engine, self.dataset, self.names)

    def test_box_metrics_include_precision_recall_and_localization(self):
        self.image('sample.jpg', BOX_LABEL)
        result = self.evaluate()
        self.assertEqual(result['status'], 'evaluated')
        self.assertEqual(result['box_images'], 1)
        for key in ('precision', 'recall', 'f1', 'mean_iou'):
            self.assertAlmostEqual(result[key], 1.0)

    def test_per_class_and_sample_evidence_uses_the_same_matches_as_aggregate(self):
        self.image('batch-a/01.jpg', BOX_LABEL + '1 0.15 0.15 0.1 0.1\n')
        self.image('batch-b/01.jpg', BOX_LABEL)
        self.image('batch-b/02.jpg', '')
        self.image('batch-b/03.jpg')
        self.image('batch-b/04.jpg', BOX_LABEL, image_ok=False)
        legacy = self.image('batch-b/05.jpg')
        store.write(legacy.with_suffix('.json'), {'targets': [{'shape': 'cylinder'}]})
        result = self.evaluate([[detection()], [detection('cone')], [detection()]])

        self.assertEqual(result['box_images'], 2)
        self.assertEqual(result['negative_images'], 1)
        self.assertEqual(result['images'], 3)
        self.assertEqual(result['class_only_images'], 1)
        self.assertEqual(result['skipped'], 2)
        self.assertEqual(result['per_class'], {
            'cube': {'box_images': 2, 'targets': 2, 'tp': 1, 'fp': 1, 'fn': 1},
            'cone': {'box_images': 1, 'targets': 1, 'tp': 0, 'fp': 1, 'fn': 1},
            'cylinder': {'box_images': 0, 'targets': 0, 'tp': 0, 'fp': 0, 'fn': 0},
        })
        self.assertEqual(result['missing_classes'], ['cylinder'])
        self.assertEqual(result['matched'], 1)
        self.assertEqual(result['false_positives'], 2)
        self.assertEqual(result['false_negatives'], 2)
        self.assertAlmostEqual(result['precision'], 1/3)
        self.assertAlmostEqual(result['recall'], 1/3)
        self.assertAlmostEqual(result['mean_iou'], 1.0)
        self.assertEqual(result['failed_samples'], [
            {'sample': 'batch-a/01.jpg', 'reason': 'detection_mismatch', 'fp': 0, 'fn': 1},
            {'sample': 'batch-b/01.jpg', 'reason': 'detection_mismatch', 'fp': 1, 'fn': 1},
            {'sample': 'batch-b/02.jpg', 'reason': 'detection_mismatch', 'fp': 1, 'fn': 0},
            {'sample': 'batch-b/03.jpg', 'reason': 'missing_labels'},
            {'sample': 'batch-b/04.jpg', 'reason': 'unreadable_image'},
            {'sample': 'batch-b/05.jpg', 'reason': 'class_only_labels'},
        ])

    def test_empty_label_files_cannot_count_toward_boxed_image_minimum(self):
        for i in range(self.gate['regression_min_images'] + 1):
            self.image(f'{i:03}.jpg', BOX_LABEL if i == 0 else '')
        result = self.evaluate([[detection()]] + [[]] * self.gate['regression_min_images'])
        self.assertEqual(result['box_images'], 1)
        self.assertEqual(result['negative_images'], self.gate['regression_min_images'])
        self.assertEqual(result['precision'], 1.0)
        self.assertEqual(result['recall'], 1.0)
        self.assertFalse(model_dataset.regression_passes(result, self.gate))

    def test_release_gate_defaults_and_threshold_boundaries(self):
        expected = {'regression_min_images': 20, 'regression_precision_min': 0.90,
                    'regression_recall_min': 0.90, 'regression_iou_min': 0.50}
        for cfg in (self.gate, cm.load_gate_cfg(self.root / 'missing-config.json')):
            self.assertEqual({key: cfg[key] for key in expected}, expected)
        result = {'status': 'evaluated', 'box_images': 20, 'precision': 0.90,
                  'recall': 0.90, 'mean_iou': 0.50}
        self.assertTrue(model_dataset.regression_passes(result, self.gate))
        for metric, bad in [('box_images', 19), ('precision', .89), ('recall', .89), ('mean_iou', .49)]:
            with self.subTest(metric=metric):
                self.assertFalse(model_dataset.regression_passes({**result, metric: bad}, self.gate))

    def test_promotion_rejects_invalid_regression_reports_before_backup_or_install(self):
        candidates = self.root / 'candidates'
        candidate = candidates / 'abcdef12'
        candidate.mkdir(parents=True)
        models = self.root / 'models'
        models.mkdir()
        classes_path = self.root / 'classes.json'
        proposed_path = candidate / 'classes.proposed.json'
        meta_path = candidate / 'meta.json'
        report_path = candidate / 'report.json'
        state_path = candidate / 'state.json'
        current_classes = {'classes': [{'id': 0, 'name': 'cube'}]}
        proposed_classes = {'classes': [{'id': 0, 'name': 'cube', 'shape_cn': 'cube',
                                           'height_mm': 30, 'thin_wall': False}]}
        store.write(classes_path, current_classes)
        store.write(proposed_path, proposed_classes)
        store.write(meta_path, {'names': ['cube']})
        (candidate / 'model.bin').write_bytes(b'candidate-bin')
        (candidate / 'model.onnx').write_bytes(b'candidate-onnx')
        (models / 'model.bin').write_bytes(b'active-bin')
        state = {
            'stage': 'validated',
            'approved_at': '2026-01-01T00:00:00+08:00',
            'approved_by': 'test',
            'approved_live_sha': store.digest(classes_path),
            'approved_sha': store.digest(proposed_path),
            'validated_files': store.fingerprint(candidate),
        }
        no_dataset = self.evaluate([])
        self.assertEqual(no_dataset['status'], 'no_dataset')
        self.assertEqual(no_dataset['missing_classes'], self.names)
        self.image('cube/legacy.jpg')
        class_only = self.evaluate([])
        self.assertEqual(class_only['status'], 'no_box_labels')
        self.assertEqual(class_only['class_only_images'], 1)
        self.image('sample-00.jpg', BOX_LABEL)
        too_few = self.evaluate()
        for i in range(1, self.gate['regression_min_images']):
            self.image(f'sample-{i:02}.jpg', BOX_LABEL)
        too_inaccurate = self.evaluate([[detection('cone')]] * self.gate['regression_min_images'])
        self.assertEqual(too_inaccurate['box_images'], self.gate['regression_min_images'])
        self.assertEqual(too_inaccurate['precision'], 0.0)
        passing = self.evaluate()
        self.assertTrue(model_dataset.regression_passes(passing, self.gate))
        legacy_passing = {key: value for key, value in passing.items() if key != 'schema_version'}

        with (patch.multiple(store, CANDIDATES=candidates, MODELS=models, CLASSES_JSON=classes_path),
              patch.object(store, 'production_lock', return_value=nullcontext()),
              patch.object(store, '_backup', side_effect=RuntimeError('backup boundary')) as backup,
              patch.object(store, '_install') as install):
            for regression, message in [('no_dataset', '缺少回归数据集'),
                                        (no_dataset, '缺少回归数据集'),
                                        (class_only, '带目标框的回归图片不足'),
                                        (too_few, '带目标框的回归图片不足'),
                                        (too_inaccurate, '回归精确率'),
                                        (legacy_passing, '请重新运行板端验证')]:
                with self.subTest(message=message, regression=regression):
                    store.write(report_path, {'board_validation': 'passed', 'regression': regression})
                    store.write(state_path, {**state, 'validated_report_sha': store.digest(report_path)})
                    with self.assertRaisesRegex(store.CandidateError, message):
                        store.promote_candidate(candidate, models_dir=models,
                                                classes_json=classes_path, force=True)
                    self.assertEqual((models / 'model.bin').read_bytes(), b'active-bin')
                    self.assertEqual(store.read(classes_path), current_classes)
            backup.assert_not_called()
            store.write(report_path, {'board_validation': 'passed', 'regression': passing})
            store.write(state_path, {**state, 'validated_report_sha': store.digest(report_path)})
            with self.assertRaisesRegex(RuntimeError, 'backup boundary'):
                store.promote_candidate(candidate, models_dir=models, classes_json=classes_path)
            backup.assert_called_once_with(models, classes_path)
            install.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
