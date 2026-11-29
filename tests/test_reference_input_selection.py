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
from stage_inputs import resolve_reference_labels


LABEL_HEADER = "review_case_id,variant,final_label\n"


class ReferenceInputSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.ref_dir = Path(self.temp_dir.name) / "03_reference_standard"
        self.ref_dir.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_candidate(self, filename: str, contents: str = LABEL_HEADER) -> Path:
        path = self.ref_dir / filename
        path.write_text(contents, encoding="utf-8")
        return path

    def test_explicit_choice_selects_one_of_four_candidates(self) -> None:
        candidates = [
            "REFERENCE_LABEL_SET.csv",
            "ARCHIVED_REFERENCE_LABEL_SET.csv",
            "REFERENCE_LABEL_SET_backup.csv",
            "REVIEWED_REFERENCE_LABEL_SET.csv",
        ]
        for filename in candidates:
            self.write_candidate(filename)

        selected = resolve_reference_labels(self.ref_dir, "REVIEWED_REFERENCE_LABEL_SET.csv")

        self.assertEqual(selected.name, "REVIEWED_REFERENCE_LABEL_SET.csv")

    def test_nonexistent_explicit_path_is_actionable(self) -> None:
        with self.assertRaises(FileNotFoundError) as caught:
            resolve_reference_labels(self.ref_dir, "missing_REFERENCE_LABEL_SET.csv")

        self.assertIn("--reference-label-file", str(caught.exception))
        self.assertIn("missing_REFERENCE_LABEL_SET.csv", str(caught.exception))

    def test_unambiguous_default_selects_the_only_candidate(self) -> None:
        candidate = self.write_candidate("FINAL_REFERENCE_LABEL_SET.csv")

        self.assertEqual(resolve_reference_labels(self.ref_dir), candidate.resolve())

    def test_ambiguous_default_refuses_to_prefer_canonical_name(self) -> None:
        self.write_candidate("REFERENCE_LABEL_SET.csv", "")
        self.write_candidate("REFERENCE_LABEL_SET_backup.csv", "")

        with self.assertRaises(ValueError) as caught:
            resolve_reference_labels(self.ref_dir)

        message = str(caught.exception)
        self.assertIn("ambiguous", message)
        self.assertIn("REFERENCE_LABEL_SET.csv", message)
        self.assertIn("REFERENCE_LABEL_SET_backup.csv", message)
        self.assertIn("--reference-label-file", message)

    def test_explicit_file_requires_expected_csv_header(self) -> None:
        invalid = self.write_candidate("custom.csv", "review_case_id,final_label\n")

        with self.assertRaisesRegex(ValueError, "missing required columns"):
            resolve_reference_labels(self.ref_dir, invalid.name)

    def test_analysis_provenance_uses_staged_filename_path_and_hash(self) -> None:
        manifest_path = Path(self.temp_dir.name) / "input_manifest.json"
        write_valid_staged_manifest(
            manifest_path.parent,
            reference_filename="REVIEWED_REFERENCE_LABEL_SET.csv",
            reference_path="03_reference_standard/REVIEWED_REFERENCE_LABEL_SET.csv",
        )

        source = reference_label_source_from_manifest(
            manifest_path, expected_frame_rows=SYNTHETIC_EXPECTED_FRAME_ROWS
        )

        self.assertEqual(source["filename"], "REVIEWED_REFERENCE_LABEL_SET.csv")
        self.assertEqual(source["path"], "03_reference_standard/REVIEWED_REFERENCE_LABEL_SET.csv")
        self.assertEqual(source["sha256"], "a" * 64)



if __name__ == "__main__":
    unittest.main()
