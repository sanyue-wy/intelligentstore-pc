import unittest
from unittest.mock import Mock
import cv2
from vision.cameras.uvc import PhysicalCamera

def make_camera(actual, mode=1, ok=True):
    cam = PhysicalCamera.__new__(PhysicalCamera)
    cap = Mock()
    cap.set.return_value = ok
    cap.get.side_effect = lambda prop: mode if prop == cv2.CAP_PROP_AUTO_EXPOSURE else actual
    cam._cap = cap
    return cam

class ExposureReadbackTest(unittest.TestCase):
    def test_matched_and_clamped(self):
        cam = make_camera(78)
        self.assertTrue(cam.set_exposure(7800))
        self.assertEqual(cam.get_exposure_us(), 7800)
        self.assertFalse(cam.set_exposure(1000))
        self.assertFalse(make_camera(78, mode=3).set_exposure(7800))
        self.assertFalse(make_camera(78, ok=False).set_exposure(7800))