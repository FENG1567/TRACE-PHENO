"""Transparent AP phenotype rules used by the public synthetic tests."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Mapping

from .numeric import parse_enzyme_result


def normalize_icd(code: object) -> str:
    """Remove the periods and whitespace used as ICD display separators."""
    return re.sub(r"[.\s]", "", str(code or "").upper())


def _normalize_icd_version(version: object) -> str | None:
    normalized = re.sub(r"[.\s-]", "", str(version or "").upper())
    if normalized in {"9", "ICD9", "ICD9CM"}:
        return "9"
    if normalized in {"10", "ICD10", "ICD10CM"}:
        return "10"
    return None


def _is_versioned_icd10_ap(normalized: str) -> bool:
    return normalized.startswith("K85")


def is_ap_icd(code: object, icd_version: object | None = None) -> bool:
    """Match the supported AP code families, optionally requiring ICD version.

    With an explicit version, only ICD-9-CM 577.0 or normalized ICD-10-CM
    codes beginning K85 match; an unknown version or a code from
    the other version is rejected. Omitting the version retains family-prefix
    matching for the public synthetic fixtures.
    Version labels may be 9/ICD9/ICD9CM or 10/ICD10/ICD10CM; spaces, periods,
    and hyphens in the label are ignored.
    """
    normalized = normalize_icd(code)
    if icd_version is None:
        return normalized == "5770" or normalized.startswith("K85")
    version = _normalize_icd_version(icd_version)
    if version == "9":
        return normalized == "5770"
    if version == "10":
        return _is_versioned_icd10_ap(normalized)
    return False


def _present(value: object) -> bool:
    return str(value or "").strip().lower() not in {"", "nan", "none"}


def pain_assertion(row: Mapping[str, object]) -> bool | None:
    text = str(row.get("text_pain") or "").strip().lower()
    negation = str(row.get("text_negation") or "").strip().lower()
    if not text:
        return None
    if "history of" in text or "template" in str(row.get("nc_reason") or "").lower():
        return False
    if negation or text.startswith("no "):
        return False
    return "pain" in text


def imaging_assertion(row: Mapping[str, object]) -> bool | None:
    text = str(row.get("imaging") or "").strip().lower()
    if not text:
        return None
    if "no pancreatitis" in text or "negative" in text:
        return False
    return any(token in text for token in ("positive", "pancreatitis", "edema", "oedema"))


@dataclass(frozen=True)
class PhenotypeResult:
    phenotype: str
    positive: bool | None
    status: str
    evidence: dict[str, bool | None]
    score: float | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def evaluate_ap_case(row: Mapping[str, object]) -> dict[str, PhenotypeResult]:
    """Evaluate a pre-filtered row using the public synthetic-rule contract.

    Raw clinical extraction, time-window selection, specimen matching, and
    negation handling are performed by the credentialed extractor. ``P1``
    interprets ``icd_position`` as a first-billed-position proxy; the legacy
    ``primary``/``principal`` and ``1``/``01`` aliases remain for fixtures.
    """
    icd_version = row.get("icd_version") if "icd_version" in row else None
    icd = is_ap_icd(row.get("icd_code"), icd_version)
    position = str(row.get("icd_position") or "").strip().lower()
    first_position = icd and position in {"primary", "principal", "1", "01"}
    enzyme = parse_enzyme_result(row.get("enzyme_value"), row.get("ref_upper"), row.get("enzyme_unit"))
    enzyme_positive = enzyme.multiple_uln is not None and enzyme.multiple_uln >= 3.0
    pain = pain_assertion(row)
    imaging = imaging_assertion(row)
    domains = {"pain": pain, "enzyme": enzyme_positive if enzyme.status == "computable" else None, "imaging": imaging}
    positive_domains = sum(value is True for value in domains.values())
    observed_domains = sum(value is not None for value in domains.values())
    p3_positive = positive_domains >= 2
    p3_status = "computable" if p3_positive or observed_domains >= 2 else "not_computable"
    p4_score = 0.35 * (pain is True) + 0.35 * (enzyme_positive is True) + 0.30 * (imaging is True)
    p4_positive = p4_score >= 0.40
    p4_status = "computable" if p4_positive or observed_domains >= 2 else "not_computable"
    base_evidence = {"icd": icd, **domains}
    return {
        "P0": PhenotypeResult("P0", icd, "computable", base_evidence),
        "P1": PhenotypeResult("P1", first_position, "computable", base_evidence),
        "P2": PhenotypeResult(
            "P2",
            icd and enzyme_positive if enzyme.status == "computable" else None,
            "computable" if enzyme.status == "computable" else "not_computable",
            base_evidence,
        ),
        "P3": PhenotypeResult("P3", p3_positive if p3_status == "computable" else None, p3_status, base_evidence),
        "P4": PhenotypeResult("P4", p4_positive if p4_status == "computable" else None, p4_status, base_evidence, p4_score),
    }

