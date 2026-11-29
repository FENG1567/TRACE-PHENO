# Credentialed extraction and numerical reproduction

The reproducibility workflow re-extracts the frozen TRACE-PHENO frame and recomputes the reference, transport, and paired downstream analyses from authorized data. Run a package copy inside the approved protected workspace, outside the public Git checkout. The frame, source files, reference keys and labels, split and stratum fields, staging inputs, and row-level outputs must stay in that protected workspace.

## Workflow

1. `reextract_corrected_frame.py` validates the original frame and versioned source SHA-256 manifest, then writes a corrected frame and extraction summary to a private output directory.
2. `stage_inputs.py` verifies the corrected frame and frozen inputs, preserving original case keys, labels, strata, and split assignments. It writes row-level staging files only to the protected workspace.
3. `run_server_analysis.py` reads the staging bundle and writes to the fresh directory named by `TRACE_PHENO_OUTPUT_DIR`. It refuses to overwrite a non-empty output directory and verifies staged-input hashes before analysis.

See [the credentialed guide](../docs/CREDENTIALLED_REPRODUCTION.md) for command templates, required input manifests, validation checks, and file-handling boundaries. Paths and selected label filenames in the guide are illustrative; substitute the approved protected paths and exact frozen artifacts.

## Verified numerical environment

The completed reanalysis used Python 3.12.3, NumPy 2.2.6, and SciPy 1.15.3 with single-thread numerical libraries. Set `OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, and `MKL_NUM_THREADS=1` before launching Python. The recorded versions are in `requirements-recorded.txt`.

The original frame contract is 546,028 rows and SHA-256 `2ffa02e69ff726a92f93fa0e3ee113da1ec98a978691ed8c0c37520e02ddf0f0`. The corrected frame produced by the completed run has SHA-256 `472ce439db0a103b79c83d054c3185c728d35e0c99b8863f9770d0a6d08792d1`.

## Public output boundary

The public reanalysis output bundle is limited to the aggregate files explicitly listed in `public_output_allowlist.txt`. Do not copy source-integrity manifests, logs, row-level or encounter-level files, input manifests, row-level cohort membership, cluster counts, patient tokens, labels, or restricted provenance into the public package. The analysis runner may create additional aggregate diagnostics in its private output directory; those are not automatically public.

The MIMIC-IV enzyme selection uses item IDs `50956` (lipase) and `50867`/`53087` (amylase), selected by exact dictionary labels and the `Blood` fluid field. This is an operational dictionary field and does not establish a serum specimen. The Atlanta clinical criterion retains its serum requirement. NWICU supports only a partial, lipase-only enzyme comparison; eICU uses the strict fixed thresholds and ICU-stay-relative time windows documented in the source tables.

The public synthetic evaluator accepts pre-filtered observations. It does not reproduce raw clinical extraction, diagnose disease, or establish clinical accuracy. Synthetic examples are software checks only.

## Focused tests

From this directory, run `python -m unittest discover -s tests -p 'test_*.py'`. These tests use synthetic fixtures and do not require restricted source files.