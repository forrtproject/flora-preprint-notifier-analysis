#!/usr/bin/env Rscript
# End-to-end synthetic fixture test for scripts/03_analyse.R
#
# Uses the real locked baseline structure if present (or builds a standalone synthetic
# cohort if run in a fresh CI clone), synthesizes realistic follow-up outcomes with all
# edge cases (VoR, updated preprint, confirmed unchanged, postprint, withdrawal,
# vor_inaccessible + fallback, failed parse, apparent drop adjudicated as still_cited vs
# confirmed_dropped), runs scripts/03_analyse.R, and verifies every output & invariant.

suppressPackageStartupMessages({
  library(dplyr)
  library(readr)
  library(tibble)
})

set.seed(20270308)

tmp_root <- tempfile("flora_r_test_")
base_dir <- file.path(tmp_root, "baseline")
fu_dir <- file.path(tmp_root, "followup")
out_dir <- file.path(tmp_root, "results")
dir.create(base_dir, recursive = TRUE)
dir.create(fu_dir, recursive = TRUE)

# If real local baseline exists, test directly against its exact cluster/server structure;
# otherwise synthesize a 600-preprint clustered cohort so CI works without AWS data.
real_cohort_path <- "data/baseline/cohort.csv"
real_pairs_path <- "data/baseline/baseline_pairs.csv"

if (file.exists(real_cohort_path) && file.exists(real_pairs_path)) {
  cat("[test_r_analysis] Testing against REAL baseline cohort structure + SYNTHETIC follow-up outcomes\n")
  cohort <- readr::read_csv(real_cohort_path, show_col_types = FALSE)
  pairs <- readr::read_csv(real_pairs_path, show_col_types = FALSE)
  file.copy(real_cohort_path, file.path(base_dir, "cohort.csv"))
  file.copy(real_pairs_path, file.path(base_dir, "baseline_pairs.csv"))
  if (file.exists("data/baseline/screening_ledger.csv")) {
    file.copy("data/baseline/screening_ledger.csv", file.path(base_dir, "screening_ledger.csv"))
  }
  if (file.exists("data/baseline/email_delivery_flags.csv")) {
    file.copy("data/baseline/email_delivery_flags.csv", file.path(base_dir, "email_delivery_flags.csv"))
  }
} else {
  cat("[test_r_analysis] Testing against standalone SYNTHETIC cohort + follow-up outcomes\n")
  n_clusters <- 300L
  cluster_sizes <- sample(c(1L, 1L, 1L, 2L, 3L, 5L), n_clusters, replace = TRUE)
  cluster_arms <- rep(c("treatment", "control"), length.out = n_clusters)
  rows <- list()
  pair_rows <- list()
  idx <- 0L
  for (c_i in seq_len(n_clusters)) {
    cid <- sprintf("C%04d", c_i)
    arm <- cluster_arms[c_i]
    srv <- sample(c("psyarxiv", "psyarxiv", "psyarxiv", "socarxiv", "osf", "edarxiv", "metaarxiv"), 1)
    for (j in seq_len(cluster_sizes[c_i])) {
      idx <- idx + 1L
      oid <- sprintf("syn%04d_v1", idx)
      base_id <- sprintf("syn%04d", idx)
      n_t <- sample(c(1L, 1L, 2L), 1)
      rows[[idx]] <- tibble(
        osf_id = oid, base_osf_id = base_id, version = 1L,
        provider_id = srv, server_collapsed = ifelse(srv == "metaarxiv", "other", srv),
        arm = arm, cluster_id = cid, assigned_at = "2026-04-01T00:00:00Z",
        date_created = "2026-03-01T00:00:00Z",
        total_references = sample(25:90, 1), team_size = sample(1:8, 1),
        email_archive_verified = (arm == "treatment"),
        email_recipient_count = ifelse(arm == "treatment", 2L, 0L),
        baseline_target_count = n_t,
        has_failed_replication = sample(c(TRUE, FALSE), 1),
        has_multiple_targets = n_t > 1L,
        baseline_exclusion_flag = FALSE, baseline_exclusion_reason = "",
        cross_arm_all_author_overlap = (runif(1) < 0.08)
      )
      for (t_k in seq_len(n_t)) {
        pair_rows[[length(pair_rows) + 1L]] <- tibble(
          osf_id = oid, base_osf_id = base_id, arm = arm,
          original_doi = sprintf("10.1000/orig.%04d.%d", idx, t_k),
          replication_doi = sprintf("10.1000/rep.%04d.%d", idx, t_k),
          outcome_label = sample(c("failed", "successful", "mixed"), 1),
          ref_id = paste0("b", t_k),
          citation_validation_status = "pass",
          evidence_source = ifelse(arm == "treatment", "email_originals", "db_flora_refs"),
          in_sent_email = (arm == "treatment"), in_db_refs = TRUE,
          possible_self_title_match = FALSE
        )
      }
    }
  }
  cohort <- bind_rows(rows)
  pairs <- bind_rows(pair_rows)
  readr::write_csv(cohort, file.path(base_dir, "cohort.csv"))
  readr::write_csv(pairs, file.path(base_dir, "baseline_pairs.csv"))
}

