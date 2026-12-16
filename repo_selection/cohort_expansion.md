# Thirty-repository comparison

The expansion keeps the December 1 cutoff and existing eligibility minimums:
24 months, 500 commits, five linked human committers with at least five commits,
100 human merged PRs, 30 independently reviewed merged PRs, and three human
reviewers. The existing snapshot-language, software-project, public repository,
complete-pagination and recent-activity checks still apply. Missing submitted
reviewer identities remain collection failures; thresholds are not relaxed.

The original ten repositories are retained. Additional independent software
projects are discovered through public GitHub metadata, classified as software,
then screened by the existing `collect_candidate` implementation. Discovery
counts are leads, not proof of eligibility. Rejections and incomplete records
are retained. Screening stops once at least 30 complete eligible records are
available; selection uses no bus-factor or judge scores.

Selection uses seed 42 and the original frozen review-intensity/concentration
boundaries. It targets five repositories per stratum. If eligible strata cannot
fill that target, quotas are explicitly redistributed to the least-filled
available strata, with warnings and actual counts recorded. This sampling
adjustment achieves the requested total without changing eligibility criteria.
The candidate pool is not claimed to be exhaustive or a population sample.

Files are separated from the original experiment:

- `results/evaluation/cohort_30/`: discovery, classification, screening evidence,
  frozen selection, collection status, and consolidated project comparisons.
- `dataset/evaluation_cohorts/cohort_30.json`: the separate frozen dataset catalog.
- `results/evaluation/<owner>--<repo>/project.json`: project scoring artifacts.
- `results/evaluation/weight_sweep_30/`: the preserved, stopped 32-configuration run.
- `results/evaluation/weight_sweep_30_five/`: the active five-configuration experiment.

The expansion CLI has `discover`, `screen`, `freeze`, `collect`, and `compare`
stages. Screening may use independent batch folders; `freeze` incorporates their
completed records. Collection uses the established full Git/GitHub collector,
including PR commits, issues, reviews, timelines, source hashes and the cutoff.
It does not overwrite the original selected-cohort catalog. Project comparison
reuses completed same-snapshot results or computes RepoAtlas and Truck-Factor.
`compare --allow-partial` can process complete, hash-matched exports while the
remaining collection runs, explicitly marking other repositories pending.
Semantic clustering and component scoring are not needed for the project judge.
Large PR commit lists are checked against Git base/head membership and the
reported count; capped API listings are recovered through the complete
repository-history endpoint. Recovery hashes and bounds are retained in raw
metadata. GraphQL resource-limit errors reduce page batch sizes without dropping
nodes or relaxing final counts. See [GitHub's PR commit-list documentation](https://docs.github.com/en/rest/pulls/pulls#list-commits-on-a-pull-request)
for the PR-specific endpoint's 250-commit limit.

Prepare or run the new experiment:

```sh
rtk proxy .venv/bin/python run_expanded_weight_sweep.py
rtk proxy .venv/bin/python run_expanded_weight_sweep.py --stage screen --run
rtk proxy .venv/bin/python run_expanded_weight_sweep.py --stage finalists --run
rtk proxy .venv/bin/python run_expanded_weight_sweep.py --stage holdout --run
rtk proxy .venv/bin/python run_expanded_weight_sweep.py --stage audit
```

At the user's request the wrapper now pins five configurations total: default,
commit-emphasis, review-emphasis, pr-emphasis, and the original screening leader
maintenance-emphasis (historically recorded as sample-017). This makes 150 local outcomes (five times 30 repositories) and 80
screening tasks (four alternatives times 20 development repositories).
The project threshold remains unchanged,
with 20 development and 10 held-out repositories.
The six development repositories from the original weighting run are forced
into development, so previously seen weight judgments cannot leak into the new
held-out set. The other repositories are split with seeded stratum allocations.
It retains separate numeric and contributor-set judgments, shared evidence, provider/model pinning, source
hashes, exact-prompt reuse, and reversed-order checks. `--stage all --run` runs
the sequence, stopping if any stage fails. The shortlist and selection gates are
unchanged; missing/unstable numeric judgments cannot silently select a winner.
The wrapper also offers both earlier experiments as inference caches. Only
identical evidence/output pairs are considered, and responses are reused only
when model, system prompt, and user prompt match exactly. Original transcript
hashes and response indices are retained and audited. Reused responses do not
become extra independent repository observations or new inference charges.
The reduced grid retains the earlier frozen evidence superset exactly, after
checking source hashes, snapshots, native comparisons, and local weight outcomes.
This prevents a smaller candidate list from changing the evidence underlying an
existing judgment. The original 20/10 split is retained and the larger run's
implementation and artifacts are preserved.

Generate the requested Seaborn (`sns.heatmap`) plots using the project environment
with Matplotlib and Seaborn installed:

```sh
rtk proxy uv sync --extra genai --extra evaluation-plots
rtk proxy env MPLCONFIGDIR=/tmp/repo-atlas-matplotlib .venv/bin/python \
  -m evaluation plot screen --output results/evaluation/weight_sweep_30_five
```

`bus_factor_heatmap` shows every configuration's calculated number for all 30
repositories. `preference_heatmap` shows numeric judge preference against the
default on development repositories, with missing/invalid judgments masked.
`agreement_confusion_matrix` compares first-order and reversed-order decisions
after mapping back to variant/default/tie/insufficient evidence. It counts each
distinct evaluated output pair once and excludes deterministic ties and invalid
responses that were never order-tested. CSV and JSON matrices accompany PNG/SVG
plots. These are agreement matrices, not accuracy against a ground-truth bus
factor. The original completed experiment also has these plots for reference.
