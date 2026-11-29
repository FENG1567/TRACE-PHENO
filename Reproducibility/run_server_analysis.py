"""Run the aggregate-only TRACE-PHENO revision analyses in the restricted environment."""
from __future__ import annotations

import csv
import hashlib
import json
import platform
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

import numpy as np
from scipy.stats import beta


ROOT = Path(__file__).resolve().parent
INPUT = ROOT / "inputs"
OUTPUT = Path(os.environ.get("TRACE_PHENO_OUTPUT_DIR", str(ROOT / "outputs")))
PRODUCTION_EXPECTED_FRAME_ROWS = 546_028
REF_SEED = 20260816
REF_BOOT = 5000
DOWNSTREAM_SEED = 20260815
DOWNSTREAM_BOOT = 2000
STRATA = ["S1_A1", "S1_A2", "S2", "S3", "S4"]
POLICIES = {
    "strict": {"definitive_AP": 1, "non_AP": 0},
    "probable_positive": {"definitive_AP": 1, "probable_AP": 1, "non_AP": 0},
    "probable_negative": {"definitive_AP": 1, "probable_AP": 0, "non_AP": 0},
    "all_uncertain_positive": {
        "definitive_AP": 1,
        "probable_AP": 1,
        "indeterminate": 1,
        "non_AP": 0,
    },
    "all_uncertain_negative": {
        "definitive_AP": 1,
        "probable_AP": 0,
        "indeterminate": 0,
        "non_AP": 0,
    },
}
PHENOTYPES = ("P0", "P1", "P2", "P3")
CLINICAL_PHENOTYPES = ("P0", "P1", "P2")
METRICS = ("sensitivity", "specificity", "ppv", "npv")
CLINICAL_REFERENCE_STATUS = "Clinician-adjudicated reference (two independent clinicians; third adjudicator)"
P3_REFERENCE_STATUS = "Clinician-adjudicated reference (two independent clinicians; third adjudicator); P3 shares evidence rules and is rule concordance, not independent clinical validation"
APPROVED_EXTERNAL_CONTEXT_COUNTS = {
    "eICU": {"base_n": 200859, "P0": 667, "P2_proxy": 484},
    "NWICU": {"base_n": 61843, "P0": 580, "P2": 343},
}
DELIVERABLE_OUTPUTS = {
    "BENCHMARK_METRICS.csv", "BENCHMARK_CONFUSION.csv", "VALIDATION_POLICY_COUNTS.csv",
    "P3_RULE_CONCORDANCE.csv", "P3_CALIBRATION_POLICY.csv", "P3_SENSITIVITY_SUPPLEMENT_TABLE6.csv",
    "BOUNDARY_INTERVALS.csv", "SAMPLING_DESIGN.csv", "TRANSPORT_COMPUTABILITY.csv",
    "P0_TO_P2_RETENTION.csv", "MIMIC_COHORT_BURDEN.csv", "MIMIC_SET_DECOMPOSITION.csv",
    "MIMIC_P0_SECONDARY_ONLY.csv", "MIMIC_MEMBERSHIP_PATTERNS.csv",
    "MIMIC_PAIRED_DOWNSTREAM_BOOTSTRAP.csv", "analysis_summary.json",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(
        character in "0123456789abcdefABCDEF" for character in value
    )


def _verified_input_file(manifest_path: Path, metadata: object, name: str, section: str) -> Path:
    if not isinstance(metadata, dict):
        raise ValueError(f"input manifest is missing {section}.{name} metadata")
    filename = metadata.get("filename", name)
    digest = metadata.get("sha256")
    if filename != name or not _is_sha256(digest):
        raise ValueError(f"invalid {section}.{name} filename or SHA-256 metadata")
    path = manifest_path.parent / name
    if not path.is_file():
        raise FileNotFoundError(f"missing staged input {path}")
    if sha256(path) != digest.lower():
        raise ValueError(f"staged {section}.{name} SHA-256 does not match the input manifest")
    return path


def validate_approved_external_context(transport: dict[str, object]) -> None:
    for context, expected in APPROVED_EXTERNAL_CONTEXT_COUNTS.items():
        values = transport.get(context)
        if not isinstance(values, dict):
            raise ValueError(f"aggregate context is missing {context}")
        observed: dict[str, int] = {}
        for key in expected:
            raw = values.get(key)
            if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).isdigit():
                raise ValueError(f"aggregate context has invalid {context}.{key} count")
            observed[key] = int(raw)
        if observed != expected:
            raise ValueError(
                f"{context} counts differ from the approved frozen context: "
                f"observed={observed}, expected={expected}"
            )


def validate_staged_inputs(
    manifest_path: Path | None = None,
    expected_frame_rows: int = PRODUCTION_EXPECTED_FRAME_ROWS,
) -> dict[str, object]:
    """Verify all staged data hashes and the complete corrected-frame snapshot before outputs."""
    path = manifest_path or INPUT / "input_manifest.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"missing {path}; restage inputs with stage_inputs.py so the selected "
            "reference-label filename, path, and SHA-256 are recorded"
        )
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read staged input manifest {path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"{path} must contain a JSON object")
    extraction = manifest.get("corrected_extraction")
    if not isinstance(extraction, dict):
        raise ValueError(f"{path} does not record corrected_extraction metadata")
    expected_override = expected_frame_rows != PRODUCTION_EXPECTED_FRAME_ROWS
    if (
        extraction.get("completion_status") != "COMPLETE"
        or extraction.get("pending_stages") != []
        or extraction.get("frame_rows") != expected_frame_rows
        or extraction.get("expected_frame_rows") != expected_frame_rows
        or extraction.get("production_expected_frame_rows") != PRODUCTION_EXPECTED_FRAME_ROWS
        or extraction.get("expected_rows_overridden") is not expected_override
        or not _is_sha256(extraction.get("frame_sha256"))
        or not _is_sha256(extraction.get("summary_sha256"))
    ):
        raise ValueError("corrected extraction manifest is incomplete or has an invalid frame snapshot")

    reference = manifest.get("reference")
    source = reference.get("reference_label_source") if isinstance(reference, dict) else None
    if not isinstance(source, dict):
        raise ValueError(
            f"{path} does not record reference.reference_label_source; restage inputs "
            "with the updated stage_inputs.py before running the analysis"
        )

    filename = source.get("filename")
    source_path = source.get("path")
    digest = source.get("sha256")
    if not all(isinstance(value, str) and value for value in (filename, source_path, digest)):
        raise ValueError(f"invalid reference_label_source fields in {path}")
    relative_path = PurePosixPath(source_path)
    if relative_path.is_absolute() or ".." in relative_path.parts or relative_path.name != filename:
        raise ValueError(f"invalid reference-label source path in {path}: {source_path}")
    if not _is_sha256(digest):
        raise ValueError(f"invalid SHA-256 for reference-label source in {path}")
    if reference.get("corrected_frame_sha256") != extraction["frame_sha256"] or reference.get(
        "corrected_frame_rows"
    ) != expected_frame_rows:
        raise ValueError("reference staging did not use the validated corrected-frame snapshot")
    source_hashes = reference.get("source_hashes")
    if not isinstance(source_hashes, dict) or source_hashes.get(filename) != digest:
        raise ValueError(f"reference-label source SHA-256 does not match source_hashes in {path}")
    for staged_name in ("validation_inputs.csv", "sampling_design_inputs.csv"):
        staged_metadata = reference.get(staged_name)
        staged_digest = staged_metadata.get("sha256") if isinstance(staged_metadata, dict) else None
        if not _is_sha256(staged_digest):
            raise ValueError(f"missing or invalid SHA-256 for {staged_name} in {path}; restage inputs")
        staged_path = path.parent / staged_name
        if not staged_path.is_file():
            raise FileNotFoundError(
                f"missing staged reference input {staged_path}; restage inputs before analysis"
            )
        if sha256(staged_path) != staged_digest.lower():
            raise ValueError(
                f"staged {staged_name} SHA-256 does not match {path}; the manifest may be stale "
                "after a partial restage. Restage inputs before analysis"
            )
    downstream = manifest.get("downstream")
    aggregate = manifest.get("aggregate")
    if not isinstance(downstream, dict) or not isinstance(aggregate, dict):
        raise ValueError("input manifest is missing downstream or aggregate inputs")
    downstream_source_hash = downstream.get("source_hash")
    if not _is_sha256(downstream_source_hash) or downstream_source_hash.lower() != extraction["frame_sha256"].lower():
        raise ValueError("downstream staging source hash differs from the corrected-frame snapshot")
    if downstream.get("base_admissions") != expected_frame_rows:
        raise ValueError("downstream admission count differs from the corrected-frame snapshot")
    for name in ("mimic_admission_cluster_outcomes.csv", "mimic_patient_cluster_counts.csv"):
        _verified_input_file(path, downstream.get(name), name, "downstream")
    aggregate_path = _verified_input_file(
        path, aggregate.get("aggregate_context_inputs.json"), "aggregate_context_inputs.json", "aggregate"
    )
    if aggregate.get("approved_external_context_counts") != APPROVED_EXTERNAL_CONTEXT_COUNTS:
        raise ValueError("input manifest external-context counts differ from the approved frozen values")
    aggregate_data = json.loads(aggregate_path.read_text(encoding="utf-8"))
    transport = aggregate_data.get("transport") if isinstance(aggregate_data, dict) else None
    if not isinstance(transport, dict):
        raise ValueError("aggregate_context_inputs.json is missing transport contexts")
    validate_approved_external_context(transport)
    return manifest


