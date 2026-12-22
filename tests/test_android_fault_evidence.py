"""A corrupted replay artifact must not turn a green app test into qualification."""
import copy
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "brainflow_driver"))
import qa_android_faults as checker


class AndroidFaultEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "ecg.tsv"
        self.batch = {"stream": "ecg", "count": 2, "index": 0, "number": 0, "generation": 1,
            "anchor": 1234, "reference": 6, "mono": 123456789012345, "utc": 1700000000123456789,
            "raw_hex": struct.pack("<ii", -123, 12345).hex()}
        self.rows = []
        for offset, value in enumerate((-123, 12345)):
            row = [0.] * 19
            row[0] = offset; row[1] = value; row[4] = value & 0xffffffff
            row[7] = 1234; row[8] = offset; row[9] = 2; row[10] = 0; row[11] = 1; row[12] = 6
            row[13] = self.batch["mono"] & 0xffffffff; row[14] = self.batch["mono"] >> 32
            row[15] = self.batch["utc"] & 0xffffffff; row[16] = self.batch["utc"] >> 32
            row[17] = self.batch["utc"] / 1e9
            self.rows.append(row)
        self.write_rows()

    def write_rows(self):
        self.path.write_text("\n".join("\t".join(f"{v:.6f}" for v in row) for row in self.rows) + "\n")

    def test_exact_native_words_and_both_receipt_clocks(self):
        result = checker.check_stream(self.path, [self.batch], "ecg")
        self.assertEqual(result["samples"], 2)
        self.assertEqual(result["batches"], 1)
        self.assertEqual(result["raw_bytes_and_clocks"], "PASS")

    def test_missing_and_duplicated_samples_are_rejected(self):
        for rows in (self.rows[:1], self.rows + [self.rows[-1]], [self.rows[1], self.rows[0]]):
            original = self.rows
            try:
                self.rows = rows; self.write_rows()
                with self.assertRaises(ValueError):
                    checker.check_stream(self.path, [self.batch], "ecg")
            finally:
                self.rows = original

    def test_wrong_device_clock_raw_word_receipt_or_generation_is_rejected(self):
        original = copy.deepcopy(self.rows)
        for column in (4, 7, 11, 12, 13, 14, 15, 16):
            self.rows = copy.deepcopy(original); self.rows[0][column] += 1; self.write_rows()
            with self.subTest(column=column), self.assertRaises(ValueError):
                checker.check_stream(self.path, [self.batch], "ecg")

    def test_nonfinite_or_wrong_display_value_is_rejected(self):
        for value in (float("nan"), float("inf"), -122):
            self.rows[0][1] = value; self.write_rows()
            with self.subTest(value=value), self.assertRaises(ValueError):
                checker.check_stream(self.path, [self.batch], "ecg")

    def test_bad_ledger_sequence_and_raw_length_are_rejected(self):
        for change in ({"index": 16}, {"number": 1}, {"raw_hex": "1234"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                checker.check_stream(self.path, [dict(self.batch, **change)], "ecg")

    def test_known_corruption_exemption_is_exactly_one_injected_byte(self):
        original = self.path.read_text()
        self.path.write_text("9" + original[1:])
        with self.assertRaises(ValueError):
            checker.check_stream(self.path, [self.batch], "ecg")
        result = checker.check_stream(self.path, [self.batch], "ecg", injected_first_byte=True)
        self.assertEqual(result["samples"], 2)
        self.path.write_text("9" + original[1:].replace("12345.000000", "12346.000000", 1))
        with self.assertRaises(ValueError):
            checker.check_stream(self.path, [self.batch], "ecg", injected_first_byte=True)
        self.path.write_text(original)
        with self.assertRaisesRegex(ValueError, "corruption is missing"):
            checker.check_stream(self.path, [self.batch], "ecg", injected_first_byte=True)

    def test_empty_or_incomplete_scenario_set_cannot_pass(self):
        result = checker.check(self.root, required={"normal", "disconnect"})
        self.assertFalse(result["passed"])
        self.assertFalse(result["physical_qualified"])
        self.assertIn("No Android replay evidence", result["errors"][0]["error"])

    def capture(self):
        name = "movesense_hr2_20261222_120000_001"
        self.path.rename(self.root / f"{name}_ecg.tsv")
        session = {"name": name, "metadata": {"provenance": "SIMULATED", "streams": {"ecg": {}}},
            "completion": {"state": "stopped", "accepted": {"ecg": checker.check_stream(
                self.root / f"{name}_ecg.tsv", [self.batch], "ecg")}}, "assessment": {"driver_to_file": "PASS"}}
        expected = {"scenario": "normal", "provenance": "SIMULATED", "batches": [self.batch],
                    "expected_state": "stopped", "expected_assessment": "PASS"}
        (self.root / f"{name}_session.json").write_text(json.dumps(session))
        (self.root / "expected.json").write_text(json.dumps(expected))
        return name, session

    def test_complete_capture_still_requires_independent_integrity_pass(self):
        self.capture()
        with patch.object(checker, "check_brainflow_session", return_value={"driver_to_file": "PASS"}):
            self.assertTrue(checker.check_capture(self.root)["passed"])
        with patch.object(checker, "check_brainflow_session", return_value={"driver_to_file": "FAIL"}):
            with self.assertRaisesRegex(ValueError, "Independent file integrity"):
                checker.check_capture(self.root)

    def test_simulation_cannot_be_labelled_physical(self):
        name, session = self.capture()
        session["metadata"]["provenance"] = "PHYSICAL"
        (self.root / f"{name}_session.json").write_text(json.dumps(session))
        with self.assertRaisesRegex(ValueError, "SIMULATED"):
            checker.check_capture(self.root)


if __name__ == "__main__":
    unittest.main()
