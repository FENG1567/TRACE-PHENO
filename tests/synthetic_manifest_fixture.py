"""Explicit one-row synthetic manifest builder for input-contract tests."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

SYNTHETIC_EXPECTED_FRAME_ROWS = 1
PRODUCTION_EXPECTED_FRAME_ROWS = 546_028


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def write_valid_staged_manifest(
    input_dir: Path,
    reference_filename: str = "SYNTHETIC_REFERENCE_LABEL_SET.csv",
    reference_path: str | None = None,
) -> Path:
    """Write a complete, hash-consistent synthetic staged bundle.

    Callers must pass SYNTHETIC_EXPECTED_FRAME_ROWS to the production validator;
    its default remains the 546,028-row production guard.
    """
    input_dir.mkdir(parents=True, exist_ok=True)
    validation_bytes = b"stratum,final_label\nsynthetic,non_AP\n"
    sampling_bytes = b"stratum,patient_pool_N\nsynthetic,1\n"
    outcomes_bytes = b"hadm_id,subject_id\nh1,s1\n"
    patient_counts_bytes = b"subject_id,admissions\ns1,1\n"
    aggregate_bytes = json.dumps(
        {
            "transport": {
                "eICU": {"base_n": 200859, "P0": 667, "P2_proxy": 484},
                "NWICU": {"base_n": 61843, "P0": 580, "P2": 343},
            }
        },
        sort_keys=True,
    ).encode("utf-8")
    (input_dir / "validation_inputs.csv").write_bytes(validation_bytes)
    (input_dir / "sampling_design_inputs.csv").write_bytes(sampling_bytes)
    (input_dir / "mimic_admission_cluster_outcomes.csv").write_bytes(outcomes_bytes)
    (input_dir / "mimic_patient_cluster_counts.csv").write_bytes(patient_counts_bytes)
    (input_dir / "aggregate_context_inputs.json").write_bytes(aggregate_bytes)

    frame_digest = _digest(b"synthetic corrected frame snapshot with one row\n")
    reference_digest = "a" * 64
    if reference_path is None:
        reference_path = f"03_reference_standard/{reference_filename}"
    manifest = {
        "corrected_extraction": {
            "completion_status": "COMPLETE",
            "pending_stages": [],
            "frame_rows": SYNTHETIC_EXPECTED_FRAME_ROWS,
            "expected_frame_rows": SYNTHETIC_EXPECTED_FRAME_ROWS,
            "production_expected_frame_rows": PRODUCTION_EXPECTED_FRAME_ROWS,
            "expected_rows_overridden": True,
            "frame_sha256": frame_digest,
            "summary_sha256": _digest(b"synthetic corrected extraction summary\n"),
        },
        "reference": {
            "reference_label_source": {
                "filename": reference_filename,
                "path": reference_path,
                "sha256": reference_digest,
            },
            "source_hashes": {reference_filename: reference_digest},
            "corrected_frame_sha256": frame_digest,
            "corrected_frame_rows": SYNTHETIC_EXPECTED_FRAME_ROWS,
            "validation_inputs.csv": {
                "rows": 1,
                "sha256": _digest(validation_bytes),
            },
            "sampling_design_inputs.csv": {
                "rows": 1,
                "sha256": _digest(sampling_bytes),
            },
        },
        "downstream": {
            "source_hash": frame_digest,
            "base_admissions": SYNTHETIC_EXPECTED_FRAME_ROWS,
            "mimic_admission_cluster_outcomes.csv": {
                "filename": "mimic_admission_cluster_outcomes.csv",
                "sha256": _digest(outcomes_bytes),
            },
            "mimic_patient_cluster_counts.csv": {
                "filename": "mimic_patient_cluster_counts.csv",
                "sha256": _digest(patient_counts_bytes),
            },
        },
        "aggregate": {
            "aggregate_context_inputs.json": {
                "filename": "aggregate_context_inputs.json",
                "sha256": _digest(aggregate_bytes),
            },
            "approved_external_context_counts": {
                "eICU": {"base_n": 200859, "P0": 667, "P2_proxy": 484},
                "NWICU": {"base_n": 61843, "P0": 580, "P2": 343},
            },
        },
    }
    manifest_path = input_dir / "input_manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path
