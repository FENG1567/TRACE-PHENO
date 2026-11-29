"""Small, data-free regression tests for the restricted reanalysis contracts."""
from __future__ import annotations

import csv
import importlib.util
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch


HERE = Path(__file__).resolve().parents[1]


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


stage = load_module("stage_inputs_tested", "stage_inputs.py")
analysis = load_module("run_server_analysis_tested", "run_server_analysis.py")


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def make_reference_tree(root: Path) -> tuple[Path, Path, dict[str, dict[str, str]]]:
    project = root / "project"
    ref = project / "03_reference_standard"
    ref.mkdir(parents=True)
    strata = ("S1_A1", "S1_A2", "S2", "S3", "S4")
    all_rows: list[dict[str, str]] = []
    pilot_rows: list[dict[str, str]] = []
    split_rows: list[dict[str, str]] = []
    case_rows: list[dict[str, str]] = []
    corrected: dict[str, dict[str, str]] = {}
    label_by_val = (["definitive_AP"] * 20 + ["non_AP"] * 66
                    + ["probable_AP"] * 57 + ["indeterminate"] * 97)
    val_i = 0
    for i in range(900):
        hadm = f"h{i:04d}"
        subject = f"s{i:04d}"
        stratum = strata[i % len(strata)]
        representative = "True"
        record = {"hadm_id": hadm, "subject_id": subject, "representative": representative}
        all_rows.append(record)
        if i < 100:
            pilot_rows.append(record)
            split_name = None
        else:
            split_name = "dev" if i < 660 else "val"
            # The file named FORMAL_SAMPLE_LIST contains the 800 formal cases;
            # pilot cases are separately listed and packeted with them.
            split_rows.append({**record, "split": split_name, "pat_stratum": stratum})
        case_id = f"c{i:04d}"
        case_rows.append({"hadm_id": hadm, "review_case_id": case_id})
        final_label = "non_AP"
        if split_name == "val":
            final_label = label_by_val[val_i]
            val_i += 1
            corrected[hadm] = {
                "stratum": stratum,
                "icd_ap_any": "True" if val_i % 2 else "False",
                "icd_ap_primary": "True" if val_i % 4 == 0 else "False",
                "enz_any": "True" if val_i % 3 else "False",
                "enz_full_ge3": "True" if val_i % 5 == 0 else "False",
                "text_pain_pos": "True" if val_i % 7 == 0 else "False",
                "text_pain_neg": "False",
                "img_pos": "True" if val_i % 11 == 0 else "False",
                "img_neg": "False",
            }
        # The source-label rows are frozen input; these synthetic rows only
        # exercise the same join and count constraints.
        case_rows[-1]["final_label"] = final_label
    write_csv(ref / "FORMAL_SAMPLE_LIST.csv", all_rows[100:], ["hadm_id", "subject_id", "representative"])
    write_csv(ref / "PILOT_SAMPLE_LIST.csv", pilot_rows, ["hadm_id", "subject_id", "representative"])
    write_csv(ref / "DEV_VALIDATION_SPLIT.csv", split_rows,
              ["hadm_id", "subject_id", "representative", "split", "pat_stratum"])
    packet_rows = [{"hadm_id": row["hadm_id"], "review_case_id": row["review_case_id"]}
                   for row in case_rows]
    write_csv(ref / "PACKET_MANIFEST.csv", packet_rows, ["hadm_id", "review_case_id"])
    labels = [{"review_case_id": r["review_case_id"], "variant": "strict", "final_label": r["final_label"]}
              for r in case_rows]
    write_csv(ref / "AI_ASSISTED_REFERENCE_SET.csv", labels,
              ["review_case_id", "variant", "final_label"])
    (ref / "SAMPLING_WEIGHTS.json").write_text(
        json.dumps({"patient_pools": {s: 1000 for s in strata}}), encoding="utf-8"
    )
    return project, ref / "AI_ASSISTED_REFERENCE_SET.csv", corrected


