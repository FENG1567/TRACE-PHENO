"""Create minimal identifier-free inputs for the restricted reanalysis."""
from __future__ import annotations

import argparse
import csv
import os
import hashlib
import json
import secrets
from datetime import datetime
from collections import Counter, defaultdict
from pathlib import Path


PROJECT = None
OUT = Path(__file__).resolve().parent / "inputs"
CORRECTED_FRAME: Path | None = None
CORRECTED_SUMMARY: dict[str, object] | None = None
SEED_REFERENCE = 20260816
SEED_DOWNSTREAM = 20260815
PRODUCTION_EXPECTED_FRAME_ROWS = 546_028
APPROVED_EXTERNAL_CONTEXT_COUNTS = {
    "eICU": {"base_n": 200859, "P0": 667, "P2_proxy": 484},
    "NWICU": {"base_n": 61843, "P0": 580, "P2": 343},
}
CORRECTED_FRAME_SHA256: str | None = None
CORRECTED_SUMMARY_SHA256: str | None = None
CORRECTED_EXPECTED_N: int | None = None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def write_csv(path: Path, rows: list[dict[str, object]], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)


def truth(value: str | None) -> bool:
    return value == "True"


REFERENCE_LABEL_COLUMNS = {"review_case_id", "variant", "final_label"}


def validate_reference_label_file(path: Path, ref_dir: Path) -> Path:
    """Validate the selected label table's location, format, and required header."""
    if not path.is_file():
        raise FileNotFoundError(f"reference label file does not exist or is not a file: {path}")
    try:
        path.relative_to(ref_dir)
    except ValueError as exc:
        raise ValueError(f"reference label file must be inside {ref_dir}: {path}") from exc
    if path.suffix.lower() != ".csv":
        raise ValueError(f"reference label file must be a .csv file: {path}")
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle), None)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ValueError(f"cannot read reference label CSV {path}: {exc}") from exc
    if not header:
        raise ValueError(f"reference label CSV is empty or has no header: {path}")
    if len(header) != len(set(header)):
        raise ValueError(f"reference label CSV has duplicate column names: {path}")
    missing = sorted(REFERENCE_LABEL_COLUMNS.difference(header))
    if missing:
        raise ValueError(f"reference label CSV is missing required columns {missing}: {path}")
    return path


def resolve_reference_labels(ref_dir: Path, requested_path: str | Path | None = None) -> Path:
    """Resolve a sole candidate by default, or validate an explicit selection.

    Relative explicit paths are interpreted under ``ref_dir``. The canonical
    filename has no priority when other candidate label tables are present.
    """
    ref_dir = ref_dir.expanduser().resolve()
    if requested_path is not None:
        supplied = Path(requested_path).expanduser()
        candidate = supplied if supplied.is_absolute() else ref_dir / supplied
        try:
            candidate = candidate.resolve(strict=True)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"--reference-label-file does not exist: {candidate}") from exc
        return validate_reference_label_file(candidate, ref_dir)

    candidates = sorted(
        p.resolve()
        for p in ref_dir.glob("*REFERENCE*SET*.csv")
        if p.is_file()
    )
    if len(candidates) == 1:
        return validate_reference_label_file(candidates[0], ref_dir)
    if not candidates:
        raise FileNotFoundError(
            f"no reference label CSV matching '*REFERENCE*SET*.csv' found in {ref_dir}; "
            "supply --reference-label-file with the intended CSV filename"
        )
    names = "\n".join(f"  - {p.name}" for p in candidates)
    raise ValueError(
        f"ambiguous reference label CSVs in {ref_dir}:\n{names}\n"
        "select the intended table with --reference-label-file <filename> "
        f"(a relative path is resolved under {ref_dir})"
    )