def reference_label_source_from_manifest(
    manifest_path: Path | None = None,
    expected_frame_rows: int = PRODUCTION_EXPECTED_FRAME_ROWS,
) -> dict[str, str]:
    """Read and validate the selected reference-label source recorded at staging."""
    path = manifest_path or INPUT / "input_manifest.json"
    manifest = validate_staged_inputs(path, expected_frame_rows)
    reference = manifest.get("reference")
    source = reference.get("reference_label_source") if isinstance(reference, dict) else None
    if not isinstance(source, dict):
        raise ValueError(f"{path} does not record reference.reference_label_source")
    return {
        "filename": str(source["filename"]),
        "path": str(source["path"]),
        "sha256": str(source["sha256"]).lower(),
    }


def write_csv(path: Path, rows: list[dict[str, object]], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)


def as_bool(value: str) -> bool:
    return value.lower() == "true"


def prepare_reference() -> tuple[list[dict[str, object]], dict[str, int]]:
    raw = read_csv(INPUT / "validation_inputs.csv")
    design = read_csv(INPUT / "sampling_design_inputs.csv")
    weights = {r["stratum"]: int(r["patient_pool_N"]) for r in design}
    val_n = Counter(r["stratum"] for r in raw)
    rows: list[dict[str, object]] = []
    for r in raw:
        if r["stratum"] not in weights or val_n[r["stratum"]] < 1:
            raise ValueError("Invalid validation stratum")
        expected_weight = weights[r["stratum"]] / val_n[r["stratum"]]
        if not np.isclose(float(r["weight"]), expected_weight, rtol=0, atol=1e-10):
            raise ValueError("Input design weight does not equal patient pool / validation n")
        row: dict[str, object] = {
            "stratum": r["stratum"],
            "final_label": r["final_label"],
            "weight": float(r["weight"]),
            "P0": as_bool(r["P0"]),
            "P1": as_bool(r["P1"]),
        }
        enzyme = as_bool(r["enzyme_ge3"])
        row["P2"] = row["P0"] and as_bool(r["has_enzyme"]) and enzyme
        pain = as_bool(r["pain_pos"]) and not as_bool(r["pain_neg"])
        image = as_bool(r["image_pos"])
        image_conflict_resolved = as_bool(r["image_pos"]) and not as_bool(r["image_neg"])
        row["enzyme_ge3"] = enzyme
        row["pain_effective"] = pain
        row["image_pos"] = image
        row["image_neg"] = as_bool(r["image_neg"])
        row["P3"] = int(pain) + int(enzyme) + int(image) >= 2
        row["P3_conflict_resolved"] = int(pain) + int(enzyme) + int(image_conflict_resolved) >= 2
        row["P3_remove_pain"] = int(enzyme) + int(image) >= 2
        row["P3_remove_image"] = int(pain) + int(enzyme) >= 2
        rows.append(row)

    if any(row["P1"] and not row["P0"] for row in rows):
        raise ValueError("P1 is not nested within P0 in the validation admissions")

    label_counts = Counter(row["final_label"] for row in rows)
    strict = label_counts["definitive_AP"] + label_counts["non_AP"]
    pp = strict + label_counts["probable_AP"]
    if (len(rows), strict, label_counts["definitive_AP"], label_counts["non_AP"], pp) != (240, 86, 20, 66, 143):
        raise ValueError(f"Validation label counts failed frozen checks: {label_counts}")
    if {row["stratum"] for row in rows} != set(STRATA):
        raise ValueError(f"Reference-sample strata differ from the frozen design: {sorted(val_n)}")
    allowed_labels = {"definitive_AP", "non_AP", "probable_AP", "indeterminate"}
    unexpected_labels = sorted(set(label_counts).difference(allowed_labels))
    if unexpected_labels:
        raise ValueError(f"Unexpected reference labels: {unexpected_labels}")
    return rows, dict(val_n)


def label(row: dict[str, object], mapping: dict[str, int]) -> int | None:
    value = mapping.get(str(row["final_label"]))
    return value


def components(rows: list[dict[str, object]], phenotype: str, mapping: dict[str, int], weighted: bool) -> dict[str, float]:
    counts = {key: 0.0 for key in ("tp", "fp", "fn", "tn")}
    for row in rows:
        y = label(row, mapping)
        if y is None:
            continue
        predicted = bool(row[phenotype])
        weight = float(row["weight"]) if weighted else 1.0
        key = "tp" if predicted and y else "fp" if predicted else "fn" if y else "tn"
        counts[key] += weight
    return counts


def metric_values(c: dict[str, float]) -> dict[str, float | None]:
    def ratio(a: float, b: float) -> float | None:
        return a / (a + b) if a + b > 0 else None

    return {
        "sensitivity": ratio(c["tp"], c["fn"]),
        "specificity": ratio(c["tn"], c["fp"]),
        "ppv": ratio(c["tp"], c["fp"]),
        "npv": ratio(c["tn"], c["fn"]),
    }