elig <- cohort |> filter(!tolower(as.character(baseline_exclusion_flag)) %in% c("true", "1"))
pairs_elig <- pairs |> filter(osf_id %in% elig$osf_id)
pairs_by_osf <- split(pairs_elig, pairs_elig$osf_id)

# Assign synthetic follow-up statuses (including every edge case!)
n_elig <- nrow(elig)
statuses <- sample(
  c("confirmed_unchanged", "updated_preprint", "version_of_record",
    "vor_inaccessible", "retrieval_or_parse_failed", "excluded_postprint", "excluded_published_before_treatment", "excluded_withdrawn"),
  n_elig,
  replace = TRUE,
  prob = c(0.55, 0.22, 0.16, 0.025, 0.015, 0.01, 0.01, 0.01)
)
# Guarantee at least 2 of every edge case
statuses[1:16] <- rep(c("vor_inaccessible", "retrieval_or_parse_failed", "excluded_postprint",
                        "excluded_published_before_treatment", "excluded_withdrawn", "version_of_record", "updated_preprint", "confirmed_unchanged"), each = 2)

doc_rows <- list()
fu_ref_rows <- list()
fb_ref_rows <- list()
drop_review_rows <- list()

# Cluster-level random effect so ICC > 0
u_cluster <- setNames(rnorm(n_distinct(elig$cluster_id), 0, 0.4), unique(elig$cluster_id))