def corrected_flags_by_hadm(
    frame_path: Path,
    summary_path: Path,
    expected_n: int = PRODUCTION_EXPECTED_FRAME_ROWS,
) -> dict[str, dict[str, str]]:
    """Load only corrected extraction flags after COMPLETE/status/hash validation."""
    global CORRECTED_SUMMARY, CORRECTED_FRAME_SHA256, CORRECTED_SUMMARY_SHA256, CORRECTED_EXPECTED_N
    if type(expected_n) is not int or expected_n <= 0:
        raise ValueError("expected_n must be a positive integer")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("completion_status") != "COMPLETE" or summary.get("pending_stages") != []:
        raise ValueError("corrected extraction is not COMPLETE or still has pending stages")
    if summary.get("output_file") != "corrected_frame.csv":
        raise ValueError("corrected extraction summary does not identify corrected_frame.csv")
    actual_hash = sha256(frame_path)
    summary_hash = sha256(summary_path)
    if summary.get("output_frame_sha256") != actual_hash:
        raise ValueError("corrected frame SHA-256 does not match its COMPLETE extraction summary")
    required = {
        "hadm_id", "subject_id", "admittime", "dischtime", "deathtime", "n_icustays",
        "icd_ap_any", "icd_ap_primary", "enz_any", "enz_full_ge3", "text_pain_pos",
        "text_pain_neg", "img_pos", "img_neg", "stratum",
    }
    rows: dict[str, dict[str, str]] = {}
    n = 0
    with frame_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = sorted(required.difference(reader.fieldnames or []))
        if missing:
            raise ValueError(f"corrected frame is missing required columns {missing}")
        for row in reader:
            n += 1
            hadm = row.get("hadm_id", "")
            subject = row.get("subject_id", "")
            if not hadm or not subject:
                raise ValueError("corrected frame contains a missing admission or patient key")
            if hadm in rows:
                raise ValueError("corrected frame contains duplicate admissions")
            for flag in ("icd_ap_any", "icd_ap_primary", "enz_any", "enz_full_ge3",
                         "text_pain_pos", "text_pain_neg", "img_pos", "img_neg"):
                if row.get(flag) not in ("True", "False"):
                    raise ValueError(f"corrected frame has an invalid Boolean value for {flag}")
            rows[hadm] = row
    expected_rows = summary.get("frame_rows")
    if not isinstance(expected_rows, int) or expected_rows != n:
        raise ValueError("corrected frame row count does not match its COMPLETE summary")
    if n != expected_n:
        raise ValueError(f"corrected frame has {n} rows; expected exactly {expected_n}")
    if summary.get("expected_frame_rows") not in (None, n):
        raise ValueError("corrected frame row count differs from expected_frame_rows")
    if sha256(frame_path) != actual_hash or sha256(summary_path) != summary_hash:
        raise ValueError("corrected frame or extraction summary changed during validation")
    CORRECTED_SUMMARY = summary
    CORRECTED_FRAME_SHA256 = actual_hash
    CORRECTED_SUMMARY_SHA256 = summary_hash
    CORRECTED_EXPECTED_N = expected_n
    return rows


