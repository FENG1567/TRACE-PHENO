# Credentialed re-extraction and numerical reproduction

This workflow reruns the frozen clinical extraction and numerical analyses in an authorized data environment. Copy the package to a protected workspace outside the public Git checkout before running it. The extracted frame, source files, reference labels, identifiers, strata, split assignments, staged inputs, manifests that expose private paths, and row-level outputs must remain there.

## Public evaluator boundary

`trace_pheno.phenotypes` is a transparent evaluator for already-filtered observations and the public synthetic fixtures. It is not a raw MIMIC extractor. The credentialed extractor in `Reproducibility/reextract_corrected_frame.py` handles source versions, code normalization, time-window selection, specimen/result matching, and negation-aware clinical text. The public evaluator does not reproduce those raw-data steps and its synthetic examples do not establish clinical accuracy.

For synthetic rows, the optional `icd_version` field is checked strictly: ICD-9-CM accepts the acute-pancreatitis family code `577.0`, and ICD-10-CM accepts normalized codes beginning `K85`. Recognized version labels are `9`/`ICD9`/`ICD9CM` and `10`/`ICD10`/`ICD10CM`, ignoring spaces, periods, and hyphens. A supplied unknown version or a code from the other version is rejected. If `icd_version` is omitted, legacy family-prefix matching remains available for the public synthetic fixtures only. `P1` treats the first billed diagnosis position as a proxy; the legacy `primary`, `principal`, `1`, and `01` values are retained for those fixtures. This is not a claim that the underlying clinical record's primary diagnosis has been verified.

The credentialed extraction contract uses ICD-9-CM `577.0` and normalized ICD-10-CM codes beginning `K85`, the designated enzyme item IDs `50867`, `50956`, and `53087`, same-row enzyme results with positive upper limits of normal, observations from 24 hours before through 48 hours after onset, and negation-aware text. In MIMIC-IV the selected enzyme items are in the dictionary's `Blood` fluid category; this operational field does not establish that the specimen is serum. The Atlanta clinical criterion retains its serum requirement. These raw-evidence rules belong to the credentialed extractor; do not treat the toy evaluator as an implementation of them.

## Frozen inputs and source integrity

The original candidate frame is a fixed input: it must have 546,028 rows and SHA-256 `2ffa02e69ff726a92f93fa0e3ee113da1ec98a978691ed8c0c37520e02ddf0f0`. Preserve its bytes and verify the expected row count and digest; do not resample it, relabel it, or regenerate its keys. The authorized staging run also requires the original reference keys and labels, locked strata and development/validation split, corrected extraction frame and summary, and frozen transport context. Supply the selected reference-label file explicitly.

Before source consumption, the extractor requires a private `--required-source-sha256` manifest. It is JSON with `schema_version: 1` and a `sources` object containing `diagnoses_icd`, `d_labitems`, `labevents`, `discharge`, and `radiology`; each entry provides `size_bytes` and `sha256`. Use the approved manifest for the exact authorized source files. The manifest verifies source identity; it does not replace access controls or authorize moving source data.

## Run in the authorized workspace

Use paths to the original frame, authorized source roots, and a private extraction output directory. The example pins the original frame identity; replace the illustrative paths with the protected paths for the approved run.

```bash
python Reproducibility/reextract_corrected_frame.py \
  --frame /authorized/project/03_reference_standard/CANDIDATE_FRAME.csv \
  --mimic-source /authorized/MIMIC-IV-3.1 \
  --note-source /authorized/MIMIC-IV-Note-2.2 \
  --out-dir /authorized/project/reextract_output \
  --expected-frame-rows 546028 \
  --expected-frame-sha256 2ffa02e69ff726a92f93fa0e3ee113da1ec98a978691ed8c0c37520e02ddf0f0 \
  --required-source-sha256 /authorized/project/source_integrity.json

python Reproducibility/stage_inputs.py \
  --project-root /authorized/project \
  --reference-label-file /authorized/project/03_reference_standard/selected_reference_labels.csv \
  --corrected-frame /authorized/project/reextract_output/corrected_frame.csv \
  --corrected-summary /authorized/project/reextract_output/corrected_extraction_summary.json \
  --frozen-transport-context /authorized/project/05_transport/frozen_transport_context.json

TRACE_PHENO_OUTPUT_DIR=/authorized/project/run_outputs/fresh-run-01 \
  python Reproducibility/run_server_analysis.py
```

Replace the illustrative reference-label and transport-context filenames with the selected frozen artifacts. Keep staging inputs and every output under the authorized workspace. Set `TRACE_PHENO_OUTPUT_DIR` to a fresh, empty or not-yet-created directory; the runner rejects a non-empty output directory instead of overwriting it. The staged files and analysis outputs are restricted even when they contain aggregate summaries.

Keep the reference labels, row keys, strata, and split assignments from the original frozen project. The workflow must not re-sample or re-label cases to obtain a preferred result. A successful rerun is a numerical reproduction from the authorized frozen inputs; external proxy checks do not establish clinical accuracy.

## Public release boundary

Do not add source files, patient-level or encounter-level rows, reference keys or labels, strata, split assignments, staging inputs, or restricted analysis outputs to the repository. Public synthetic fixtures and aggregate files remain separate from the credentialed extraction workflow.
