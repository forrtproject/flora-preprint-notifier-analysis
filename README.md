# FLoRA-Notify Analysis Pipeline

Reproducible data extraction and prespecified statistical analysis for the **FLoRA-Notify** cluster-randomised controlled trial (see registered protocol `FLoRA-Notify protocol - final.md` in `flora_preprint_notifier`).

## Locked Analysis Decisions (`config/analysis_config.json`)

- **Follow-up cutoff:** **7 March 2027, 23:59:59 UTC** (6 months after the last verified email send on 7 September 2026 per Protocol §3.3), with follow-up data downloaded on **8 March 2027**.
- **Cohort boundary:** Keep all randomised preprints across creation-date window edges; deduplicate to one record per base OSF ID (`base_osf_id`).
- **Baseline targets:** Follow the email pipeline rule (Protocol §5.1: flag an original only when zero of its linked replications were cited at baseline), using `email_originals` for archive-verified sent treatment preprints and DB `flora_ref_pairs` symmetrically for controls/unsent treatment.
- **Post-allocation exclusions (symmetric across both arms):** Duplicate base OSF IDs, matches rejected by citation validation (Issue #70), self-replication-only preprints (Issue #69), confirmed postprints (earliest public/online date before OSF upload), and whole-preprint withdrawals. Operational non-delivery and bounces remain in the assigned treatment arm under ITT.
- **Withdrawn baseline version with a newer public OSF sibling:** Include the latest eligible public sibling created on or before cutoff.
- **Inaccessible Version of Record & missing outcomes:** Verified-but-inaccessible VoR coded `NA` in primary (updated-preprint fallback sensitivity); complete-case primary analysis accompanied by arm-level missingness and Manski worst-case bounds.
- **Primary statistical model:** `glm(improved ~ treatment + server_collapsed, family = binomial())` with **`clubSandwich::vcovCR(..., type = "CR2")`** cluster-robust variance and Satterthwaite degrees of freedom, fed into `marginaleffects` for marginal risk difference (percentage points) and log-scale delta-method risk ratio (with `sandwich::vcovCL` HC1 as a sanity check). Servers with `< 10` preprints or zero outcome variation collapse into `"other"`.
- **Sensitivities:** All-recipients-bounced exclusion (plus any-recipient-bounced), replication-added-only outcome, end-of-trial all-author cross-arm overlap exclusion (§14.6), VoR-inaccessible updated-preprint fallback, and Manski bounds.

## Pipeline Overview

1. **`scripts/01_export_baseline.py`** *(run now, read-only)* — Exports locked, PII-free baseline tables (`cohort.csv`, `baseline_pairs.csv`, `baseline_references.csv`, `screening_ledger.csv`), a blinded baseline review queue (`manual_review_baseline_blinded.csv`), and `baseline_audit_report.md` into `data/baseline/`.
2. **`scripts/04_export_gmail_bounces.py`** *(optional, run now, read-only)* — Joins Gmail DSN bounces and `prod_email_suppression` in memory and writes PII-free per-preprint bounce/unsubscribe flags to `data/baseline/email_delivery_flags.csv`.
3. **`scripts/02_extract_followup.py`** *(run on 8 March 2027)* — Three resumable local stages with zero writes to production:
   - `--stage metadata`: freezes OSF version/withdrawal history and Crossref VoR candidates as of cutoff, writing `data/followup/manual_review_vor_blinded.csv` (arm hidden).
   - `--stage extract --require-reviewed`: selects follow-up documents per the version hierarchy, extracts references via local GROBID `0.8.2.1-full` (`docker compose up -d`), Unpaywall OA PDFs, manual PDFs, or Crossref reference deposits, and augments missing DOIs per Protocol §7.1 using a strictly local SQLite cache (`data/followup/cache/api_cache.sqlite`). Writes `followup_documents.csv` + `followup_references.csv`.
   - `--stage build-drop-review`: writes `data/followup/manual_review_drops_blinded.csv` (arm hidden) to verify every apparent dropped original against unresolved citations.
4. **`scripts/03_analyse.R`** *(run after blinded reviews lock)* — Enforces hard pre-lock validation checks, derives outcomes and CONSORT counts, and outputs primary, secondary, interaction, exploratory, and sensitivity results to `results/`.

## Quick Start & Tests

```bash
# Python setup
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Run unit tests (Python) and end-to-end synthetic analysis test (R)
.venv/bin/pytest -q
Rscript tests/test_r_analysis.R

# Read-only baseline export (requires read-only AWS env vars in ../flora_preprint_notifier/.env)
.venv/bin/python scripts/01_export_baseline.py
.venv/bin/python scripts/04_export_gmail_bounces.py
```

## Privacy

`data/` and `results/` are gitignored by default. Neither the baseline export nor the bounce join script ever writes or prints author email addresses, message bodies, or credentials.
