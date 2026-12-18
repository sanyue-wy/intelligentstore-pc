"""Synthetic-only offline tests; never open hardware or emit real calibration."""
import copy
import hashlib
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import cv2
import numpy as np

from vision.white_reference import DEFAULT_SETTINGS, WhiteReferenceMap, validate_settings


def settings(**updates):
    result = dict(rows=4, cols=4, frames=5, strength=1.0)
    result.update(updates)
    return validate_settings(result)


def frames_for(image, count=5):
    return [image.copy() for _ in range(count)]


def corners_for(image, margin=0):
    h, w = image.shape[:2]
    return [[margin, margin], [w - 1 - margin, margin],
            [w - 1 - margin, h - 1 - margin], [margin, h - 1 - margin]]


def uniform(value=200, h=160, w=160):
    return np.full((h, w, 3), value, dtype=np.uint8)


def gradient(h=192, w=240):
    # Additive achromatic shading plus a channel cast: both must be corrected.
    x = np.linspace(-1, 1, w)[None, :]
    y = np.linspace(-1, 1, h)[:, None]
    light = np.ones((h, w)) * 200 + 14 * x + 8 * y
    return np.stack([light + 3 * y, light - 2 * x, light + 7 * x], axis=2).astype(np.uint8)


def reseal(payload):
    # Recompute a public checksum to ensure semantic validation is not replaced
    # with a checksum-only "security" check. This is not a signature.
    raw = json.dumps({k: v for k, v in payload.items() if k != 'id'},
                     sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
    payload['id'] = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    return payload


class SettingsTests(unittest.TestCase):
    def test_defaults_and_independent_copy(self):
        got = validate_settings({})
        self.assertEqual(got, DEFAULT_SETTINGS)
        got['rows'] = 2
        self.assertEqual(DEFAULT_SETTINGS['rows'], 8)

    def test_bad_types_nonfinite_and_ranges(self):
        bad = [None, [], 'x', {'typo': 1}, {'enabled': 1}, {'path': ''},
               {'path': 'a\x00b'}, {'path': 3}, {'rows': True}, {'cols': 1},
               {'rows': 33}, {'rows': 4.0}, {'frames': 2}, {'frames': 61},
               {'strength': float('nan')}, {'strength': float('inf')},
               {'strength': True}, {'strength': -0.1}, {'strength': 1.01},
               {'s_max': 256}, {'v_min': 245}, {'v_min': 200, 'v_max': 199},
               {'min_pixels': 0}, {'min_pixels': 5000}, {'min_fraction': 0},
               {'min_valid_fraction': 1.1}, {'gain_min': 1.01}, {'gain_min': 0.49},
               {'gain_max': 0.99}, {'gain_max': 2.01}, {'min_frame_fraction': 0.49},
               {'max_temporal_cv': 0}, {'rows': 32, 'cols': 32, 'min_pixels': 1000},
               {'rows': 10 ** 1000}, {'min_pixels': np.bool_(True)}]
        for item in bad:
            with self.subTest(item=repr(item)[:120]):
                # None is the explicitly supported default.
                if item is None:
                    self.assertEqual(validate_settings(item), DEFAULT_SETTINGS)
                else:
                    with self.assertRaises(ValueError):
                        validate_settings(item)

    def test_numpy_numeric_settings_normalized(self):
        got = settings(rows=np.int64(4), strength=np.float64(0.6))
        self.assertIs(type(got['rows']), int)
        self.assertIs(type(got['strength']), float)
        json.dumps(got, allow_nan=False)


class CalibrationTests(unittest.TestCase):
    def build(self, image=None, cfg=None, corners=None, context=None, frames=None):
        if image is None:
            image = uniform()
        if cfg is None:
            cfg = settings()
        if corners is None:
            corners = corners_for(image)
        if context is None:
            context = {'camera': 'synthetic', 'intrinsics': [1.0, 2.0], 'undistorted': True}
        if frames is None:
            frames = frames_for(image, cfg['frames'])
        return WhiteReferenceMap.build(frames, corners, cfg, context)

    def test_uniform_identity_no_input_mutation(self):
        image = uniform()
        initial = image.copy()
        m = self.build(image)
        result = m.apply(image)
        self.assertIsNot(result, image)
        np.testing.assert_array_equal(result, initial)
        np.testing.assert_array_equal(image, initial)
        self.assertEqual(m.summary()['valid_cells'], 16)
        self.assertEqual(m.summary()['target_bgr'], [200, 200, 200])
        np.testing.assert_array_equal(m.apply(image[19:20, 21:22], origin=(21, 19)), image[19:20, 21:22])

    def test_strength_zero_and_gain_one_strict_identity(self):
        image = gradient()
        m = self.build(image)
        for out in [m.apply(image, strength=0), m.apply(image, gain_min=1, gain_max=1)]:
            np.testing.assert_array_equal(out, image)
            self.assertIsNot(out, image)

    def test_known_gradient_corrects_luminance_and_color(self):
        image = gradient()
        m = self.build(image, settings(rows=8, cols=8))
        corrected = m.apply(image, gain_min=0.5, gain_max=2)
        source_error = float(np.std(image.astype(float), axis=(0, 1)).mean())
        target_error = float(np.std(corrected.astype(float), axis=(0, 1)).mean())
        self.assertLess(target_error, source_error * 0.25)
        self.assertLess(float(np.std(corrected[20:-20, 20:-20].mean(axis=2))), 1.1)
        # Different corner brightnesses converge to ONE common target.
        self.assertLess(float(np.abs(corrected[20, 20].astype(float) - corrected[-21, -21]).max()), 3)

    def test_strength_monotonic_and_bounded(self):
        image = gradient()
        m = self.build(image)
        half = m.apply(image, strength=0.5, gain_min=0.9, gain_max=1.1)
        full = m.apply(image, strength=1, gain_min=0.9, gain_max=1.1)
        self.assertLessEqual(float(np.abs(half.astype(float) - image).mean()),
                             float(np.abs(full.astype(float) - image).mean()))
        self.assertTrue((full.astype(float) >= np.rint(image.astype(float) * 0.9)).all())
        self.assertTrue((full.astype(float) <= np.rint(image.astype(float) * 1.1)).all())

    def test_cell_boundary_continuity(self):
        m = self.build(gradient(), settings(rows=8, cols=8))
        out = m.apply(uniform(100, 192, 240), gain_min=0.5, gain_max=2)
        # Smooth grid gradients have no step at a cell boundary.
        self.assertLessEqual(int(np.abs(np.diff(out.astype(int), axis=1)).max()), 1)
        self.assertLessEqual(int(np.abs(np.diff(out.astype(int), axis=0)).max()), 1)

    def test_full_image_and_crops_match_perspective(self):
        image = gradient(192, 240)
        corners = [[15, 21], [211, 10], [225, 173], [28, 181]]
        m = self.build(image, settings(rows=6, cols=7), corners)
        full = m.apply(image)
        for left, top, right, bottom in [(0, 0, 31, 33), (23, 47, 129, 158),
                                        (100, 80, 240, 192), (0, 125, 240, 192)]:
            with self.subTest(crop=(left, top, right, bottom)):
                cropped = m.apply(image[top:bottom, left:right], origin=(left, top))
                np.testing.assert_array_equal(cropped, full[top:bottom, left:right])

    def test_outside_tray_byte_identical(self):
        image = gradient()
        m = self.build(image, corners=[[30, 30], [208, 15], [215, 169], [35, 174]])
        corrected = m.apply(image)
        # Conservative strips strictly outside the polygon.
        np.testing.assert_array_equal(corrected[:10], image[:10])
        np.testing.assert_array_equal(corrected[180:], image[180:])
        np.testing.assert_array_equal(corrected[:, :20], image[:, :20])
        np.testing.assert_array_equal(corrected[:, 225:], image[:, 225:])
        self.assertGreater(int(np.abs(corrected.astype(int) - image).sum()), 0)

    def test_fractional_corner_exterior_stays_identical(self):
        image = gradient()
        q = [[0.000001, 0], [238, 0], [238, 190], [0.000001, 190]]
        m = self.build(image, corners=q)
        result = m.apply(image)
        # Inverse homography tolerance must not accidentally include x=0.
        np.testing.assert_array_equal(result[:, 0], image[:, 0])
        np.testing.assert_array_equal(result[:, 239], image[:, 239])

    def test_invalid_cell_unit_fallback_and_mask(self):
        image = uniform()
        image[:40, :40] = 0
        m = self.build(image)
        summary = m.summary()
        self.assertFalse(summary['valid_mask'][0][0])
        self.assertEqual(summary['valid_cells'], 15)
        self.assertEqual(summary['fallback_cells'], 1)
        self.assertEqual(summary['gains'][0][0], [1, 1, 1])
        result = m.apply(uniform(100))
        np.testing.assert_array_equal(result[:20, :20], 100)
        self.assertTrue(np.isfinite(result).all())

    def test_all_invalid_dark_overexposed_or_colored(self):
        for value in [0, 100, 149, 246, 255, [0, 200, 200], [200, 0, 200]]:
            image = np.empty((160, 160, 3), dtype=np.uint8)
            image[:] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.build(image)

    def test_widespread_contamination_is_rejected(self):
        image = uniform()
        image[:100] = [0, 0, 230]
        with self.assertRaises(ValueError):
            self.build(image)

    def test_robust_to_minority_outliers(self):
        image = uniform()
        frames = frames_for(image)
        frames[0][:] = [10, 10, 255]
        # One rejected exposure does not pollute the reference or count as white.
        m = self.build(image, frames=frames)
        self.assertEqual(m.summary()['cells'][0][0]['bgr'], [200, 200, 200])
        self.assertEqual(m.summary()['cells'][0][0]['valid_frames'], 4)

    def test_relaxed_frame_gate_does_not_include_rejected_samples(self):
        cfg = settings(frames=4, min_frame_fraction=0.5)
        frames = [uniform(), uniform(), uniform(0), uniform(0)]
        m = self.build(cfg=cfg, frames=frames)
        self.assertEqual(m.summary()['cells'][0][0]['bgr'], [200, 200, 200])
        self.assertEqual(m.summary()['cells'][0][0]['valid_frames'], 2)

    def test_spatial_samples_do_not_multiply_by_frame_count(self):
        image = uniform()
        with self.assertRaises(ValueError):
            self.build(image, settings(rows=2, cols=2), [[0, 0], [9, 0], [9, 9], [0, 9]])
        # 25 source pixels per cell times 5 frames must NOT satisfy min_pixels=40.

    def test_white_fraction_counts_distinct_pixels(self):
        image = np.zeros((160, 160, 3), dtype=np.uint8)
        image[::4, ::4] = 200
        with self.assertRaises(ValueError):
            self.build(image)

    def test_frame_count_shape_dtype_rejected(self):
        image = uniform()
        invalid = [[], frames_for(image, 4), frames_for(image, 6),
                   [image] * 4 + [uniform(h=159)],
                   [image.astype(float)] * 5,
                   [np.full((160, 160, 3), float('nan'))] * 5,
                   [np.full((160, 160, 3), float('inf'))] * 5,
                   [image[:, :, 0]] * 5, [image[:, :, :2]] * 5, 'not frames']
        for item in invalid:
            with self.subTest(shape=type(item).__name__), self.assertRaises(ValueError):
                self.build(image, frames=item)

    def test_temporal_flicker_rejected(self):
        image = uniform()
        frames = [uniform(v) for v in (160, 180, 200, 220, 240)]
        with self.assertRaisesRegex(ValueError, 'valid white cells'):
            self.build(image, frames=frames)

    def test_inconsistent_white_pixel_positions_rejected(self):
        frames = []
        for i in range(5):
            image = uniform()
            image[i::5] = [0, 0, 240]
            frames.append(image)
        with self.assertRaises(ValueError):
            self.build(cfg=settings(min_frame_fraction=1), frames=frames)

    def test_partial_frame_populations_rejected(self):
        frames = frames_for(uniform())
        frames[0][:] = 0
        frames[1][:] = 0
        with self.assertRaises(ValueError):
            self.build(frames=frames)

    def test_invalid_geometry(self):
        bad = [[], [[0, 0]] * 4,
               [[0, 0], [159, 159], [159, 0], [0, 159]],
               [[0, 0], [0, 159], [159, 159], [159, 0]],
               [[0, 0], [159, 0], [10, 10], [0, 159]],
               [[0, 0], [159, 0], [100, 0], [0, 0]],
               [[0, 0], [160, 0], [159, 159], [0, 159]],
               [[-1, 0], [159, 0], [159, 159], [0, 159]],
               [[0, 0], [float('nan'), 0], [159, 159], [0, 159]],
               [[0, 0], [float('inf'), 0], [159, 159], [0, 159]],
               [[False, 0], [159, 0], [159, 159], [0, 159]],
               [[0, 0], [1, 0], [1, 1], [0, 1]]]
        for corners in bad:
            with self.subTest(corners=corners), self.assertRaises(ValueError):
                self.build(corners=corners)

    def test_context_requires_bounded_strict_json(self):
        cyclic = {}
        cyclic['self'] = cyclic
        for context in [[], {'x': float('nan')}, {'x': float('inf')}, {1: 2},
                        {'x': object()}, {'x': (1, 2)}, {'x': 'a' * 70000}, cyclic]:
            with self.subTest(context_type=type(context).__name__), self.assertRaises(ValueError):
                self.build(context=context)

    def test_apply_invalid_arguments(self):
        m = self.build()
        for kwargs in [{'origin': (-1, 0)}, {'origin': (1, 1)}, {'origin': (0.1, 0)},
                       {'origin': (True, 0)}, {'origin': (0,)}, {'strength': True},
                       {'strength': float('nan')}, {'strength': float('inf')},
                       {'gain_min': 0.4}, {'gain_max': 2.1}, {'gain_min': 1.1}]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                m.apply(uniform(), **kwargs)
        for image in [uniform().astype(float), np.zeros((10, 10)), np.zeros((0, 10, 3), np.uint8)]:
            with self.assertRaises(ValueError):
                m.apply(image)

    def test_compatible_identity_and_build_parameters(self):
        image = uniform()
        corners = corners_for(image)
        context = {'camera': 'synthetic', 'intrinsics': [1.0, 2.0], 'undistorted': True}
        cfg = settings()
        m = self.build(image, cfg, corners, context)
        self.assertTrue(m.compatible(image.shape, corners, context, cfg))
        self.assertTrue(m.compatible(image.shape[:2], corners, context))
        for key, value in [('enabled', True), ('path', '/inert/config/path'), ('strength', 0.1),
                           ('gain_min', 0.9), ('gain_max', 1.1)]:
            altered = dict(cfg, **{key: value})
            self.assertTrue(m.compatible(image.shape, corners, context, altered), key)
        for key, value in [('rows', 5), ('cols', 5), ('frames', 6), ('s_max', 71),
                           ('v_min', 151), ('v_max', 244), ('min_pixels', 41),
                           ('min_fraction', 0.3), ('min_valid_fraction', 0.8),
                           ('min_frame_fraction', 0.9), ('max_temporal_cv', 0.05)]:
            altered = dict(cfg, **{key: value})
            self.assertFalse(m.compatible(image.shape, corners, context, altered), key)
        self.assertFalse(m.compatible([159, 160, 3], corners, context))
        altered = copy.deepcopy(corners)
        altered[0][0] += 1
        self.assertFalse(m.compatible(image.shape, altered, context))
        self.assertFalse(m.compatible(image.shape, corners, dict(context, camera='different')))
        self.assertFalse(m.compatible(image.shape, corners, dict(context, undistorted=False)))
        self.assertFalse(m.compatible(image.shape, corners, {'bad': float('nan')}))
        self.assertFalse(m.compatible(image.shape, corners, context, {'rows': True}))

    def test_summary_is_json_safe_and_cannot_mutate_map(self):
        m = self.build()
        out = m.summary()
        json.dumps(out, allow_nan=False)
        self.assertEqual(len(out['id']), 64)
        self.assertEqual(out['image_shape'], [160, 160, 3])
        self.assertEqual(out['frames'], 5)
        self.assertEqual(out['cells'][0][0]['white_pixels'], 1600)
        self.assertEqual(out['cells'][0][0]['spatial_pixels'], 1600)
        self.assertEqual(out['cells'][0][0]['temporal_cv'], 0)
        out['cells'][0][0]['bgr'][0] = -100
        out['settings']['rows'] = 99
        out['gains'][0][0][0] = 99
        self.assertEqual(m.summary()['cells'][0][0]['bgr'], [200, 200, 200])
        np.testing.assert_array_equal(m.apply(uniform()), uniform())

    def test_deterministic_identity(self):
        one, two = self.build(), self.build()
        self.assertEqual(one.summary()['id'], two.summary()['id'])

    def test_cpu_and_memory_budget_synthetic_camera(self):
        image = gradient(480, 640)
        start = time.perf_counter()
        m = self.build(image, settings(rows=8, cols=8))
        built = time.perf_counter() - start
        start = time.perf_counter()
        result = m.apply(image)
        applied = time.perf_counter() - start
        self.assertEqual(result.shape, image.shape)
        self.assertLess(built, 30, f'build unexpectedly slow: {built:.3f}s')
        self.assertLess(applied, 10, f'apply unexpectedly slow: {applied:.3f}s')
        self.assertLessEqual(sum(c['sampled_pixels'] for row in m.summary()['cells'] for c in row), 262144)
        self.assertTrue(all(c['sampled_pixels'] <= 4096 for row in m.summary()['cells'] for c in row))

    def test_capture_resource_limit_rejected_before_sampling(self):
        image = np.broadcast_to(np.uint8(200), (2048, 2048, 3))
        with self.assertRaisesRegex(ValueError, 'frame byte budget'):
            self.build(image, settings(frames=60), frames=[image] * 60)


class PersistenceTests(unittest.TestCase):
    build = CalibrationTests.build


def _save_load_roundtrip(self):
    image = gradient()
    m = self.build(image)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'map.json')
        m.save(path)
        restored = WhiteReferenceMap.load(path)
        self.assertEqual(restored.summary(), m.summary())
        np.testing.assert_array_equal(restored.apply(image), m.apply(image))
        self.assertEqual(os.listdir(tmp), ['map.json'])