def make_reference_inputs(labels_path: Path, corrected: dict[str, dict[str, str]]) -> dict[str, dict[str, object]]:
    ref_dir = PROJECT / "03_reference_standard"
    split_path = ref_dir / "DEV_VALIDATION_SPLIT.csv"
    packet_path = ref_dir / "PACKET_MANIFEST.csv"
    design_path = ref_dir / "SAMPLING_WEIGHTS.json"

    strict_labels = {
        row["review_case_id"]: row["final_label"]
        for row in read_csv(labels_path)
        if row["variant"] == "strict"
    }
    packet_rows = read_csv(packet_path)
    packet_case = {row["hadm_id"]: row["review_case_id"] for row in packet_rows}
    sample_path = ref_dir / "FORMAL_SAMPLE_LIST.csv"
    pilot_path = ref_dir / "PILOT_SAMPLE_LIST.csv"
    sample_rows = read_csv(sample_path)
    pilot_rows = read_csv(pilot_path)
    split_rows = read_csv(split_path)
    val = [row for row in split_rows if row["split"] == "val"]
    split_counts = Counter(row["split"] for row in split_rows)
    # Interpret the filenames using the observed sets: FORMAL_SAMPLE_LIST has
    # the 800 formal admissions and equals the dev/validation split. The
    # 900-case packet/label set is 100 pilot + those 800 formal admissions.
    sample_hadm = {row["hadm_id"] for row in sample_rows if row.get("hadm_id")}
    pilot_hadm = {row["hadm_id"] for row in pilot_rows if row.get("hadm_id")}
    split_hadm = {row["hadm_id"] for row in split_rows if row.get("hadm_id")}
    packet_hadm = {row["hadm_id"] for row in packet_rows if row.get("hadm_id")}
    packet_cases = {row["review_case_id"] for row in packet_rows if row.get("review_case_id")}
    strict_case_rows = [row for row in read_csv(labels_path) if row["variant"] == "strict"]
    strict_cases = {row["review_case_id"] for row in strict_case_rows if row.get("review_case_id")}
    if (
        len(sample_rows) != 800 or len(sample_hadm) != 800
        or len(pilot_rows) != 100 or len(pilot_hadm) != 100
        or len(split_rows) != 800 or len(split_hadm) != 800
        or (split_counts["dev"], split_counts["val"]) != (560, 240)
        or set(split_counts) != {"dev", "val"}
        or sample_hadm != split_hadm
        or pilot_hadm & sample_hadm
        or len(pilot_hadm | sample_hadm) != 900
        or packet_hadm != pilot_hadm | sample_hadm
        or packet_cases != strict_cases
        or len(packet_case) != len(packet_rows)
        or len(packet_cases) != len(packet_rows)
        or len(strict_cases) != len(strict_case_rows)
    ):
        raise ValueError(
            "Frozen reference-set audit failed: expected 800 formal = 560 dev + 240 val, "
            "100 disjoint pilot admissions, and packets/strict labels covering their "
            "900-case union"
        )
    if not val or len({row["hadm_id"] for row in val}) != len(val):
        raise ValueError("Validation sample is empty or has duplicate admissions")
    if any(not truth(row["representative"]) for row in val):
        raise ValueError("Validation rows do not all use the representative-patient unit")
    if len({row["subject_id"] for row in val}) != len(val):
        raise ValueError("Validation split contains repeated patients")

    design = json.loads(design_path.read_text(encoding="utf-8"))
    pools = {key: int(value) for key, value in design["patient_pools"].items()}
    val_by_stratum = Counter(row["pat_stratum"] for row in val)
    if set(val_by_stratum) != set(pools):
        raise ValueError("Validation strata do not match the frozen patient pools")

    staged: list[dict[str, object]] = []
    label_counts = Counter()
    for row in val:
        case_id = packet_case.get(row["hadm_id"])
        if case_id is None or case_id not in strict_labels:
            raise ValueError("A validation admission has no strict reference label")
        corrected_row = corrected.get(row["hadm_id"])
        if corrected_row is None:
            raise ValueError("a frozen validation admission is absent from the COMPLETE corrected frame")
        if corrected_row["stratum"] != row["pat_stratum"]:
            raise ValueError("corrected extraction changed a frozen validation stratum")
        label = strict_labels[case_id]
        label_counts[label] += 1
        staged.append(
            {
                "stratum": row["pat_stratum"],
                "final_label": label,
                "weight": pools[row["pat_stratum"]] / val_by_stratum[row["pat_stratum"]],
                "P0": truth(corrected_row["icd_ap_any"]),
                "P1": truth(corrected_row["icd_ap_primary"]),
                "enzyme_ge3": truth(corrected_row["enz_full_ge3"]),
                "has_enzyme": truth(corrected_row["enz_any"]),
                "pain_pos": truth(corrected_row["text_pain_pos"]),
                "pain_neg": truth(corrected_row["text_pain_neg"]),
                "image_pos": truth(corrected_row["img_pos"]),
                "image_neg": truth(corrected_row["img_neg"]),
            }
        )

    strict_n = label_counts["definitive_AP"] + label_counts["non_AP"]
    probable_pos_n = strict_n + label_counts["probable_AP"]
    probable_neg_n = strict_n + label_counts["probable_AP"]
    if (strict_n, label_counts["definitive_AP"], label_counts["non_AP"]) != (86, 20, 66):
        raise ValueError(f"Strict validation counts mismatch: {label_counts}")
    if probable_pos_n != 143 or probable_neg_n != 143:
        raise ValueError(f"Boundary-policy validation counts mismatch: {label_counts}")

    write_csv(
        OUT / "validation_inputs.csv",
        staged,
        [
            "stratum", "final_label", "weight", "P0", "P1", "enzyme_ge3", "has_enzyme",
            "pain_pos", "pain_neg", "image_pos", "image_neg",
        ],
    )
    design_rows = []
    formal_counts = Counter(row["pat_stratum"] for row in split_rows)
    dev_counts = Counter(row["pat_stratum"] for row in split_rows if row["split"] == "dev")
    for stratum in sorted(pools):
        design_rows.append(
            {
                "stratum": stratum,
                "patient_pool_N": pools[stratum],
                "formal_sample_n": formal_counts[stratum],
                "development_n": dev_counts[stratum],
                "validation_n": val_by_stratum[stratum],
            }
        )
    write_csv(
        OUT / "sampling_design_inputs.csv",
        design_rows,
        ["stratum", "patient_pool_N", "formal_sample_n", "development_n", "validation_n"],
    )
    label_source_path = labels_path.relative_to(PROJECT).as_posix()
    return {
        "corrected_frame_sha256": CORRECTED_FRAME_SHA256,
        "corrected_frame_rows": CORRECTED_EXPECTED_N,
        "validation_inputs.csv": {"rows": len(staged), "sha256": sha256(OUT / "validation_inputs.csv")},
        "sampling_design_inputs.csv": {"rows": len(design_rows), "sha256": sha256(OUT / "sampling_design_inputs.csv")},
        "counts": {
            "strict_n": strict_n,
            "strict_positive_n": label_counts["definitive_AP"],
            "strict_negative_n": label_counts["non_AP"],
            "probable_positive_policy_n": probable_pos_n,
            "probable_positive_n": label_counts["definitive_AP"] + label_counts["probable_AP"],
            "probable_negative_policy_n": probable_neg_n,
            "probable_negative_n": label_counts["definitive_AP"],
            "label_counts_in_validation": dict(label_counts),
        },
        "source_hashes": {p.name: sha256(p) for p in (split_path, labels_path, packet_path, design_path)},
        "reference_label_source": {
            "filename": labels_path.name,
            "path": label_source_path,
            "sha256": sha256(labels_path),
        },
        "source_relative_paths": [
            "03_reference_standard/DEV_VALIDATION_SPLIT.csv",
            label_source_path,
            "03_reference_standard/PACKET_MANIFEST.csv",
            "03_reference_standard/SAMPLING_WEIGHTS.json",
        ],
    }


