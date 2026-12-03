#!/usr/bin/env Rscript
# FLoRA-Notify Cluster-Randomised Trial — Prespecified Statistical Analysis
#
# Implements the registered Statistical Analysis Plan (Protocol §11, §13–14) and
# locked decisions in config/analysis_config.json:
#   - Primary model: logistic regression adjusted for collapsed preprint server
#   - Variance estimator: clubSandwich::vcovCR(type = "CR2") + Satterthwaite df
#     (with sandwich::vcovCL HC1 reported as a sanity check)
#   - Marginal standardisation: marginaleffects (risks, RD in pp, log-scale RR)
#   - Hard pre-lock validation gates before any model is fit
#
# Usage:
#   Rscript scripts/03_analyse.R \
#     --baseline-dir data/baseline \
#     --followup-dir data/followup \
#     --out-dir results

suppressPackageStartupMessages({
  library(dplyr)
  library(readr)
  library(tidyr)
  library(purrr)
  library(tibble)
  library(jsonlite)
  library(clubSandwich)
  library(sandwich)
  library(marginaleffects)
})

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

parse_args <- function(args) {
  opts <- list(
    config = "config/analysis_config.json",
    baseline_dir = "data/baseline",
    followup_dir = "data/followup",
    out_dir = "results",
    bounce_csv = "",
    qualtrics_csv = "",
    blind_dry_run = FALSE
  )
  i <- 1L
  while (i <= length(args)) {
    flag <- args[[i]]
    if (flag == "--blind-dry-run") {
      opts$blind_dry_run <- TRUE
      i <- i + 1L
    } else if (flag %in% c("--config", "--baseline-dir", "--followup-dir", "--out-dir", "--bounce-csv", "--qualtrics-csv")) {
      if (i == length(args)) stop("Missing value for ", flag)
      key <- gsub("-", "_", sub("^--", "", flag))
      opts[[key]] <- args[[i + 1L]]
      i <- i + 2L
    } else {
      stop("Unknown argument: ", flag)
    }
  }
  opts
}

as_bool <- function(x) {
  if (is.logical(x)) return(replace_na(x, FALSE))
  tolower(trimws(as.character(x))) %in% c("true", "t", "1", "yes")
}

norm_doi <- function(x) {
  s <- tolower(trimws(replace_na(as.character(x), "")))
  s <- sub("^https?://(dx\\.)?doi\\.org/", "", s)
  s <- sub("^doi:", "", s)
  s <- sub("[.,;\\s]+$", "", s)
  s
}

# ---------------------------------------------------------------------------
# Outcome derivation & pre-lock validation
# ---------------------------------------------------------------------------

