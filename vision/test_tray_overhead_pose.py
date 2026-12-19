import unittest
import numpy as np
from vision import tray

class TestOverheadPose(unittest.TestCase):
    def test_projection_against_pinhole_model(self):
        for angle in (0.0, 5.0):
            with self.subTest(angle=angle):
                a = np.deg2rad(angle)
                rx = np.array([[1., 0., 0.], [0., np.cos(a), -np.sin(a)], [0., np.sin(a), np.cos(a)]])
                r = rx @ np.diag([1., -1., -1.])
                camera = np.array([80., 70., 200.])
                k = np.array([[500., 0., 320.], [0., 500., 240.], [0., 0., 1.]])
                p = k @ np.column_stack((r, -r @ camera))
                z0 = 10.
                g = p[:, [0, 1, 3]].copy()
                g[:, 2] += z0 * p[:, 2]
                g /= g[2, 2]
                pose = tray.estimate_pose(g, (320., 240.), (640, 480), focal=500., z0=z0)
                self.assertTrue(pose["ok"], pose.get("msg"))
                self.assertAlmostEqual(pose["height_mm"], 200., places=1)
                self.assertAlmostEqual(pose["tilt_deg"], angle, places=1)
                for height in (0., 10., 30.):
                    h = tray.height_homography(pose, height)
                    for xy in ((10., 20.), (80., 70.), (120., 130.)):
                        predicted = h @ np.array([*xy, 1.])
                        expected = p @ np.array([*xy, height, 1.])
                        np.testing.assert_allclose(predicted[:2] / predicted[2], expected[:2] / expected[2], atol=1e-7)
                        