def _parse_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("corrected frame contains an invalid admission/discharge timestamp") from exc


def make_downstream_input(frame_path: Path) -> dict[str, object]:
    values = ("P0", "P1", "P2", "P3")
    initial_hash = sha256(frame_path)
    if CORRECTED_FRAME_SHA256 is not None and initial_hash != CORRECTED_FRAME_SHA256:
        raise ValueError("corrected frame SHA-256 changed between validation and downstream staging")
    patient_tokens: dict[str, str] = {}
    totals = {p: {"n": 0, "deaths": 0} for p in values}
    total_rows = 0
    patient_counts: dict[str, dict[str, int]] = {}
    anonymous_admissions: list[dict[str, object]] = []
    with frame_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            total_rows += 1
            subject = row["subject_id"]
            token = patient_tokens.setdefault(subject, secrets.token_hex(12))
            counts = patient_counts.setdefault(token, {f"{x}_{p}": 0 for p in values for x in ("n", "d")})
            death = bool(row.get("deathtime"))
            icu_use = int((row.get("n_icustays") or "0") not in ("", "0"))
            admit = _parse_datetime(row.get("admittime", ""))
            discharge = _parse_datetime(row.get("dischtime", ""))
            los = None
            if admit is not None and discharge is not None:
                # The prespecified endpoint keeps every parseable timestamp
                # difference; staging must not introduce a positive-LOS filter.
                los = (discharge - admit).total_seconds() / 86400
            icd_any = truth(row.get("icd_ap_any"))
            icd_primary = truth(row.get("icd_ap_primary"))
            enzyme_ge3 = truth(row.get("enz_full_ge3"))
            has_enzyme = truth(row.get("enz_any"))
            pain = truth(row.get("text_pain_pos")) and not truth(row.get("text_pain_neg"))
            image = truth(row.get("img_pos"))
            memberships = {
                "P0": icd_any,
                "P1": icd_primary,
                "P2": icd_any and has_enzyme and enzyme_ge3,
                "P3": int(pain) + int(enzyme_ge3) + int(image) >= 2,
            }
            if (memberships["P1"] and not memberships["P0"]) or (
                memberships["P2"] and not memberships["P0"]
            ):
                raise ValueError("corrected admission violates P1/P2 nesting within P0")
            safe = {"cluster_token": token, **{p: int(member) for p, member in memberships.items()},
                    "death": int(death), "icu_use": icu_use, "los_days": "" if los is None else los}
            anonymous_admissions.append(safe)
            for phenotype, member in memberships.items():
                if member:
                    counts[f"n_{phenotype}"] += 1
                    counts[f"d_{phenotype}"] += int(death)
                    totals[phenotype]["n"] += 1
                    totals[phenotype]["deaths"] += int(death)

    final_hash = sha256(frame_path)
    if final_hash != initial_hash or (
        CORRECTED_FRAME_SHA256 is not None and final_hash != CORRECTED_FRAME_SHA256
    ):
        raise ValueError("corrected frame SHA-256 changed during downstream staging")
    if CORRECTED_EXPECTED_N is not None and total_rows != CORRECTED_EXPECTED_N:
        raise ValueError("downstream staging row count differs from the validated corrected frame")

    # Original subject/admission identifiers are replaced by random patient-cluster tokens.
    output_rows = [{"cluster_token": token, **summary} for token, summary in patient_counts.items()]
    fields = ["cluster_token"] + [f"{x}_{p}" for p in values for x in ("n", "d")]
    write_csv(OUT / "mimic_patient_cluster_counts.csv", output_rows, fields)
    write_csv(OUT / "mimic_admission_cluster_outcomes.csv", anonymous_admissions,
              ["cluster_token", *values, "death", "icu_use", "los_days"])
    return {
        "mimic_patient_cluster_counts.csv": {
            "rows": len(output_rows),
            "sha256": sha256(OUT / "mimic_patient_cluster_counts.csv"),
            "columns": fields,
            "contains_original_patient_or_admission_ids": False,
        },
        "mimic_admission_cluster_outcomes.csv": {
            "rows": len(anonymous_admissions),
            "sha256": sha256(OUT / "mimic_admission_cluster_outcomes.csv"),
            "columns": ["cluster_token", *values, "death", "icu_use", "los_days"],
            "contains_original_patient_or_admission_ids": False,
        },
        "source_hash": final_hash,
        "source_relative_path": "corrected_frame.csv",
        "source_rows": total_rows,
        "phenotype_death_totals": totals,
        "base_admissions": total_rows,
        "patient_clusters": len(output_rows),
        "random_cluster_tokens": True,
    }