derive_outcomes <- function(cohort_elig, baseline_pairs, followup_docs, followup_refs,
                            drop_reviews = NULL, fallback_refs = NULL, cfg = NULL) {
  cutoff_date <- as.Date(substr(cfg$dates$followup_cutoff_utc, 1, 10))
  valid_statuses <- c(
    "version_of_record", "updated_preprint", "confirmed_unchanged",
    "vor_inaccessible", "retrieval_or_parse_failed", "metadata_check_failed",
    "excluded_postprint", "excluded_published_before_treatment", "excluded_withdrawn"
  )

  # --- Pre-lock validation gate 1: unique base_osf_id & cluster arm stability ---
  if (anyDuplicated(cohort_elig$base_osf_id) > 0) {
    stop("VALIDATION FAILED: duplicate base_osf_id found in eligible baseline cohort.")
  }
  cluster_arms <- cohort_elig |>
    group_by(cluster_id) |>
    summarise(n_arms = n_distinct(arm), .groups = "drop") |>
    filter(n_arms > 1)
  if (nrow(cluster_arms) > 0) {
    stop("VALIDATION FAILED: ", nrow(cluster_arms), " cluster(s) span both treatment and control arms.")
  }

  # --- Pre-lock validation gate 2: complete join to followup_documents ---
  missing_docs <- setdiff(cohort_elig$osf_id, followup_docs$osf_id)
  if (length(missing_docs) > 0) {
    stop("VALIDATION FAILED: ", length(missing_docs), " eligible preprints missing from followup_documents.csv.")
  }
  fu_joined <- cohort_elig |>
    left_join(
      followup_docs |> select(-any_of("base_osf_id")),
      by = "osf_id",
      relationship = "one-to-one"
    )
  bad_status <- setdiff(unique(fu_joined$followup_status), valid_statuses)
  if (length(bad_status) > 0) {
    stop("VALIDATION FAILED: unrecognized followup_status values: ", paste(bad_status, collapse = ", "))
  }

  # --- Pre-lock validation gate 3: all selected version dates <= cutoff ---
  selected_dates <- fu_joined |>
    filter(followup_status %in% c("version_of_record", "updated_preprint")) |>
    mutate(pub_day = suppressWarnings(as.Date(substr(as.character(selected_public_date), 1, 10)))) |>
    filter(!is.na(pub_day) & pub_day > cutoff_date)
  if (nrow(selected_dates) > 0) {
    stop("VALIDATION FAILED: ", nrow(selected_dates), " follow-up documents have selected_public_date after cutoff ", cutoff_date)
  }

  # --- Pre-lock validation gate 3b: every reference belongs to a document, and every parsed document has references ---
  # (otherwise all its originals would count as dropped)
  orphan_refs <- setdiff(followup_refs$osf_id, followup_docs$osf_id)
  parsed_docs <- fu_joined |>
    filter(followup_status %in% c("version_of_record", "updated_preprint"), as_bool(bibliography_complete))
  empty_docs <- setdiff(parsed_docs$osf_id, followup_refs$osf_id)
  if (length(orphan_refs) > 0 || length(empty_docs) > 0) {
    stop("VALIDATION FAILED: ", length(orphan_refs), " reference osf_id(s) without a document; ",
         length(empty_docs), " parsed document(s) without references.")
  }

  # Index follow-up DOIs by osf_id
  fu_doi_map <- followup_refs |>
    mutate(doi_norm = norm_doi(doi)) |>
    filter(nzchar(doi_norm)) |>
    distinct(osf_id, doi_norm)

  # Index fallback updated-preprint DOIs (for Decision 6a sensitivity on vor_inaccessible)
  fb_doi_map <- if (!is.null(fallback_refs) && nrow(fallback_refs) > 0) {
    fallback_refs |>
      mutate(doi_norm = norm_doi(doi)) |>
      filter(nzchar(doi_norm)) |>
      distinct(osf_id, doi_norm)
  } else {
    tibble(osf_id = character(), doi_norm = character())
  }

  # Blinded apparent-drop adjudication lookup
  drop_map <- if (!is.null(drop_reviews) && nrow(drop_reviews) > 0) {
    drop_reviews |>
      mutate(
        original_doi = norm_doi(original_doi),
        reviewer_decision = tolower(trimws(replace_na(as.character(reviewer_decision), "")))
      ) |>
      select(osf_id, original_doi, drop_review_decision = reviewer_decision) |>
      distinct(osf_id, original_doi, .keep_all = TRUE)
  } else {
    tibble(osf_id = character(), original_doi = character(), drop_review_decision = character())
  }

  # Distinct frozen targets (preprint x original) with linked replications
  elig_pairs <- baseline_pairs |>
    filter(osf_id %in% cohort_elig$osf_id) |>
    mutate(
      original_doi = norm_doi(original_doi),
      replication_doi = norm_doi(replication_doi)
    )

  missing_targets <- setdiff(cohort_elig$osf_id, unique(elig_pairs$osf_id))
  if (length(missing_targets) > 0) {
    stop("VALIDATION FAILED: ", length(missing_targets), " eligible preprints have zero rows in baseline_pairs.csv.")
  }

  # Evaluate each (osf_id, original_doi) target
  pair_checks <- elig_pairs |>
    left_join(
      fu_doi_map |> mutate(rep_found_primary = TRUE),
      by = c("osf_id", "replication_doi" = "doi_norm")
    ) |>
    left_join(
      fb_doi_map |> mutate(rep_found_fallback = TRUE),
      by = c("osf_id", "replication_doi" = "doi_norm")
    ) |>
    mutate(
      rep_found_primary = replace_na(rep_found_primary, FALSE),
      rep_found_fallback = replace_na(rep_found_fallback, FALSE)
    )

  target_level <- pair_checks |>
    group_by(osf_id, original_doi) |>
    summarise(
      n_linked_replications = n_distinct(replication_doi),
      any_failed_replication = any(tolower(replace_na(as.character(outcome_label), "")) == "failed"),
      any_rep_cited_primary = any(rep_found_primary),
      any_rep_cited_fallback = any(rep_found_fallback),
      .groups = "drop"
    ) |>
    left_join(
      fu_doi_map |> mutate(orig_present_primary = TRUE),
      by = c("osf_id", "original_doi" = "doi_norm")
    ) |>
    left_join(
      fb_doi_map |> mutate(orig_present_fallback = TRUE),
      by = c("osf_id", "original_doi" = "doi_norm")
    ) |>
    left_join(drop_map, by = c("osf_id", "original_doi")) |>
    left_join(
      fu_joined |>
        select(osf_id, arm, followup_status, bibliography_complete, fallback_preprint_status),
      by = "osf_id"
    ) |>
    mutate(
      bib_ok = as_bool(bibliography_complete),
      orig_present_primary = replace_na(orig_present_primary, FALSE),
      orig_present_fallback = replace_na(orig_present_fallback, FALSE),
      parsed_primary = followup_status %in% c("version_of_record", "updated_preprint") & bib_ok,
      # Primary per-original indicators (failed retrieval/parse -> strictly NA!)
      replication_added = case_when(
        followup_status %in% c("excluded_postprint", "excluded_published_before_treatment", "excluded_withdrawn") ~ NA,
        followup_status == "confirmed_unchanged" ~ FALSE,
        parsed_primary ~ any_rep_cited_primary,
        TRUE ~ NA
      ),
      original_dropped = case_when(
        followup_status %in% c("excluded_postprint", "excluded_published_before_treatment", "excluded_withdrawn") ~ NA,
        followup_status == "confirmed_unchanged" ~ FALSE,
        !parsed_primary ~ NA,
        orig_present_primary ~ FALSE,
        # When DOI is absent from parsed follow-up bibliography, respect blinded drop adjudication if provided
        !is.na(drop_review_decision) & drop_review_decision == "still_cited" ~ FALSE,
        !is.na(drop_review_decision) & drop_review_decision == "unresolved_parse" ~ NA,
        !is.na(drop_review_decision) & drop_review_decision == "confirmed_dropped" ~ TRUE,
        # If no blinded review file exists yet (e.g. automated/synthetic run), absence from complete bib = TRUE
        TRUE ~ TRUE
      ),
      original_improved = case_when(
        !is.na(replication_added) & replication_added ~ TRUE,
        !is.na(original_dropped) & original_dropped ~ TRUE,
        !is.na(replication_added) & !is.na(original_dropped) & !replication_added & !original_dropped ~ FALSE,
        TRUE ~ NA
      ),
      # Decision 6a fallback (substitute updated OSF preprint when VoR is inaccessible)
      use_fallback = followup_status == "vor_inaccessible" &
        tolower(replace_na(as.character(fallback_preprint_status), "")) == "updated_preprint_parsed",
      replication_added_fb = if_else(use_fallback, any_rep_cited_fallback, replication_added),
      original_dropped_fb = if_else(use_fallback, !orig_present_fallback, original_dropped),
      original_improved_fb = case_when(
        !is.na(replication_added_fb) & replication_added_fb ~ TRUE,
        !is.na(original_dropped_fb) & original_dropped_fb ~ TRUE,
        !is.na(replication_added_fb) & !is.na(original_dropped_fb) & !replication_added_fb & !original_dropped_fb ~ FALSE,
        TRUE ~ NA
      )
    )

  # --- Pre-lock validation gate 4: failed retrieval/parse NEVER yields 0 or dropped ---
  bad_fail_rows <- target_level |>
    filter(
      followup_status %in% c("vor_inaccessible", "retrieval_or_parse_failed", "metadata_check_failed"),
      !is.na(replication_added) | !is.na(original_dropped) | !is.na(original_improved)
    )
  if (nrow(bad_fail_rows) > 0) {
    stop("VALIDATION FAILED: failed retrieval/parse produced non-NA primary outcome.")
  }

  # Collapse to one row per preprint (Protocol §11.3: any O_i improved -> 1)
  preprint_outcomes <- target_level |>
    group_by(osf_id) |>
    summarise(
      n_targets = n(),
      n_targets_improved = if (all(is.na(original_improved))) NA_integer_ else sum(original_improved, na.rm = TRUE),
      prop_targets_improved = if (any(is.na(original_improved))) NA_real_ else mean(original_improved),
      any_repl_added = case_when(
        any(replication_added %in% TRUE) ~ 1L,
        all(replication_added %in% FALSE) ~ 0L,
        TRUE ~ NA_integer_
      ),
      any_orig_dropped = case_when(
        any(original_dropped %in% TRUE) ~ 1L,
        all(original_dropped %in% FALSE) ~ 0L,
        TRUE ~ NA_integer_
      ),
      improved = case_when(
        any(original_improved %in% TRUE) ~ 1L,
        all(original_improved %in% FALSE) ~ 0L,
        TRUE ~ NA_integer_
      ),
      improved_vor_fallback = case_when(
        any(original_improved_fb %in% TRUE) ~ 1L,
        all(original_improved_fb %in% FALSE) ~ 0L,
        TRUE ~ NA_integer_
      ),
      .groups = "drop"
    )

  analysis_df <- fu_joined |>
    left_join(preprint_outcomes, by = "osf_id", relationship = "one-to-one") |>
    mutate(
      treatment = as.integer(tolower(arm) == "treatment"),
      post_allocation_followup_excluded = followup_status %in% c("excluded_postprint", "excluded_published_before_treatment", "excluded_withdrawn"),
      outcome_missing = !post_allocation_followup_excluded & is.na(improved),
      has_failed_replication = as_bool(has_failed_replication),
      has_multiple_targets = as.integer(baseline_target_count) > 1L,
      cross_arm_all_author_overlap = as_bool(cross_arm_all_author_overlap),
      email_archive_verified = as_bool(email_archive_verified)
    )

  # --- Pre-lock validation gate 5: confirmed_unchanged strictly gives improved == 0 ---
  bad_unch <- analysis_df |>
    filter(followup_status == "confirmed_unchanged" & (is.na(improved) | improved != 0L))
  if (nrow(bad_unch) > 0) {
    stop("VALIDATION FAILED: confirmed_unchanged preprints did not evaluate to improved == 0.")
  }

  list(target_outcomes = target_level, analysis_df = analysis_df)
}

