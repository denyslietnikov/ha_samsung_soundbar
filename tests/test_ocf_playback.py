"""Only hardware-confirmed native Roon enums may refine media presentation."""

import importlib.util
from pathlib import Path
from unittest import TestCase


class TestPlaybackProjection(TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / (
            "custom_components/samsung_soundbar/ocf_playback.py"
        )
        self.assertTrue(path.is_file(), "playback projector is missing")
        spec = importlib.util.spec_from_file_location("pure_ocf_playback", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def test_only_exact_confirmed_statuses_without_position_or_private_fields(self):
        for status, expected in (("PLAYING", "playing"), ("PAUSED", "paused")):
            self.assertEqual(
                self.module.project_playback_state(
                    {"x.com.samsung.networkaudio.status": status, "position": 573}
                ),
                {"media_playback_state": expected},
            )

    def test_unknown_malformed_or_ambiguous_status_does_not_invent_state(self):
        for status in (None, False, 1, [], {}, "STOPPED", "playing", "PAUSE", ""):
            self.assertEqual(
                self.module.project_playback_state(
                    {"x.com.samsung.networkaudio.status": status}
                ),
                {},
            )
        for payload in (None, [], True, "PLAYING", {"status": "PLAYING"}):
            self.assertEqual(self.module.project_playback_state(payload), {})