def metric_denominators(c: dict[str, float]) -> dict[str, tuple[float, float]]:
    """Return success-weight and denominator-weight for each reported metric."""
    return {
        "sensitivity": (c["tp"], c["tp"] + c["fn"]),
        "specificity": (c["tn"], c["tn"] + c["fp"]),
        "ppv": (c["tp"], c["tp"] + c["fp"]),
        "npv": (c["tn"], c["tn"] + c["fn"]),
    }


def metric_denominator_weight_squares(
    rows: list[dict[str, object]], phenotype: str, mapping: dict[str, int], weighted: bool
) -> dict[str, float]:
    """Return sum(w^2) over each metric's actual denominator records."""
    squared = {name: 0.0 for name in METRICS}
    for row in rows:
        y = label(row, mapping)
        if y is None:
            continue
        predicted = bool(row[phenotype])
        denominator_membership = {
            "sensitivity": y == 1,
            "specificity": y == 0,
            "ppv": predicted,
            "npv": not predicted,
        }
        weight = float(row["weight"]) if weighted else 1.0
        for metric, included in denominator_membership.items():
            if included:
                squared[metric] += weight * weight
    return squared


def _agreement(rows: list[dict[str, object]], policy: dict[str, int], weighted: bool) -> float | None:
    denominator = numerator = 0.0
    for row in rows:
        y = label(row, policy)
        if y is None:
            continue
        weight = float(row["weight"]) if weighted else 1.0
        denominator += weight
        numerator += weight * (int(bool(row["P3"])) == y)
    return numerator / denominator if denominator else None


def bootstrap_reference(
    rows: list[dict[str, object]], policy: dict[str, int], phenotype: str, rng: np.random.Generator
) -> tuple[
    dict[str, tuple[float | None, float | None]],
    dict[str, tuple[float | None, float | None]],
    tuple[float | None, float | None],
    tuple[float | None, float | None],
    dict[str, dict[str, int]],
    dict[str, int],
]:
    by_stratum: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        by_stratum[str(row["stratum"])].append(row)
    weighted_draws: dict[str, list[float]] = defaultdict(list)
    unweighted_draws: dict[str, list[float]] = defaultdict(list)
    agreement_draws: dict[str, list[float]] = {"weighted": [], "unweighted": []}
    valid_draws: dict[str, dict[str, int]] = {"weighted": Counter(), "unweighted": Counter()}
    for _ in range(REF_BOOT):
        sample: list[dict[str, object]] = []
        for stratum in STRATA:
            pool = by_stratum[stratum]
            picks = rng.integers(0, len(pool), size=len(pool))
            sample.extend(pool[int(i)] for i in picks)
        for weighted, store in ((True, weighted_draws), (False, unweighted_draws)):
            values = metric_values(components(sample, phenotype, policy, weighted))
            scale = "weighted" if weighted else "unweighted"
            for name, value in values.items():
                if value is not None:
                    store[name].append(value)
                    valid_draws[scale][name] += 1
        if phenotype == "P3":
            for weighted, scale in ((True, "weighted"), (False, "unweighted")):
                agreement_value = _agreement(sample, policy, weighted)
                if agreement_value is not None:
                    agreement_draws[scale].append(agreement_value)

    def intervals(draws: dict[str, list[float]]) -> dict[str, tuple[float | None, float | None]]:
        output = {}
        for name in METRICS:
            values = draws.get(name, [])
            output[name] = (float(np.quantile(values, 0.025)), float(np.quantile(values, 0.975))) if values else (None, None)
        return output

    def agreement_interval(values: list[float]) -> tuple[float | None, float | None]:
        return (float(np.quantile(values, 0.025)), float(np.quantile(values, 0.975))) if values else (None, None)

    return (
        intervals(weighted_draws),
        intervals(unweighted_draws),
        agreement_interval(agreement_draws["weighted"]),
        agreement_interval(agreement_draws["unweighted"]),
        {scale: dict(counts) for scale, counts in valid_draws.items()},
        {scale: len(values) for scale, values in agreement_draws.items()},
    )


def kish_wilson(successes: float, total: float, total_w2: float, z: float = 1.959963984540054) -> tuple[float, float, float]:
    if total <= 0 or total_w2 <= 0:
        return (float("nan"), float("nan"), float("nan"))
    p = successes / total
    n_eff = total * total / total_w2
    z2 = z * z
    den = 1.0 + z2 / n_eff
    center = (p + z2 / (2 * n_eff)) / den
    half = z * np.sqrt(p * (1 - p) / n_eff + z2 / (4 * n_eff * n_eff)) / den
    lower = 0.0 if p == 0 else float(max(0, center - half))
    upper = 1.0 if p == 1 else float(min(1, center + half))
    return lower, upper, float(n_eff)


def clopper_pearson(successes: int, total: int, alpha: float = 0.05) -> tuple[float, float]:
    if total <= 0:
        return (float("nan"), float("nan"))
    low = 0.0 if successes == 0 else float(beta.ppf(alpha / 2, successes, total - successes + 1))
    high = 1.0 if successes == total else float(beta.ppf(1 - alpha / 2, successes + 1, total - successes))
    return low, high


def p3_sensitivity_interval(
    estimate: float | None,
    bootstrap_ci: tuple[float | None, float | None],
    scale: str,
    success_weight: float,
    denominator_weight: float,
    denominator_weight_sq: float,
    unweighted_successes: int,
    unweighted_denominator: int,
) -> tuple[float | None, float | None, bool, float | None, str, str]:
    """Replace only a zero-width P3 sensitivity bootstrap CI at an exact boundary."""
    raw_low, raw_high = bootstrap_ci
    bootstrap_method = (
        f"{REF_BOOT}-replicate stratified patient bootstrap"
        if raw_low is not None else "not estimated"
    )
    degenerate_boundary = estimate in (0.0, 1.0) and raw_low == raw_high == estimate
    boundary_effective_n_kish = None
    ci_lower, ci_upper = raw_low, raw_high
    ci_method = bootstrap_method
    if degenerate_boundary:
        if scale == "design_weighted":
            ci_lower, ci_upper, boundary_effective_n_kish = kish_wilson(
                success_weight, denominator_weight, denominator_weight_sq
            )
            ci_method = "Kish effective-n Wilson score interval for a degenerate boundary interval"
        elif scale == "unweighted_sample":
            ci_lower, ci_upper = clopper_pearson(unweighted_successes, unweighted_denominator)
            ci_method = "Clopper-Pearson exact interval for a degenerate boundary interval"
        else:
            raise ValueError(f"Unexpected P3 sensitivity scale: {scale}")
    return (
        ci_lower,
        ci_upper,
        degenerate_boundary,
        boundary_effective_n_kish,
        ci_method,
        bootstrap_method,
    )