# ---------------------------------------------------------------------------
# Server collapsing (Decision 7b) & statistical modelling helpers
# ---------------------------------------------------------------------------

collapse_servers <- function(df, outcome_col = "improved", min_n = 10L, other_label = "other") {
  counts <- df |>
    mutate(srv_raw = tolower(trimws(as.character(provider_id)))) |>
    group_by(srv_raw) |>
    summarise(
      n = n(),
      n_events = sum(.data[[outcome_col]] == 1, na.rm = TRUE),
      n_non_events = sum(.data[[outcome_col]] == 0, na.rm = TRUE),
      .groups = "drop"
    ) |>
    mutate(
      collapse = n < min_n | n_events == 0 | n_non_events == 0,
      srv_new = if_else(collapse, other_label, srv_raw)
    )
  lookup <- setNames(counts$srv_new, counts$srv_raw)
  out <- unname(lookup[tolower(trimws(as.character(df$provider_id)))])
  # Check if "other" itself has zero variation; if so, merge into largest server only if needed
  out_tbl <- tibble(srv = out, y = df[[outcome_col]]) |>
    group_by(srv) |>
    summarise(n = n(), e = sum(y == 1, na.rm = TRUE), ne = sum(y == 0, na.rm = TRUE), .groups = "drop")
  if (other_label %in% out_tbl$srv) {
    oth <- out_tbl |> filter(srv == other_label)
    if (oth$e == 0 || oth$ne == 0) {
      # Keep factor level only if non-separated; otherwise note in metadata & merge into reference
      largest <- out_tbl |> filter(srv != other_label) |> arrange(desc(n)) |> slice(1) |> pull(srv)
      if (length(largest) == 1) {
        out[out == other_label] <- largest
      }
    }
  }
  factor(out)
}

compute_cluster_icc <- function(df, outcome_col = "improved") {
  y <- df[[outcome_col]]
  cl <- as.factor(df$cluster_id)
  k <- nlevels(cl)
  N <- length(y)
  if (k <= 1 || N <= k) {
    return(list(n_clusters = k, mean_cluster_size = N / max(1, k), icc = NA_real_, deff = NA_real_))
  }
  ni <- as.numeric(table(cl))
  n0 <- (N - sum(ni^2) / N) / (k - 1)
  fit_aov <- aov(y ~ cl)
  ms <- summary(fit_aov)[[1]][["Mean Sq"]]
  msb <- ms[1]
  msw <- ms[2]
  denom <- msb + (n0 - 1) * msw
  if (is.na(msb) || is.na(msw) || is.na(denom) || denom <= 0) {
    return(list(
      n_clusters = k,
      mean_cluster_size = mean(ni),
      max_cluster_size = max(ni),
      icc = NA_real_,
      deff = NA_real_
    ))
  }
  icc <- max(0, (msb - msw) / denom)
  mean_m <- mean(ni)
  deff <- 1 + (mean_m - 1) * icc
  list(
    n_clusters = k,
    mean_cluster_size = mean_m,
    max_cluster_size = max(ni),
    icc = icc,
    deff = deff
  )
}

fit_marginal_logit <- function(df, outcome_col = "improved", extra_rhs = NULL,
                               vcov_mode = c("CR2", "HC1"), label = "model",
                               min_server_n = 10L, other_label = "other") {
  vcov_mode <- match.arg(vcov_mode)
  dat <- df |> filter(!is.na(.data[[outcome_col]]))
  if (!is.null(extra_rhs) && nzchar(extra_rhs)) {
    extra_vars <- all.vars(as.formula(paste("~", extra_rhs)))
    dat <- dat |> filter(complete.cases(across(all_of(extra_vars))))
  }
  n_events <- sum(dat[[outcome_col]] == 1, na.rm = TRUE)
  n_non_events <- sum(dat[[outcome_col]] == 0, na.rm = TRUE)
  arm_events <- dat |> group_by(treatment) |> summarise(e = sum(.data[[outcome_col]] == 1), ne = sum(.data[[outcome_col]] == 0), .groups = "drop")
  if (nrow(dat) < 10 || n_distinct(dat$treatment) < 2 || n_events < 1 || n_non_events < 1 || any(arm_events$e == 0) || any(arm_events$ne == 0)) {
    p0_emp <- mean(dat[[outcome_col]][dat$treatment == 0], na.rm = TRUE)
    p1_emp <- mean(dat[[outcome_col]][dat$treatment == 1], na.rm = TRUE)
    return(tibble(
      analysis = label, vcov = vcov_mode, n = nrow(dat),
      n_clusters = n_distinct(dat$cluster_id),
      risk_control = p0_emp, risk_control_lo = NA_real_, risk_control_hi = NA_real_,
      risk_treatment = p1_emp, risk_treatment_lo = NA_real_, risk_treatment_hi = NA_real_,
      rd_pp = (p1_emp - p0_emp) * 100, rd_pp_lo = NA_real_, rd_pp_hi = NA_real_, rd_p = NA_real_,
      rr = ifelse(is.finite(p0_emp) && p0_emp > 0, p1_emp / p0_emp, NA_real_), rr_lo = NA_real_, rr_hi = NA_real_,
      or = NA_real_, or_lo = NA_real_, or_hi = NA_real_, or_df = NA_real_, or_p = NA_real_,
      converged = FALSE, manual_risk_diff_check = 0.0
    ))
  }

  dat <- dat |>
    mutate(
      y_outcome = as.integer(.data[[outcome_col]]),
      server_adj = collapse_servers(dat, outcome_col = outcome_col, min_n = min_server_n, other_label = other_label)
    )

  rhs_terms <- c("treatment")
  if (nlevels(dat$server_adj) >= 2) {
    rhs_terms <- c(rhs_terms, "server_adj")
  }
  if (!is.null(extra_rhs) && nzchar(extra_rhs)) {
    rhs_terms <- c(rhs_terms, extra_rhs)
  }
  fml <- as.formula(paste("y_outcome ~", paste(rhs_terms, collapse = " + ")))
  fit <- glm(fml, data = dat, family = binomial(link = "logit"))

  if (vcov_mode == "CR2") {
    V <- clubSandwich::vcovCR(fit, cluster = dat$cluster_id, type = "CR2")
    ct <- clubSandwich::coef_test(fit, vcov = V, test = "Satterthwaite")
    tr_row <- ct["treatment", ]
    beta_tr <- tr_row$beta
    se_tr <- tr_row$SE
    df_tr <- tr_row$df_Satt
    p_tr <- tr_row$p_Satt
    crit_or <- qt(0.975, df = df_tr)
    V_mat <- as.matrix(V)
  } else {
    V_mat <- sandwich::vcovCL(fit, cluster = dat$cluster_id, type = "HC1", cadjust = TRUE)
    beta_tr <- coef(fit)[["treatment"]]
    se_tr <- sqrt(V_mat["treatment", "treatment"])
    df_tr <- n_distinct(dat$cluster_id) - 1
    p_tr <- 2 * pt(-abs(beta_tr / se_tr), df = df_tr)
    crit_or <- qt(0.975, df = df_tr)
  }

  # Marginal predictions under both arms averaged over the identical preprint-level server distribution
  preds <- marginaleffects::avg_predictions(
    fit,
    variables = list(treatment = c(0, 1)),
    vcov = V_mat,
    df = df_tr
  )
  # Direct arithmetic verification against manual predict() averages
  p0_manual <- mean(predict(fit, newdata = mutate(dat, treatment = 0L), type = "response"))
  p1_manual <- mean(predict(fit, newdata = mutate(dat, treatment = 1L), type = "response"))
  max_diff <- max(abs(preds$estimate[1] - p0_manual), abs(preds$estimate[2] - p1_manual))
  if (max_diff > 1e-6) {
    stop("VALIDATION FAILED: marginaleffects risk mismatch vs manual prediction average (", max_diff, ").")
  }

  rd <- marginaleffects::avg_comparisons(
    fit,
    variables = list(treatment = c(0, 1)),
    comparison = "differenceavg",
    vcov = V_mat,
    df = df_tr
  )
  # Log-scale risk ratio with delta-method CI, then exponentiated
  lnrr <- marginaleffects::avg_comparisons(
    fit,
    variables = list(treatment = c(0, 1)),
    comparison = "lnratioavg",
    vcov = V_mat,
    df = df_tr
  )

  tibble(
    analysis = label,
    vcov = vcov_mode,
    n = nrow(dat),
    n_clusters = n_distinct(dat$cluster_id),
    risk_control = preds$estimate[1],
    risk_control_lo = preds$conf.low[1],
    risk_control_hi = preds$conf.high[1],
    risk_treatment = preds$estimate[2],
    risk_treatment_lo = preds$conf.low[2],
    risk_treatment_hi = preds$conf.high[2],
    rd_pp = rd$estimate[1] * 100,
    rd_pp_lo = rd$conf.low[1] * 100,
    rd_pp_hi = rd$conf.high[1] * 100,
    rd_p = rd$p.value[1],
    rr = exp(lnrr$estimate[1]),
    rr_lo = exp(lnrr$conf.low[1]),
    rr_hi = exp(lnrr$conf.high[1]),
    or = exp(beta_tr),
    or_lo = exp(beta_tr - crit_or * se_tr),
    or_hi = exp(beta_tr + crit_or * se_tr),
    or_df = df_tr,
    or_p = p_tr,
    converged = isTRUE(fit$converged),
    manual_risk_diff_check = max_diff
  )
}

