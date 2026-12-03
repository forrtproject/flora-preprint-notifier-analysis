# FLoRA-Notify Analysis Pipeline

Reproducible data extraction and prespecified statistical analysis for the **FLoRA-Notify** cluster-randomised controlled trial (see registered protocol `FLoRA-Notify protocol - final.md` in `flora_preprint_notifier`).

## Locked Analysis Decisions (`config/analysis_config.json`)

- **Follow-up cutoff:** **7 March 2027, 23:59:59 UTC** (6 months after the last verified email send on 7 September 2026 per Protocol §3.3), with follow-up data downloaded on **8 March 2027**.
- **Cohort boundary:** Keep all randomised preprints across creation-date window edges; deduplicate to one record per base OSF ID (`base_osf_id`).
- **Baseline targets:** Follow the email pipeline rule (Protocol §5.1: flag an original only when zero of its linked replications were cited at baseline), using `email_originals` for archive-verified sent treatment preprints and DB `flora_ref_pairs` symmetrically for controls/unsent treatment.
- **Post-allocation exclusions (symmetric across both arms):** Duplicate base OSF IDs, matches rejected by citation validation (Issue #70), self-replication-only preprints (Issue #69), confirmed postprints (earliest public/online date before OSF upload), papers published on or before the day of allocation (their reference list could no longer change; own CONSORT line), and whole-preprint withdrawals. Operational non-delivery and bounces remain in the assigned treatment arm under ITT.
- **Withdrawn baseline version with a newer public OSF sibling:** Include the latest eligible public sibling created on or before cutoff.
- **Inaccessible Version of Record & missing outcomes:** Verified-but-inaccessible VoR coded `NA` in primary (updated-preprint fallback sensitivity); complete-case primary analysis accompanied by arm-level missingness and Manski worst-case bounds.
- **References of published versions:** GROBID on the published PDF (same pipeline as baseline), then on the accepted manuscript (unless it is the baseline file itself); Crossref-deposited references only as a recorded fallback, with a sensitivity analysis that excludes them.
- **Extensions of the protocol to report (agreed 3 December 2026, before follow-up data exist):** (1) papers published on or before allocation are excluded in both arms, beyond the postprint rule of §11.2 and in line with eligibility criterion 3 (§5.1); (2) OpenAlex is searched only for references whose title resembles a target study, whereas §7.1 searches every unresolved reference; (3) OpenAlex is an additional source of candidate published versions, all verified by a person; (4) accepted manuscripts count when the published PDF is unavailable.
- **Primary statistical model:** `glm(improved ~ treatment + server_collapsed, family = binomial())` with **`clubSandwich::vcovCR(..., type = "CR2")`** cluster-robust variance and Satterthwaite degrees of freedom, fed into `marginaleffects` for marginal risk difference (percentage points) and log-scale delta-method risk ratio (with `sandwich::vcovCL` HC1 as a sanity check). Servers with `< 10` preprints or zero outcome variation collapse into `"other"`.
- **Sensitivities:** All-recipients-bounced exclusion (plus any-recipient-bounced), replication-added-only outcome, end-of-trial all-author cross-arm overlap exclusion (§14.6), VoR-inaccessible updated-preprint fallback, exclusion of reference lists taken from Crossref deposits, and Manski bounds.

## Pipeline Overview

1. **`scripts/01_export_baseline.py`** *(run now, read-only)* — Exports locked, PII-free baseline tables (`cohort.csv`, `baseline_pairs.csv`, `baseline_references.csv`, `screening_ledger.csv`), a blinded baseline review queue (`manual_review_baseline_blinded.csv`), and `baseline_audit_report.md` into `data/baseline/`.
2. **`scripts/04_export_gmail_bounces.py`** *(optional, run now, read-only)* — Joins Gmail DSN bounces and `prod_email_suppression` in memory and writes PII-free per-preprint bounce/unsubscribe flags to `data/baseline/email_delivery_flags.csv`.
3. **`scripts/02_extract_followup.py`** *(run on 8 March 2027)* — Resumable stages with zero writes to production. Review sheets never show the arm.
   - `--stage metadata`: freezes OSF version/withdrawal history and candidate published versions as of the cutoff, and writes `manual_review_vor_blinded.csv`. Candidates come from the DOI linked on OSF, Crossref title and author searches (Protocol §11.2) and, additionally, records OpenAlex has merged with the preprint. Tier A rows are near-certain, tier B rows need a closer look; a person confirms every row; conference abstracts are not published versions. If Crossref rate-limits the run, rerun with `--workers 2`.
   - `--stage fetch --require-reviewed`: downloads the PDFs the confirmed decisions call for. OSF versions come from OSF. Published versions come from Unpaywall (published-version copies only), then the `download-paper` skill. With `--vor-browser` the skill may also use the running, signed-in Chrome, through OpenCode `browse` only (at most `--max-browser 30` papers per run, one attempt per paper; clear `browser_tried` in `fetch_log.csv` to try one again). Each published-version PDF is checked: preprints, documents of up to three pages (often conference abstracts) and unclear files go to `manual_review_vor_pdf_blinded.csv` (`accept` / `reject`) and are not used until accepted. PDFs saved by hand go in `manual_pdfs/<osf_id>.pdf`; rerun the stage to pick them up.
   - `--stage grobid`: runs GROBID `0.8.2.1-full` with the baseline settings on GitHub Actions through the private `my_grobid` repository (about 9 minutes plus 15–25 seconds per PDF). `--grobid-backend local --grobid-url …` uses a local server (`docker compose up -d`).
   - `--stage extract --require-reviewed`: reads the references. Published versions use the GROBID list; if there is no PDF or the list is incomplete, the list deposited at Crossref is used and recorded as `retrieval_method = crossref_reference_deposit`; otherwise the published version is `vor_inaccessible`. References are parsed, validated and DOI-augmented with the notifier's own code from a `flora_preprint_notifier` checkout (`NOTIFIER_REPO`, default `../flora_preprint_notifier`), run without its database (`src/flora_analysis/production_refs.py`); the commit is printed. OpenAlex (metered: $1 per day free) is searched only for references whose title resembles a target original or replication, on the reasoning that other references could not resolve to a target; the baseline searched every reference. If any lookup fails because of an outage or rate limit, nothing is written; rerun the stage to continue. Writes `followup_documents.csv` and `followup_references.csv`.
   - `--stage build-drop-review`: writes `manual_review_drops_blinded.csv` to verify every apparently dropped original against unresolved citations.

   Environment variables: `MY_GROBID` (path to `my_grobid.py`; default `../../my_grobid/my_grobid.py`) and `DOWNLOAD_PAPER_DIR` (default `~/.claude/skills/download-paper`). `pdftotext` is required; `soffice` converts Word files from OSF.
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