def boundary_ci_rows(rows: list[dict[str, object]], policy_name: str, mapping: dict[str, int]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for phenotype in CLINICAL_PHENOTYPES:
        for metric in METRICS:
            weighted_num = weighted_den = weighted_den2 = 0.0
            unweighted_success = unweighted_n = 0
            for row in rows:
                y = label(row, mapping)
                if y is None:
                    continue
                pred = bool(row[phenotype])
                eligible = (
                    y == 1 if metric == "sensitivity" else
                    y == 0 if metric == "specificity" else
                    pred if metric == "ppv" else not pred
                )
                if not eligible:
                    continue
                if metric == "sensitivity":
                    success = pred
                elif metric == "specificity":
                    success = not pred
                elif metric == "ppv":
                    success = y == 1
                else:
                    success = y == 0
                w = float(row["weight"])
                weighted_den += w
                weighted_den2 += w * w
                weighted_num += w * int(success)
                unweighted_n += 1
                unweighted_success += int(success)
            low, high, n_eff = kish_wilson(weighted_num, weighted_den, weighted_den2)
            u_low, u_high = clopper_pearson(unweighted_success, unweighted_n)
            result.extend(
                [
                    {
                        "policy": policy_name,
                        "phenotype": phenotype,
                        "metric": metric,
                        "scale": "design_weighted",
                        "estimate": weighted_num / weighted_den if weighted_den else None,
                        "success_weight": weighted_num,
                        "denominator_weight": weighted_den,
                        "ci_lower": low,
                        "ci_upper": high,
                        "denominator_n": unweighted_n,
                        "effective_n_kish": n_eff,
                        "ci_method": "Kish effective-n Wilson score interval",
                    },
                    {
                        "policy": policy_name,
                        "phenotype": phenotype,
                        "metric": metric,
                        "scale": "unweighted_sample",
                        "estimate": unweighted_success / unweighted_n if unweighted_n else None,
                        "success_weight": unweighted_success,
                        "denominator_weight": unweighted_n,
                        "ci_lower": u_low,
                        "ci_upper": u_high,
                        "denominator_n": unweighted_n,
                        "effective_n_kish": None,
                        "ci_method": "Clopper-Pearson exact interval",
                    },
                ]
            )
    return result


def run_reference() -> dict[str, object]:
    rows, val_n = prepare_reference()
    rng = np.random.default_rng(REF_SEED)
    metric_rows: list[dict[str, object]] = []
    confusion_rows: list[dict[str, object]] = []
    rule_rows: list[dict[str, object]] = []
    calibration_rows: list[dict[str, object]] = []
    p3_sensitivity_rows: list[dict[str, object]] = []
    boundary_rows: list[dict[str, object]] = []
    policy_counts: list[dict[str, object]] = []

    for policy_name, mapping in POLICIES.items():
        eligible = [r for r in rows if label(r, mapping) is not None]
        positives = sum(label(r, mapping) == 1 for r in eligible)
        negatives = len(eligible) - positives
        policy_counts.append(
            {"policy": policy_name, "eligible_n": len(eligible), "positive_n": positives, "negative_n": negatives}
        )
        for phenotype in PHENOTYPES:
            wc = components(rows, phenotype, mapping, True)
            uc = components(rows, phenotype, mapping, False)
            weighted_values = metric_values(wc)
            unweighted_values = metric_values(uc)
            (weighted_ci, unweighted_ci, weighted_agreement_ci, unweighted_agreement_ci,
             valid_draws, valid_agreement_draws) = bootstrap_reference(rows, mapping, phenotype, rng)
            weighted_denoms = metric_denominators(wc)
            unweighted_denoms = metric_denominators(uc)
            weighted_den2 = metric_denominator_weight_squares(rows, phenotype, mapping, True)
            unweighted_den2 = metric_denominator_weight_squares(rows, phenotype, mapping, False)
            for scale, comp in (("design_weighted", wc), ("unweighted_sample", uc)):
                if phenotype in CLINICAL_PHENOTYPES:
                    confusion_rows.append(
                        {
                            "policy": policy_name,
                            "phenotype": phenotype,
                            "scale": scale,
                            "eligible_n": len(eligible),
                            "positive_n": positives,
                            "negative_n": negatives,
                            **comp,
                        }
                    )
            for scale, values, cis, denoms, valid_scale in (
                ("design_weighted", weighted_values, weighted_ci, weighted_denoms, "weighted"),
                ("unweighted_sample", unweighted_values, unweighted_ci, unweighted_denoms, "unweighted"),
            ):
                for metric in METRICS:
                    if phenotype in CLINICAL_PHENOTYPES:
                        success_weight, denominator_weight = denoms[metric]
                        denominator_weight_sq = (
                            weighted_den2[metric] if scale == "design_weighted" else unweighted_den2[metric]
                        )
                        effective_n_kish = (
                            denominator_weight * denominator_weight / denominator_weight_sq
                            if denominator_weight > 0 and denominator_weight_sq > 0 else None
                        )
                        metric_rows.append(
                            {
                                "policy": policy_name,
                                "phenotype": phenotype,
                                "scale": scale,
                                "metric": metric,
                                "estimate": values[metric],
                                "metric_denominator_n": int(unweighted_denoms[metric][1]),
                                "metric_numerator_n": int(unweighted_denoms[metric][0]),
                                "metric_denominator_weight": denominator_weight,
                                "metric_denominator_weight_sq": denominator_weight_sq,
                                "metric_numerator_weight": success_weight,
                                "metric_effective_n_kish": effective_n_kish,
                                "bootstrap_valid_draws": valid_draws[valid_scale].get(metric, 0),
                                "boundary_effective_n_kish": None,
                                "ci_lower": cis[metric][0],
                                "ci_upper": cis[metric][1],
                                "bootstrap_ci_lower": cis[metric][0],
                                "bootstrap_ci_upper": cis[metric][1],
                                "ci_level": 0.95,
                                "ci_method": f"{REF_BOOT}-replicate stratified patient bootstrap",
                                "ci_method_bootstrap": f"{REF_BOOT}-replicate stratified patient bootstrap",
                                "degenerate_boundary": False,
                                "eligible_n": len(eligible),
                                "positive_n": positives,
                                "negative_n": negatives,
                                "target_frame": "patient frame; one prespecified representative hospitalization per patient",
                                "reference_status": CLINICAL_REFERENCE_STATUS,
                            }
                        )
            if phenotype == "P3":
                for weighted, scale in ((True, "design_weighted"), (False, "unweighted_sample")):
                    agreement = _agreement(rows, mapping, weighted)
                    total = sum((float(r["weight"]) if weighted else 1.0) for r in eligible)
                    matches = agreement * total if agreement is not None else None
                    if weighted:
                        total_w2 = sum(float(r["weight"]) ** 2 for r in eligible)
                        robust_low, robust_high, effective_n = kish_wilson(float(matches or 0), total, total_w2)
                        raw_low, raw_high = weighted_agreement_ci
                    else:
                        match_n = sum(bool(r["P3"]) == label(r, mapping) for r in eligible)
                        robust_low, robust_high = clopper_pearson(match_n, len(eligible))
                        effective_n = None
                        raw_low, raw_high = unweighted_agreement_ci
                    degenerate_boundary = (
                        agreement in (0.0, 1.0)
                        and raw_low is not None
                        and raw_high == raw_low
                    )
                    if degenerate_boundary:
                        ci_low, ci_high = robust_low, robust_high
                        ci_method = "Kish effective-n Wilson score interval for a degenerate boundary interval" if weighted else "Clopper-Pearson exact interval for a degenerate boundary interval"
                    else:
                        ci_low, ci_high = raw_low, raw_high
                        ci_method = f"{REF_BOOT}-replicate stratified patient bootstrap" if raw_low is not None else "not estimated"
                    rule_rows.append(
                        {
                            "policy": policy_name,
                            "scale": scale,
                            "eligible_n": len(eligible),
                            "positive_n": positives,
                            "negative_n": negatives,
                            "weighted_or_sample_matches": matches,
                            "weighted_or_sample_eligible_total": total,
                            "rule_concordance": agreement,
                            "ci_lower": ci_low,
                            "ci_upper": ci_high,
                            "effective_n_kish": effective_n,
                            "bootstrap_ci_lower": raw_low,
                            "bootstrap_ci_upper": raw_high,
                            "bootstrap_valid_draws": valid_agreement_draws["weighted" if weighted else "unweighted"],
                            "ci_method": ci_method,
                            "ci_method_bootstrap": f"{REF_BOOT}-replicate stratified patient bootstrap" if raw_low is not None else "not estimated",
                            "degenerate_boundary": degenerate_boundary,
                            "reference_status": P3_REFERENCE_STATUS,
                        }
                    )
                    confusion = components(rows, "P3", mapping, weighted)
                    values = metric_values(confusion)
                    denominators = metric_denominators(confusion)
                    calibration_rows.append(
                        {
                            "policy": policy_name,
                            "scale": scale,
                            "eligible_n": len(eligible),
                            "positive_n": positives,
                            "negative_n": negatives,
                            "tp": confusion["tp"], "fp": confusion["fp"],
                            "fn": confusion["fn"], "tn": confusion["tn"],
                            "sensitivity": values["sensitivity"],
                            "specificity": values["specificity"],
                            "ppv": values["ppv"], "npv": values["npv"],
                            "predicted_positive_total": denominators["ppv"][1],
                            "observed_positive_rate_among_P3_positive": values["ppv"],
                            "predicted_negative_total": denominators["npv"][1],
                            "observed_negative_rate_among_P3_negative": values["npv"],
                            "rule_concordance": agreement,
                            "interpretation": "deterministic-rule agreement under the stated label policy; not probability calibration",
                        }
                    )
        boundary_rows.extend(boundary_ci_rows(rows, policy_name, mapping))

    # Supplementary Table 6 sensitivity set: keep clinician labels and the
    # original stratified patient-bootstrap design fixed while changing only P3.
    strict_mapping = POLICIES["strict"]
    for phenotype, variant in (
        ("P3", "primary"),
        ("P3_conflict_resolved", "image_conflict_resolved"),
        ("P3_remove_pain", "remove_pain"),
        ("P3_remove_image", "remove_image"),
    ):
        wc = components(rows, phenotype, strict_mapping, True)
        uc = components(rows, phenotype, strict_mapping, False)
        (weighted_ci, unweighted_ci, _, _, valid_draws,
         _) = bootstrap_reference(rows, strict_mapping, phenotype, rng)
        for scale, comp, cis, valid_scale in (
            ("design_weighted", wc, weighted_ci, "weighted"),
            ("unweighted_sample", uc, unweighted_ci, "unweighted"),
        ):
            denoms = metric_denominators(comp)
            values = metric_values(comp)
            den2 = metric_denominator_weight_squares(rows, phenotype, strict_mapping, scale == "design_weighted")
            for metric in METRICS:
                num, den = denoms[metric]
                unweighted_num, unweighted_den = metric_denominators(uc)[metric]
                denominator_weight_sq = den2[metric]
                (ci_lower, ci_upper, degenerate_boundary, boundary_effective_n_kish,
                 ci_method, ci_method_bootstrap) = p3_sensitivity_interval(
                    values[metric],
                    cis[metric],
                    scale,
                    num,
                    den,
                    denominator_weight_sq,
                    int(unweighted_num),
                    int(unweighted_den),
                )
                p3_sensitivity_rows.append(
                    {
                        "variant": variant,
                        "phenotype": phenotype,
                        "policy": "strict",
                        "scale": scale,
                        "metric": metric,
                        "estimate": values[metric],
                        "ci_lower": ci_lower,
                        "ci_upper": ci_upper,
                        "bootstrap_ci_lower": cis[metric][0],
                        "bootstrap_ci_upper": cis[metric][1],
                        "metric_denominator_n": int(unweighted_den),
                        "metric_numerator_n": int(unweighted_num),
                        "metric_denominator_weight": den,
                        "metric_denominator_weight_sq": denominator_weight_sq,
                        "metric_numerator_weight": num,
                        "metric_effective_n_kish": (
                            den * den / denominator_weight_sq
                            if den > 0 and denominator_weight_sq > 0 else None
                        ),
                        "bootstrap_valid_draws": valid_draws[valid_scale].get(metric, 0),
                        "ci_method": ci_method,
                        "ci_method_bootstrap": ci_method_bootstrap,
                        "degenerate_boundary": degenerate_boundary,
                        "boundary_effective_n_kish": boundary_effective_n_kish,
                    }
                )

    # Replace only zero-width bootstrap intervals at an exact boundary. Keep the
    # raw bootstrap bounds and method alongside the boundary-interval values.
    boundary_index = {
        (str(row["policy"]), str(row["phenotype"]), str(row["metric"]), str(row["scale"])): row
        for row in boundary_rows
    }
    for row in metric_rows:
        low = row["bootstrap_ci_lower"]
        high = row["bootstrap_ci_upper"]
        estimate = row["estimate"]
        if estimate in (0, 1) and low == high == estimate:
            boundary_row = boundary_index[(str(row["policy"]), str(row["phenotype"]), str(row["metric"]), str(row["scale"]))]
            row["ci_lower"] = boundary_row["ci_lower"]
            row["ci_upper"] = boundary_row["ci_upper"]
            row["ci_method"] = f"{boundary_row['ci_method']} for a degenerate boundary interval"
            row["degenerate_boundary"] = True
            row["boundary_effective_n_kish"] = boundary_row["effective_n_kish"]

    write_csv(OUTPUT / "BENCHMARK_METRICS.csv", metric_rows, list(metric_rows[0]))
    write_csv(OUTPUT / "BENCHMARK_CONFUSION.csv", confusion_rows, list(confusion_rows[0]))
    write_csv(OUTPUT / "VALIDATION_POLICY_COUNTS.csv", policy_counts, list(policy_counts[0]))
    write_csv(OUTPUT / "P3_RULE_CONCORDANCE.csv", rule_rows, list(rule_rows[0]))
    write_csv(OUTPUT / "P3_CALIBRATION_POLICY.csv", calibration_rows, list(calibration_rows[0]))
    write_csv(OUTPUT / "P3_SENSITIVITY_SUPPLEMENT_TABLE6.csv", p3_sensitivity_rows, list(p3_sensitivity_rows[0]))
    write_csv(OUTPUT / "BOUNDARY_INTERVALS.csv", boundary_rows, list(boundary_rows[0]))

    sampling_rows: list[dict[str, object]] = []
    for source in read_csv(INPUT / "sampling_design_inputs.csv"):
        n_formal = int(source["formal_sample_n"])
        n_val = int(source["validation_n"])
        pool = int(source["patient_pool_N"])
        sampling_rows.append(
            {
                **source,
                "formal_selection_probability": n_formal / pool,
                "formal_design_weight": pool / n_formal,
                "validation_selection_probability": n_val / pool,
                "validation_design_weight": pool / n_val,
                "sampling_unit": "patient",
            }
        )
    write_csv(OUTPUT / "SAMPLING_DESIGN.csv", sampling_rows, list(sampling_rows[0]))
    counts_by_policy = {row["policy"]: row for row in policy_counts}
    strict_counts = counts_by_policy["strict"]
    return {
        "validation_records": len(rows),
        "strict_validation_n": strict_counts["eligible_n"],
        "strict_positive_n": strict_counts["positive_n"],
        "strict_negative_n": strict_counts["negative_n"],
        "boundary_policy_validation_n": counts_by_policy["probable_positive"]["eligible_n"],
        "boundary_positive_counts": {
            "probable_positive": counts_by_policy["probable_positive"]["positive_n"],
            "probable_negative": counts_by_policy["probable_negative"]["positive_n"],
        },
        "all_uncertain_policy_validation_n": counts_by_policy["all_uncertain_positive"]["eligible_n"],
        "all_uncertain_positive_counts": {
            "all_uncertain_positive": counts_by_policy["all_uncertain_positive"]["positive_n"],
            "all_uncertain_negative": counts_by_policy["all_uncertain_negative"]["positive_n"],
        },
        "policy_counts": {
            row["policy"]: {
                "eligible_n": row["eligible_n"],
                "positive_n": row["positive_n"],
                "negative_n": row["negative_n"],
            }
            for row in policy_counts
        },
        "seed": REF_SEED,
        "bootstrap_replicates": REF_BOOT,
        "primary_phenotypes": list(CLINICAL_PHENOTYPES),
        "P3_reporting": "rule concordance, label-policy calibration table, and Supplementary Table 6 sensitivity variants",
    }


def make_transport_rows(data: dict[str, object]) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    ctx = data["transport"]
    # Only the five prespecified contexts are accepted.
    if list(ctx) != ["MIMIC", "eICU", "NWICU", "SICdb", "HiRID"]:
        raise ValueError("Unexpected transport contexts")
    validate_approved_external_context(ctx)
    matrix: list[dict[str, object]] = []

    def add(context: str, phenotype: str, status: str, base_n: int, count: int | None, note: str) -> None:
        matrix.append(
            {
                "context": context,
                "phenotype": phenotype,
                "status": status,
                "positive_yield": count,
                "analysis_unit_denominator": base_n,
                "yield_per_1000": count / base_n * 1000 if count is not None and base_n else None,
                "interpretation": note,
            }
        )

    m = ctx["MIMIC"]
    for p, status, note in (
        ("P0", "direct", "source benchmark cohort"),
        ("P1", "direct", "source benchmark cohort"),
        ("P2", "direct", "source benchmark cohort"),
        ("P3", "rule_concordance_only", "shared evidence rules; not independent clinical performance"),
        ("P4", "definitionally_equivalent_to_P3", "weighted threshold reduces to the same binary rule"),
    ):
        count = int(m["yield"]["P3"]) if p == "P4" else int(m["yield"][p])
        add("MIMIC", p, status, int(m["base_n"]), count, note)

    e = ctx["eICU"]
    for p, status, count, note in (
        ("P0", "adapted", e["P0"], "mixed ICD-9/10 parser"),
        ("P1", "partial", e["P1"], "diagnosis-priority semantics not independently verified"),
        ("P2_direct", e["P2_direct_status"], None, "contemporaneous local ULN unavailable"),
        ("P2_proxy", "proxy", e["P2_proxy"], e.get("P2_proxy_definition", "strict lipase >180 U/L or amylase >330 U/L on any ICU-associated labtime; fixed proxy, not site ULN or MIMIC -24/+48-hour window")),
        ("P3", e["P3_status"], None, "required domains are absent or semantically unsupported"),
        ("P4", e["P4_status"], None, "required evidence domains unavailable"),
    ):
        add("eICU", p, status, int(e["base_n"]), count, note)

    n = ctx["NWICU"]
    for p, status, count, note in (
        ("P0", "direct", n["P0"], "ICD-10 any-position"),
        ("P1", "partial", n["P1"], "seq_num 0/1 primary semantics remain unverified"),
        ("P2", "partial", n["P2"], n.get("P2_definition", "lipase-only partial rule; row-specific upper limit with unit/reference pairing caveat")),
        ("P3", n["P3_status"], None, "free text and imaging unavailable"),
        ("P4", n["P4_status"], None, "free text and imaging unavailable"),
    ):
        add("NWICU", p, status, int(n["base_n"]), count, note)

    s = ctx["SICdb"]
    for p, status, count, note in (
        ("P0", s["P0_status"], s["P0"], "only principal diagnosis is available; partial any-position mapping"),
        ("P1", "adapted", s["P1"], "source-specific principal ICD-10 field; first-billed equivalence is not established"),
        ("P2", s["P2_status"], None, "contemporaneous ULN unavailable"),
        ("P3", s["P3_P4_status"], None, "text and imaging unavailable"),
        ("P4", s["P3_P4_status"], None, "text and imaging unavailable"),
    ):
        add("SICdb", p, status, int(s["base_n"]), count, note)

    h = ctx["HiRID"]
    for p, status, note in (
        ("P0", "not_identifiable", "diagnostic domain absent; do not encode as negative"),
        ("P1", "not_identifiable", "diagnostic domain absent; do not encode as negative"),
        ("P2", "not_identifiable", "diagnostic domain absent"),
        ("P3", "not_computable", "required enzyme/text/imaging anchors absent"),
        ("P4", "not_identifiable", "required diagnostic evidence absent"),
    ):
        add("HiRID", p, status, int(h["base_n"]), None, note)

    e_decomp = e.get("P0_P2_decomposition")
    if not isinstance(e_decomp, dict):
        raise ValueError("eICU aggregate context is missing its P0/P2 decomposition")
    e_both = int(e_decomp["both"])
    e_only_p0 = int(e_decomp["only_P0"])
    e_only_p2 = int(e_decomp["only_P2"])
    if (
        e_both + e_only_p0 != int(e["P0"])
        or e_both + e_only_p2 != int(e["P2_proxy"])
        or e_only_p2 != 0
    ):
        raise ValueError("eICU P0/P2 decomposition does not reconcile")
    ncu = int(n["P0"])
    np2 = int(n["P2"])
    if ncu <= 0 or np2 < 0 or np2 > ncu:
        raise ValueError("NWICU partial P2 count does not reconcile with P0")
    retention = [
        {
            "context": "eICU",
            "p0_status": "adapted",
            "p2_status": "proxy",
            "analysis_unit_denominator": int(e["base_n"]),
            "p0_n": int(e["P0"]),
            "p2_n": int(e["P2_proxy"]),
            "p0_to_p2_retention": e_both / int(e["P0"]),
            "p0_excluded_after_p2": e_only_p0,
            "p2_outside_p0": e_only_p2,
            "nesting_check": (
                f"aggregate decomposition: both={e_both}, only P0={e_only_p0}, "
                f"only P2={e_only_p2}"
            ),
        },
        {
            "context": "NWICU",
            "p0_status": "direct",
            "p2_status": "partial",
            "analysis_unit_denominator": int(n["base_n"]),
            "p0_n": ncu,
            "p2_n": np2,
            "p0_to_p2_retention": np2 / ncu,
            "p0_excluded_after_p2": ncu - np2,
            "p2_outside_p0": 0,
            "nesting_check": (
                "partial lipase-only P2 is defined within P0; no independent "
                "row-level cross-tab is available in the frozen aggregate"
            ),
        },
    ]
    write_csv(
        OUTPUT / "TRANSPORT_COMPUTABILITY.csv",
        matrix,
        ["context", "phenotype", "status", "positive_yield", "analysis_unit_denominator", "yield_per_1000", "interpretation"],
    )
    write_csv(
        OUTPUT / "P0_TO_P2_RETENTION.csv",
        retention,
        ["context", "p0_status", "p2_status", "analysis_unit_denominator", "p0_n", "p2_n", "p0_to_p2_retention", "p0_excluded_after_p2", "p2_outside_p0", "nesting_check"],
    )
    return matrix, retention


def _outcome_summary(records: list[dict[str, object]]) -> dict[str, object]:
    n = len(records)
    deaths = sum(int(row["death"]) for row in records)
    icu_n = sum(int(row["icu_use"]) for row in records)
    los = [float(row["los_days"]) for row in records if row["los_days"] is not None]
    return {
        "admissions": n,
        "deaths": deaths,
        "mortality": deaths / n if n else None,
        "icu_admissions": icu_n,
        "icu_use": icu_n / n if n else None,
        "los_n": len(los),
        "los_median_days": float(np.median(los)) if los else None,
    }


def run_downstream(data: dict[str, object]) -> dict[str, object]:
    """Recompute MIMIC cohort outcomes and paired contrasts from corrected admissions."""
    source = INPUT / "mimic_admission_cluster_outcomes.csv"
    patients: dict[str, list[dict[str, object]]] = defaultdict(list)
    records: list[dict[str, object]] = []
    pattern_records: dict[str, list[dict[str, object]]] = defaultdict(list)
    totals = {p: {"n": 0, "deaths": 0} for p in PHENOTYPES}
    pair_components = {
        f"{a}_vs_{b}": {name: [] for name in ("both", f"only_{a}", f"only_{b}", "neither")}
        for a, b in (("P0", "P1"), ("P0", "P2"), ("P0", "P3"), ("P1", "P2"), ("P1", "P3"), ("P2", "P3"))
    }
    n_rows = 0
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"cluster_token", *PHENOTYPES, "death", "icu_use", "los_days"}
        missing = sorted(required.difference(reader.fieldnames or []))
        if missing:
            raise ValueError(f"Corrected admission outcomes are missing columns {missing}")
        for row in reader:
            n_rows += 1
            token = row["cluster_token"]
            if not token:
                raise ValueError("Missing anonymous patient-cluster token")
            obs: dict[str, object] = {p: int(row[p]) for p in PHENOTYPES}
            if any(obs[p] not in (0, 1) for p in PHENOTYPES):
                raise ValueError("Membership flags must be binary")
            if obs["P1"] and not obs["P0"]:
                raise ValueError("P1 is not nested within P0 at the admission level")
            if obs["P2"] and not obs["P0"]:
                raise ValueError("P2 is not nested within P0 at the admission level")
            obs.update({
                "death": int(row["death"]),
                "icu_use": int(row["icu_use"]),
                "los_days": None if row["los_days"] == "" else float(row["los_days"]),
                "cluster_token": token,
            })
            if obs["death"] not in (0, 1) or obs["icu_use"] not in (0, 1):
                raise ValueError("Death and ICU flags must be binary")
            patients[token].append(obs)
            records.append(obs)
            pattern = "".join(str(obs[p]) for p in PHENOTYPES)
            pattern_records[pattern].append(obs)
            for p in PHENOTYPES:
                if obs[p]:
                    totals[p]["n"] += 1
                    totals[p]["deaths"] += int(obs["death"])
            for pair, components_by_name in pair_components.items():
                a, b = pair.split("_vs_")
                ina, inb = bool(obs[a]), bool(obs[b])
                component = "both" if ina and inb else f"only_{a}" if ina else f"only_{b}" if inb else "neither"
                components_by_name[component].append(obs)

    if n_rows != int(data["transport"]["MIMIC"]["base_n"]):
        raise ValueError("Corrected admission row count does not reconcile with staged frame metadata")
    expected_totals = {
        p: {"n": int(data["transport"]["MIMIC"]["yield"][p]),
            "deaths": int(data["transport"]["MIMIC"]["deaths"][p])}
        for p in PHENOTYPES
    }
    if totals != expected_totals:
        raise ValueError("Recomputed cohort membership/deaths do not reconcile to corrected staging totals")

    burden_rows = []
    for p in PHENOTYPES:
        selected = [row for row in records if row[p]]
        burden_rows.append({"phenotype": p, **_outcome_summary(selected)})
    write_csv(OUTPUT / "MIMIC_COHORT_BURDEN.csv", burden_rows, list(burden_rows[0]))

    decomposition_rows = []
    for pair, components_by_name in pair_components.items():
        for component, subset in components_by_name.items():
            decomposition_rows.append({
                "comparison": pair,
                "component": component,
                **_outcome_summary(subset),
            })
    write_csv(OUTPUT / "MIMIC_SET_DECOMPOSITION.csv", decomposition_rows, list(decomposition_rows[0]))
    p0_secondary = pair_components["P0_vs_P1"]["only_P0"]
    p0_secondary_row = {"component": "P0_any_position_without_P1_first_position", **_outcome_summary(p0_secondary)}
    write_csv(OUTPUT / "MIMIC_P0_SECONDARY_ONLY.csv", [p0_secondary_row], list(p0_secondary_row))

    pattern_rows = []
    for pattern, subset in sorted(pattern_records.items()):
        pattern_rows.append({
            "membership_pattern_P0P1P2P3": pattern,
            "admissions": len(subset),
            "deaths": sum(int(row["death"]) for row in subset),
            "icu_admissions": sum(int(row["icu_use"]) for row in subset),
            "los_n": sum(row["los_days"] is not None for row in subset),
            "los_median_days": _outcome_summary(subset)["los_median_days"],
        })
    write_csv(OUTPUT / "MIMIC_MEMBERSHIP_PATTERNS.csv", pattern_rows, list(pattern_rows[0]))

    rng = np.random.default_rng(DOWNSTREAM_SEED)
    contrasts = [("P0", "P1"), ("P0", "P2"), ("P0", "P3"), ("P2", "P3")]
    result_rows: list[dict[str, object]] = []
    for a, b in contrasts:
        union = [token for token, admissions in patients.items()
                 if any(row[a] or row[b] for row in admissions)]
        k = len(union)
        if not k:
            raise ValueError(f"Empty patient union for {a}/{b}")
        contributions = {
            token: {
                phenotype: (
                    sum(int(row[phenotype]) for row in admissions),
                    sum(int(row[phenotype]) * int(row["death"]) for row in admissions),
                )
                for phenotype in (a, b)
            }
            for token, admissions in patients.items()
        }
        n_a, d_a = (sum(v) for v in zip(*(contributions[token][a] for token in union)))
        n_b, d_b = (sum(v) for v in zip(*(contributions[token][b] for token in union)))
        point_a, point_b = d_a / n_a, d_b / n_b
        draws: list[float] = []
        for _ in range(DOWNSTREAM_BOOT):
            multiplicities = Counter(rng.integers(0, k, size=k).tolist())
            boot_n_a = boot_d_a = boot_n_b = boot_d_b = 0
            for index, token in enumerate(union):
                copies = multiplicities.get(index, 0)
                if copies:
                    patients_in_draw = copies
                    n, d = contributions[token][a]
                    boot_n_a += patients_in_draw * n
                    boot_d_a += patients_in_draw * d
                    n, d = contributions[token][b]
                    boot_n_b += patients_in_draw * n
                    boot_d_b += patients_in_draw * d
            if boot_n_a and boot_n_b:
                draws.append(boot_d_b / boot_n_b - boot_d_a / boot_n_a)
        if not draws:
            raise ValueError(f"No valid paired bootstrap draws for {a}/{b}")
        d = np.asarray(draws, dtype=float)
        result_rows.append({
            "comparison": f"{b}_minus_{a}",
            "phenotype_A": a, "phenotype_B": b,
            "unit": "patient-level paired cluster bootstrap; every sampled patient contributes all admissions; draw multiplicity preserved",
            "patients_in_union": k,
            "admissions_A": n_a, "deaths_A": d_a, "mortality_A": point_a,
            "admissions_B": n_b, "deaths_B": d_b, "mortality_B": point_b,
            "point_difference_B_minus_A": point_b - point_a,
            "bootstrap_median": float(np.median(d)),
            "ci_lower": float(np.quantile(d, 0.025)),
            "ci_upper": float(np.quantile(d, 0.975)),
            "ci_level": 0.95,
            "ci_method": "paired patient-cluster percentile bootstrap with draw multiplicity preserved",
            "bootstrap_replicates_requested": DOWNSTREAM_BOOT,
            "bootstrap_valid_draws": len(draws),
            "seed": DOWNSTREAM_SEED,
        })
    write_csv(OUTPUT / "MIMIC_PAIRED_DOWNSTREAM_BOOTSTRAP.csv", result_rows, list(result_rows[0]))
    p01 = next(row for row in result_rows if row["comparison"] == "P1_minus_P0")
    return {
        "base_admissions": n_rows,
        "patient_clusters": len(patients),
        "phenotype_death_totals_recomputed": totals,
        "P1_nested_in_P0_admission_level": True,
        "P2_nested_in_P0_admission_level": True,
        "P0_secondary_only_admissions": _outcome_summary(p0_secondary),
        "P0_only_patient_clusters": sum(
            any(row["P0"] for row in admissions) and not any(row["P1"] for row in admissions)
            for admissions in patients.values()
        ),
        "interval_P1_minus_P0": [p01["ci_lower"], p01["ci_upper"]],
        "point_difference_P1_minus_P0": p01["point_difference_B_minus_A"],
        "bootstrap_median_P1_minus_P0": p01["bootstrap_median"],
        "bootstrap_replicates": DOWNSTREAM_BOOT,
        "bootstrap_valid_draws_P1_minus_P0": p01["bootstrap_valid_draws"],
    }


