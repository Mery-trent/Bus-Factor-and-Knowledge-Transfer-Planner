# Repository selection

Run this tool on **new candidates**, before running either bus-factor method.
It produces eligibility records and a seeded sample from six strata: low/high
commit concentration × low/medium/high review intensity. It does not choose
candidates based on either method's scores or use the existing historical catalog.

## Prepare candidates

Create a text file with one GitHub `owner/name` or repository URL per line.
Blank lines and `#` comments are allowed. For example:

```text
owner/first-project
owner/second-project
```

Manually classify project types in a JSON file. Confirm `software` only for an
independent software project; use `tutorial`, `mirror`, `generated`, or another
exclusion label otherwise. Unknown classifications fail eligibility. This human
check prevents stars, descriptions, or API flags from standing in for project type.

```json
{
  "owner/first-project": "software",
  "owner/second-project": "tutorial"
}
```

## Run

Set `GITHUB_TOKEN` or `GH_TOKEN` in your environment. The project `.env` is also
loaded if `python-dotenv` is installed. Do not put tokens in candidate files.

```sh
rtk proxy .venv/bin/python -m repo_selection screen \
  --candidates candidates.txt \
  --project-types project_types.json \
  --cutoff 2026-12-01T00:00:00Z \
  --output results/repository_selection \
  --seed 42 --per-stratum 2
```

Alternatively repeat `--repo owner/name`. The cutoff must include a timezone
and must not be in the future. All candidates share the cutoff. The script pins
the current default branch's latest commit at/before that cutoff, then enumerates
its reachable commit history. This does not reconstruct the historical default
branch or detect all earlier history rewrites.

For large candidate pools add `--transport graphql` to batch PR evidence requests.
This requires a configured token but does not need additional project scopes.
Nested reviews, comments, and timeline connections are fully paginated. Project
timeline events that require broader GraphQL permissions use public REST instead.
GraphQL timeline evidence retains event type, timestamp and actor rather than
every REST event payload field; neither format is a full pipeline sidecar.
Use `--workers 3` to screen up to three repositories concurrently (maximum 4).
The shared response cache uses atomic writes, and sampling is independent of
worker completion order.

The script collects every eligible PR, its submitted reviews, issue-style
discussion comments, and dated PR timeline events. This can require many API
requests on large projects. Responses are cached under the output directory,
separately for each cutoff. A failed request rejects that candidate and returns
a nonzero exit code while continuing other candidates. Rerun the same command
to resume cached requests. Use a fresh output directory for a fresh observation;
cached API responses are not automatically refreshed.

## Default thresholds

| Field | Minimum |
| --- | ---: |
| Age in completed months, from earliest reachable commit timestamp | 24 |
| Reachable commits | 500 |
| Human committers with at least 5 commits | 5 |
| Merged PRs by humans | 100 |
| Merged PRs with independent human review before merge | 30 |
| Distinct human reviewers on those PRs | 3 |

These are provisional research choices, not established standards. Override
them with `--thresholds thresholds.json`, containing any subset of:

```json
{
  "age_months": 24,
  "commit_count": 500,
  "qualifying_human_committers": 5,
  "commits_per_committer": 5,
  "merged_pr_count": 100,
  "reviewed_merged_pr_count": 30,
  "human_reviewer_count": 3
}
```

Only Python, Java and C/C++ snapshots are supported. Language is determined by
recognized source-extension counts, following the pipeline's language rules.
Unlinked commit authors do not establish human committers. Exact normalized
email can resolve an unlinked occurrence when that email maps unambiguously to
one GitHub ID elsewhere in the collected history. Known GitHub bots are excluded
from human contribution and review metrics. Custom bots and aliases still need
manual audit. `unresolved_identity_rate` is the fraction of all commits with a
non-bot author that remains unlinked; no automatic maximum is imposed.
PRs with deleted/unavailable authors remain in the collected evidence, but do
not establish human-authored merged PRs or independent reviews. Their count is
reported explicitly. Submitted reviews with unavailable reviewer IDs still cause
collection failure, matching the downstream enrichment identity requirements.

Eligibility counts use all pre-cutoff history. Sampling metrics use the preceding
calendar year: merged PR review intensity and top-three human committer share.
Candidates need both recent human commits and recent human-authored merged PRs.
Review intensity uses reviews submitted by the merge timestamp; later pre-cutoff
reviews remain in evidence but do not qualify the PR as reviewed during development.

## Outputs and interpretation

- `selection.json`: criteria, cutoff, sampling boundaries, warnings, and candidate records.
- `selection.csv`: flat records for inspection; arrays are JSON-encoded cells.
- `selected_repositories.txt`: selected `owner/name` values, one per line.
- `evidence/<owner>--<name>.json`: collected pre-cutoff PR evidence.
- `cache/`: checkpointed API responses, which can contain public author emails and discussion text.

While screening is in progress, `screening_complete` is false and no final sample
is published. Final sampling uses interpolated review tertiles and the median
commit share. Ties remain in the lower group. Underfilled or empty groups produce
warnings and are **not** silently filled from other groups. Identical candidate
records and seed produce identical selections regardless of input order.
Language and size are reported, but are not balancing constraints. Inspect their
distribution before freezing the sample, and document any additional selection rule.

`complete` means all pages succeeded **within the selection scope**: submitted
PR reviews, PR issue-comments, and dated PR timeline events. It does not mean all
GitHub enrichment required by Repo Atlas has been prepared. Standalone issue
discussion and inline review comments are outside this screening scope. Deleted
records are unrecoverable, edited bodies and account information are observed
values, and PR timelines cannot prove complete historical issue-link coverage.
The script does not reconstruct historical closure actors from current PR state.

The screening evidence is deliberately separate from existing pipeline exports.
After freezing the sample, collect the full Repo Atlas inputs, verify enrichment
coverage again, enforce the same activity cutoff, and run both methods at each
recorded SHA. Do not pass screening evidence directly as a pipeline sidecar.

Run offline validation with:

```sh
rtk proxy .venv/bin/python -m unittest discover -s tests
```


## Expanded 30-repository cohort

```sh
python -m repo_selection expand --stage discover
python -m repo_selection expand --stage screen
python -m repo_selection expand --stage freeze
python -m repo_selection expand --stage collect
python -m repo_selection expand --stage repair
python -m evaluation cohort compare
```

The expansion commands use `results/repo_selection/cohort_30/`. They retain the
original eligibility criteria, cutoff, and original cohort members. See
[expansion details](cohort_expansion.md). Collection writes the shared inputs under
`dataset/`; evaluation writes method comparisons under `results/evaluation/`.

Selection modules are `criteria.py`, `selection.py`, `github.py`, and
`collection.py`. Their public entry point is `python -m repo_selection`.

See [cohort evaluation](../evaluation/cohort.md) and
[LLM judge protocol](../evaluation/judge.md) for evaluation operations.
