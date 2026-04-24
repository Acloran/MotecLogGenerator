import tempfile
import unittest
from pathlib import Path

from data_log import DataLog, Message
from motec_converter_core import FileSettings, build_args_for_settings, detect_split_ranges, process_log_file


class MotecConverterBeaconTests(unittest.TestCase):
    def test_process_log_file_writes_segment_relative_beacon_sidecar(self):
        data_log = DataLog("Segmented Session")
        data_log.add_channel("Speed", "kph", float, 1)
        data_log.channels["Speed"].messages = [
            Message(0.0, 0.0),
            Message(10.0, 10.0),
            Message(20.0, 20.0),
            Message(30.0, 30.0),
            Message(40.0, 40.0),
        ]

        settings = FileSettings()
        settings.segment_ranges = [(10.0, 30.0)]
        settings.beacon_markers = [5.0, 15.0, 25.0, 35.0]
        settings.secondary_beacon_markers = [[12.0, 22.0, 32.0], [17.0, 27.0, 37.0]]
        args = build_args_for_settings(settings, "Auto")

        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = str(Path(temp_dir) / "output.ld")
            written_files = process_log_file(
                "source.csv",
                "CSV",
                output_path,
                args,
                settings=settings,
                source_data_log=data_log,
            )

            self.assertEqual([output_path], written_files)
            ldx_text = Path(output_path).with_suffix(".ldx").read_text(encoding="utf-8")
            self.assertIn('Time="5000000.000000"', ldx_text)
            self.assertIn('Time="15000000.000000"', ldx_text)
            self.assertIn('ClassName="SPLTBCN"', ldx_text)
            self.assertIn('Time="2000000.000000"', ldx_text)
            self.assertIn('Time="7000000.000000"', ldx_text)
            self.assertIn('Time="12000000.000000"', ldx_text)
            self.assertIn('Time="17000000.000000"', ldx_text)
            self.assertNotIn('Time="25000000.000000"', ldx_text)
            self.assertNotIn('Time="27000000.000000"', ldx_text)

    def test_detect_split_ranges_supports_drive_state_channel(self):
        data_log = DataLog("Drive State Session")
        data_log.add_channel("Drive State", "state", float, 0)
        data_log.channels["Drive State"].messages = [
            Message(0.0, 0.0),
            Message(10.0, 1.0),
            Message(20.0, 1.0),
            Message(30.0, 1.0),
            Message(40.0, 0.0),
            Message(55.0, 0.0),
            Message(60.0, 1.0),
            Message(70.0, 1.0),
            Message(80.0, 0.0),
            Message(95.0, 0.0),
            Message(100.0, 1.0),
            Message(110.0, 1.0),
            Message(120.0, 0.0),
        ]

        self.assertEqual(
            [(10.0, 30.0), (60.0, 70.0), (100.0, 110.0)],
            detect_split_ranges(data_log.channels["Drive State"]),
        )

    def test_detect_split_ranges_supports_rpm_channel(self):
        data_log = DataLog("RPM Session")
        data_log.add_channel("Engine RPM", "rpm", float, 0)
        data_log.channels["Engine RPM"].messages = [
            Message(0.0, 0.0),
            Message(10.0, 2600.0),
            Message(20.0, 2800.0),
            Message(30.0, 2500.0),
            Message(40.0, 700.0),
            Message(55.0, 650.0),
            Message(60.0, 3000.0),
            Message(70.0, 3200.0),
            Message(80.0, 650.0),
            Message(95.0, 600.0),
            Message(100.0, 3400.0),
            Message(110.0, 3600.0),
            Message(120.0, 650.0),
        ]

        self.assertEqual(
            [(10.0, 30.0), (60.0, 70.0), (100.0, 110.0)],
            detect_split_ranges(data_log.channels["Engine RPM"]),
        )


if __name__ == "__main__":
    unittest.main()
