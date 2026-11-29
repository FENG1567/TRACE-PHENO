from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path


REPRODUCIBILITY_DIR = Path(__file__).resolve().parents[1] / Path('Reproducibility')
sys.path.insert(0, str(REPRODUCIBILITY_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from synthetic_manifest_fixture import SYNTHETIC_EXPECTED_FRAME_ROWS, write_valid_staged_manifest
from run_server_analysis import reference_label_source_from_manifest


class StagedReferenceInputIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.input_dir = Path(self.temp_dir.name)
        self.manifest_path = self.input_dir / "input_manifest.json"
        self.validation_path = self.input_dir / "validation_inputs.csv"
        self.sampling_path = self.input_dir / "sampling_design_inputs.csv"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_valid_bundle(self) -> None:
        self.manifest_path = write_valid_staged_manifest(self.input_dir)

    def test_matching_staged_reference_files_pass_hash_validation(self) -> None:
        self.write_valid_bundle()

        source = reference_label_source_from_manifest(
            self.manifest_path, expected_frame_rows=SYNTHETIC_EXPECTED_FRAME_ROWS
        )

        self.assertEqual(source["filename"], "SYNTHETIC_REFERENCE_LABEL_SET.csv")

    def test_changed_validation_csv_is_rejected(self) -> None:
        self.write_valid_bundle()
        self.validation_path.write_bytes(b"changed synthetic validation bytes\n")

        with self.assertRaisesRegex(ValueError, "validation_inputs.csv SHA-256"):
            reference_label_source_from_manifest(
            self.manifest_path, expected_frame_rows=SYNTHETIC_EXPECTED_FRAME_ROWS
        )

    def test_missing_validation_csv_is_rejected(self) -> None:
        self.write_valid_bundle()
        self.validation_path.unlink()

        with self.assertRaisesRegex(FileNotFoundError, "validation_inputs.csv"):
            reference_label_source_from_manifest(
            self.manifest_path, expected_frame_rows=SYNTHETIC_EXPECTED_FRAME_ROWS
        )

    def test_changed_sampling_design_csv_is_rejected(self) -> None:
        self.write_valid_bundle()
        self.sampling_path.write_bytes(b"changed synthetic sampling bytes\n")

        with self.assertRaisesRegex(ValueError, "sampling_design_inputs.csv SHA-256"):
            reference_label_source_from_manifest(
            self.manifest_path, expected_frame_rows=SYNTHETIC_EXPECTED_FRAME_ROWS
        )


if __name__ == "__main__":
    unittest.main()