def validate_approved_external_context(transport: dict[str, object]) -> None:
    """Reject internally consistent but unapproved external transport counts."""
    for context, expected in APPROVED_EXTERNAL_CONTEXT_COUNTS.items():
        values = transport.get(context)
        if not isinstance(values, dict):
            raise ValueError(f"frozen transport context is missing {context}")
        observed: dict[str, int] = {}
        for key in expected:
            raw = values.get(key)
            if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).isdigit():
                raise ValueError(f"{context} frozen count {key} is not an integer")
            observed[key] = int(raw)
        if observed != expected:
            raise ValueError(
                f"{context} frozen counts differ from the approved context: "
                f"observed={observed}, expected={expected}"
            )


def make_aggregate_inputs(downstream: dict[str, object], frozen_context_file: Path) -> dict[str, object]:
    """Retain frozen non-MIMIC transport context, refreshing MIMIC from corrected flags."""
    safe = json.loads(frozen_context_file.read_text(encoding="utf-8"))
    if not isinstance(safe, dict) or not isinstance(safe.get("transport"), dict):
        raise ValueError("frozen aggregate context must contain a transport object")
    transport = safe["transport"]
    required_contexts = {"MIMIC", "eICU", "NWICU", "SICdb", "HiRID"}
    if set(transport) != required_contexts:
        raise ValueError("frozen aggregate context has an unexpected transport-context set")
    validate_approved_external_context(transport)
    totals = downstream["phenotype_death_totals"]
    base_n = int(downstream["base_admissions"])
    transport["MIMIC"] = {
        "base_n": base_n,
        "yield": {p: int(totals[p]["n"]) for p in ("P0", "P1", "P2", "P3")},
        "deaths": {p: int(totals[p]["deaths"]) for p in ("P0", "P1", "P2", "P3")},
    }
    transport["eICU"]["P2_proxy_definition"] = (
        "P0 intersect any ICU-associated lipase >180 U/L or amylase >330 U/L record; "
        "all available labtime offsets were eligible; fixed literature thresholds, "
        "not local 3xULN and not the MIMIC -24/+48 hour window"
    )
    transport["NWICU"]["P2_definition"] = (
        "partial, lipase-only: P0 intersect lipase >=3x row-specific upper reference limit; "
        "unit/reference pairing caveat remains; this is not the eICU fixed-threshold proxy"
    )
    safe["downstream_prior"] = {
        "base_n": base_n,
        "P0_n": int(totals["P0"]["n"]),
        "P0_deaths": int(totals["P0"]["deaths"]),
        "P1_n": int(totals["P1"]["n"]),
        "P1_deaths": int(totals["P1"]["deaths"]),
        "source": "recomputed from COMPLETE corrected_frame.csv",
    }
    out = OUT / "aggregate_context_inputs.json"
    out.write_text(json.dumps(safe, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        out.name: {"sha256": sha256(out), "bytes": out.stat().st_size},
        "frozen_context_sha256": sha256(frozen_context_file),
        "frozen_context_source": frozen_context_file.name,
        "approved_external_context_counts": APPROVED_EXTERNAL_CONTEXT_COUNTS,
    }


def main() -> None:
    global PROJECT
    parser = argparse.ArgumentParser(description="Create identifier-free inputs in an authorized source environment.")
    parser.add_argument("--project-root", default=os.environ.get("TRACE_PHENO_PROJECT_ROOT"),
                        help="Path to the authorized trace_pheno project (or set TRACE_PHENO_PROJECT_ROOT).")
    parser.add_argument(
        "--reference-label-file",
        required=True,
        help=(
            "Exact reference-label CSV to use; relative paths are resolved under "
            "<project-root>/03_reference_standard."
        ),
    )
    parser.add_argument("--corrected-frame", required=True,
                        help="COMPLETE corrected_frame.csv produced by the reviewed extraction")
    parser.add_argument("--corrected-summary",
                        help="COMPLETE corrected_extraction_summary.json (defaults beside corrected frame)")
    parser.add_argument("--frozen-transport-context", required=True,
                        help="Frozen aggregate context JSON; only non-MIMIC values are retained")
    args = parser.parse_args()
    if not args.project_root:
        parser.error("supply --project-root or set TRACE_PHENO_PROJECT_ROOT")
    PROJECT = Path(args.project_root).expanduser().resolve()
    if not (PROJECT / "03_reference_standard").is_dir():
        parser.error("project root must contain 03_reference_standard")
    try:
        labels_path = resolve_reference_labels(PROJECT / "03_reference_standard", args.reference_label_file)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    OUT.mkdir(parents=True, exist_ok=True)
    corrected_frame = Path(args.corrected_frame).expanduser().resolve()
    corrected_summary = (Path(args.corrected_summary).expanduser().resolve()
                         if args.corrected_summary else corrected_frame.parent / "corrected_extraction_summary.json")
    frozen_context = Path(args.frozen_transport_context).expanduser().resolve()
    try:
        corrected = corrected_flags_by_hadm(corrected_frame, corrected_summary)
        reference_inputs = make_reference_inputs(labels_path, corrected)
        downstream_inputs = make_downstream_input(corrected_frame)
        aggregate_inputs = make_aggregate_inputs(downstream_inputs, frozen_context)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    frame_snapshot = CORRECTED_FRAME_SHA256
    summary_snapshot = CORRECTED_SUMMARY_SHA256
    if not frame_snapshot or not summary_snapshot:
        parser.error("corrected extraction snapshot was not validated")
    if (
        reference_inputs.get("corrected_frame_sha256") != frame_snapshot
        or downstream_inputs.get("source_hash") != frame_snapshot
        or sha256(corrected_frame) != frame_snapshot
        or sha256(corrected_summary) != summary_snapshot
    ):
        parser.error("corrected frame or summary changed across staging passes")
    manifest = {
        "purpose": "Minimal aggregate and de-identified inputs for restricted reproducible analyses",
        "reference_seed": SEED_REFERENCE,
        "reference_bootstrap_replicates": 5000,
        "downstream_seed": SEED_DOWNSTREAM,
        "downstream_bootstrap_replicates": 2000,
        "reference": reference_inputs,
        "downstream": downstream_inputs,
        "aggregate": aggregate_inputs,
        "corrected_extraction": {
            "summary_filename": corrected_summary.name,
            "summary_sha256": summary_snapshot,
            "frame_filename": corrected_frame.name,
            "frame_sha256": frame_snapshot,
            "completion_status": CORRECTED_SUMMARY["completion_status"] if CORRECTED_SUMMARY else None,
            "pending_stages": CORRECTED_SUMMARY["pending_stages"] if CORRECTED_SUMMARY else None,
            "frame_rows": len(corrected),
            "expected_frame_rows": CORRECTED_EXPECTED_N,
            "production_expected_frame_rows": PRODUCTION_EXPECTED_FRAME_ROWS,
            "expected_rows_overridden": CORRECTED_EXPECTED_N != PRODUCTION_EXPECTED_FRAME_ROWS,
        },
    }
    (OUT / "input_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