def verify_no_sensitive_columns() -> None:
    for path in INPUT.glob("*.csv"):
        header = next(csv.reader(path.open("r", encoding="utf-8", newline="")), [])
        forbidden = {"hadm_id", "subject_id", "patientunitstayid", "hospitalid", "hospital_id", "cluster_id"}
        if forbidden.intersection(x.lower() for x in header):
            raise ValueError(f"Identifier-bearing input column found in {path.name}")


def delivered_output_hashes(output_dir: Path = OUTPUT) -> dict[str, str]:
    missing = sorted(name for name in DELIVERABLE_OUTPUTS if not (output_dir / name).is_file())
    if missing:
        raise ValueError(f"expected output artifacts were not generated: {missing}")
    return {name: sha256(output_dir / name) for name in sorted(DELIVERABLE_OUTPUTS)}


def main() -> None:
    if OUTPUT.exists() and any(OUTPUT.iterdir()):
        raise FileExistsError(
            "Analysis output directory must be empty; set TRACE_PHENO_OUTPUT_DIR to a fresh directory."
        )
    input_manifest = validate_staged_inputs()
    reference_source = input_manifest["reference"]["reference_label_source"]
    reference_label_source = {
        "filename": str(reference_source["filename"]),
        "path": str(reference_source["path"]),
        "sha256": str(reference_source["sha256"]).lower(),
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    verify_no_sensitive_columns()
    reference = run_reference()
    aggregate = json.loads((INPUT / "aggregate_context_inputs.json").read_text(encoding="utf-8"))
    downstream = run_downstream(aggregate)
    matrix, retention = make_transport_rows(aggregate)
    missing_pre_summary = sorted(
        name for name in DELIVERABLE_OUTPUTS - {"analysis_summary.json"} if not (OUTPUT / name).is_file()
    )
    if missing_pre_summary:
        raise ValueError(f"analysis stages did not generate expected artifacts: {missing_pre_summary}")
    extraction = input_manifest["corrected_extraction"]
    summary = {
        "completion_status": "COMPLETE",
        "frame_provenance": {
            "extraction_completion_status": extraction["completion_status"],
            "rows": extraction["frame_rows"],
            "sha256": extraction["frame_sha256"],
            "summary_sha256": extraction["summary_sha256"],
            "source_integrity_status": (
                "verified: corrected-frame hash matches COMPLETE extraction, reference staging, "
                "and downstream staging"
            ),
        },
        "runtime": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "scipy": __import__("scipy").__version__,
            "threads": {k: __import__("os").environ.get(k) for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS")},
        },
        "reference_analysis": reference,
        "transport_contexts": ["MIMIC", "eICU", "NWICU", "SICdb", "HiRID"],
        "transport_rows": len(matrix),
        "retention_rows": len(retention),
        "downstream_analysis": downstream,
        "reference_provenance": {
            "source_artifact_filename": reference_label_source["filename"],
            "source_artifact_path": reference_label_source["path"],
            "source_artifact_sha256": reference_label_source["sha256"],
            "adjudication_design": (
                "Two clinicians independently applied the frozen label manual; "
                "a third clinician adjudicated disagreements and ambiguous cases."
            ),
            "label_policies": [
                "strict",
                "probable_positive",
                "probable_negative",
                "all_uncertain_positive",
                "all_uncertain_negative",
            ],
            "primary_policy": "strict",
        },
        "limitations": [
            "eICU P2 uses strict lipase >180 U/L or amylase >330 U/L on any ICU-associated labtime; it is a fixed-threshold proxy and does not use the MIMIC -24/+48-hour window.",
            "NWICU P2 is a partial, lipase-only rule using row-specific reference limits; unit/reference pairing remains a caveat.",
            "Transport yields describe operational execution, not clinical accuracy or disease prevalence.",
            "P3 is reported only as rule concordance; it is excluded from the clinical performance table.",
            "No patient or hospital identifiers are present in the staged inputs or aggregate outputs.",
        ],
    }
    (OUTPUT / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    delivered = delivered_output_hashes()
    manifest = {
        "input_sha256": {p.name: sha256(p) for p in sorted(INPUT.iterdir()) if p.is_file()},
        "script_sha256": sha256(Path(__file__)),
        "output_sha256": delivered,
    }
    lines = [f"{value}  {name}" for name, value in delivered.items()]
    (OUTPUT / "CHECKSUMS.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (OUTPUT / "PROVENANCE.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