for (i in seq_len(n_elig)) {
  r <- elig[i, ]
  oid <- r$osf_id
  st <- statuses[i]
  is_tr <- tolower(r$arm) == "treatment"
  p_pair <- pairs_by_osf[[oid]]
  origs <- unique(p_pair$original_doi)
  reps <- unique(p_pair$replication_doi)

  fb_st <- ""
  if (st == "vor_inaccessible" && i %% 2 == 1) {
    fb_st <- "updated_preprint_parsed"
    # Fallback updated preprint cites original (no improvement)
    for (o in origs) {
      fb_ref_rows[[length(fb_ref_rows) + 1L]] <- tibble(osf_id = oid, base_osf_id = r$base_osf_id, phase = "followup_fallback", ref_id = "fb1", doi = o)
    }
  }

  doc_rows[[i]] <- tibble(
    osf_id = oid,
    base_osf_id = r$base_osf_id,
    followup_status = st,
    selected_source = ifelse(st == "version_of_record", "vor", ifelse(st == "updated_preprint", "osf_updated", ifelse(st == "confirmed_unchanged", "baseline_unchanged", "none"))),
    selected_osf_id = ifelse(st %in% c("updated_preprint", "confirmed_unchanged"), oid, ""),
    selected_doi = ifelse(st %in% c("version_of_record", "vor_inaccessible"), paste0("10.9999/vor.", i), ""),
    selected_public_date = ifelse(st %in% c("version_of_record", "updated_preprint"), "2027-02-15", ""),
    retrieval_method = case_when(
      st == "version_of_record" ~ ifelse(i %% 3 == 0, "crossref_reference_deposit", "vor_pdf_grobid"),
      st == "updated_preprint" ~ "osf_grobid",
      st == "vor_inaccessible" ~ "inaccessible",
      TRUE ~ ""
    ),
    document_sha256 = "",
    followup_ref_count = ifelse(st %in% c("version_of_record", "updated_preprint"), 40L, 0L),
    bibliography_complete = st %in% c("version_of_record", "updated_preprint", "confirmed_unchanged"),
    fallback_preprint_status = fb_st,
    fallback_preprint_osf_id = ifelse(nzchar(fb_st), paste0(r$base_osf_id, "_v9"), ""),
    fallback_ref_count = ifelse(nzchar(fb_st), 40L, 0L),
    selection_reason = "synthetic_fixture"
  )

  if (st %in% c("version_of_record", "updated_preprint")) {
    fu_ref_rows[[length(fu_ref_rows) + 1L]] <- tibble(osf_id = oid, base_osf_id = r$base_osf_id, phase = "followup", ref_id = "other", doi = "10.9999/other")
    # True treatment effect: ~+12 pp among updated documents
    linpred <- -1.2 + ifelse(is_tr, 0.85, 0.0) + u_cluster[[r$cluster_id]]
    prob_add_rep <- plogis(linpred)
    prob_drop_orig <- plogis(linpred - 1.5)

    for (o in origs) {
      keep_orig <- runif(1) > prob_drop_orig
      if (keep_orig) {
        fu_ref_rows[[length(fu_ref_rows) + 1L]] <- tibble(osf_id = oid, base_osf_id = r$base_osf_id, phase = "followup", ref_id = paste0("o_", o), doi = o)
      } else {
        # Blinded adjudication: 20% were actually still cited (DOI lookup miss), 80% genuinely dropped
        dec <- ifelse(runif(1) < 0.2, "still_cited", "confirmed_dropped")
        drop_review_rows[[length(drop_review_rows) + 1L]] <- tibble(
          osf_id = oid, original_doi = o, reviewer_decision = dec
        )
      }
    }
    if (runif(1) < prob_add_rep && length(reps) > 0) {
      fu_ref_rows[[length(fu_ref_rows) + 1L]] <- tibble(osf_id = oid, base_osf_id = r$base_osf_id, phase = "followup", ref_id = "rep_added", doi = reps[1])
    }
  }
}

readr::write_csv(bind_rows(doc_rows), file.path(fu_dir, "followup_documents.csv"))
readr::write_csv(bind_rows(fu_ref_rows), file.path(fu_dir, "followup_references.csv"))
readr::write_csv(bind_rows(fb_ref_rows), file.path(fu_dir, "followup_fallback_references.csv"))
if (length(drop_review_rows) > 0) {
  readr::write_csv(bind_rows(drop_review_rows), file.path(fu_dir, "manual_review_drops_blinded.csv"))
}

# Run scripts/03_analyse.R end-to-end
cmd <- sprintf(
  "Rscript scripts/03_analyse.R --baseline-dir %s --followup-dir %s --out-dir %s",
  shQuote(base_dir), shQuote(fu_dir), shQuote(out_dir)
)
status <- system(cmd)
stopifnot(status == 0L)

# Verify outputs exist and key statistical invariants hold
res <- readr::read_csv(file.path(out_dir, "primary_and_sensitivity_results.csv"), show_col_types = FALSE)
consort <- readr::read_csv(file.path(out_dir, "consort_counts.csv"), show_col_types = FALSE)
ds <- readr::read_csv(file.path(out_dir, "analysis_dataset.csv"), show_col_types = FALSE)

