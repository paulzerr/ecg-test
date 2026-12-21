"""A subset of intact recordings must not qualify a larger physical test run."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "brainflow_driver"))
from qa_inventory import verify_inventory


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.count = 0

    def capture(self, *, cancelled=False, ecg_only=False):
        self.count += 1
        base = f"movesense_hr2_20261221_120000_{self.count:03d}"
        streams = {"ecg": {"rate": 512}}
        if not ecg_only:
            streams["acc"] = {"rate": 104}
        report = {"name": base, "metadata": {"streams": streams},
                  "completion": {"state": "cancelled" if cancelled else "stopped"}}
        session = self.root / (base + "_session.json")
        session.write_text(json.dumps(report))
        for stream in streams:
            (self.root / (base + "_" + stream + ".tsv")).write_text("header\n")
        return base, session

    def test_complete_eight_case_suite_has_ten_captures_and_twenty_nine_files(self):
        self.capture(ecg_only=True)
        for _ in range(8):
            self.capture()
        self.capture(cancelled=True)
        result = verify_inventory(self.root, "physical")
        self.assertEqual(result["files"], 29)
        self.assertEqual(result["data_recordings"], 9)
        self.assertEqual(result["cancelled_recordings"], 1)
        self.assertFalse(result["control_only"])

    def test_valid_subset_cannot_pass_full_suite(self):
        self.capture()
        with self.assertRaisesRegex(ValueError, "Incomplete physical capture"):
            verify_inventory(self.root, "physical")

    def test_each_case_has_its_exact_profile_and_capture_counts(self):
        specifications = {"physical.a": [(False, False)], "physical.b": [(False, False)],
            "physical.c": [(False, True), (False, False)], "physical.d": [(False, False)],
            "physical.e": [(False, False), (False, False)],
            "physical.f": [(True, False), (False, False)], "physical.h": [(False, False)],
            "endurance": [(False, False)]}
        for case, profiles in specifications.items():
            with self.subTest(case=case):
                for path in self.root.iterdir():
                    path.unlink()
                for cancelled, ecg_only in profiles:
                    self.capture(cancelled=cancelled, ecg_only=ecg_only)
                self.assertEqual(verify_inventory(self.root, case)["data_recordings"],
                                 sum(not cancelled for cancelled, _ in profiles))

    def test_connect_cancel_control_accepts_no_files_and_never_claims_data(self):
        result = verify_inventory(self.root, "physical.g")
        self.assertTrue(result["control_only"])
        self.assertEqual(result["files"], 0)
        self.assertEqual(result["data_recordings"], 0)
        self.capture()
        with self.assertRaisesRegex(ValueError, "Incomplete physical.g"):
            verify_inventory(self.root, "physical.g")

    def test_missing_tsv_and_orphan_tsv_are_rejected(self):
        base, session = self.capture()
        (self.root / (base + "_acc.tsv")).unlink()
        with self.assertRaisesRegex(ValueError, "missing=.*_acc.tsv"):
            verify_inventory(self.root)
        session.unlink()
        with self.assertRaisesRegex(ValueError, "orphan_or_unexpected=.*_ecg.tsv"):
            verify_inventory(self.root)

    def test_extra_stream_file_cannot_hide_behind_ecg_only_metadata(self):
        base, _ = self.capture(ecg_only=True)
        (self.root / (base + "_acc.tsv")).write_text("header\n")
        with self.assertRaisesRegex(ValueError, "orphan_or_unexpected"):
            verify_inventory(self.root, "physical.a")

    def test_filename_metadata_mismatch_and_failed_recording_are_rejected(self):
        _, session = self.capture()
        report = json.loads(session.read_text())
        report["name"] = "../another-recording"
        session.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "filename/name mismatch"):
            verify_inventory(self.root)
        report["name"] = session.name.removesuffix("_session.json")
        report["completion"]["state"] = "failed"
        session.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "Unsuccessful recording state"):
            verify_inventory(self.root)

    def test_unexpected_files_and_nonfiles_are_rejected(self):
        for name in ("unrelated.json", "movesense_hr2_bad_session.json"):
            path = self.root / name
            path.write_text("{}")
            with self.assertRaises(ValueError):
                verify_inventory(self.root)
            path.unlink()
        (self.root / "nested").mkdir()
        with self.assertRaisesRegex(ValueError, "Unexpected recording entry"):
            verify_inventory(self.root)

    def test_missing_directory_and_unknown_case_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "directory is missing"):
            verify_inventory(self.root / "missing", "physical.g")
        with self.assertRaisesRegex(ValueError, "Unknown physical inventory case"):
            verify_inventory(self.root, "physical.typo")


if __name__ == "__main__":
    unittest.main()
