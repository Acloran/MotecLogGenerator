import tempfile
import unittest
from pathlib import Path

from track_cuts import build_track_cut_config, load_track_cut_config, parse_track_cut_config, save_track_cut_config


class TrackCutConfigTests(unittest.TestCase):
    def test_build_and_parse_track_cut_round_trip(self):
        config = build_track_cut_config(
            (1.0, 2.0, 3.0, 4.0),
            [(5.0, 6.0, 7.0, 8.0)],
            name="Test Track",
            source_path="/tmp/session.csv",
        )

        parsed = parse_track_cut_config(config)

        self.assertEqual((1.0, 2.0, 3.0, 4.0), parsed["primary_line"])
        self.assertEqual([(5.0, 6.0, 7.0, 8.0)], parsed["secondary_lines"])
        self.assertEqual("Test Track", parsed["name"])
        self.assertEqual("/tmp/session.csv", parsed["source_path"])

    def test_save_and_load_track_cut_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "track_cut.json"
            save_track_cut_config(
                config_path,
                (10.0, 20.0, 30.0, 40.0),
                [(11.0, 21.0, 31.0, 41.0), (12.0, 22.0, 32.0, 42.0)],
                name="Road Course",
            )

            loaded = load_track_cut_config(config_path)

            self.assertEqual((10.0, 20.0, 30.0, 40.0), loaded["primary_line"])
            self.assertEqual(2, len(loaded["secondary_lines"]))
            self.assertEqual("Road Course", loaded["name"])
            self.assertEqual(str(config_path), loaded["path"])


if __name__ == "__main__":
    unittest.main()
