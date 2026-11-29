"""Synthetic-only tests for the corrected TRACE-PHENO extraction pass."""

import csv
import gzip
import importlib.util
import json
import tempfile
import unittest
import zipfile
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "reextract_corrected_frame.py"
SPEC = importlib.util.spec_from_file_location("reextract_corrected_frame", MODULE_PATH)
extract = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(extract)


class CorrectedExtractionTests(unittest.TestCase):
    def test_icd_normalization_is_version_specific_and_p1_is_seq_one(self):
        self.assertTrue(extract.is_ap_code("577.0", "9"))
        self.assertTrue(extract.is_ap_code(" 5 7 7 0 ", "9"))
        self.assertTrue(extract.is_ap_code("K85.3", "10"))
        self.assertFalse(extract.is_ap_code("K85.3", "9"))
        self.assertFalse(extract.is_ap_code("577.0", "10"))
        self.assertFalse(extract.is_ap_code("577.0", ""))
        self.assertFalse(extract.is_ap_code("K85.3", "11"))

    def test_pain_negation_and_independent_conflict(self):
        pos, neg = extract.positive_negative_flags(
            extract.PAIN_WORDS, extract.PAIN_NEG, "No abdominal pain")
        self.assertFalse(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.PAIN_WORDS, extract.PAIN_NEG, "Denies epigastric pain.")
        self.assertFalse(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.PAIN_WORDS, extract.PAIN_NEG,
            "Denies epigastric pain. However, severe epigastric pain was reported later.")
        self.assertTrue(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.PAIN_WORDS, extract.PAIN_NEG,
            "No abdominal pain, but the patient later reports epigastric pain.")
        self.assertTrue(pos)
        self.assertTrue(neg)
        self.assertFalse(pos and not neg)

        pos, neg = extract.positive_negative_flags(
            extract.PAIN_WORDS, extract.PAIN_NEG, "Severe abdominal pain is present.")
        self.assertTrue(pos)
        self.assertFalse(neg)

    def test_imaging_negation_normal_pancreas_and_independent_conflict(self):
        pos, neg = extract.positive_negative_flags(
            extract.IMAGING_POS, extract.IMAGING_NEG, "No evidence of pancreatitis.")
        self.assertFalse(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.IMAGING_POS, extract.IMAGING_NEG, "No evidence of acute pancreatitis.")
        self.assertFalse(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.IMAGING_POS, extract.IMAGING_NEG,
            "No evidence of pancreatitis or pancreatic necrosis.")
        self.assertFalse(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.IMAGING_POS, extract.IMAGING_NEG, "Normal pancreas.")
        self.assertFalse(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.IMAGING_POS, extract.IMAGING_NEG,
            "No pancreatitis is seen; separate images show pancreatic stranding.")
        self.assertTrue(pos)
        self.assertTrue(neg)
        self.assertFalse(pos and not neg)

        pos, neg = extract.positive_negative_flags(
            extract.IMAGING_POS, extract.IMAGING_NEG,
            "No evidence of pancreatitis, but pancreatic stranding is present.")
        self.assertTrue(pos)
        self.assertTrue(neg)

        pos, neg = extract.positive_negative_flags(
            extract.IMAGING_POS, extract.IMAGING_NEG,
            "No evidence of acute pancreatitis. However, pancreatic necrosis is reported separately.")
        self.assertTrue(pos)
        self.assertTrue(neg)

    def test_dynamic_blood_enzyme_item_selection(self):
        rows = [
            {"itemid": "1", "label": "Lipase", "fluid": "Blood"},
            {"itemid": "2", "label": " Amylase ", "fluid": "blood"},
            {"itemid": "3", "label": "Lipase", "fluid": "Urine"},
            {"itemid": "4", "label": "Lipase", "fluid": "Serum"},
            {"itemid": "5", "label": "Amylase", "fluid": "Ascites"},
            {"itemid": "6", "label": "Lipase ratio", "fluid": "Blood"},
            {"itemid": "7", "label": "Lipase, body fluid", "fluid": "Blood"},
            {"itemid": "8", "label": "Pleural lipase", "fluid": "Pleural"},
        ]
        selected, stats = extract.select_blood_enzyme_items(rows)
        self.assertEqual(set(selected), {"1", "2"})
        self.assertEqual(stats["selected_item_count"], 2)
        self.assertEqual(stats["excluded_candidate_item_counts"]["urine_fluid"], 1)
        self.assertEqual(stats["excluded_candidate_item_counts"]["serum_fluid"], 1)
        self.assertEqual(stats["excluded_candidate_item_counts"]["ascites_fluid"], 1)
        self.assertEqual(stats["excluded_candidate_item_counts"]["ratio_label"], 1)

    def test_uln_and_time_window_validation(self):
        self.assertIsNone(extract.valid_ratio("300", "0"))
        self.assertIsNone(extract.valid_ratio("300", "nan"))
        self.assertIsNone(extract.valid_ratio("nan", "100"))
        self.assertIsNone(extract.valid_ratio("-1", "100"))
        self.assertEqual(extract.valid_ratio("300", "100"), 3.0)
        self.assertEqual(extract.within_lab_windows(-24), (True, False))
        self.assertEqual(extract.within_lab_windows(48), (True, False))
        self.assertEqual(extract.within_lab_windows(0), (True, True))
        self.assertEqual(extract.within_lab_windows(24), (True, True))
        self.assertEqual(extract.within_lab_windows(-24.001), (False, False))
        self.assertEqual(extract.within_lab_windows(48.001), (False, False))
        self.assertEqual(extract._format_csv_value(2.999999), "2.999999")
        self.assertEqual(extract._numeric_migration_counts([("2.3333", 7 / 3)])
                         ["precision_only_change"], 1)
        self.assertEqual(extract._numeric_migration_counts([("2.3333", 7 / 3)])
                         ["numeric_changed"], 0)
        self.assertIs(extract._frame_bool(False), False)
        self.assertIs(extract._frame_bool(0), False)
        self.assertIs(extract._frame_bool(True), True)
        self.assertIsNone(extract._frame_bool(None))

    def test_resolver_supports_directory_and_zip_and_rejects_wrong_or_ambiguous_versions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            versioned = root / "mimic-iv-3.1" / "hosp"
            versioned.mkdir(parents=True)
            file_path = versioned / "diagnoses_icd.csv.gz"
            self._write_gzip(file_path, ["hadm_id", "seq_num", "icd_code", "icd_version"], [])
            directory_source = extract.DataSource(str(root / "mimic-iv-3.1"), "mimic", "3.1")
            self.assertEqual(directory_source.resolve("diagnoses_icd.csv.gz").member,
                             "hosp/diagnoses_icd.csv.gz")

            archive_path = root / "mimic-iv_3.1.0.zip"
            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.write(file_path, "mimic-iv-3.1/hosp/diagnoses_icd.csv.gz")
            zipped = extract.DataSource(str(archive_path), "mimic", "3.1")
            with zipped.resolve("diagnoses_icd.csv.gz").open_text() as stream:
                self.assertIn("hadm_id", stream.readline())

            wrong_path = root / "mimic-iv-3.0.zip"
            with zipfile.ZipFile(wrong_path, "w") as archive:
                archive.writestr("mimic-iv-3.0/hosp/diagnoses_icd.csv.gz", b"")
            wrong = extract.DataSource(str(wrong_path), "mimic", "3.1")
            with self.assertRaises(extract.ExtractionError):
                wrong.resolve("diagnoses_icd.csv.gz")

            note_v_root = root / "mimic_note_v2.2"
            note_v_root.mkdir()
            note_source = extract.DataSource(str(note_v_root), "note", "2.2")
            self.assertEqual(note_source.version_check["status"], "verified")

            duplicate = root / "ambiguous"
            for subdir in ("one/hosp", "two/hosp"):
                path = duplicate / subdir / "diagnoses_icd.csv"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("hadm_id,seq_num,icd_code,icd_version\n", encoding="utf-8")
            ambiguous = extract.DataSource(str(duplicate), "mimic", "3.1")
            with self.assertRaises(extract.ExtractionError):
                ambiguous.resolve("diagnoses_icd.csv.gz")

    def test_complete_extraction_preserves_frame_and_reports_aggregated_migrations(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mimic_zip = root / "mimic-iv_3.1.0.zip"
            note_root = root / "mimic-iv-note-2.2"
            note_root.mkdir()
            frame = root / "frozen_frame.csv"
            out_dir = root / "private_output"
            self._make_mimic_zip(mimic_zip)
            self._make_note_directory(note_root)
            self._write_frame(frame)
            original_bytes = frame.read_bytes()
            manifest = self._make_source_manifest(
                root / "source_manifest.json", mimic_zip, note_root,
                include_labs=True, include_notes=True)

            args = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(mimic_zip),
                "--note-source", str(note_root), "--out-dir", str(out_dir),
                "--required-source-sha256", str(manifest),
                "--expected-frame-rows", "3", "--expected-frame-sha256", "",
                "--only-diagnoses",
            ])
            partial = extract.run_pipeline(args)
            self.assertEqual(partial["completion_status"], "INCOMPLETE_diagnoses_only")
            self.assertFalse((out_dir / "corrected_frame.csv").exists())
            self.assertTrue((out_dir / "diagnoses_only_frame.csv").exists())

            complete_args = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(mimic_zip),
                "--note-source", str(note_root), "--out-dir", str(out_dir),
                "--required-source-sha256", str(manifest),
                "--expected-frame-rows", "3", "--expected-frame-sha256", "",
            ])
            summary = extract.run_pipeline(complete_args)
            self.assertEqual(summary["completion_status"], "COMPLETE")
            self.assertEqual(summary["frame_rows"], 3)
            self.assertTrue(summary["stratum_preservation"]["identical"])
            self.assertFalse(summary["stratum_preservation"]["sampling_recomputed"])
            self.assertEqual(summary["diagnosis_rule"]["counts"]["frame_positive_admissions_by_icd_version"],
                             {"9": 1, "10": 1})
            self.assertEqual(summary["diagnosis_rule"]["counts"]["frame_first_position_admissions_by_icd_version"],
                             {"9": 1, "10": 0})
            self.assertEqual(summary["blood_enzyme_rule"]["details"]["item_selection"]["selected_item_count"], 2)
            self.assertEqual(summary["blood_enzyme_rule"]["details"]["processing_counts"]
                             ["selected_rows_negative_valuenum_rejected"], 1)

            with (out_dir / "corrected_frame.csv").open(encoding="utf-8", newline="") as stream:
                corrected = {row["hadm_id"]: row for row in csv.DictReader(stream)}
            self.assertEqual(set(corrected), {"1001", "1002", "1003"})
            self.assertEqual(corrected["1001"]["stratum"], "S1_A1")
            self.assertEqual(corrected["1001"]["icd_ap_any"], "True")
            self.assertEqual(corrected["1001"]["icd_ap_primary"], "True")
            self.assertEqual(corrected["1002"]["icd_ap_any"], "True")
            self.assertEqual(corrected["1002"]["icd_ap_primary"], "False")
            self.assertEqual(corrected["1003"]["icd_ap_any"], "False")
            self.assertEqual(corrected["1001"]["enz_full_ge3"], "True")
            self.assertEqual(corrected["1001"]["enz_early_ge3"], "False")
            self.assertEqual(corrected["1003"]["enz_any"], "True")
            self.assertEqual(corrected["1003"]["enz_early_any"], "True")
            self.assertEqual(corrected["1003"]["enz_full_ge3"], "False")
            self.assertEqual(corrected["1003"]["enz_early_ge3"], "False")
            self.assertAlmostEqual(float(corrected["1003"]["enz_full_max_uln"]), 2.999999, places=12)
            self.assertLess(float(corrected["1003"]["enz_full_max_uln"]), 3.0)
            self.assertEqual(corrected["1001"]["text_pain_pos"], "True")
            self.assertEqual(corrected["1001"]["text_pain_neg"], "True")
            self.assertEqual(corrected["1002"]["text_pain_pos"], "False")
            self.assertEqual(corrected["1002"]["text_pain_neg"], "True")
            self.assertEqual(corrected["1001"]["img_pos"], "True")
            self.assertEqual(corrected["1001"]["img_neg"], "True")
            self.assertEqual(corrected["1002"]["img_pos"], "False")
            self.assertEqual(corrected["1002"]["img_neg"], "True")
            self.assertEqual(corrected["1003"]["img_pos"], "True")
            self.assertEqual(corrected["1003"]["img_neg"], "False")
            self.assertEqual(frame.read_bytes(), original_bytes)

            self.assertEqual(
                summary["old_to_new_migrations_by_original_stratum"]["diagnoses"]
                ["by_original_stratum"]["S1_A1"]["P0_icd_ap_any"]["old_false_to_new_true"], 1)
            self.assertEqual(
                summary["old_to_new_migrations_by_original_stratum"]["notes"]
                ["by_original_stratum"]["S1_A1"]["text_pain_pos"]["old_false_to_new_true"], 1)
            self.assertEqual(summary["derived_flag_counts"]["pain_positive_negative_conflict"], 1)
            self.assertEqual(summary["derived_flag_counts"]["imaging_positive_negative_conflict"], 1)
            self.assertEqual(summary["derived_flag_counts"]["effective_pain_pos_not_neg"], 1)
            self.assertEqual(summary["derived_flag_counts"]["img_pos_not_neg_sensitivity"], 1)
            pain_effective_migration = (summary["old_to_new_migrations_by_original_stratum"]
                                        ["derived_sensitivity"]["effective_pain_pos_and_not_neg"]
                                        ["by_original_stratum"]["S3"])
            self.assertEqual(pain_effective_migration["old_false_to_new_true"], 1)
            image_effective_migration = (summary["old_to_new_migrations_by_original_stratum"]
                                         ["derived_sensitivity"]["img_pos_and_not_neg"]
                                         ["by_original_stratum"]["S3"])
            self.assertEqual(image_effective_migration["old_false_to_new_true"], 1)
            self.assertIn("decoded_csv_sha256", summary["source_hash_metadata"]["diagnoses_icd"])
            self.assertEqual(summary["source_hash_metadata"]["note_version_check"]["status"], "verified")

            log_text = (out_dir / "extraction.log").read_text(encoding="utf-8")
            self.assertNotIn("No abdominal pain", log_text)
            self.assertNotIn("SyntheticPatientID", log_text)
            summary_text = (out_dir / "corrected_extraction_summary.json").read_text(encoding="utf-8")
            self.assertNotIn("No abdominal pain", summary_text)
            self.assertNotIn('"subject_id"', summary_text)
            self.assertIn("stage=diagnoses cache=hit", log_text)

    def test_skip_notes_is_explicitly_incomplete_and_does_not_relabel_flags(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mimic_zip = root / "mimic-iv_3.1.0.zip"
            self._make_mimic_zip(mimic_zip)
            frame = root / "frozen_frame.csv"
            self._write_frame(frame)
            out_dir = root / "stage_output"
            manifest = self._make_source_manifest(
                root / "source_manifest.json", mimic_zip,
                include_labs=True, include_notes=False)
            args = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(mimic_zip),
                "--out-dir", str(out_dir), "--skip-notes",
                "--required-source-sha256", str(manifest),
                "--expected-frame-rows", "3", "--expected-frame-sha256", "",
            ])
            summary = extract.run_pipeline(args)
            self.assertEqual(summary["completion_status"], "INCOMPLETE_notes_skipped")
            self.assertEqual(summary["old_to_new_migrations_by_original_stratum"]["notes"]["status"],
                             "not_processed")
            self.assertFalse((out_dir / "corrected_frame.csv").exists())
            with (out_dir / "notes_skipped_frame.csv").open(encoding="utf-8", newline="") as stream:
                corrected = {row["hadm_id"]: row for row in csv.DictReader(stream)}
            self.assertEqual(corrected["1001"]["text_pain_pos"], "False")
            self.assertEqual(corrected["1001"]["text_pain_neg"], "False")

    def test_defer_labs_processes_notes_caches_them_and_preserves_old_enzyme_flags(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mimic_zip = root / "mimic-iv_3.1.0.zip"
            note_root = root / "mimic-iv-note-2.2"
            note_root.mkdir()
            self._make_mimic_zip(mimic_zip)
            self._make_note_directory(note_root)
            frame = root / "frozen_frame.csv"
            self._write_frame(frame)
            out_dir = root / "deferred_output"
            manifest = self._make_source_manifest(
                root / "source_manifest.json", mimic_zip, note_root,
                include_labs=True, include_notes=True)

            deferred_args = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(mimic_zip),
                "--note-source", str(note_root), "--out-dir", str(out_dir),
                "--required-source-sha256", str(manifest),
                "--expected-frame-rows", "3", "--expected-frame-sha256", "",
                "--defer-labs",
            ])
            summary = extract.run_pipeline(deferred_args)
            self.assertEqual(summary["completion_status"], "INCOMPLETE_labs_deferred")
            self.assertEqual(summary["pending_stages"], ["blood_enzymes"])
            self.assertEqual(summary["blood_enzyme_rule"]["status"], "deferred")
            self.assertEqual(summary["old_to_new_migrations_by_original_stratum"]["blood_enzymes"]["status"],
                             "not_processed")
            self.assertTrue((out_dir / "partial_frame.csv").exists())
            self.assertFalse((out_dir / "corrected_frame.csv").exists())
            self.assertTrue((out_dir / ".cache" / "notes.json.gz").exists())
            with (out_dir / "partial_frame.csv").open(encoding="utf-8", newline="") as stream:
                partial_rows = {row["hadm_id"]: row for row in csv.DictReader(stream)}
            self.assertEqual(partial_rows["1001"]["enz_any"], "False")
            self.assertEqual(partial_rows["1001"]["enz_full_max_uln"], "1.0")
            self.assertEqual(partial_rows["1001"]["text_pain_pos"], "True")
            self.assertEqual(partial_rows["1001"]["text_pain_neg"], "True")

            full_args = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(mimic_zip),
                "--note-source", str(note_root), "--out-dir", str(out_dir),
                "--required-source-sha256", str(manifest),
                "--expected-frame-rows", "3", "--expected-frame-sha256", "",
            ])
            full_summary = extract.run_pipeline(full_args)
            self.assertEqual(full_summary["completion_status"], "COMPLETE")
            log_text = (out_dir / "extraction.log").read_text(encoding="utf-8")
            self.assertIn("stage=notes cache=hit", log_text)

    def test_frame_identity_changes_invalidate_admission_and_anchor_dependent_caches(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mimic_zip = root / "mimic-iv_3.1.0.zip"
            note_root = root / "mimic-iv-note-2.2"
            note_root.mkdir()
            self._make_mimic_zip(mimic_zip)
            self._make_note_directory(note_root)
            frame = root / "frozen_frame.csv"
            self._write_frame(frame)
            out_dir = root / "cache_output"
            manifest = self._make_source_manifest(
                root / "source_manifest.json", mimic_zip, note_root,
                include_labs=True, include_notes=True)

            def stage_args():
                return extract.build_parser().parse_args([
                    "--frame", str(frame), "--mimic-source", str(mimic_zip),
                    "--note-source", str(note_root), "--out-dir", str(out_dir),
                    "--required-source-sha256", str(manifest),
                    "--expected-frame-rows", "3", "--expected-frame-sha256", "",
                    "--defer-labs",
                ])

            extract.run_pipeline(stage_args())
            content = frame.read_text(encoding="utf-8")
            content = content.replace("1003", "1099").replace("2020-01-02 00:00:00", "2020-01-04 00:00:00")
            frame.write_text(content, encoding="utf-8")
            extract.run_pipeline(stage_args())
            log_text = (out_dir / "extraction.log").read_text(encoding="utf-8")
            self.assertNotIn("stage=diagnoses cache=hit", log_text)
            self.assertNotIn("stage=notes cache=hit", log_text)
            self.assertIn("stage=diagnoses cache=miss_or_stale", log_text)
            self.assertIn("stage=notes cache=miss_or_stale", log_text)

    def test_cache_signature_binds_verified_source_hash_frame_hash_and_anchors(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "mimic-iv-3.1"
            source_path = source_dir / "hosp" / "diagnoses_icd.csv.gz"
            self._write_gzip(source_path, ["hadm_id", "seq_num", "icd_code", "icd_version"], [])
            source = extract.DataSource(str(source_dir), "mimic", "3.1").resolve("diagnoses_icd.csv.gz")
            digest, size = source.raw_sha256_and_size()
            source.verified_sha256 = digest
            source.verified_size_bytes = size
            anchors = extract._anchor_fingerprint({
                "1001": extract.parse_datetime("2020-01-02 00:00:00"),
                "1002": None,
            })
            baseline = extract._cache_signature([source], "diagnoses", "frame-hash", anchors)
            different_anchors = extract._anchor_fingerprint({
                "1001": extract.parse_datetime("2020-01-03 00:00:00"),
                "1002": None,
            })
            self.assertNotEqual(baseline, extract._cache_signature(
                [source], "diagnoses", "frame-hash", different_anchors))
            self.assertNotEqual(baseline, extract._cache_signature(
                [source], "diagnoses", "different-frame-hash", anchors))
            source.verified_sha256 = "f" * 64
            self.assertNotEqual(baseline, extract._cache_signature(
                [source], "diagnoses", "frame-hash", anchors))

    def test_required_source_manifest_rejects_well_formed_truncated_gzip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "mimic-iv-3.1"
            source_path = source_dir / "hosp" / "diagnoses_icd.csv.gz"
            self._write_gzip(source_path,
                             ["hadm_id", "seq_num", "icd_code", "icd_version"], [
                                 {"hadm_id": "1001", "seq_num": "1", "icd_code": "K85.3", "icd_version": "10"},
                                 {"hadm_id": "1002", "seq_num": "1", "icd_code": "K85.4", "icd_version": "10"},
                             ])
            source = extract.DataSource(str(source_dir), "mimic", "3.1").resolve("diagnoses_icd.csv.gz")
            expected_sha, expected_size = source.raw_sha256_and_size()
            self._write_gzip(source_path,
                             ["hadm_id", "seq_num", "icd_code", "icd_version"], [
                                 {"hadm_id": "1001", "seq_num": "1", "icd_code": "K85.3", "icd_version": "10"},
                             ])
            with gzip.open(source_path, "rt", encoding="utf-8") as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 1)
            logger = extract.logging.getLogger("test_source_integrity")
            with self.assertRaisesRegex(extract.ExtractionError, "integrity check failed"):
                source.verify_required("diagnoses_icd",
                                       {"sha256": expected_sha, "size_bytes": expected_size},
                                       logger)

    def test_required_source_manifest_mismatch_stops_before_any_source_stage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mimic_zip = root / "mimic-iv_3.1.0.zip"
            note_root = root / "mimic-iv-note-2.2"
            note_root.mkdir()
            self._make_mimic_zip(mimic_zip)
            self._make_note_directory(note_root)
            frame = root / "frozen_frame.csv"
            self._write_frame(frame)
            out_dir = root / "integrity_output"
            manifest = self._make_source_manifest(
                root / "source_manifest.json", mimic_zip, note_root,
                include_notes=True)
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            payload["sources"]["diagnoses_icd"]["sha256"] = "0" * 64
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            args = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(mimic_zip),
                "--note-source", str(note_root), "--out-dir", str(out_dir),
                "--required-source-sha256", str(manifest),
                "--expected-frame-rows", "3", "--expected-frame-sha256", "",
                "--defer-labs",
            ])
            with self.assertRaisesRegex(extract.ExtractionError, "integrity check failed"):
                extract.run_pipeline(args)
            self.assertFalse((out_dir / ".cache" / "diagnoses.json.gz").exists())

    def test_default_frame_identity_guard_rejects_a_non_frozen_frame(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            frame = root / "synthetic.csv"
            self._write_frame(frame)
            args = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(root),
                "--out-dir", str(root / "guard_output"),
                "--required-source-sha256", str(root / "unused.json"),
            ])
            with self.assertRaisesRegex(extract.ExtractionError, "SHA-256"):
                extract.run_pipeline(args)

            stage_dir = root / "existing_final_output"
            stage_dir.mkdir()
            (stage_dir / "corrected_frame.csv").write_text("already complete\n", encoding="utf-8")
            staged = extract.build_parser().parse_args([
                "--frame", str(frame), "--mimic-source", str(root),
                "--out-dir", str(stage_dir), "--expected-frame-rows", "3",
                "--required-source-sha256", str(root / "unused.json"),
                "--expected-frame-sha256", "", "--defer-labs",
            ])
            with self.assertRaisesRegex(extract.ExtractionError, "existing corrected frame"):
                extract.run_pipeline(staged)

    def test_partial_frame_and_tmp_paths_cannot_alias_input(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            out_dir = Path(temp_dir) / "output"
            out_dir.mkdir()
            for input_name in ("partial_frame.csv", "partial_frame.csv.tmp"):
                with self.subTest(input_name=input_name):
                    with self.assertRaisesRegex(extract.ExtractionError, "overwrite the input frame"):
                        extract._validate_outputs_not_inputs(out_dir, out_dir / input_name)

    @staticmethod
    def _make_source_manifest(path, mimic_root, note_root=None,
                              include_labs=False, include_notes=False):
        mimic = extract.DataSource(str(mimic_root), "mimic", "3.1")
        sources = {"diagnoses_icd": mimic.resolve("diagnoses_icd.csv.gz")}
        if include_labs:
            sources["d_labitems"] = mimic.resolve("d_labitems.csv.gz")
            sources["labevents"] = mimic.resolve("labevents.csv.gz")
        if include_notes:
            note_source = extract.DataSource(str(note_root), "note", "2.2")
            sources["discharge"] = note_source.resolve("discharge.csv.gz")
            sources["radiology"] = note_source.resolve("radiology.csv.gz")
        records = {}
        for name, source in sources.items():
            digest, size = source.raw_sha256_and_size()
            records[name] = {"sha256": digest, "size_bytes": size}
        path.write_text(json.dumps({"schema_version": 1, "sources": records}), encoding="utf-8")
        return path

    @staticmethod
    def _write_gzip(path, headers, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=headers, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)

    @staticmethod
    def _write_frame(path):
        headers = list(extract.FRAME_COLUMNS)
        rows = [
            {"hadm_id": "1001", "subject_id": "9001", "anchor_age": "44",
             "admittime": "2020-01-02 00:00:00", "dischtime": "2020-01-03 00:00:00",
             "deathtime": "", "admission_type": "EMERGENCY", "admission_location": "ED",
             "n_icustays": "0", "icd_ap_any": "False", "icd_ap_primary": "False",
             "enz_any": "False", "enz_full_max_uln": "1.0", "enz_full_ge3": "False",
             "enz_early_ge3": "False", "enz_early_any": "False", "text_pain_pos": "False",
             "text_pain_neg": "False", "text_hx_pancreatitis": "False", "img_pos": "False",
             "img_neg": "False", "has_discharge": "False", "has_radiology": "False",
             "hard_neg_signals": "", "stratum": "S1_A1"},
            {"hadm_id": "1002", "subject_id": "9002", "anchor_age": "51",
             "admittime": "2020-01-02T00:00:00", "dischtime": "2020-01-03 00:00:00",
             "deathtime": "", "admission_type": "EMERGENCY", "admission_location": "ED",
             "n_icustays": "1", "icd_ap_any": "False", "icd_ap_primary": "False",
             "enz_any": "False", "enz_full_max_uln": "", "enz_full_ge3": "False",
             "enz_early_ge3": "False", "enz_early_any": "False", "text_pain_pos": "False",
             "text_pain_neg": "False", "text_hx_pancreatitis": "False", "img_pos": "False",
             "img_neg": "False", "has_discharge": "False", "has_radiology": "False",
             "hard_neg_signals": "", "stratum": "S2"},
            {"hadm_id": "1003", "subject_id": "9003", "anchor_age": "39",
             "admittime": "2020-01-02", "dischtime": "2020-01-03",
             "deathtime": "", "admission_type": "ELECTIVE", "admission_location": "HOME",
             "n_icustays": "0", "icd_ap_any": "False", "icd_ap_primary": "False",
             "enz_any": "False", "enz_full_max_uln": "", "enz_full_ge3": "False",
             "enz_early_ge3": "False", "enz_early_any": "False", "text_pain_pos": "False",
             "text_pain_neg": "False", "text_hx_pancreatitis": "False", "img_pos": "False",
             "img_neg": "False", "has_discharge": "False", "has_radiology": "False",
             "hard_neg_signals": "", "stratum": "S3"},
        ]
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=headers, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)

    @classmethod
    def _make_mimic_zip(cls, path):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "mimic-iv-3.1"
            hosp = root / "hosp"
            cls._write_gzip(hosp / "diagnoses_icd.csv.gz",
                            ["hadm_id", "seq_num", "icd_code", "icd_version"], [
                                {"hadm_id": "1001", "seq_num": "1", "icd_code": "577.0", "icd_version": "9"},
                                {"hadm_id": "1002", "seq_num": "2", "icd_code": "K85.3", "icd_version": "10"},
                                {"hadm_id": "1003", "seq_num": "1", "icd_code": "577.0", "icd_version": "10"},
                                {"hadm_id": "1003", "seq_num": "1", "icd_code": "K85.3", "icd_version": "9"},
                            ])
            cls._write_gzip(hosp / "d_labitems.csv.gz",
                            ["itemid", "label", "fluid", "category"], [
                                {"itemid": "11", "label": "Lipase", "fluid": "Blood", "category": "Chemistry"},
                                {"itemid": "12", "label": "Amylase", "fluid": "Blood", "category": "Chemistry"},
                                {"itemid": "13", "label": "Lipase", "fluid": "Urine", "category": "Chemistry"},
                                {"itemid": "14", "label": "Lipase ratio", "fluid": "Blood", "category": "Chemistry"},
                                {"itemid": "15", "label": "Lipase", "fluid": "Serum", "category": "Chemistry"},
                            ])
            cls._write_gzip(hosp / "labevents.csv.gz",
                            ["itemid", "hadm_id", "charttime", "valuenum", "ref_range_upper"], [
                                {"itemid": "11", "hadm_id": "1001", "charttime": "2020-01-01 00:00:00", "valuenum": "300", "ref_range_upper": "100"},
                                {"itemid": "12", "hadm_id": "1001", "charttime": "2020-01-03 00:00:00", "valuenum": "50", "ref_range_upper": "0"},
                                {"itemid": "11", "hadm_id": "1001", "charttime": "2020-01-04 00:00:00", "valuenum": "200", "ref_range_upper": "100"},
                                {"itemid": "12", "hadm_id": "1002", "charttime": "2020-01-04 00:00:00", "valuenum": "300", "ref_range_upper": "100"},
                                {"itemid": "11", "hadm_id": "1003", "charttime": "2020-01-02 00:00:00", "valuenum": "100", "ref_range_upper": "nan"},
                                {"itemid": "12", "hadm_id": "1003", "charttime": "2020-01-02 12:00:00", "valuenum": "-1", "ref_range_upper": "100"},
                                {"itemid": "11", "hadm_id": "1003", "charttime": "2020-01-02 06:00:00", "valuenum": "299.9999", "ref_range_upper": "100"},
                            ])
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                for file_path in root.rglob("*"):
                    if file_path.is_file():
                        archive.write(file_path, file_path.relative_to(root.parent).as_posix())

    @classmethod
    def _make_note_directory(cls, root):
        note = root / "note"
        cls._write_gzip(note / "discharge.csv.gz", ["note_id", "hadm_id", "text"], [
            {"note_id": "D1", "hadm_id": "1001", "text": "No abdominal pain, but the patient later reports epigastric pain."},
            {"note_id": "D2", "hadm_id": "1001", "text": "History of pancreatitis."},
            {"note_id": "D3", "hadm_id": "1002", "text": "No abdominal pain."},
            {"note_id": "D4", "hadm_id": "1003", "text": "Abdominal pain is present."},
        ])
        cls._write_gzip(note / "radiology.csv.gz", ["note_id", "hadm_id", "text"], [
            {"note_id": "R1", "hadm_id": "1001", "text": "No evidence of pancreatitis."},
            {"note_id": "R2", "hadm_id": "1001", "text": "Pancreatic stranding is present."},
            {"note_id": "R3", "hadm_id": "1002", "text": "Normal pancreas."},
            {"note_id": "R4", "hadm_id": "1003", "text": "Pancreatic stranding is present."},
        ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