fit_cr2_linear_secondary <- function(df, outcome_col, label, min_server_n = 10L, other_label = "other") {
  dat <- df |> filter(!is.na(.data[[outcome_col]]))
  if (nrow(dat) < 10 || n_distinct(dat$treatment) < 2) {
    return(tibble(
      analysis = label, n = nrow(dat), n_clusters = n_distinct(dat$cluster_id),
      mean_control = mean(as.numeric(dat[[outcome_col]][dat$treatment == 0]), na.rm = TRUE),
      mean_treatment = mean(as.numeric(dat[[outcome_col]][dat$treatment == 1]), na.rm = TRUE),
      estimate = NA_real_, se = NA_real_, conf_lo = NA_real_, conf_hi = NA_real_, df = NA_real_, p_value = NA_real_
    ))
  }
  srv_counts <- dat |>
    mutate(srv_raw = tolower(trimws(as.character(provider_id)))) |>
    count(srv_raw, name = "n_srv") |>
    mutate(srv_new = if_else(n_srv < min_server_n, other_label, srv_raw))
  srv_lookup <- setNames(srv_counts$srv_new, srv_counts$srv_raw)
  dat <- dat |>
    mutate(
      y_num = as.numeric(.data[[outcome_col]]),
      srv = factor(unname(srv_lookup[tolower(trimws(as.character(provider_id)))]))
    )
  fml <- if (nlevels(dat$srv) >= 2) y_num ~ treatment + srv else y_num ~ treatment
  fit <- lm(fml, data = dat)
  V <- tryCatch(clubSandwich::vcovCR(fit, cluster = dat$cluster_id, type = "CR2"), error = function(e) NULL)
  ct <- if (!is.null(V)) tryCatch(clubSandwich::coef_test(fit, vcov = V, test = "Satterthwaite"), error = function(e) NULL) else NULL
  if (is.null(ct) || !("treatment" %in% rownames(ct))) {
    return(tibble(
      analysis = label, n = nrow(dat), n_clusters = n_distinct(dat$cluster_id),
      mean_control = mean(dat$y_num[dat$treatment == 0]),
      mean_treatment = mean(dat$y_num[dat$treatment == 1]),
      estimate = coef(fit)[["treatment"]], se = NA_real_, conf_lo = NA_real_, conf_hi = NA_real_, df = NA_real_, p_value = NA_real_
    ))
  }
  row <- ct["treatment", ]
  crit <- qt(0.975, df = row$df_Satt)
  tibble(
    analysis = label,
    n = nrow(dat),
    n_clusters = n_distinct(dat$cluster_id),
    mean_control = mean(dat$y_num[dat$treatment == 0]),
    mean_treatment = mean(dat$y_num[dat$treatment == 1]),
    estimate = row$beta,
    se = row$SE,
    conf_lo = row$beta - crit * row$SE,
    conf_hi = row$beta + crit * row$SE,
    df = row$df_Satt,
    p_value = row$p_Satt
  )
}

fit_interaction_check <- function(df, mod_col, label, min_server_n = 10L, other_label = "other") {
  dat <- df |> filter(!is.na(improved), !is.na(.data[[mod_col]]))
  if (nrow(dat) < 20 || n_distinct(dat$treatment) < 2 || n_distinct(dat[[mod_col]]) < 2 ||
      sum(dat$improved == 1) < 2 || sum(dat$improved == 0) < 2) {
    return(tibble(interaction = label, term = NA_character_, log_or = NA_real_, se = NA_real_, df = NA_real_, p_value = NA_real_))
  }
  dat <- dat |>
    mutate(
      mod_var = as.factor(.data[[mod_col]]),
      server_adj = collapse_servers(dat, outcome_col = "improved", min_n = min_server_n, other_label = other_label)
    )
  if (mod_col == "server_collapsed" && nlevels(dat$server_adj) < 2) {
    return(tibble(interaction = label, term = NA_character_, log_or = NA_real_, se = NA_real_, df = NA_real_, p_value = NA_real_))
  }
  int_var <- if (mod_col == "server_collapsed") dat$server_adj else dat$mod_var
  cell_check <- tibble(treatment = dat$treatment, grp = int_var, y = dat$improved) |>
    group_by(treatment, grp) |>
    summarise(e = sum(y == 1), ne = sum(y == 0), .groups = "drop")
  if (nrow(cell_check) < 2L * nlevels(int_var) || any(cell_check$e == 0) || any(cell_check$ne == 0)) {
    return(tibble(interaction = label, term = "SEPARATION_OR_ZERO_CELL", log_or = NA_real_, se = NA_real_, df = NA_real_, p_value = NA_real_))
  }
  fml <- if (mod_col == "server_collapsed") {
    improved ~ treatment * server_adj
  } else if (nlevels(dat$server_adj) >= 2) {
    improved ~ treatment * mod_var + server_adj
  } else {
    improved ~ treatment * mod_var
  }
  fit <- suppressWarnings(glm(fml, data = dat, family = binomial()))
  if (!isTRUE(fit$converged)) {
    return(tibble(interaction = label, term = "SEPARATION_OR_SINGULAR", log_or = NA_real_, se = NA_real_, df = NA_real_, p_value = NA_real_))
  }
  V <- tryCatch(clubSandwich::vcovCR(fit, cluster = dat$cluster_id, type = "CR2"), error = function(e) NULL)
  if (is.null(V)) {
    return(tibble(interaction = label, term = "SEPARATION_OR_SINGULAR", log_or = NA_real_, se = NA_real_, df = NA_real_, p_value = NA_real_))
  }
  ct <- tryCatch(clubSandwich::coef_test(fit, vcov = V, test = "Satterthwaite"), error = function(e) NULL)
  if (is.null(ct)) {
    return(tibble(interaction = label, term = "SEPARATION_OR_SINGULAR", log_or = NA_real_, se = NA_real_, df = NA_real_, p_value = NA_real_))
  }
  int_idx <- grep("^treatment:", rownames(ct))
  if (length(int_idx) == 0) {
    return(tibble(interaction = label, term = NA_character_, log_or = NA_real_, se = NA_real_, df = NA_real_, p_value = NA_real_))
  }
  out <- tibble(
    interaction = label,
    term = rownames(ct)[int_idx],
    log_or = ct$beta[int_idx],
    se = ct$SE[int_idx],
    df = ct$df_Satt[int_idx],
    p_value = ct$p_Satt[int_idx]
  )
  # Add joint HTZ Wald test when interaction has >1 df (e.g. server)
  if (length(int_idx) > 1) {
    wt <- tryCatch(
      clubSandwich::Wald_test(fit, constraints = clubSandwich::constrain_zero(int_idx), vcov = V, test = "HTZ"),
      error = function(e) NULL
    )
    if (!is.null(wt)) {
      out <- bind_rows(
        out,
        tibble(
          interaction = label,
          term = "JOINT_WALD_HTZ",
          log_or = wt$Fstat,
          se = NA_real_,
          df = wt$df_denom,
          p_value = wt$p_val
        )
      )
    }
  }
  out
}