class StagingContractTests(unittest.TestCase):
    def test_parseable_negative_los_is_retained_without_changing_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frame = root / 'corrected_frame.csv'
            output = root / 'out'
            output.mkdir()
            rows = []
            for i, discharge in enumerate(('2020-01-01 00:00:00', '2020-01-05 00:00:00')):
                rows.append(dict(hadm_id=f'h{i}', subject_id=f's{i}',
                                 admittime='2020-01-02 00:00:00', dischtime=discharge,
                                 deathtime='', n_icustays='0', icd_ap_any='True',
                                 icd_ap_primary='False', enz_any='False', enz_full_ge3='False',
                                 text_pain_pos='False', text_pain_neg='False', img_pos='False'))
            write_csv(frame, rows, list(rows[0]))
            with patch.multiple(stage, OUT=output, CORRECTED_FRAME_SHA256=stage.sha256(frame),
                                CORRECTED_EXPECTED_N=2):
                manifest = stage.make_downstream_input(frame)
            values = [float(r['los_days']) for r in stage.read_csv(output / 'mimic_admission_cluster_outcomes.csv')]
            self.assertEqual(values, [-1.0, 3.0])
            self.assertEqual(manifest['base_admissions'], 2)
            summary = analysis._outcome_summary([
                {'death': 0, 'icu_use': 0, 'los_days': value} for value in values])
            self.assertEqual(summary['los_n'], 2)
            self.assertEqual(summary['los_median_days'], 1.0)

    def test_complete_hash_gate_and_hadm_join(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frame = root / "corrected_frame.csv"
            fields = ["hadm_id", "subject_id", "admittime", "dischtime", "deathtime", "n_icustays",
                      "icd_ap_any", "icd_ap_primary", "enz_any", "enz_full_ge3", "text_pain_pos",
                      "text_pain_neg", "img_pos", "img_neg", "stratum"]
            write_csv(frame, [{"hadm_id": "h1", "subject_id": "s1", "admittime": "", "dischtime": "",
                               "deathtime": "", "n_icustays": "0", "icd_ap_any": "True",
                               "icd_ap_primary": "False", "enz_any": "False", "enz_full_ge3": "False",
                               "text_pain_pos": "False", "text_pain_neg": "False", "img_pos": "False",
                               "img_neg": "False", "stratum": "S1_A1"}], fields)
            summary = root / "corrected_extraction_summary.json"
            summary.write_text(json.dumps({"completion_status": "COMPLETE", "pending_stages": [],
                                           "output_file": "corrected_frame.csv", "frame_rows": 1,
                                           "expected_frame_rows": 1,
                                           "output_frame_sha256": stage.sha256(frame)}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "expected exactly 546028"):
                stage.corrected_flags_by_hadm(frame, summary)
            self.assertEqual(
                stage.corrected_flags_by_hadm(frame, summary, expected_n=1)["h1"]["icd_ap_any"], "True"
            )
            payload = json.loads(summary.read_text(encoding="utf-8"))
            payload["output_frame_sha256"] = "0" * 64
            summary.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                stage.corrected_flags_by_hadm(frame, summary, expected_n=1)
            payload["output_frame_sha256"] = stage.sha256(frame)
            payload["completion_status"] = "PENDING"
            summary.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not COMPLETE"):
                stage.corrected_flags_by_hadm(frame, summary, expected_n=1)

    def test_reference_sets_are_900_total_not_900_formal(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, labels_path, corrected = make_reference_tree(Path(tmp))
            stage.PROJECT = project
            stage.OUT = Path(tmp) / "out"
            stage.OUT.mkdir()
            result = stage.make_reference_inputs(labels_path, corrected)
            self.assertEqual(result["validation_inputs.csv"]["rows"], 240)
            counts = result["counts"]
            self.assertEqual((counts["strict_n"], counts["strict_positive_n"], counts["strict_negative_n"]),
                             (86, 20, 66))
            with (stage.OUT / "sampling_design_inputs.csv").open(encoding="utf-8", newline="") as handle:
                design = list(csv.DictReader(handle))
            self.assertEqual(sum(int(r["formal_sample_n"]) for r in design), 800)
            self.assertEqual(sum(int(r["development_n"]) for r in design), 560)
            self.assertEqual(sum(int(r["validation_n"]) for r in design), 240)
            with (stage.OUT / "validation_inputs.csv").open(encoding="utf-8", newline="") as handle:
                validation = list(csv.DictReader(handle))
            self.assertEqual(validation[0]["P0"], "True")
            self.assertEqual(float(validation[0]["weight"]), 1000 / 48)

    def test_staging_rejects_non_nested_corrected_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frame = root / "corrected_frame.csv"
            fields = ["hadm_id", "subject_id", "admittime", "dischtime", "deathtime", "n_icustays",
                      "icd_ap_any", "icd_ap_primary", "enz_any", "enz_full_ge3", "text_pain_pos",
                      "text_pain_neg", "img_pos", "img_neg", "stratum"]
            row = {"hadm_id": "h1", "subject_id": "s1", "admittime": "", "dischtime": "",
                   "deathtime": "", "n_icustays": "0", "icd_ap_any": "False",
                   "icd_ap_primary": "True", "enz_any": "False", "enz_full_ge3": "False",
                   "text_pain_pos": "False", "text_pain_neg": "False", "img_pos": "False",
                   "img_neg": "False", "stratum": "S1_A1"}
            write_csv(frame, [row], fields)
            stage.CORRECTED_FRAME_SHA256 = stage.sha256(frame)
            stage.CORRECTED_EXPECTED_N = 1
            stage.OUT = root / "out"
            stage.OUT.mkdir()
            with self.assertRaisesRegex(ValueError, "P1/P2 nesting"):
                stage.make_downstream_input(frame)


class AnalysisContractTests(unittest.TestCase):
    def write_analysis_inputs(self, root: Path) -> tuple[Path, Path]:
        input_dir, output_dir = root / "inputs", root / "outputs"
        strata = ("S1_A1", "S1_A2", "S2", "S3", "S4")
        labels = (["definitive_AP"] * 20 + ["non_AP"] * 66
                  + ["probable_AP"] * 57 + ["indeterminate"] * 97)
        rows = []
        for i, label in enumerate(labels):
            rows.append({"stratum": strata[i % len(strata)], "final_label": label, "weight": 1000 / 48,
                         "P0": str(i % 2 == 0), "P1": str(i % 4 == 0),
                         "enzyme_ge3": str(i % 5 == 0), "has_enzyme": str(i % 3 == 0),
                         "pain_pos": str(i % 7 == 0), "pain_neg": "False",
                         "image_pos": str(i % 11 == 0), "image_neg": "False"})
        write_csv(input_dir / "validation_inputs.csv", rows, list(rows[0]))
        design = [{"stratum": s, "patient_pool_N": 1000, "formal_sample_n": 160,
                   "development_n": 112, "validation_n": 48} for s in strata]
        write_csv(input_dir / "sampling_design_inputs.csv", design, list(design[0]))
        return input_dir, output_dir

    def test_reference_metrics_include_denominators_effective_n_and_draw_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            input_dir, output_dir = self.write_analysis_inputs(Path(tmp))
            analysis.INPUT, analysis.OUTPUT = input_dir, output_dir
            analysis.OUTPUT.mkdir()
            with patch.object(analysis, "REF_BOOT", 24):
                summary = analysis.run_reference()
            self.assertEqual(summary["validation_records"], 240)
            with (output_dir / "BENCHMARK_METRICS.csv").open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 5 * 3 * 4 * 2)
            for row in rows:
                self.assertGreater(int(row["metric_denominator_n"]), 0)
                self.assertGreater(float(row["metric_denominator_weight_sq"]), 0)
                self.assertGreater(float(row["metric_effective_n_kish"]), 0)
                self.assertLessEqual(int(row["bootstrap_valid_draws"]), 24)
                expected_ess = (float(row["metric_denominator_weight"]) ** 2
                                / float(row["metric_denominator_weight_sq"]))
                self.assertAlmostEqual(float(row["metric_effective_n_kish"]), expected_ess)
            with (output_dir / "P3_SENSITIVITY_SUPPLEMENT_TABLE6.csv").open(
                encoding="utf-8", newline=""
            ) as handle:
                ablations = list(csv.DictReader(handle))
            self.assertEqual(len(ablations), 4 * 4 * 2)
            self.assertTrue(all(row["metric_denominator_weight_sq"] for row in ablations))
            self.assertTrue(all(row["metric_effective_n_kish"] for row in ablations))
            with (output_dir / "P3_RULE_CONCORDANCE.csv").open(encoding="utf-8", newline="") as handle:
                concordance = list(csv.DictReader(handle))
            self.assertEqual(len(concordance), 5 * 2)
            self.assertTrue(all(0 < int(row["bootstrap_valid_draws"]) <= 24 for row in concordance))

    def test_downstream_bootstrap_is_patient_paired_and_preserves_all_admissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            input_dir, output_dir = Path(tmp) / "inputs", Path(tmp) / "outputs"
            input_dir.mkdir()
            output_dir.mkdir()
            rows = []
            for patient in range(8):
                for admission in range(2):
                    p0 = patient < 6
                    rows.append({"cluster_token": f"pt{patient}", "P0": int(p0),
                                 "P1": int(patient < 4), "P2": int(patient < 2),
                                 "P3": int(patient in (3, 6, 7)), "death": int((patient + admission) % 5 == 0),
                                 "icu_use": int(patient % 2 == 0), "los_days": 2.0 + admission})
            write_csv(input_dir / "mimic_admission_cluster_outcomes.csv", rows, list(rows[0]))
            totals = {p: {"n": sum(r[p] for r in rows),
                          "deaths": sum(r[p] * r["death"] for r in rows)} for p in ("P0", "P1", "P2", "P3")}
            data = {"transport": {"MIMIC": {"base_n": len(rows), "yield": {p: totals[p]["n"] for p in totals},
                                                       "deaths": {p: totals[p]["deaths"] for p in totals}}}}
            analysis.INPUT, analysis.OUTPUT = input_dir, output_dir
            with patch.object(analysis, "DOWNSTREAM_BOOT", 80):
                summary = analysis.run_downstream(data)
            self.assertEqual(summary["patient_clusters"], 8)
            self.assertTrue(summary["P1_nested_in_P0_admission_level"])
            self.assertTrue(summary["P2_nested_in_P0_admission_level"])
            self.assertGreater(summary["bootstrap_valid_draws_P1_minus_P0"], 0)
            self.assertEqual(summary["bootstrap_replicates"], 80)
            self.assertEqual(summary["base_admissions"], 16)
            self.assertTrue((output_dir / "MIMIC_P0_SECONDARY_ONLY.csv").is_file())
            self.assertTrue((output_dir / "MIMIC_SET_DECOMPOSITION.csv").is_file())
            self.assertTrue((output_dir / "MIMIC_MEMBERSHIP_PATTERNS.csv").is_file())
            with (output_dir / "MIMIC_PAIRED_DOWNSTREAM_BOOTSTRAP.csv").open(encoding="utf-8", newline="") as handle:
                bootstrap = list(csv.DictReader(handle))
            self.assertTrue(all("multiplicity preserved" in row["unit"] for row in bootstrap))
            self.assertTrue(all(int(row["bootstrap_replicates_requested"]) == 80 for row in bootstrap))
            rows[0]["P0"] = 0
            rows[0]["P1"] = 1
            write_csv(input_dir / "mimic_admission_cluster_outcomes.csv", rows, list(rows[0]))
            with patch.object(analysis, "DOWNSTREAM_BOOT", 1):
                with self.assertRaisesRegex(ValueError, "P1 is not nested within P0"):
                    analysis.run_downstream(data)

    def test_fixed_paired_draw_preserves_multiplicity_and_all_cluster_admissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            input_dir, output_dir = Path(tmp) / "inputs", Path(tmp) / "outputs"
            input_dir.mkdir()
            output_dir.mkdir()
            rows = [
                {"cluster_token": "p0", "P0": 1, "P1": 1, "P2": 1, "P3": 1,
                 "death": 1, "icu_use": 0, "los_days": 1.0},
                {"cluster_token": "p0", "P0": 1, "P1": 0, "P2": 1, "P3": 1,
                 "death": 0, "icu_use": 1, "los_days": 2.0},
                {"cluster_token": "p1", "P0": 1, "P1": 1, "P2": 1, "P3": 1,
                 "death": 1, "icu_use": 0, "los_days": 3.0},
                {"cluster_token": "p2", "P0": 1, "P1": 0, "P2": 0, "P3": 1,
                 "death": 0, "icu_use": 0, "los_days": 4.0},
                {"cluster_token": "p2", "P0": 1, "P1": 0, "P2": 0, "P3": 1,
                 "death": 0, "icu_use": 0, "los_days": 5.0},
                {"cluster_token": "p2", "P0": 1, "P1": 0, "P2": 0, "P3": 1,
                 "death": 0, "icu_use": 0, "los_days": 6.0},
            ]
            write_csv(input_dir / "mimic_admission_cluster_outcomes.csv", rows, list(rows[0]))
            totals = {p: {"n": sum(r[p] for r in rows),
                          "deaths": sum(r[p] * r["death"] for r in rows)} for p in ("P0", "P1", "P2", "P3")}
            data = {"transport": {"MIMIC": {"base_n": len(rows),
                    "yield": {p: totals[p]["n"] for p in totals},
                    "deaths": {p: totals[p]["deaths"] for p in totals}}}}
            analysis.INPUT, analysis.OUTPUT = input_dir, output_dir

            class FixedRng:
                calls = 0

                def integers(self, low, high, size):
                    self.calls += 1
                    if (low, high, size) != (0, 3, 3):
                        raise AssertionError((low, high, size))
                    return analysis.np.array([0, 0, 1])

            fixed_rng = FixedRng()
            with patch.object(analysis.np.random, "default_rng", return_value=fixed_rng):
                with patch.object(analysis, "DOWNSTREAM_BOOT", 1):
                    summary = analysis.run_downstream(data)
            self.assertEqual(summary["patient_clusters"], 3)
            self.assertEqual(fixed_rng.calls, 4)
            with (output_dir / "MIMIC_PAIRED_DOWNSTREAM_BOOTSTRAP.csv").open(
                encoding="utf-8", newline=""
            ) as handle:
                paired = list(csv.DictReader(handle))
            p1_vs_p0 = next(row for row in paired if row["comparison"] == "P1_minus_P0")
            self.assertAlmostEqual(float(p1_vs_p0["point_difference_B_minus_A"]), 2 / 3)
            self.assertAlmostEqual(float(p1_vs_p0["bootstrap_median"]), 0.4)
            self.assertAlmostEqual(float(p1_vs_p0["ci_lower"]), 0.4)
            self.assertAlmostEqual(float(p1_vs_p0["ci_upper"]), 0.4)
            self.assertEqual(int(p1_vs_p0["bootstrap_valid_draws"]), 1)

    def test_approved_external_context_counts_are_frozen(self):
        context = {"eICU": {"base_n": 200859, "P0": 667, "P2_proxy": 484},
                   "NWICU": {"base_n": 61843, "P0": 580, "P2": 343}}
        stage.validate_approved_external_context(context)
        analysis.validate_approved_external_context(context)
        context["eICU"]["P2_proxy"] = 485
        with self.assertRaisesRegex(ValueError, "approved"):
            stage.validate_approved_external_context(context)
        with self.assertRaisesRegex(ValueError, "approved"):
            analysis.validate_approved_external_context(context)

    def test_manifest_hashes_cover_admissions_and_frozen_aggregate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir, output_dir = root / "inputs", root / "outputs"
            input_dir.mkdir()
            output_dir.mkdir()
            validation = input_dir / "validation_inputs.csv"
            design = input_dir / "sampling_design_inputs.csv"
            write_csv(validation, [{"stratum": "S1_A1"}], ["stratum"])
            write_csv(design, [{"stratum": "S1_A1"}], ["stratum"])
            admissions = input_dir / "mimic_admission_cluster_outcomes.csv"
            patients = input_dir / "mimic_patient_cluster_counts.csv"
            write_csv(admissions, [{"cluster_token": "p0", "icu_use": 0, "los_days": 1.0}],
                      ["cluster_token", "icu_use", "los_days"])
            write_csv(patients, [{"cluster_token": "p0", "n_P0": 1}], ["cluster_token", "n_P0"])
            aggregate_path = input_dir / "aggregate_context_inputs.json"
            aggregate_payload = {"transport": {
                "MIMIC": {"base_n": 3}, "eICU": {"base_n": 200859, "P0": 667, "P2_proxy": 484},
                "NWICU": {"base_n": 61843, "P0": 580, "P2": 343}, "SICdb": {}, "HiRID": {},
            }}
            aggregate_path.write_text(json.dumps(aggregate_payload), encoding="utf-8")
            manifest_path = input_dir / "input_manifest.json"
            digest = "a" * 64
            manifest = {
                "reference": {
                    "corrected_frame_sha256": digest, "corrected_frame_rows": 3,
                    "reference_label_source": {"filename": "AI_ASSISTED_REFERENCE_SET.csv",
                        "path": "03_reference_standard/AI_ASSISTED_REFERENCE_SET.csv", "sha256": "b" * 64},
                    "source_hashes": {"AI_ASSISTED_REFERENCE_SET.csv": "b" * 64},
                    "validation_inputs.csv": {"sha256": analysis.sha256(validation)},
                    "sampling_design_inputs.csv": {"sha256": analysis.sha256(design)},
                },
                "downstream": {
                    "source_hash": digest, "base_admissions": 3,
                    "mimic_admission_cluster_outcomes.csv": {"sha256": analysis.sha256(admissions)},
                    "mimic_patient_cluster_counts.csv": {"sha256": analysis.sha256(patients)},
                },
                "aggregate": {
                    "aggregate_context_inputs.json": {"sha256": analysis.sha256(aggregate_path)},
                    "approved_external_context_counts": analysis.APPROVED_EXTERNAL_CONTEXT_COUNTS,
                },
                "corrected_extraction": {
                    "completion_status": "COMPLETE", "pending_stages": [], "frame_sha256": digest,
                    "summary_sha256": "c" * 64,
                    "frame_rows": 3, "expected_frame_rows": 3,
                    "production_expected_frame_rows": analysis.PRODUCTION_EXPECTED_FRAME_ROWS,
                    "expected_rows_overridden": True,
                },
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            analysis.validate_staged_inputs(manifest_path, expected_frame_rows=3)
            analysis.reference_label_source_from_manifest(manifest_path, expected_frame_rows=3)
            write_csv(admissions, [{"cluster_token": "p1-edited", "icu_use": 1, "los_days": 9.0}],
                      ["cluster_token", "icu_use", "los_days"])
            with self.assertRaisesRegex(ValueError, "downstream.*SHA-256"):
                analysis.validate_staged_inputs(manifest_path, expected_frame_rows=3)
            manifest["downstream"]["mimic_admission_cluster_outcomes.csv"]["sha256"] = analysis.sha256(admissions)
            manifest["downstream"]["source_hash"] = "d" * 64
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "source hash differs"):
                analysis.validate_staged_inputs(manifest_path, expected_frame_rows=3)
            manifest["downstream"]["source_hash"] = digest
            aggregate_payload["transport"]["eICU"]["P2_proxy"] = 485
            aggregate_path.write_text(json.dumps(aggregate_payload), encoding="utf-8")
            manifest["aggregate"]["aggregate_context_inputs.json"]["sha256"] = analysis.sha256(aggregate_path)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "approved frozen context"):
                analysis.validate_staged_inputs(manifest_path, expected_frame_rows=3)

    def test_output_hashes_ignore_unlisted_stale_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            for name in analysis.DELIVERABLE_OUTPUTS:
                (output_dir / name).write_text(name, encoding="utf-8")
            (output_dir / "private_stale_result.csv").write_text("old", encoding="utf-8")
            hashes = analysis.delivered_output_hashes(output_dir)
            self.assertEqual(set(hashes), analysis.DELIVERABLE_OUTPUTS)

    def test_existing_complete_output_is_not_modified_by_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            marker = output_dir / "analysis_summary.json"
            original = '{"completion_status":"COMPLETE","previous_run":true}'
            marker.write_text(original, encoding="utf-8")
            with patch.object(analysis, "OUTPUT", output_dir):
                with self.assertRaisesRegex(FileExistsError, "must be empty"):
                    analysis.main()
            self.assertEqual(marker.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main(verbosity=2)
