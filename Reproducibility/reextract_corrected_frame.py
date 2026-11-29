#!/usr/bin/env python3
"""Reviewable, streaming correction pass for an existing TRACE-PHENO frame.

This program reads the frozen full frame and MIMIC-IV 3.1 / Note 2.2 sources.
It updates extraction flags only. It never resamples, changes the stored
stratum, or edits the input frame. Intermediate modes write explicitly named
partial frames and set an INCOMPLETE completion status in their summary.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import time
import zipfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence


EXTRACTOR_VERSION = "2026-11-30.3"
CSV_FIELD_LIMIT = 2**31 - 1
DEFAULT_FRAME_ROWS = 546_028
DEFAULT_FRAME_SHA256 = "2ffa02e69ff726a92f93fa0e3ee113da1ec98a978691ed8c0c37520e02ddf0f0"
FRAME_COLUMNS = (
    "hadm_id", "subject_id", "anchor_age", "admittime", "dischtime",
    "deathtime", "admission_type", "admission_location", "n_icustays",
    "icd_ap_any", "icd_ap_primary", "enz_any", "enz_full_max_uln",
    "enz_full_ge3", "enz_early_ge3", "enz_early_any", "text_pain_pos",
    "text_pain_neg", "text_hx_pancreatitis", "img_pos", "img_neg",
    "has_discharge", "has_radiology", "hard_neg_signals", "stratum",
)

PAIN_WORDS = re.compile(
    r"\b(abdominal pain|abd pain|abd\. pain|epigastric pain|epigastric|abdominal discomfort|"
    r"belly pain|stomach pain|upper abdominal pain|pain radiating to the back|"
    r"radiating to back|severe abdominal pain|acute abdominal pain)\b", re.I)
PAIN_NEG = re.compile(
    r"\b(?:(?:no|without|denies|denied|negative for|absence of)\s+"
    r"(?:(?:any|evidence of|signs of)\s+)*(?:abdominal|abd\.?|epigastric)\s+pain|"
    r"no abdominal discomfort|denies abdominal discomfort)\b", re.I)
PANCREATITIS_HX = re.compile(
    r"\b(history of pancreatitis|hx of pancreatitis|past history of pancreatitis|"
    r"prior pancreatitis|recurrent pancreatitis|chronic pancreatitis)\b", re.I)
IMAGING_POS = re.compile(
    r"\b(pancreatitis|pancreatic stranding|peripancreatic|peri-pancreatic|pancreatic necrosis|"
    r"pseudocyst|pancreatic inflammation|edematous pancreas|enlarged pancreas|"
    r"necrotizing pancreatitis|pancreatic phlegmon)\b", re.I)
IMAGING_NEG = re.compile(
    r"\b(no\s+(?:evidence of\s+)?(?:acute\s+)?pancreatitis|"
    r"negative for\s+(?:acute\s+)?pancreatitis|without\s+(?:acute\s+)?pancreatitis|"
    r"unremarkable pancreas|normal pancreas|no peripancreatic)\b", re.I)

MIMIC_FILES = {
    "diagnoses": "diagnoses_icd.csv.gz",
    "lab_items": "d_labitems.csv.gz",
    "lab_events": "labevents.csv.gz",
}
NOTE_FILES = {
    "discharge": "discharge.csv.gz",
    "radiology": "radiology.csv.gz",
}

DIAGNOSIS_FIELDS = ("icd_ap_any", "icd_ap_primary")
ENZYME_FLAG_FIELDS = (
    "enz_any", "enz_full_ge3", "enz_early_ge3", "enz_early_any",
)
NOTE_FLAG_FIELDS = (
    "text_pain_pos", "text_pain_neg", "text_hx_pancreatitis", "img_pos",
    "img_neg", "has_discharge", "has_radiology",
)
OLD_SIGNAL_FIELDS = (
    "icd_ap_any", "icd_ap_primary", "enz_any", "enz_full_max_uln",
    "enz_full_ge3", "enz_early_ge3", "enz_early_any", "text_pain_pos",
    "text_pain_neg", "text_hx_pancreatitis", "img_pos", "img_neg",
    "has_discharge", "has_radiology",
)


class ExtractionError(RuntimeError):
    """An error with a deliberately non-sensitive message."""


class HashingLines:
    """Iterator wrapper that hashes decoded source lines as CSV is consumed."""

    def __init__(self, stream: Iterable[str]):
        self._iterator = iter(stream)
        self._digest = hashlib.sha256()

    def __iter__(self) -> "HashingLines":
        return self

    def __next__(self) -> str:
        line = next(self._iterator)
        self._digest.update(line.encode("utf-8"))
        return line

    @property
    def hexdigest(self) -> str:
        return self._digest.hexdigest()


class SourceFile:
    """One unambiguous CSV/CSV.GZ member, stored directly or inside a ZIP."""

    def __init__(self, container: Path, member: str, *, in_zip: bool,
                 root: Path, zip_size: int | None = None,
                 zip_crc: int | None = None, zip_uncompressed_size: int | None = None):
        self.container = container.resolve()
        self.member = member.replace("\\", "/")
        self.in_zip = in_zip
        self.root = root.resolve()
        self.zip_size = zip_size
        self.zip_crc = zip_crc
        self.zip_uncompressed_size = zip_uncompressed_size
        self.verified_sha256: str | None = None
        self.verified_size_bytes: int | None = None

    @contextmanager
    def open_text(self) -> Iterator[io.TextIOBase]:
        if self.in_zip:
            try:
                with zipfile.ZipFile(self.container) as archive:
                    with archive.open(self.member, "r") as raw:
                        if self.member.lower().endswith(".gz"):
                            with gzip.GzipFile(fileobj=raw, mode="rb") as decoded:
                                with io.TextIOWrapper(decoded, encoding="utf-8", errors="replace", newline="") as text:
                                    yield text
                        else:
                            with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="") as text:
                                yield text
            except (OSError, zipfile.BadZipFile, KeyError, EOFError) as exc:
                raise ExtractionError("Could not read a selected ZIP source member") from None
        else:
            path = self.container / self.member
            try:
                if path.name.lower().endswith(".gz"):
                    with gzip.open(path, "rt", encoding="utf-8", errors="replace", newline="") as text:
                        yield text
                else:
                    with path.open("rt", encoding="utf-8", errors="replace", newline="") as text:
                        yield text
            except (OSError, EOFError) as exc:
                raise ExtractionError("Could not read a selected source file") from None

    def signature(self) -> dict[str, Any]:
        try:
            stat = self.container.stat()
        except OSError:
            raise ExtractionError("A selected source is no longer available") from None
        result: dict[str, Any] = {
            "container": str(self.container),
            "member": self.member,
            "container_size": stat.st_size,
            "container_mtime_ns": stat.st_mtime_ns,
            "in_zip": self.in_zip,
            "verified_sha256": self.verified_sha256,
            "verified_size_bytes": self.verified_size_bytes,
        }
        if self.in_zip:
            result.update({"member_size": self.zip_uncompressed_size,
                           "member_compressed_size": self.zip_size,
                           "member_crc32": self.zip_crc})
        else:
            target = self.container / self.member
            try:
                child = target.stat()
            except OSError:
                raise ExtractionError("A selected source is no longer available") from None
            result.update({"file_size": child.st_size, "file_mtime_ns": child.st_mtime_ns})
        return result

    def raw_sha256_and_size(self, logger: logging.Logger | None = None,
                            source_name: str = "source") -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        next_report = 512 * 1024 * 1024
        try:
            if self.in_zip:
                with zipfile.ZipFile(self.container) as archive:
                    with archive.open(self.member, "r") as stream:
                        while True:
                            block = stream.read(1024 * 1024)
                            if not block:
                                break
                            digest.update(block)
                            size += len(block)
                            if logger and size >= next_report:
                                logger.info("source_integrity_progress source=%s bytes=%d", source_name, size)
                                next_report += 512 * 1024 * 1024
            else:
                path = self.container / self.member
                with path.open("rb") as stream:
                    while True:
                        block = stream.read(1024 * 1024)
                        if not block:
                            break
                        digest.update(block)
                        size += len(block)
                        if logger and size >= next_report:
                            logger.info("source_integrity_progress source=%s bytes=%d", source_name, size)
                            next_report += 512 * 1024 * 1024
        except (OSError, EOFError, zipfile.BadZipFile, KeyError):
            raise ExtractionError(f"Could not verify required source {source_name}") from None
        return digest.hexdigest(), size

    def verify_required(self, source_name: str, expected: Mapping[str, Any],
                        logger: logging.Logger) -> dict[str, Any]:
        expected_sha = str(expected.get("sha256") or "").strip().lower()
        expected_size = expected.get("size_bytes")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise ExtractionError(f"Required source manifest has an invalid SHA-256 for {source_name}")
        try:
            expected_size = int(expected_size)
        except (TypeError, ValueError, OverflowError):
            raise ExtractionError(f"Required source manifest has an invalid byte size for {source_name}") from None
        actual_sha, actual_size = self.raw_sha256_and_size(logger, source_name)
        if actual_sha != expected_sha or actual_size != expected_size:
            raise ExtractionError(f"Required source integrity check failed for {source_name}")
        self.verified_sha256 = actual_sha
        self.verified_size_bytes = actual_size
        logger.info("source_integrity_verified source=%s bytes=%d sha256=%s",
                    source_name, actual_size, actual_sha)
        return {"size_bytes": actual_size, "sha256": actual_sha, "status": "verified"}

    def public_metadata(self, decoded_sha256: str) -> dict[str, Any]:
        if self.verified_sha256 is None or self.verified_size_bytes is None:
            raise ExtractionError("A source was consumed without required integrity verification")
        return {
            "member": self.member,
            "format": "zip_member" if self.in_zip else "file",
            "size_bytes": self.verified_size_bytes,
            "sha256": self.verified_sha256,
            "decoded_csv_sha256": decoded_sha256,
        }


class DataSource:
    def __init__(self, root_value: str, kind: str, expected_version: str):
        self.root = Path(root_value).expanduser().resolve()
        self.kind = kind
        self.expected_version = expected_version
        if not self.root.exists():
            raise ExtractionError(f"{kind} source does not exist")
        if self.root.is_file():
            if not zipfile.is_zipfile(self.root):
                raise ExtractionError(f"{kind} source file must be a ZIP archive")
            self.in_zip = True
        elif self.root.is_dir():
            self.in_zip = False
        else:
            raise ExtractionError(f"{kind} source is not a file or directory")

    def _candidate_names(self, target_name: str) -> list[tuple[str, int | None, int | None, int | None]]:
        allowed = {target_name.lower(), target_name.lower().removesuffix(".gz")}
        found: list[tuple[str, int | None, int | None, int | None]] = []
        if self.in_zip:
            try:
                with zipfile.ZipFile(self.root) as archive:
                    for info in archive.infolist():
                        if info.is_dir():
                            continue
                        base = info.filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
                        if base in allowed:
                            found.append((info.filename, info.compress_size, info.CRC, info.file_size))
            except (OSError, zipfile.BadZipFile):
                raise ExtractionError(f"{self.kind} source is not a readable ZIP archive") from None
        else:
            for directory, subdirs, filenames in os.walk(self.root):
                subdirs.sort()
                for filename in filenames:
                    if filename.lower() in allowed:
                        full = Path(directory) / filename
                        rel = full.relative_to(self.root).as_posix()
                        found.append((rel, None, None, None))
        return found

    def _version_marker(self, member: str) -> str | None:
        text = (str(self.root) + "/" + member).lower().replace("\\", "/")
        if self.kind == "note":
            match = re.search(r"mimic[-_ ]?iv[-_ ]?note[-_ ]v?(\d+\.\d+)", text)
            if not match:
                match = re.search(r"note[-_ ]?v?(\d+\.\d+)", text)
        else:
            match = re.search(r"mimic[-_ ]?iv[-_ ](\d+\.\d+)", text)
        return match.group(1) if match else None

    def resolve(self, target_name: str) -> SourceFile:
        candidates = self._candidate_names(target_name)
        if len(candidates) == 0:
            raise ExtractionError(f"Required {self.kind} source member was not found: {target_name}")
        if len(candidates) != 1:
            raise ExtractionError(f"Ambiguous {self.kind} source: multiple {target_name} candidates")
        member, compressed_size, crc, uncompressed_size = candidates[0]
        marker = self._version_marker(member)
        if marker is not None and not marker.startswith(self.expected_version):
            raise ExtractionError(
                f"Wrong {self.kind} source version marker; expected {self.expected_version}, found {marker}")
        return SourceFile(self.root, member, in_zip=self.in_zip, root=self.root,
                          zip_size=compressed_size, zip_crc=crc,
                          zip_uncompressed_size=uncompressed_size)

    @property
    def version_check(self) -> dict[str, str]:
        text = str(self.root).lower()
        marker = None
        if self.kind == "note":
            match = re.search(r"mimic[-_ ]?iv[-_ ]?note[-_ ]v?(\d+\.\d+)", text)
            if not match:
                match = re.search(r"note[-_ ]?v?(\d+\.\d+)", text)
        else:
            match = re.search(r"mimic[-_ ]?iv[-_ ](\d+\.\d+)", text)
        if match:
            marker = match.group(1)
        return {"expected": self.expected_version,
                "detected_marker": marker or "unmarked_unique_source",
                "status": "verified" if marker and marker.startswith(self.expected_version)
                else "unique_source_unmarked"}


def configure_logging(out_dir: Path) -> logging.Logger:
    logger = logging.getLogger("corrected_extraction")
    logger.setLevel(logging.INFO)
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.FileHandler(out_dir / "extraction.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger


def _load_required_source_manifest(manifest_path: str | None) -> dict[str, dict[str, Any]]:
    if not manifest_path:
        raise ExtractionError("--required-source-sha256 manifest is required before source consumption")
    try:
        with Path(manifest_path).expanduser().open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, json.JSONDecodeError):
        raise ExtractionError("Could not read the required source SHA-256 manifest") from None
    sources = payload.get("sources") if isinstance(payload, dict) else None
    if (not isinstance(sources, dict)
            or payload.get("schema_version") != 1):
        raise ExtractionError("Required source manifest must contain a sources object")
    return sources


def _verify_required_sources(sources: Mapping[str, SourceFile],
                             manifest: Mapping[str, Mapping[str, Any]],
                             logger: logging.Logger) -> dict[str, dict[str, Any]]:
    verified = {}
    for source_name, source in sources.items():
        expected = manifest.get(source_name)
        if not isinstance(expected, Mapping):
            raise ExtractionError(f"Required source manifest is missing {source_name}")
        verified[source_name] = source.verify_required(source_name, expected, logger)
    return verified


def normalize_icd_code(code: Any) -> str:
    return re.sub(r"[.\s]", "", str(code or "").upper())


def valid_icd_version(value: Any) -> int | None:
    normalized = str(value or "").strip()
    if normalized == "9":
        return 9
    if normalized == "10":
        return 10
    return None


def is_ap_code(code: Any, icd_version: Any) -> bool:
    version = valid_icd_version(icd_version)
    normalized = normalize_icd_code(code)
    return (version == 9 and normalized == "5770") or (
        version == 10 and normalized.startswith("K85"))


def _spans_overlap(left: tuple[int, int], right: tuple[int, int]) -> bool:
    return left[0] < right[1] and right[0] < left[1]


def negative_match_spans(positive_pattern: re.Pattern[str],
                         negative_pattern: re.Pattern[str],
                         text: str) -> list[tuple[int, int]]:
    """Return negation spans, extending across directly coordinated `or/nor` lists.

    Contrastive clauses such as `but` and `however` are deliberately not
    crossed, so a separately stated positive finding remains detectable.
    """
    positive_matches = list(positive_pattern.finditer(text))
    spans = []
    coordinator = re.compile(r"\s*,?\s*(?:or|nor)\s+", re.I)
    for negative in negative_pattern.finditer(text):
        end = negative.end()
        for positive in positive_matches:
            if positive.start() < end:
                continue
            between = text[end:positive.start()]
            if coordinator.fullmatch(between):
                end = positive.end()
                continue
            break
        spans.append((negative.start(), end))
    return spans


def matched_outside_negative_spans(positive_pattern: re.Pattern[str],
                                   negative_pattern: re.Pattern[str],
                                   text: str) -> bool:
    negative_spans = negative_match_spans(positive_pattern, negative_pattern, text)
    return any(not any(_spans_overlap(match.span(), neg) for neg in negative_spans)
               for match in positive_pattern.finditer(text))


def positive_negative_flags(positive_pattern: re.Pattern[str],
                            negative_pattern: re.Pattern[str],
                            text: str) -> tuple[bool, bool]:
    negative = bool(negative_match_spans(positive_pattern, negative_pattern, text))
    positive = matched_outside_negative_spans(positive_pattern, negative_pattern, text)
    return positive, negative


def select_blood_enzyme_items(rows: Iterable[Mapping[str, Any]]) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    selected: dict[str, dict[str, str]] = {}
    excluded = Counter()
    inventory_rows = 0
    for row in rows:
        inventory_rows += 1
        itemid = str(row.get("itemid") or "").strip()
        label = str(row.get("label") or "").strip()
        fluid = str(row.get("fluid") or "").strip()
        normalized_label = re.sub(r"\s+", "", label).lower()
        fluid_key = re.sub(r"\s+", "", fluid).lower()
        is_exact = normalized_label in {"lipase", "amylase"}
        is_analyte_like = "lipase" in normalized_label or "amylase" in normalized_label
        if is_exact and fluid_key == "blood":
            if not itemid:
                excluded["missing_itemid"] += 1
                continue
            record = {"fluid": fluid, "label": label}
            if itemid in selected and selected[itemid] != record:
                raise ExtractionError("d_labitems contains conflicting selected item definitions")
            selected[itemid] = record
        elif "ratio" in normalized_label or "/" in normalized_label:
            excluded["ratio_label"] += 1
        elif is_exact and fluid_key:
            category = {
                "urine": "urine_fluid", "serum": "serum_fluid",
                "ascites": "ascites_fluid", "pleural": "pleural_fluid",
            }.get(fluid_key, "other_non_blood_fluid")
            excluded[category] += 1
        elif is_analyte_like:
            excluded["non_exact_analyte_label"] += 1
    if not selected:
        raise ExtractionError("No exact blood lipase/amylase items were selected from d_labitems")
    public_items = [{"itemid": itemid, **selected[itemid]} for itemid in sorted(selected)]
    stats = {"d_labitems_rows": inventory_rows,
             "selected_item_count": len(selected),
             "selected_blood_items": public_items,
             "excluded_candidate_item_counts": dict(sorted(excluded.items()))}
    return selected, stats


def parse_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    candidates = [text, text.replace("Z", "+00:00")]
    for candidate in candidates:
        try:
            parsed = datetime.fromisoformat(candidate)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def within_lab_windows(delta_hours: float) -> tuple[bool, bool]:
    """Return inclusion in full [-24,+48]h and early [0,+24]h windows."""
    return -24 <= delta_hours <= 48, 0 <= delta_hours <= 24


def valid_ratio(value: Any, upper: Any) -> float | None:
    try:
        numeric_value = float(value)
        numeric_upper = float(upper)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric_value) or numeric_value < 0 or not math.isfinite(numeric_upper) or numeric_upper <= 0:
        return None
    ratio = numeric_value / numeric_upper
    return ratio if math.isfinite(ratio) else None


def _finite_value(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _csv_reader(stream: Iterable[str], required: Sequence[str], source_name: str):
    reader = csv.DictReader(stream)
    headers = reader.fieldnames
    if not headers:
        raise ExtractionError(f"{source_name} CSV has no header")
    if len(headers) != len(set(headers)):
        raise ExtractionError(f"{source_name} CSV has duplicate column names")
    missing = [name for name in required if name not in headers]
    if missing:
        raise ExtractionError(f"{source_name} CSV is missing required columns")
    return reader


def _frame_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "y"}:
        return True
    if normalized in {"false", "0", "no", "n"}:
        return False
    return None


def _json_bool(value: Any) -> bool:
    return bool(value)


def _anchor_fingerprint(admittime_by_hadm: Mapping[str, datetime | None]) -> str:
    anchors = [
        [hadm_id, anchor.isoformat() if anchor is not None else None]
        for hadm_id, anchor in sorted(admittime_by_hadm.items())
    ]
    encoded = json.dumps(anchors, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _cache_signature(sources: Sequence[SourceFile], stage: str,
                     frame_sha256: str, anchors_sha256: str) -> str:
    if any(source.verified_sha256 is None or source.verified_size_bytes is None
           for source in sources):
        raise ExtractionError("A cache signature requires verified source fingerprints")
    payload = {"version": EXTRACTOR_VERSION, "stage": stage,
               "frame_sha256": frame_sha256,
               "anchors_sha256": anchors_sha256,
               "inputs": [source.signature() for source in sources]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _load_cache(cache_path: Path, signature: str, stage: str,
                logger: logging.Logger) -> dict[str, Any] | None:
    if not cache_path.exists():
        return None
    try:
        with gzip.open(cache_path, "rt", encoding="utf-8") as stream:
            payload = json.load(stream)
        if (payload.get("version") == EXTRACTOR_VERSION
                and payload.get("stage") == stage
                and payload.get("signature") == signature):
            logger.info("stage=%s cache=hit", stage)
            return payload.get("result")
    except (OSError, EOFError, json.JSONDecodeError):
        pass
    logger.info("stage=%s cache=miss_or_stale", stage)
    return None


def _save_cache(cache_path: Path, signature: str, stage: str,
                result: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = cache_path.with_name(cache_path.name + ".tmp")
    try:
        with gzip.open(temp_path, "wt", encoding="utf-8") as stream:
            json.dump({"version": EXTRACTOR_VERSION, "stage": stage,
                       "signature": signature, "result": result}, stream,
                      ensure_ascii=False, separators=(",", ":"))
        os.replace(temp_path, cache_path)
    except OSError:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExtractionError(f"Could not save {stage} stage cache") from None


def _load_frame(frame_path: Path, logger: logging.Logger, expected_rows: int | None):
    open_fn = gzip.open if frame_path.name.lower().endswith(".gz") else open
    rows: list[dict[str, Any]] = []
    row_by_hadm: dict[str, dict[str, Any]] = {}
    admittime_by_hadm: dict[str, datetime | None] = {}
    invalid_admittimes = 0
    hashing: HashingLines
    try:
        with open_fn(frame_path, "rt", encoding="utf-8-sig", errors="replace", newline="") as stream:
            hashing = HashingLines(stream)
            reader = _csv_reader(hashing, FRAME_COLUMNS, "frame")
            for row in reader:
                if None in row:
                    raise ExtractionError("Frame has rows with more values than its header")
                hadm_id = str(row.get("hadm_id") or "").strip()
                if not hadm_id or hadm_id in row_by_hadm:
                    raise ExtractionError("Frame has a missing or duplicate admission key")
                row["hadm_id"] = hadm_id
                rows.append(row)
                row_by_hadm[hadm_id] = row
                admittime = parse_datetime(row.get("admittime"))
                admittime_by_hadm[hadm_id] = admittime
                if admittime is None:
                    invalid_admittimes += 1
                if len(rows) % 100_000 == 0:
                    logger.info("stage=frame_read rows=%d", len(rows))
    except ExtractionError:
        raise
    except (OSError, EOFError, csv.Error) as exc:
        raise ExtractionError("Could not read the input frame CSV") from None
    if not rows:
        raise ExtractionError("Input frame is empty")
    if expected_rows is not None and len(rows) != expected_rows:
        raise ExtractionError("Input frame row count does not match the expected frozen frame")
    snapshots = [tuple([row.get("stratum", ""), *(row.get(field, "") for field in OLD_SIGNAL_FIELDS)])
                 for row in rows]
    old_strata = Counter(str(row.get("stratum") or "__MISSING__") for row in rows)
    logger.info("stage=frame_read complete rows=%d missing_or_invalid_admittime=%d",
                len(rows), invalid_admittimes)
    return rows, row_by_hadm, admittime_by_hadm, snapshots, old_strata, invalid_admittimes, hashing.hexdigest


def _run_diagnoses(source: SourceFile, frame_hadm_ids: set[str], cache_dir: Path,
                   frame_sha256: str, anchors_sha256: str,
                   logger: logging.Logger) -> dict[str, Any]:
    stage = "diagnoses"
    signature = _cache_signature([source], stage, frame_sha256, anchors_sha256)
    cache_path = cache_dir / f"{stage}.json.gz"
    cached = _load_cache(cache_path, signature, stage, logger)
    if cached is not None:
        return cached

    ap_any: set[str] = set()
    ap_primary: set[str] = set()
    frame_matches_by_version: dict[str, set[str]] = {"9": set(), "10": set()}
    frame_primary_by_version: dict[str, set[str]] = {"9": set(), "10": set()}
    stats: Counter[str] = Counter()
    with source.open_text() as text:
        hashing = HashingLines(text)
        reader = _csv_reader(hashing, ("hadm_id", "seq_num", "icd_code", "icd_version"), "diagnoses_icd")
        for row in reader:
            stats["diagnosis_rows"] += 1
            version_raw = str(row.get("icd_version") or "").strip()
            version = valid_icd_version(version_raw)
            if not version_raw:
                stats["rows_missing_icd_version"] += 1
            elif version is None:
                stats["rows_invalid_icd_version"] += 1
            if version is None:
                continue
            version_key = str(version)
            if not is_ap_code(row.get("icd_code"), version):
                continue
            stats[f"matching_ap_diagnosis_rows_icd{version}"] += 1
            hadm_id = str(row.get("hadm_id") or "").strip()
            if hadm_id in frame_hadm_ids:
                ap_any.add(hadm_id)
                frame_matches_by_version[version_key].add(hadm_id)
                if str(row.get("seq_num") or "").strip() == "1":
                    ap_primary.add(hadm_id)
                    frame_primary_by_version[version_key].add(hadm_id)
            if stats["diagnosis_rows"] % 1_000_000 == 0:
                logger.info("stage=diagnoses progress rows=%d matching_ap_rows=%d",
                            stats["diagnosis_rows"],
                            stats["matching_ap_diagnosis_rows_ic9"] + stats["matching_ap_diagnosis_rows_ic10"])
    result = {
        "ap_any_hadm_ids": sorted(ap_any),
        "ap_primary_hadm_ids": sorted(ap_primary),
        "stats": {**dict(stats),
                  "frame_positive_admissions_total": len(ap_any),
                  "frame_first_position_admissions_total": len(ap_primary),
                  "frame_positive_admissions_by_icd_version": {
                      version: len(frame_matches_by_version[version]) for version in ("9", "10")},
                  "frame_first_position_admissions_by_icd_version": {
                      version: len(frame_primary_by_version[version]) for version in ("9", "10")}},
        "source_metadata": source.public_metadata(hashing.hexdigest),
    }
    _save_cache(cache_path, signature, stage, result)
    logger.info("stage=diagnoses complete rows=%d ap_admissions=%d first_position_admissions=%d",
                stats["diagnosis_rows"], len(ap_any), len(ap_primary))
    return result


def _run_labs(items_source: SourceFile, events_source: SourceFile,
              frame_hadm_ids: set[str], admittime_by_hadm: Mapping[str, datetime | None],
              cache_dir: Path, frame_sha256: str, anchors_sha256: str,
              logger: logging.Logger) -> dict[str, Any]:
    stage = "blood_enzymes"
    signature = _cache_signature([items_source, events_source], stage,
                                 frame_sha256, anchors_sha256)
    cache_path = cache_dir / f"{stage}.json.gz"
    cached = _load_cache(cache_path, signature, stage, logger)
    if cached is not None:
        return cached

    with items_source.open_text() as text:
        item_hashing = HashingLines(text)
        item_reader = _csv_reader(item_hashing, ("itemid", "label", "fluid"), "d_labitems")
        item_defs, item_stats = select_blood_enzyme_items(item_reader)
    selected_ids = set(item_defs)

    per_hadm: dict[str, dict[str, Any]] = {}
    stats: Counter[str] = Counter()
    with events_source.open_text() as text:
        hashing = HashingLines(text)
        reader = _csv_reader(hashing, ("itemid", "hadm_id", "charttime", "valuenum", "ref_range_upper"), "labevents")
        for row in reader:
            stats["labevents_rows"] += 1
            if str(row.get("itemid") or "").strip() not in selected_ids:
                continue
            stats["selected_blood_item_rows"] += 1
            hadm_id = str(row.get("hadm_id") or "").strip()
            if not hadm_id:
                stats["selected_rows_missing_hadm_id"] += 1
                continue
            if hadm_id not in frame_hadm_ids:
                stats["selected_rows_outside_frame"] += 1
                continue
            admission_time = admittime_by_hadm.get(hadm_id)
            chart_time = parse_datetime(row.get("charttime"))
            if chart_time is None:
                stats["selected_rows_missing_or_invalid_charttime"] += 1
                continue
            if admission_time is None:
                stats["selected_rows_missing_admittime_anchor"] += 1
                continue
            delta_hours = (chart_time - admission_time).total_seconds() / 3600.0
            in_full, in_early = within_lab_windows(delta_hours)
            if not in_full:
                stats["selected_rows_outside_full_window"] += 1
                continue
            stats["selected_rows_in_full_window"] += 1
            value = _finite_value(row.get("valuenum"))
            if value is None:
                stats["selected_rows_invalid_valuenum"] += 1
                continue
            if value < 0:
                stats["selected_rows_negative_valuenum_rejected"] += 1
                continue
            state = per_hadm.setdefault(hadm_id, {
                "enz_any": False, "enz_full_max_uln": None, "enz_full_ge3": False,
                "enz_early_ge3": False, "enz_early_any": False,
            })
            state["enz_any"] = True
            if in_early:
                state["enz_early_any"] = True
                stats["selected_rows_in_early_window_with_valuenum"] += 1
            ratio = valid_ratio(value, row.get("ref_range_upper"))
            if ratio is None:
                stats["valid_valuenum_rows_without_valid_uln"] += 1
                continue
            stats["valid_ratio_rows_in_full_window"] += 1
            old_max = state["enz_full_max_uln"]
            state["enz_full_max_uln"] = ratio if old_max is None else max(float(old_max), ratio)
            if ratio >= 3:
                state["enz_full_ge3"] = True
                stats["full_window_ge3_observations"] += 1
            if in_early:
                if ratio >= 3:
                    state["enz_early_ge3"] = True
                    stats["early_window_ge3_observations"] += 1
                stats["valid_ratio_rows_in_early_window"] += 1
            if stats["labevents_rows"] % 5_000_000 == 0:
                logger.info("stage=blood_enzymes progress rows=%d selected_rows=%d",
                            stats["labevents_rows"], stats["selected_blood_item_rows"])

    result = {
        "per_hadm": per_hadm,
        "item_selection": item_stats,
        "stats": {**dict(stats),
                  "admissions_with_blood_enzyme_observation_full_window": len(per_hadm),
                  "admissions_with_blood_enzyme_observation_early_window": sum(
                      bool(v["enz_early_any"]) for v in per_hadm.values())},
        "source_metadata": {
            "d_labitems": items_source.public_metadata(item_hashing.hexdigest),
            "labevents": events_source.public_metadata(hashing.hexdigest),
        },
    }
    _save_cache(cache_path, signature, stage, result)
    logger.info("stage=blood_enzymes complete rows=%d selected_rows=%d admissions=%d",
                stats["labevents_rows"], stats["selected_blood_item_rows"], len(per_hadm))
    return result


def _empty_text_state() -> dict[str, bool]:
    return {"text_pain_pos": False, "text_pain_neg": False,
            "text_hx_pancreatitis": False, "img_pos": False, "img_neg": False,
            "has_discharge": False, "has_radiology": False}


def _scan_note_text(state: dict[str, bool], body: str, is_radiology: bool) -> None:
    if is_radiology:
        state["has_radiology"] = True
        positive, negative = positive_negative_flags(IMAGING_POS, IMAGING_NEG, body)
        state["img_pos"] = state["img_pos"] or positive
        state["img_neg"] = state["img_neg"] or negative
    else:
        state["has_discharge"] = True
        positive, negative = positive_negative_flags(PAIN_WORDS, PAIN_NEG, body)
        state["text_pain_pos"] = state["text_pain_pos"] or positive
        state["text_pain_neg"] = state["text_pain_neg"] or negative
        state["text_hx_pancreatitis"] = state["text_hx_pancreatitis"] or bool(PANCREATITIS_HX.search(body))


def _run_notes(discharge_source: SourceFile, radiology_source: SourceFile,
               frame_hadm_ids: set[str], cache_dir: Path,
               frame_sha256: str, anchors_sha256: str,
               logger: logging.Logger) -> dict[str, Any]:
    stage = "notes"
    signature = _cache_signature([discharge_source, radiology_source], stage,
                                 frame_sha256, anchors_sha256)
    cache_path = cache_dir / f"{stage}.json.gz"
    cached = _load_cache(cache_path, signature, stage, logger)
    if cached is not None:
        return cached

    per_hadm: dict[str, dict[str, bool]] = {}
    stats: Counter[str] = Counter()
    source_hashes: dict[str, dict[str, Any]] = {}
    for label, source, is_radiology in (
        ("discharge", discharge_source, False),
        ("radiology", radiology_source, True),
    ):
        required = ("hadm_id", "text")
        with source.open_text() as text:
            hashing = HashingLines(text)
            reader = _csv_reader(hashing, required, f"note_{label}")
            for row in reader:
                stats[f"{label}_rows"] += 1
                hadm_id = str(row.get("hadm_id") or "").strip()
                if hadm_id not in frame_hadm_ids:
                    continue
                stats[f"{label}_rows_linked_to_frame"] += 1
                state = per_hadm.setdefault(hadm_id, _empty_text_state())
                _scan_note_text(state, str(row.get("text") or ""), is_radiology)
                if stats[f"{label}_rows"] % 50_000 == 0:
                    logger.info("stage=notes source=%s progress rows=%d linked_rows=%d",
                                label, stats[f"{label}_rows"], stats[f"{label}_rows_linked_to_frame"])
            source_hashes[label] = source.public_metadata(hashing.hexdigest)
    result = {
        "per_hadm": per_hadm,
        "stats": {**dict(stats), "admissions_with_any_linked_note": len(per_hadm)},
        "source_metadata": source_hashes,
    }
    _save_cache(cache_path, signature, stage, result)
    logger.info("stage=notes complete discharge_rows=%d radiology_rows=%d admissions=%d",
                stats["discharge_rows"], stats["radiology_rows"], len(per_hadm))
    return result


def _apply_diagnoses(rows: Sequence[dict[str, Any]], result: Mapping[str, Any]) -> None:
    ap_any = set(result.get("ap_any_hadm_ids", []))
    ap_primary = set(result.get("ap_primary_hadm_ids", []))
    for row in rows:
        hadm_id = row["hadm_id"]
        row["icd_ap_any"] = hadm_id in ap_any
        row["icd_ap_primary"] = hadm_id in ap_primary


def _apply_labs(rows: Sequence[dict[str, Any]], result: Mapping[str, Any]) -> None:
    per_hadm = result.get("per_hadm", {})
    for row in rows:
        state = per_hadm.get(row["hadm_id"], {})
        row["enz_any"] = bool(state.get("enz_any", False))
        row["enz_full_max_uln"] = state.get("enz_full_max_uln")
        row["enz_full_ge3"] = bool(state.get("enz_full_ge3", False))
        row["enz_early_ge3"] = bool(state.get("enz_early_ge3", False))
        row["enz_early_any"] = bool(state.get("enz_early_any", False))


def _apply_notes(rows: Sequence[dict[str, Any]], result: Mapping[str, Any]) -> None:
    per_hadm = result.get("per_hadm", {})
    for row in rows:
        state = per_hadm.get(row["hadm_id"], {})
        for field in NOTE_FLAG_FIELDS:
            row[field] = bool(state.get(field, False))


def _format_csv_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        return repr(value)
    return value


def _write_frame(output_path: Path, rows: Sequence[Mapping[str, Any]],
                 fields: Sequence[str]) -> str:
    temp_path = output_path.with_name(output_path.name + ".tmp")
    try:
        with temp_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
            writer.writeheader()
            for row in rows:
                writer.writerow({field: _format_csv_value(row.get(field)) for field in fields})
        os.replace(temp_path, output_path)
    except OSError:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExtractionError("Could not write the stage frame") from None
    return _sha256_file(output_path)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
    except OSError:
        raise ExtractionError("Could not hash an output file") from None
    return digest.hexdigest()


def _migration_counts(pairs: Iterable[tuple[Any, Any]]) -> dict[str, int]:
    result = Counter()
    for old_value, new_value in pairs:
        old = _frame_bool(old_value)
        new = _frame_bool(new_value)
        old_key = "missing" if old is None else "true" if old else "false"
        new_key = "true" if new else "false"
        result[f"old_{old_key}_to_new_{new_key}"] += 1
    return {key: result[key] for key in (
        "old_true_to_new_true", "old_true_to_new_false",
        "old_false_to_new_true", "old_false_to_new_false",
        "old_missing_to_new_true", "old_missing_to_new_false")}


def _migration_summary(rows: Sequence[Mapping[str, Any]], snapshots: Sequence[tuple[Any, ...]],
                       processed_stages: set[str]) -> dict[str, Any]:
    indexes = {field: i + 1 for i, field in enumerate(OLD_SIGNAL_FIELDS)}
    migrations: dict[str, Any] = {}
    stage_fields = {
        "diagnoses": {"P0_icd_ap_any": "icd_ap_any", "P1_icd_ap_primary": "icd_ap_primary"},
        "blood_enzymes": {f"new_blood_{field}": field for field in ENZYME_FLAG_FIELDS},
        "notes": {field: field for field in NOTE_FLAG_FIELDS},
    }
    for stage, mapping in stage_fields.items():
        if stage not in processed_stages:
            migrations[stage] = {"status": "not_processed"}
            continue
        by_stratum: dict[str, dict[str, int]] = {}
        numeric_by_stratum: dict[str, list[tuple[Any, Any]]] = defaultdict(list)
        all_pairs: dict[str, list[tuple[Any, Any]]] = {name: [] for name in mapping}
        max_value_pairs: dict[str, list[tuple[Any, Any]]] = {"enz_full_max_uln": []} if stage == "blood_enzymes" else {}
        for row, snapshot in zip(rows, snapshots):
            stratum = str(snapshot[0] or "__MISSING__")
            group = by_stratum.setdefault(stratum, {})
            for name, field in mapping.items():
                old_value = snapshot[indexes[field]]
                new_value = row.get(field)
                pair = (old_value, new_value)
                group.setdefault(name, []).append(pair)
                all_pairs[name].append(pair)
            if stage == "blood_enzymes":
                numeric_pair = (snapshot[indexes["enz_full_max_uln"]], row.get("enz_full_max_uln"))
                max_value_pairs["enz_full_max_uln"].append(numeric_pair)
                numeric_by_stratum[stratum].append(numeric_pair)
        summarized = {}
        for stratum, grouped_pairs in by_stratum.items():
            summarized[stratum] = {name: _migration_counts(pairs) for name, pairs in grouped_pairs.items()}
            if stage == "blood_enzymes":
                summarized[stratum]["enz_full_max_uln"] = _numeric_migration_counts(
                    numeric_by_stratum.get(stratum, []))
        migrations[stage] = {
            "status": "processed",
            "by_original_stratum": summarized,
            "all_original_strata": {name: _migration_counts(pairs) for name, pairs in all_pairs.items()},
        }
        if stage == "blood_enzymes":
            migrations[stage]["all_original_strata"]["enz_full_max_uln"] = _numeric_migration_counts(
                max_value_pairs["enz_full_max_uln"])
    if "notes" in processed_stages:
        effective_by_stratum: dict[str, list[tuple[bool | None, bool]]] = defaultdict(list)
        image_sensitivity_by_stratum: dict[str, list[tuple[bool | None, bool]]] = defaultdict(list)
        all_pain: list[tuple[bool | None, bool]] = []
        all_image: list[tuple[bool | None, bool]] = []
        for row, snapshot in zip(rows, snapshots):
            stratum = str(snapshot[0] or "__MISSING__")
            old_pos = _frame_bool(snapshot[indexes["text_pain_pos"]])
            old_neg = _frame_bool(snapshot[indexes["text_pain_neg"]])
            old_effective = None if old_pos is None or old_neg is None else old_pos and not old_neg
            new_effective = _frame_bool(row.get("text_pain_pos")) is True and not _frame_bool(row.get("text_pain_neg"))
            old_img_pos = _frame_bool(snapshot[indexes["img_pos"]])
            old_img_neg = _frame_bool(snapshot[indexes["img_neg"]])
            old_sensitivity = None if old_img_pos is None or old_img_neg is None else old_img_pos and not old_img_neg
            new_sensitivity = _frame_bool(row.get("img_pos")) is True and not _frame_bool(row.get("img_neg"))
            effective_by_stratum[stratum].append((old_effective, new_effective))
            image_sensitivity_by_stratum[stratum].append((old_sensitivity, new_sensitivity))
            all_pain.append((old_effective, new_effective))
            all_image.append((old_sensitivity, new_sensitivity))
        migrations["derived_sensitivity"] = {
            "effective_pain_pos_and_not_neg": {
                "by_original_stratum": {s: _migration_counts(p) for s, p in effective_by_stratum.items()},
                "all_original_strata": _migration_counts(all_pain),
                "definition": "text_pain_pos AND NOT text_pain_neg",
            },
            "img_pos_and_not_neg": {
                "by_original_stratum": {s: _migration_counts(p) for s, p in image_sensitivity_by_stratum.items()},
                "all_original_strata": _migration_counts(all_image),
                "definition": "img_pos AND NOT img_neg; independent flags remain available",
            },
        }
    else:
        migrations["derived_sensitivity"] = {"status": "not_processed"}
    return migrations


def _numeric_migration_counts(pairs: Sequence[tuple[Any, Any]]) -> dict[str, int]:
    result = Counter()
    for old_value, new_value in pairs:
        old = _finite_value(old_value)
        new = _finite_value(new_value)
        if old is None and new is None:
            result["both_missing"] += 1
        elif old is None:
            result["old_missing_new_numeric"] += 1
        elif new is None:
            result["old_numeric_new_missing"] += 1
        elif round(old, 4) == round(new, 4):
            old_serialized = str(old_value).strip()
            new_serialized = str(_format_csv_value(new_value)).strip()
            if old_serialized == new_serialized:
                result["numeric_unchanged"] += 1
            else:
                result["precision_only_change"] += 1
        else:
            result["numeric_changed"] += 1
    keys = ("both_missing", "old_missing_new_numeric", "old_numeric_new_missing",
            "numeric_unchanged", "precision_only_change", "numeric_changed")
    return {key: result[key] for key in keys}


def _derived_counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = Counter()
    for row in rows:
        pain_pos = _frame_bool(row.get("text_pain_pos")) is True
        pain_neg = _frame_bool(row.get("text_pain_neg")) is True
        img_pos = _frame_bool(row.get("img_pos")) is True
        img_neg = _frame_bool(row.get("img_neg")) is True
        if pain_pos and not pain_neg:
            counts["effective_pain_pos_not_neg"] += 1
        if pain_pos and pain_neg:
            counts["pain_positive_negative_conflict"] += 1
        if img_pos and not img_neg:
            counts["img_pos_not_neg_sensitivity"] += 1
        if img_pos and img_neg:
            counts["imaging_positive_negative_conflict"] += 1
    return dict(counts)


def _write_summary(path: Path, summary: Mapping[str, Any]) -> None:
    temp_path = path.with_name(path.name + ".tmp")
    try:
        with temp_path.open("w", encoding="utf-8", newline="") as stream:
            json.dump(summary, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temp_path, path)
    except OSError:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExtractionError("Could not write the extraction summary") from None


def _validate_outputs_not_inputs(out_dir: Path, frame_path: Path) -> None:
    output_names = {
        "corrected_frame.csv", "diagnoses_only_frame.csv", "notes_skipped_frame.csv",
        "partial_frame.csv", "corrected_extraction_summary.json", "extraction.log",
    }
    input_resolved = frame_path.resolve()
    for name in output_names:
        for candidate in (out_dir / name, out_dir / (name + ".tmp")):
            if candidate.resolve() == input_resolved:
                raise ExtractionError("Output or temporary path would overwrite the input frame")


def run_pipeline(args: argparse.Namespace) -> dict[str, Any]:
    csv.field_size_limit(CSV_FIELD_LIMIT)
    out_dir = Path(args.out_dir).expanduser().resolve()
    frame_path = Path(args.frame).expanduser().resolve()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ExtractionError("Could not create the private output directory") from None
    logger = configure_logging(out_dir)
    _validate_outputs_not_inputs(out_dir, frame_path)
    if args.only_diagnoses and args.skip_notes:
        raise ExtractionError("--only-diagnoses and --skip-notes cannot be combined")
    if not frame_path.is_file():
        raise ExtractionError("Input frame is not a readable file")
    if (args.only_diagnoses or args.skip_notes or args.defer_labs) and (out_dir / "corrected_frame.csv").exists():
        raise ExtractionError("Incomplete stage output cannot share a directory with an existing corrected frame")
    started = time.time()
    stage_mode = ("diagnoses_only" if args.only_diagnoses else
                  "skip_notes" if args.skip_notes else
                  "defer_labs" if args.defer_labs else "complete")
    logger.info("extractor_version=%s stage_mode=%s", EXTRACTOR_VERSION, stage_mode)

    raw_frame_hash = _sha256_file(frame_path)
    if args.expected_frame_sha256 and raw_frame_hash.lower() != args.expected_frame_sha256.strip().lower():
        raise ExtractionError("Input frame SHA-256 does not match the expected frozen frame")
    rows, row_by_hadm, admittime_by_hadm, snapshots, old_strata, invalid_admittimes, frame_hash = _load_frame(
        frame_path, logger, args.expected_frame_rows)
    input_n = len(rows)
    frame_hadm_ids = set(row_by_hadm)
    anchors_sha256 = _anchor_fingerprint(admittime_by_hadm)
    cache_dir = out_dir / ".cache"
    mimic = DataSource(args.mimic_source, "mimic", "3.1")
    diagnoses_source = mimic.resolve(MIMIC_FILES["diagnoses"])
    need_labs = not args.only_diagnoses and not args.defer_labs
    need_notes = not args.only_diagnoses and not args.skip_notes
    lab_items_source = lab_events_source = None
    discharge_source = radiology_source = None
    notes = None
    if need_labs:
        lab_items_source = mimic.resolve(MIMIC_FILES["lab_items"])
        lab_events_source = mimic.resolve(MIMIC_FILES["lab_events"])
    if need_notes:
        if not args.note_source:
            raise ExtractionError("--note-source is required unless --only-diagnoses or --skip-notes is used")
        notes = DataSource(args.note_source, "note", "2.2")
        discharge_source = notes.resolve(NOTE_FILES["discharge"])
        radiology_source = notes.resolve(NOTE_FILES["radiology"])

    source_files: dict[str, SourceFile] = {"diagnoses_icd": diagnoses_source}
    if need_labs:
        source_files["d_labitems"] = lab_items_source
        source_files["labevents"] = lab_events_source
    if need_notes:
        source_files["discharge"] = discharge_source
        source_files["radiology"] = radiology_source
    manifest = _load_required_source_manifest(args.required_source_sha256)
    verified_sources = _verify_required_sources(source_files, manifest, logger)

    diagnoses_result = _run_diagnoses(diagnoses_source, frame_hadm_ids, cache_dir,
                                      raw_frame_hash, anchors_sha256, logger)
    _apply_diagnoses(rows, diagnoses_result)
    processed_stages = {"diagnoses"}
    selected_sources: dict[str, Any] = {"mimic_version_check": mimic.version_check,
                                        "diagnoses_icd": diagnoses_result["source_metadata"]}
    blood_lab_summary = None
    note_summary = None

    if need_labs:
        lab_result = _run_labs(lab_items_source, lab_events_source, frame_hadm_ids,
                               admittime_by_hadm, cache_dir, raw_frame_hash,
                               anchors_sha256, logger)
        _apply_labs(rows, lab_result)
        processed_stages.add("blood_enzymes")
        blood_lab_summary = {"item_selection": lab_result["item_selection"],
                             "processing_counts": lab_result["stats"]}
        selected_sources["d_labitems"] = lab_result["source_metadata"]["d_labitems"]
        selected_sources["labevents"] = lab_result["source_metadata"]["labevents"]

    if need_notes:
        note_result = _run_notes(discharge_source, radiology_source, frame_hadm_ids,
                                 cache_dir, raw_frame_hash, anchors_sha256, logger)
        _apply_notes(rows, note_result)
        processed_stages.add("notes")
        note_summary = {"processing_counts": note_result["stats"]}
        selected_sources["note_version_check"] = notes.version_check
        selected_sources["discharge"] = note_result["source_metadata"]["discharge"]
        selected_sources["radiology"] = note_result["source_metadata"]["radiology"]
    elif args.skip_notes and not args.only_diagnoses:
        logger.info("stage=notes status=skipped; original pain/imaging/hx flags retained")
    if args.defer_labs:
        logger.info("stage=blood_enzymes status=deferred; original enzyme flags retained")

    # Keep the source stratum immutable. This pass is not permitted to rerun sampling.
    new_strata = Counter(str(row.get("stratum") or "__MISSING__") for row in rows)
    if old_strata != new_strata:
        raise ExtractionError("Stored strata changed during extraction")

    if args.only_diagnoses:
        completion_status = "INCOMPLETE_diagnoses_only"
        output_name = "diagnoses_only_frame.csv"
        pending_stages = ["blood_enzymes", "notes"]
    elif args.defer_labs:
        completion_status = "INCOMPLETE_labs_deferred"
        output_name = "partial_frame.csv"
        pending_stages = ["blood_enzymes"]
    elif args.skip_notes:
        completion_status = "INCOMPLETE_notes_skipped"
        output_name = "notes_skipped_frame.csv"
        pending_stages = ["notes"]
    else:
        completion_status = "COMPLETE"
        output_name = "corrected_frame.csv"
        pending_stages = []

    output_path = out_dir / output_name
    output_hash = _write_frame(output_path, rows, tuple(rows[0].keys()))
    migrations = _migration_summary(rows, snapshots, processed_stages)
    frame_strata = {key: old_strata[key] for key in sorted(old_strata)}
    after_strata = {key: new_strata[key] for key in sorted(new_strata)}
    summary: dict[str, Any] = {
        "extractor_version": EXTRACTOR_VERSION,
        "completion_status": completion_status,
        "completed_stages": sorted(processed_stages),
        "pending_stages": pending_stages,
        "output_file": output_name,
        "frame_rows": input_n,
        "expected_frame_rows": args.expected_frame_rows,
        "invalid_or_missing_admittime_rows": invalid_admittimes,
        "input_frame_sha256": raw_frame_hash,
        "input_frame_sha256_decoded_csv": frame_hash,
        "output_frame_sha256": output_hash,
        "source_integrity_verification": {
            "status": "verified_before_consumption",
            "manifest_schema": 1,
            "verified_sources": verified_sources,
        },
        "source_hash_metadata": selected_sources,
        "diagnosis_rule": {
            "P0": "version 9 and normalized code exactly 5770; or version 10 and normalized code starts K85",
            "P1": "matching P0 code with seq_num == 1; first-position billed diagnosis, not clinician-verified principal",
            "normalization": "uppercase; remove periods and whitespace; invalid or missing icd_version never defaults",
            "counts": diagnoses_result["stats"],
        },
        "blood_enzyme_rule": {
            "status": ("processed" if "blood_enzymes" in processed_stages else
                       "deferred" if args.defer_labs else "not_processed"),
            "lab_item_selection_scope": "exact lipase/amylase labels with d_labitems fluid exactly Blood",
            "windows_hours": {"full": [-24, 48], "early": [0, 24]},
            "ratio": "same-row finite valuenum / finite ref_range_upper, with ref_range_upper > 0",
            "negative_valuenum": "rejected as physiologically invalid and counted; cannot become an enzyme signal",
            "any_semantics": "a selected blood analyte with finite valuenum and valid admission/chart time in the full window; invalid ULN does not erase availability",
            "missing_uln_is_not_ge3": True,
            "details": blood_lab_summary,
        },
        "text_rule": {
            "pain_positive": "positive lexicon match outside every PAIN_NEG span",
            "pain_negative": "any PAIN_NEG match; independent positive and negative descriptions may both be true",
            "effective_pain": "text_pain_pos AND NOT text_pain_neg",
            "imaging_positive": "positive lexicon match outside every IMAGING_NEG span",
            "imaging_negative": "any IMAGING_NEG match; independent positive and negative descriptions may both be true",
            "imaging_conflict_sensitivity": "img_pos AND NOT img_neg",
            "clinical_semantic_scope": "rule-based lexicons plus negation-span heuristics; not complete clinical NLP or full clinical semantic interpretation",
            "details": note_summary,
        },
        "stratum_preservation": {"before": frame_strata, "after": after_strata,
                                  "identical": frame_strata == after_strata,
                                  "sampling_recomputed": False},
        "old_to_new_migrations_by_original_stratum": migrations,
        "derived_flag_counts": _derived_counts(rows) if "notes" in processed_stages else {"status": "notes_not_processed"},
        "execution_seconds": round(time.time() - started, 2),
    }
    _write_summary(out_dir / "corrected_extraction_summary.json", summary)
    logger.info("stage=%s complete rows=%d output_sha256=%s",
                completion_status, input_n, output_hash)
    logger.info("summary=%s", str((out_dir / "corrected_extraction_summary.json").resolve()))
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frame", required=True, help="Frozen full-frame CSV or CSV.GZ")
    parser.add_argument("--mimic-source", required=True, help="MIMIC-IV 3.1 extracted root or ZIP")
    parser.add_argument("--note-source", help="MIMIC-IV Note 2.2 extracted root or ZIP")
    parser.add_argument("--out-dir", required=True, help="Private output directory")
    parser.add_argument("--expected-frame-rows", type=int, default=DEFAULT_FRAME_ROWS,
                        help=f"Frozen-frame row count guard (default: {DEFAULT_FRAME_ROWS})")
    parser.add_argument("--expected-frame-sha256", default=DEFAULT_FRAME_SHA256,
                        help="Raw input frame SHA-256 guard; set empty only for synthetic fixtures")
    parser.add_argument("--required-source-sha256", required=True,
                        help="JSON manifest with required source SHA-256 and size_bytes records")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--only-diagnoses", action="store_true",
                      help="Run/cache diagnoses only; writes an explicitly incomplete stage frame")
    mode.add_argument("--skip-notes", action="store_true",
                      help="Run/cache diagnoses and blood labs; retain input note flags and write incomplete output")
    mode.add_argument("--defer-labs", action="store_true",
                      help="Run/cache diagnoses and Note 2.2 text flags; retain input enzyme flags and write INCOMPLETE partial_frame.csv")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        summary = run_pipeline(args)
    except Exception as exc:
        out_dir = Path(args.out_dir).expanduser().resolve()
        if out_dir.exists():
            logger = logging.getLogger("corrected_extraction")
            if logger.handlers:
                logger.error("extraction_failed error_type=%s", type(exc).__name__)
        # Re-raise a sanitized exception so the console/log cannot expose a source row.
        raise ExtractionError(f"Extraction failed ({type(exc).__name__}); see extraction.log") from None
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ExtractionError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