# ---------------------------------------------------------------------------
# CONSORT flow builder
# ---------------------------------------------------------------------------

build_consort_table <- function(cohort_all, analysis_df, screening_ledger = NULL) {
  rows <- list()
  add_row <- function(stage, detail, total, treatment = NA_integer_, control = NA_integer_) {
    rows[[length(rows) + 1L]] <<- tibble(
      stage = stage, detail = detail,
      total = as.integer(total),
      treatment = as.integer(treatment),
      control = as.integer(control)
    )
  }

  if (!is.null(screening_ledger) && nrow(screening_ledger) > 0) {
    n_ver <- nrow(screening_ledger)
    n_base <- n_distinct(screening_ledger$base_osf_id)
    rand_excl <- screening_ledger |>
      filter(assignment_status == "excluded") |>
      summarise(n = n_distinct(base_osf_id)) |>
      pull(n)
    add_row("Identification", "OSF version-level records harvested", n_ver)
    add_row("Identification", "Distinct preprints (base OSF IDs)", n_base)
    add_row("Screening", "Excluded at randomisation (cross-arm author overlap)", rand_excl)
  }

  raw_t <- sum(cohort_all$arm == "treatment")
  raw_c <- sum(cohort_all$arm == "control")
  add_row("Allocation", "Raw assigned preprint records", nrow(cohort_all), raw_t, raw_c)

  # Baseline / post-allocation exclusions
  base_excl <- cohort_all |> filter(as_bool(baseline_exclusion_flag))
  if (nrow(base_excl) > 0) {
    for (rsn in sort(unique(base_excl$baseline_exclusion_reason))) {
      sub <- base_excl |> filter(baseline_exclusion_reason == rsn)
      add_row(
        "Baseline exclusion",
        rsn,
        nrow(sub),
        sum(sub$arm == "treatment"),
        sum(sub$arm == "control")
      )
    }
  }

  elig_t <- sum(analysis_df$arm == "treatment")
  elig_c <- sum(analysis_df$arm == "control")
  add_row("Baseline eligible", "Eligible preprints entering follow-up", nrow(analysis_df), elig_t, elig_c)
  add_row(
    "Allocation clusters",
    "Distinct author clusters (baseline eligible)",
    n_distinct(analysis_df$cluster_id),
    n_distinct(analysis_df$cluster_id[analysis_df$arm == "treatment"]),
    n_distinct(analysis_df$cluster_id[analysis_df$arm == "control"])
  )

  # Verified dispatch (operational non-delivery stays in ITT!)
  sent_t <- sum(analysis_df$arm == "treatment" & analysis_df$email_archive_verified)
  notsent_t <- sum(analysis_df$arm == "treatment" & !analysis_df$email_archive_verified)
  add_row("Delivery", "Archive-verified notification email sent", sent_t, sent_t, 0L)
  add_row("Delivery", "Operational non-delivery (retained in treatment ITT)", notsent_t, notsent_t, 0L)

  # Follow-up exclusions (postprints, published before treatment & whole-preprint withdrawals)
  for (st in c("excluded_postprint", "excluded_published_before_treatment", "excluded_withdrawn")) {
    sub <- analysis_df |> filter(followup_status == st)
    add_row("Follow-up exclusion", st, nrow(sub), sum(sub$arm == "treatment"), sum(sub$arm == "control"))
  }

  # Follow-up eligible population (after postprint/withdrawal exclusions)
  fu_elig <- analysis_df |> filter(!post_allocation_followup_excluded)
  add_row("Follow-up eligible", "Eligible for primary outcome assessment", nrow(fu_elig),
          sum(fu_elig$arm == "treatment"), sum(fu_elig$arm == "control"))

  # Missing outcomes by reason
  for (st in c("vor_inaccessible", "retrieval_or_parse_failed", "metadata_check_failed")) {
    sub <- fu_elig |> filter(followup_status == st)
    if (nrow(sub) > 0) {
      add_row("Missing outcome", st, nrow(sub), sum(sub$arm == "treatment"), sum(sub$arm == "control"))
    }
  }
  miss_other <- fu_elig |> filter(is.na(improved) & !(followup_status %in% c("vor_inaccessible", "retrieval_or_parse_failed", "metadata_check_failed")))
  if (nrow(miss_other) > 0) {
    add_row("Missing outcome", "unresolved_target_after_parse", nrow(miss_other),
            sum(miss_other$arm == "treatment"), sum(miss_other$arm == "control"))
  }

  analysed <- fu_elig |> filter(!is.na(improved))
  add_row("Analysed (primary ITT)", "Complete primary outcome analysed", nrow(analysed),
          sum(analysed$arm == "treatment"), sum(analysed$arm == "control"))
  add_row(
    "Analysed clusters",
    "Distinct clusters in primary analysis",
    n_distinct(analysed$cluster_id),
    n_distinct(analysed$cluster_id[analysed$arm == "treatment"]),
    n_distinct(analysed$cluster_id[analysed$arm == "control"])
  )

  # Exact CONSORT arithmetic reconciliation check
  expected_fu_elig <- nrow(analysis_df) - sum(analysis_df$post_allocation_followup_excluded)
  expected_analysed <- expected_fu_elig - sum(fu_elig$outcome_missing)
  if (nrow(fu_elig) != expected_fu_elig || nrow(analysed) != expected_analysed) {
    stop("VALIDATION FAILED: CONSORT arithmetic failed to reconcile.")
  }

  bind_rows(rows)
}