def _failed_save_preserves_old_file(self):
    m = self.build()
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'map.json')
        m.save(path)
        with open(path, 'rb') as stream:
            original = stream.read()
        for target in ['vision.white_reference.os.replace', 'vision.white_reference.os.fsync']:
            with mock.patch(target, side_effect=OSError('synthetic failure')):
                with self.assertRaises(OSError):
                    self.build(gradient()).save(path)
            with open(path, 'rb') as stream:
                self.assertEqual(stream.read(), original)
            self.assertEqual(os.listdir(tmp), ['map.json'])
            self.assertEqual(WhiteReferenceMap.load(path).summary()['id'], m.summary()['id'])


def _reject_malicious_schema_and_metadata(self):
    m = self.build()
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'map.json')
        m.save(path)
        with open(path, 'r', encoding='utf-8') as stream:
            original = json.load(stream)
        def mutate(key, value):
            data = copy.deepcopy(original)
            data[key] = value
            return data
        invalid = [mutate('version', True), mutate('version', 999), mutate('schema', 'other'),
                   mutate('algorithm', 'other'), mutate('image_shape', [160, 160, 4]),
                   mutate('context', {'bad': float('inf')}), mutate('gains', []),
                   mutate('gains', [[[True] * 3] * 4] * 4), mutate('valid_mask', [[1] * 4] * 4),
                   mutate('corners', [[0, 0]] * 4), mutate('frames', 9),
                   mutate('valid_cells', 1), mutate('total_cells', 1),
                   mutate('valid_fraction', 0.5), mutate('target_bgr', [100, 100, 100]),
                   mutate('id', 'a' * 64), mutate('settings', {'rows': 4})]
        for field, value in [('white_pixels', 5000), ('white_fraction', 0.3),
                             ('sampled_pixels', 0), ('spatial_pixels', True), ('spatial_pixels', 1700),
                             ('valid_frames', 6), ('temporal_cv', None), ('temporal_cv', -1),
                             ('bgr', [0, 0, 0]), ('bgr', None), ('hsv', [180, 0, 200]),
                             ('hsv', [0, 100, 200]), ('hsv', [0, 0, 249]),
                             ('valid', False), ('reason', 'synthetic_lie')]:
            data = copy.deepcopy(original)
            data['cells'][0][0][field] = value
            invalid.append(data)
        data = copy.deepcopy(original)
        data['gains'][0][0][0] = 1.1
        invalid.append(data)
        data = copy.deepcopy(original)
        data['gains'][0][0][0] = 999
        invalid.append(data)
        data = copy.deepcopy(original)
        data['extra'] = 'not allowed'
        invalid.append(data)
        for index, data in enumerate(invalid):
            # Semantically invalid files are also rejected with a fresh hash.
            try:
                if data.get('id') == original['id']:
                    reseal(data)
            except ValueError:
                pass
            with open(path, 'w', encoding='utf-8') as stream:
                json.dump(data, stream)
            with self.subTest(index=index), self.assertRaises(ValueError):
                WhiteReferenceMap.load(path)


def _reject_invalid_json_and_oversize(self):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'bad.json')
        for text in ['{', '[]', 'null', '{"x":NaN}', '{"x":Infinity}',
                     '{"schema":"one","schema":"two"}', '[[' * 2000 + ']]' * 2000]:
            with open(path, 'w', encoding='utf-8') as stream:
                stream.write(text)
            with self.subTest(text=text[:30]), self.assertRaises(ValueError):
                WhiteReferenceMap.load(path)
        with open(path, 'wb') as stream:
            stream.write(b'\xff\xfe\x00')
        with self.assertRaises(ValueError):
            WhiteReferenceMap.load(path)
        with open(path, 'wb') as stream:
            stream.write(b' ' * (4 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, 'file size budget'):
            WhiteReferenceMap.load(path)


PersistenceTests.test_save_load_roundtrip = _save_load_roundtrip
PersistenceTests.test_failed_save_preserves_old_file = _failed_save_preserves_old_file
PersistenceTests.test_reject_malicious_schema_and_metadata = _reject_malicious_schema_and_metadata
PersistenceTests.test_reject_invalid_json_and_oversize = _reject_invalid_json_and_oversize

if __name__ == '__main__':
    unittest.main()
