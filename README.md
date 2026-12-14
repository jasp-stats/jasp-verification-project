# JASP Verification Project

## Aim

This document contains the verification of the results computed in JASP. For this purpose, the same statistical tests have been performed on the same datasets, using other popular statistical software packages (SPSS, SAS, Minitab, R) and hand calculations.
This repository contains the R-Markdown files that document the verification process. 

These Markdown files are automatically knitted to html files and deployed as a GitHub page: https://jasp-stats.github.io/jasp-verification-project/.

## Contributing

- If you want to update the output for a test or add verification for an additional test you will only need to edit the corrosponding .Rmd files or create a new .Rmd file. 
- If you need to replace screenshots or add additional ones, they can be found in the 'Screenshots' folder. 
- The same holds for datasets, which can be found in the 'Datasets' folder. 
- You will not have to knit the .Rmd files to html, this is done automatically by GitHub Actions.

## Automated verification against a JASP build (`run_verification.py`)

The golden results this project documents are also stored machine-readably
inside the `.jasp` files in `Datasets/` (zip member
`resources/<id>/jaspResults.json`). `run_verification.py` checks a JASP build
against them:

1. for every `.jasp` file it extracts the saved analyses (module, analysis,
   options) and the stored golden results;
2. it starts a headless JASP with its JSON-RPC server (or reuses a
   already-running instance), loads the dataset CSV that sits next to the file,
   recreates every saved analysis and reruns it with the stored options
   (mapped through an old->current option-name table, since the historical
   files were saved with JASP 0.12/0.13-era option names);
3. it compares the fresh results table-by-table against the golden numbers
   with a small relative tolerance.

Run it against a build:

```bash
python3 run_verification.py --jasp /path/to/JASP --output report.json
# or against an already-running JASP's RPC server:
python3 run_verification.py --port 48164
```

Useful flags: `--parallel N` (files run in parallel JASP instances),
`--only <substring>` (limit to matching files), `--tolerance <x>` (relative
tolerance, default 1e-6), `--resume` (skip files already in the report).
The per-file JASP logs and fresh results land next to the report in
`verification-runs/`.

Verdicts: `match`/`shape-match` (all overlapping numbers reproduce within
tolerance; shape diffs = tables gained/lost rows or columns) pass;
`known-drift` tables (see `known-drift.json`) are documented upstream changes
and pass while a documented fraction of the golden values still reproduces
exactly; anything else (analysis errors, empty results, values off beyond
tolerance) is a hard failure and the script exits non-zero.

### Contributing a new verification file

Drop the `.jasp` file (saved analyses whose stored results are the golden
reference) and its dataset CSV (same base name) anywhere in this repository —
a per-module folder such as `Datasets/<ModuleName>/` keeps things tidy as the
collection grows. The harness walks the whole repository, so new files are
picked up automatically; no harness change is needed. If the current JASP
output legitimately differs from the stored golden (an upstream formula or
display change that was reviewed and accepted), record it in
`known-drift.json` with the reason and the fraction of golden values expected
to still reproduce; and if the file's saved options disagree with its own
golden results (edited after saving), add the corrected options to
`file-overrides.json`.