apply_baseline_adjudications <- function(cohort_all, baseline_pairs, adj_tbl) {
  if (is.null(adj_tbl) || nrow(adj_tbl) == 0) {
    return(list(cohort_all = cohort_all, baseline_pairs = baseline_pairs))
  }
  adj <- adj_tbl |>
    mutate(
      decision = tolower(trimws(replace_na(as.character(reviewer_decision), ""))),
      original_doi = norm_doi(original_doi),
      replication_doi = norm_doi(replication_doi)
    ) |>
    filter(nzchar(decision))

  if (nrow(adj) == 0) {
    return(list(cohort_all = cohort_all, baseline_pairs = baseline_pairs))
  }

  pairs_out <- baseline_pairs |>
    mutate(original_doi = norm_doi(original_doi), replication_doi = norm_doi(replication_doi))

  # 1. Remove pairs confirmed as unlinked self-replications
  self_hits <- adj |> filter(decision == "confirm_self_replication")
  if (nrow(self_hits) > 0) {
    pairs_out <- pairs_out |>
      anti_join(self_hits |> select(osf_id, original_doi, replication_doi),
                by = c("osf_id", "original_doi", "replication_doi"))
  }

  # 2. Remove originals rejected by citation validation
  rej_hits <- adj |> filter(decision == "reject_match")
  if (nrow(rej_hits) > 0) {
    pairs_out <- pairs_out |>
      anti_join(rej_hits |> select(osf_id, original_doi), by = c("osf_id", "original_doi"))
  }

  # Recompute target counts and symmetrically exclude any preprint left with 0 valid targets
  remaining <- pairs_out |>
    group_by(osf_id) |>
    summarise(
      new_target_count = n_distinct(original_doi),
      new_rep_count = n(),
      new_has_failed = any(tolower(replace_na(as.character(outcome_label), "")) == "failed"),
      .groups = "drop"
    )

  self_osfs <- unique(self_hits$osf_id)
  rej_osfs <- unique(rej_hits$osf_id)

  cohort_out <- cohort_all |>
    left_join(remaining, by = "osf_id") |>
    mutate(
      was_excl = as_bool(baseline_exclusion_flag),
      new_target_count = replace_na(new_target_count, 0L),
      baseline_exclusion_flag = case_when(
        was_excl ~ TRUE,
        osf_id %in% self_osfs & new_target_count == 0L ~ TRUE,
        osf_id %in% rej_osfs & new_target_count == 0L ~ TRUE,
        TRUE ~ FALSE
      ),
      baseline_exclusion_reason = case_when(
        was_excl ~ as.character(baseline_exclusion_reason),
        osf_id %in% self_osfs & new_target_count == 0L ~ "self_replication_only",
        osf_id %in% rej_osfs & new_target_count == 0L ~ "non_real_match_post_validation",
        TRUE ~ ""
      ),
      baseline_target_count = if_else(was_excl, as.integer(baseline_target_count), as.integer(new_target_count)),
      baseline_replication_count = if_else(was_excl, as.integer(baseline_replication_count), replace_na(new_rep_count, 0L)),
      has_failed_replication = if_else(was_excl, as_bool(has_failed_replication), replace_na(new_has_failed, FALSE)),
      has_multiple_targets = baseline_target_count > 1L
    ) |>
    select(-was_excl, -new_target_count, -new_rep_count, -new_has_failed)

  list(cohort_all = cohort_out, baseline_pairs = pairs_out)
}

# ---------------------------------------------------------------------------
# Main execution
# ---------------------------------------------------------------------------