p <- res |> filter(analysis == "primary_itt_cr2")
hc1 <- res |> filter(analysis == "sanity_sandwich_vcovCL_hc1")
stopifnot(nrow(p) == 1L, p$converged == TRUE, !is.na(p$rd_pp), !is.na(p$rr), !is.na(p$or_df))
stopifnot(p$rr_lo > 0, p$rr_hi > p$rr_lo)
stopifnot(abs(p$rd_pp - hc1$rd_pp) < 1e-8)  # Point estimates must match identically across CR2 and HC1!
stopifnot(all(is.na(ds$improved[ds$followup_status %in% c("vor_inaccessible", "retrieval_or_parse_failed")])))
stopifnot(all(ds$improved[ds$followup_status == "confirmed_unchanged"] == 0L))

# Verify the GROBID-only sensitivity drops exactly the preprints read from Crossref deposits
nd <- res |> filter(analysis == "sensitivity_exclude_crossref_deposited_references")
n_deposit <- sum(ds$retrieval_method %in% "crossref_reference_deposit" & !is.na(ds$improved) & !ds$post_allocation_followup_excluded)
stopifnot(n_deposit > 0, nd$n == p$n - n_deposit)

# Verify Manski bounds bracket primary RD
mlo <- res |> filter(analysis == "sensitivity_manski_lower_bound")
mhi <- res |> filter(analysis == "sensitivity_manski_upper_bound")
stopifnot(mlo$rd_pp <= p$rd_pp && p$rd_pp <= mhi$rd_pp)

# Verify --blind-dry-run mode + all-blank reviewer_decision in drop review CSV
if (length(drop_review_rows) > 0) {
  blank_drops <- bind_rows(drop_review_rows) |> mutate(reviewer_decision = "")
  readr::write_csv(blank_drops, file.path(fu_dir, "manual_review_drops_blinded.csv"))
}
blind_out <- file.path(tmp_root, "results_blind")
blind_cmd <- sprintf(
  "Rscript scripts/03_analyse.R --baseline-dir %s --followup-dir %s --out-dir %s --blind-dry-run",
  shQuote(base_dir), shQuote(fu_dir), shQuote(blind_out)
)
blind_status <- system(blind_cmd)
stopifnot(blind_status == 0L)
blind_md <- paste(readLines(file.path(blind_out, "analysis_summary.md")), collapse = "\n")
stopifnot(grepl("BLINDED DRY RUN", blind_md, fixed = TRUE))

# Verify pre-lock validation rejects a post-cutoff follow-up date!
bad_docs <- bind_rows(doc_rows)
bad_docs$selected_public_date[which(bad_docs$followup_status == "version_of_record")[1]] <- "2027-03-08"
readr::write_csv(bad_docs, file.path(fu_dir, "followup_documents.csv"))
bad_status <- system(cmd, ignore.stdout = TRUE, ignore.stderr = TRUE)
stopifnot(bad_status != 0L)

# Verify pre-lock validation rejects references detached from their papers
readr::write_csv(bind_rows(doc_rows), file.path(fu_dir, "followup_documents.csv"))
readr::write_csv(bind_rows(fu_ref_rows) |> mutate(osf_id = "local"), file.path(fu_dir, "followup_references.csv"))
stopifnot(system(cmd, ignore.stdout = TRUE, ignore.stderr = TRUE) != 0L)

cat(sprintf(
  "[test_r_analysis] ALL CHECKS PASSED (N=%d, clusters=%d, synthetic RD=%.2f pp [%.2f, %.2f], CR2 vs HC1 SE ratio=%.3f)\n",
  p$n, p$n_clusters, p$rd_pp, p$rd_pp_lo, p$rd_pp_hi,
  (p$rd_pp_hi - p$rd_pp_lo) / (hc1$rd_pp_hi - hc1$rd_pp_lo)
))
unlink(tmp_root, recursive = TRUE)