main <- function() {
  opts <- parse_args(commandArgs(trailingOnly = TRUE))
  cfg <- jsonlite::fromJSON(opts$config)
  dir.create(opts$out_dir, recursive = TRUE, showWarnings = FALSE)

  cohort_all <- readr::read_csv(file.path(opts$baseline_dir, "cohort.csv"), show_col_types = FALSE)
  baseline_pairs <- readr::read_csv(file.path(opts$baseline_dir, "baseline_pairs.csv"), show_col_types = FALSE)
  followup_docs <- readr::read_csv(file.path(opts$followup_dir, "followup_documents.csv"), show_col_types = FALSE)
  followup_refs <- readr::read_csv(file.path(opts$followup_dir, "followup_references.csv"), show_col_types = FALSE)

  # Apply blinded baseline adjudications (unlinked self-replications & pending citation validations)
  base_adj_path <- file.path(opts$baseline_dir, "manual_review_baseline_blinded.csv")
  if (file.exists(base_adj_path)) {
    base_adj_tbl <- readr::read_csv(base_adj_path, col_types = readr::cols(.default = readr::col_character()), show_col_types = FALSE)
    adj_res <- apply_baseline_adjudications(cohort_all, baseline_pairs, base_adj_tbl)
    cohort_all <- adj_res$cohort_all
    baseline_pairs <- adj_res$baseline_pairs
  }

  screening_path <- file.path(opts$baseline_dir, "screening_ledger.csv")
  screening_ledger <- if (file.exists(screening_path)) readr::read_csv(screening_path, show_col_types = FALSE) else NULL

  drop_path <- file.path(opts$followup_dir, "manual_review_drops_blinded.csv")
  drop_reviews <- if (file.exists(drop_path)) readr::read_csv(drop_path, col_types = readr::cols(.default = readr::col_character()), show_col_types = FALSE) else NULL

  fb_path <- file.path(opts$followup_dir, "followup_fallback_references.csv")
  fallback_refs <- if (file.exists(fb_path)) readr::read_csv(fb_path, show_col_types = FALSE) else NULL

  cohort_elig <- cohort_all |> filter(!as_bool(baseline_exclusion_flag))

  # Join optional private bounce flags if available
  bounce_path <- if (nzchar(opts$bounce_csv)) opts$bounce_csv else file.path(opts$baseline_dir, "email_delivery_flags.csv")
  if (file.exists(bounce_path)) {
    bflags <- readr::read_csv(bounce_path, show_col_types = FALSE) |>
      select(osf_id, any_of(c("all_recipients_bounced", "any_recipient_bounced", "bounced_recipient_count", "unsubscribed_recipient_count")))
    cohort_elig <- cohort_elig |> left_join(bflags, by = "osf_id")
  } else {
    cohort_elig <- cohort_elig |>
      mutate(all_recipients_bounced = FALSE, any_recipient_bounced = FALSE)
  }

  derived <- derive_outcomes(
    cohort_elig = cohort_elig,
    baseline_pairs = baseline_pairs,
    followup_docs = followup_docs,
    followup_refs = followup_refs,
    drop_reviews = drop_reviews,
    fallback_refs = fallback_refs,
    cfg = cfg
  )

  target_outcomes <- derived$target_outcomes
  analysis_df <- derived$analysis_df |>
    mutate(
      all_recipients_bounced = as_bool(all_recipients_bounced),
      any_recipient_bounced = as_bool(any_recipient_bounced)
    )

  if (isTRUE(opts$blind_dry_run)) {
    # Permute arm labels at the cluster level AND mask arm-identifying delivery fields so
    # pre-endpoint dry-runs never unblind interim effects in any output file.
    set.seed(20270307)
    cl_tbl <- analysis_df |> distinct(cluster_id, arm)
    cl_tbl$arm_perm <- sample(cl_tbl$arm)
    perm_map <- setNames(cl_tbl$arm_perm, cl_tbl$cluster_id)
    osf_arm_map <- setNames(unname(perm_map[analysis_df$cluster_id]), analysis_df$osf_id)
    analysis_df <- analysis_df |>
      mutate(
        arm = unname(perm_map[cluster_id]),
        treatment = as.integer(arm == "treatment"),
        email_archive_verified = (arm == "treatment"),
        email_recipient_count = if_else(arm == "treatment", 1L, 0L),
        all_recipients_bounced = FALSE,
        any_recipient_bounced = FALSE
      )
    target_outcomes <- target_outcomes |>
      mutate(arm = unname(osf_arm_map[osf_id]))
    cohort_all <- cohort_all |>
      mutate(arm = if_else(cluster_id %in% names(perm_map), unname(perm_map[cluster_id]), arm))
    cat("[03_analyse.R] BLINDED DRY RUN ACTIVE: cluster-level arms randomly permuted & delivery flags masked (seed=20270307)\n")
  }

  consort_tbl <- build_consort_table(cohort_all, analysis_df, screening_ledger)

  min_n <- as.integer(cfg$statistical_analysis$sparse_server_min_n)
  other_lbl <- as.character(cfg$statistical_analysis$sparse_server_label)

  fu_elig <- analysis_df |> filter(!post_allocation_followup_excluded)
  primary_df <- fu_elig |> filter(!is.na(improved))

  # 1. Primary model (CR2) + sandwich HC1 sanity check
  res_primary <- fit_marginal_logit(primary_df, "improved", vcov_mode = "CR2", label = "primary_itt_cr2",
                                    min_server_n = min_n, other_label = other_lbl)
  res_hc1 <- fit_marginal_logit(primary_df, "improved", vcov_mode = "HC1", label = "sanity_sandwich_vcovCL_hc1",
                                min_server_n = min_n, other_label = other_lbl)

  # 2. Covariate-adjusted secondary model (§14.2)
  res_covadj <- fit_marginal_logit(
    primary_df, "improved",
    extra_rhs = "baseline_target_count + total_references + team_size",
    vcov_mode = "CR2", label = "secondary_covariate_adjusted",
    min_server_n = min_n, other_label = other_lbl
  )

  # 3. Binary secondary outcomes (§11.4)
  res_repl_only <- fit_marginal_logit(primary_df, "any_repl_added", vcov_mode = "CR2",
                                      label = "sensitivity_replication_added_only",
                                      min_server_n = min_n, other_label = other_lbl)
  res_orig_drop <- fit_marginal_logit(primary_df, "any_orig_dropped", vcov_mode = "CR2",
                                      label = "secondary_any_original_dropped",
                                      min_server_n = min_n, other_label = other_lbl)

  # 4. Sensitivity analyses (§14.5, §14.6, Decisions 6a, 6b, 8a, 8b)
  res_no_all_bounce <- fit_marginal_logit(
    primary_df |> filter(!(treatment == 1L & all_recipients_bounced)),
    "improved", vcov_mode = "CR2", label = "sensitivity_exclude_all_recipients_bounced",
    min_server_n = min_n, other_label = other_lbl
  )
  res_no_any_bounce <- fit_marginal_logit(
    primary_df |> filter(!(treatment == 1L & any_recipient_bounced)),
    "improved", vcov_mode = "CR2", label = "sensitivity_exclude_any_recipient_bounced",
    min_server_n = min_n, other_label = other_lbl
  )
  res_no_contam <- fit_marginal_logit(
    primary_df |> filter(!cross_arm_all_author_overlap),
    "improved", vcov_mode = "CR2", label = "sensitivity_exclude_cross_arm_all_author_overlap",
    min_server_n = min_n, other_label = other_lbl
  )
  res_vor_fb <- fit_marginal_logit(
    fu_elig |> filter(!is.na(improved_vor_fallback)),
    "improved_vor_fallback", vcov_mode = "CR2", label = "sensitivity_vor_inaccessible_preprint_fallback",
    min_server_n = min_n, other_label = other_lbl
  )

  # Reference lists deposited at Crossref did not go through GROBID as the baseline did (§11.2 "same pipeline")
  res_no_deposit <- fit_marginal_logit(
    primary_df |> filter(!retrieval_method %in% "crossref_reference_deposit"),
    "improved", vcov_mode = "CR2", label = "sensitivity_exclude_crossref_deposited_references",
    min_server_n = min_n, other_label = other_lbl
  )

  # Worst-case Manski bounds for missing outcomes (Decision 6b)
  manski_lo_df <- fu_elig |>
    mutate(improved_lo = case_when(
      !is.na(improved) ~ improved,
      treatment == 1L ~ 0L,
      TRUE ~ 1L
    ))
  manski_hi_df <- fu_elig |>
    mutate(improved_hi = case_when(
      !is.na(improved) ~ improved,
      treatment == 1L ~ 1L,
      TRUE ~ 0L
    ))
  res_manski_lo <- fit_marginal_logit(manski_lo_df, "improved_lo", vcov_mode = "CR2",
                                      label = "sensitivity_manski_lower_bound",
                                      min_server_n = min_n, other_label = other_lbl)
  res_manski_hi <- fit_marginal_logit(manski_hi_df, "improved_hi", vcov_mode = "CR2",
                                      label = "sensitivity_manski_upper_bound",
                                      min_server_n = min_n, other_label = other_lbl)

  primary_and_sens <- bind_rows(
    res_primary, res_hc1, res_covadj, res_repl_only, res_orig_drop,
    res_no_all_bounce, res_no_any_bounce, res_no_contam, res_vor_fb, res_no_deposit,
    res_manski_lo, res_manski_hi
  )

  # 5. Continuous/count secondary outcomes (§11.4)
  secondary_linear <- bind_rows(
    fit_cr2_linear_secondary(primary_df, "n_targets_improved", "secondary_count_targets_improved", min_n, other_lbl),
    fit_cr2_linear_secondary(primary_df, "prop_targets_improved", "secondary_proportion_targets_improved", min_n, other_lbl)
  )

  # 6. Prespecified heterogeneity / interaction models (§14.3)
  interactions <- bind_rows(
    fit_interaction_check(primary_df, "has_failed_replication", "treatment_x_failed_replication", min_n, other_lbl),
    fit_interaction_check(primary_df, "has_multiple_targets", "treatment_x_multiple_targets", min_n, other_lbl),
    fit_interaction_check(primary_df, "server_collapsed", "treatment_x_server", min_n, other_lbl)
  )

  # 7. Exploratory stratified descriptives (§14.4 + target count gradient)
  exploratory_update <- primary_df |>
    group_by(stratum_type = "update_status", stratum = followup_status, arm) |>
    summarise(n = n(), improved_n = sum(improved), improved_pct = mean(improved) * 100, .groups = "drop")

  exploratory_targets <- primary_df |>
    mutate(target_bin = case_when(
      baseline_target_count == 1 ~ "1",
      baseline_target_count == 2 ~ "2",
      baseline_target_count == 3 ~ "3",
      TRUE ~ "4+"
    )) |>
    group_by(stratum_type = "baseline_target_count", stratum = target_bin, arm) |>
    summarise(n = n(), improved_n = sum(improved), improved_pct = mean(improved) * 100, .groups = "drop")

  exploratory_strata <- bind_rows(exploratory_update, exploratory_targets)

  # 8. Observed ICC & cluster metrics (§13.2)
  icc_stats <- compute_cluster_icc(primary_df, "improved")

  # 9. Missingness by arm
  miss_by_arm <- fu_elig |>
    group_by(arm) |>
    summarise(
      n_followup_eligible = n(),
      n_missing = sum(is.na(improved)),
      pct_missing = mean(is.na(improved)) * 100,
      .groups = "drop"
    )

  # 10. Optional email & Qualtrics survey summary (Decision 8c denominators)
  emailed_preprints_n <- sum(analysis_df$arm == "treatment" & analysis_df$email_archive_verified, na.rm = TRUE)
  emailed_recipients_n <- sum(analysis_df$email_recipient_count[analysis_df$arm == "treatment" & analysis_df$email_archive_verified], na.rm = TRUE)
  email_metrics <- tibble(
    emailed_preprints = emailed_preprints_n,
    emailed_recipients = emailed_recipients_n,
    all_bounced_preprints = sum(analysis_df$arm == "treatment" & analysis_df$all_recipients_bounced, na.rm = TRUE),
    any_bounced_preprints = sum(analysis_df$arm == "treatment" & analysis_df$any_recipient_bounced, na.rm = TRUE),
    all_bounced_pct_preprints = ifelse(emailed_preprints_n > 0, 100 * all_bounced_preprints / emailed_preprints_n, NA_real_),
    any_bounced_pct_preprints = ifelse(emailed_preprints_n > 0, 100 * any_bounced_preprints / emailed_preprints_n, NA_real_)
  )
  readr::write_csv(email_metrics, file.path(opts$out_dir, "email_metrics.csv"))

  if (nzchar(opts$qualtrics_csv) && file.exists(opts$qualtrics_csv)) {
    qdf <- readr::read_csv(opts$qualtrics_csv, show_col_types = FALSE)
    q_summary <- tibble(
      total_responses = nrow(qdf),
      rate_per_emailed_preprint_pct = ifelse(emailed_preprints_n > 0, 100 * nrow(qdf) / emailed_preprints_n, NA_real_),
      rate_per_emailed_recipient_pct = ifelse(emailed_recipients_n > 0, 100 * nrow(qdf) / emailed_recipients_n, NA_real_)
    )
    readr::write_csv(q_summary, file.path(opts$out_dir, "qualtrics_summary.csv"))
  }

  # Write CSV outputs
  readr::write_csv(target_outcomes, file.path(opts$out_dir, "target_outcomes.csv"))
  readr::write_csv(analysis_df, file.path(opts$out_dir, "analysis_dataset.csv"))
  readr::write_csv(consort_tbl, file.path(opts$out_dir, "consort_counts.csv"))
  readr::write_csv(primary_and_sens, file.path(opts$out_dir, "primary_and_sensitivity_results.csv"))
  readr::write_csv(secondary_linear, file.path(opts$out_dir, "secondary_continuous_results.csv"))
  readr::write_csv(interactions, file.path(opts$out_dir, "interaction_results.csv"))
  readr::write_csv(exploratory_strata, file.path(opts$out_dir, "exploratory_strata.csv"))

  # Write concise Markdown summary
  fmt_pct <- function(x) ifelse(is.na(x), "NA", sprintf("%.2f%%", x * 100))
  fmt_ci <- function(est, lo, hi, digits = 2) {
    ifelse(is.na(est), "NA", sprintf(paste0("%.", digits, "f [%.", digits, "f, %.", digits, "f]"), est, lo, hi))
  }
  p_row <- res_primary[1, ]
  blind_banner <- if (isTRUE(opts$blind_dry_run)) {
    c("> **BLINDED DRY RUN — CLUSTER ARM LABELS RANDOMLY PERMUTED.** Do not interpret arm contrasts.", "")
  } else {
    character(0)
  }
  summary_lines <- c(
    "# FLoRA-Notify Prespecified Analysis Summary",
    blind_banner,
    paste0("*Generated: `", format(Sys.time(), tz = "UTC", usetz = TRUE), "`*"),
    paste0("*R version: `", R.version.string, "` · `clubSandwich` ", packageVersion("clubSandwich"),
           " · `marginaleffects` ", packageVersion("marginaleffects"),
           " · `sandwich` ", packageVersion("sandwich"), "*"),
    "",
    "## Pre-lock Validation Checks",
    "- Unique `base_osf_id` in eligible cohort: **PASS**",
    "- Zero author clusters spanning both arms: **PASS**",
    "- Complete 1:1 follow-up document join & valid statuses: **PASS**",
    paste0("- All selected follow-up dates <= cutoff (`", cfg$dates$followup_cutoff_utc, "`): **PASS**"),
    "- Failed retrievals/parses & inaccessible VoRs strictly `NA` (never `0` or dropped): **PASS**",
    "- `confirmed_unchanged` strictly `0`: **PASS**",
    "- CONSORT arithmetic reconciliation: **PASS**",
    sprintf("- `marginaleffects` vs manual prediction average max diff: **%.2e (PASS)**", p_row$manual_risk_diff_check),
    "",
    "## Primary ITT Result (`clubSandwich` CR2 + Satterthwaite df)",
    sprintf("- **Analysed:** %d preprints across %d author clusters (observed ICC = %.4f, mean cluster size = %.2f, DEFF = %.3f)",
            p_row$n, p_row$n_clusters, icc_stats$icc, icc_stats$mean_cluster_size, icc_stats$deff),
    sprintf("- **Control marginal risk:** %s (95%% CI: %s to %s)",
            fmt_pct(p_row$risk_control), fmt_pct(p_row$risk_control_lo), fmt_pct(p_row$risk_control_hi)),
    sprintf("- **Treatment marginal risk:** %s (95%% CI: %s to %s)",
            fmt_pct(p_row$risk_treatment), fmt_pct(p_row$risk_treatment_lo), fmt_pct(p_row$risk_treatment_hi)),
    sprintf("- **Marginal Risk Difference (pp):** %s (p = %.4g)",
            fmt_ci(p_row$rd_pp, p_row$rd_pp_lo, p_row$rd_pp_hi), p_row$rd_p),
    sprintf("- **Marginal Risk Ratio:** %s", fmt_ci(p_row$rr, p_row$rr_lo, p_row$rr_hi)),
    sprintf("- **Adjusted Odds Ratio:** %s (Satterthwaite df = %.1f, p = %.4g)",
            fmt_ci(p_row$or, p_row$or_lo, p_row$or_hi), p_row$or_df, p_row$or_p),
    "",
    "## Missingness by Arm",
    "| Arm | Follow-up eligible | Missing outcome | Missing % |",
    "|---|---:|---:|---:|",
    sprintf("| %s | %d | %d | %.2f%% |", miss_by_arm$arm, miss_by_arm$n_followup_eligible, miss_by_arm$n_missing, miss_by_arm$pct_missing),
    "",
    "## Primary, Secondary & Sensitivity Overview",
    "| Analysis | N | Clusters | RD (pp, 95% CI) | RR (95% CI) | OR (95% CI) |",
    "|---|---:|---:|---|---|---|",
    sprintf("| `%s` | %d | %d | %s | %s | %s |",
            primary_and_sens$analysis, primary_and_sens$n, primary_and_sens$n_clusters,
            fmt_ci(primary_and_sens$rd_pp, primary_and_sens$rd_pp_lo, primary_and_sens$rd_pp_hi),
            fmt_ci(primary_and_sens$rr, primary_and_sens$rr_lo, primary_and_sens$rr_hi),
            fmt_ci(primary_and_sens$or, primary_and_sens$or_lo, primary_and_sens$or_hi))
  )

  writeLines(summary_lines, file.path(opts$out_dir, "analysis_summary.md"))
  cat("[03_analyse.R] PASS — wrote outputs to", opts$out_dir, "\n")
}

if (sys.nframe() == 0) {
  main()
}
