# Knowledge-transfer LLM judge

This separate study asks whether the recipients selected by the application's
knowledge-transfer strategies are reasonable **given the recorded evidence**.
It does not measure successful learning, willingness to participate, or actual
improvement in bus factor. Existing Coverage/Truck-Factor evaluations are unchanged.

## Run a study

Install the existing Gemini evaluation dependencies once with
`rtk proxy uv sync --extra genai` (includes LangChain and JSON Schema validation).

Run from the repository root with the existing virtual environment. Capture needs
the configured Neo4j graph and local repository exports. It uses the same scoped
activity query, bot filtering, normalization, and default weights as the app.
Capture performs no graph writes, preprocessing, or model calls.

```sh
rtk proxy .venv/bin/python -m evaluation.transfer_judge capture \
  --repo ReactiveX-RxJava --output /tmp/rxjava-transfer-capture.json

rtk proxy .venv/bin/python -m evaluation.transfer_judge prepare \
  --input /tmp/rxjava-transfer-capture.json \
  --output results/evaluation/transfer_judge_rxjava_v1 \
  --k 3 --threshold 0.1 --seed 42
```

Preparation is entirely offline. It defaults to all captured components. Use
repeated `--target CAPTURED_COMPONENT_ID` arguments to freeze a smaller cohort;
component IDs and bus factors are in the capture's `details` map. Choose the
cohort before looking at judgments. `capture --weights weights.json` accepts
the application's activity-weight keys; omitted weights use app defaults.
`prepare --similarity-weight` and `--coverage-weight` control the combined method.
`prepare --use-rating-sentinel` uses 0 in the model response for insufficient
evidence and derives abstention status from the overall rating. The saved
assessment still uses null for insufficient evidence. Use the same option
for every repository in a comparison.
Captures and prepared study directories must be new paths to avoid overwriting
an existing experiment.

Inspect `case-0001/packet.json` and `request.json` before running the judge.
Only the system prompt, packet, and response schema in `request.json` are sent.
The capture contains developer identities; private mappings must not be supplied
to the judge or to human reviewers before their independent assessment.

Cloud inference is explicit. Set the existing `GOOGLE_API_KEY` or `GEMINI_API_KEY`
configuration and select an available Gemini model:

```sh
rtk proxy .venv/bin/python -m evaluation.transfer_judge run \
  --output results/evaluation/transfer_judge_rxjava_v1 \
  --model YOUR_GEMINI_MODEL --rpm 10

rtk proxy .venv/bin/python -m evaluation.transfer_judge report \
  --output results/evaluation/transfer_judge_rxjava_v1
```

`run` uses temperature zero and schema-constrained output. Completed, validated
cases resume only when their exact request and requested model match. Failures
stop the command; rerun after resolving them. There is no automatic substitution
of models. Each case retains raw response text, model metadata, usage, request
checksum, parsed assessments, and timestamp. `last_attempt.json` retains rejected
responses for inspection. A rejected response is never included in metrics.
`report` checks raw/parsed consistency, the response contract and citation IDs;
it never calls a model. Prepared artifacts are checksummed, and changed prompts,
evidence, settings or mappings invalidate the study. These checks detect changes,
not semantic correctness of an LLM's reasoning or adversarial tampering.

## Tune on repositories, evaluate on held-out repositories

Capture at least two distinct repositories, then freeze the split before sending
any judgments:

```sh
rtk proxy .venv/bin/python -m evaluation.transfer_judge split \
  --input results/evaluation/capture_repo_a.json \
  --input results/evaluation/capture_repo_b.json \
  --input results/evaluation/capture_repo_c.json \
  --output results/evaluation/transfer_split_v1.json --seed 42 --heldout-fraction 0.25
```

The manifest pins every capture hash and assigns whole repositories using a
stable seeded hash. With three repositories, one is held out and two are for
tuning. Choose enough repositories to make both groups useful. Prepare and judge
each capture in separate study directories using the ordinary commands above.
Inspect the split manifest to keep held-out results out of all tuning decisions.

After judgments are complete, summarize both stages:

```sh
rtk proxy .venv/bin/python -m evaluation.transfer_judge split-report \
  --split results/evaluation/transfer_split_v1.json \
  --study results/evaluation/study_repo_a \
  --study results/evaluation/study_repo_b \
  --study results/evaluation/study_repo_c \
  --output results/evaluation/transfer_split_report_v1.json
```

The report selects the method with the highest mean suitability on tuning
repositories, breaking ties by suitable fraction, and reports held-out metrics
separately. It does not change RepoAtlas automatically. Every run uses identical
component evidence and candidate-level judgments for compared methods, avoiding
extra judge calls for ranking variants. Repeatedly tuning on the same split still
overfits its tuning group; a new untouched held-out cohort is needed for another
round of method selection.

## Blinding and evidence

The study calls `api.recommendations.rank_recipients` for contribution-gap,
coverage-growth, and combined rankings. Baselines are a seeded random sample
without replacement and the eligible developers with the largest summed weighted
component activity. This latter baseline is component activity, so work spanning
several components can count in each; it is not deduplicated project activity.
All methods use the same eligibility threshold and top-k cap.

Each component's judge packet contains the shuffled, deduplicated union of these
top-k lists, so the same recipient receives one assessment even when methods
overlap. The judge sees anonymous developer/component IDs, component labels,
file samples and functionality summaries, knowledge concentration, and raw
activity counts and contribution shares in the target and qualifying components.
It never receives developer names/emails/GitHub IDs, method memberships, ranks,
ranking scores, or computed similarity values. Fixed seeds make sampling and
shuffling reproducible. This is one shuffled order, not a position-bias study.

File evidence is limited to the first five sorted paths per component and their
available functionality summaries, truncated to 1,200 characters each. The packet
states these limits. Summaries may be machine generated and may also have informed
the combined strategy, so judgments are not independent semantic ground truth.
Missing summaries and review collection status remain explicit. Capture records
the selected snapshot and input hashes, but does not independently verify that
the live graph was imported at that snapshot. Verify graph provenance before
making historical claims. The captured activity itself is frozen and hashed.

Missing/incomplete semantic artifacts skip the combined method; they never
silently replace it with another strategy. Empty eligibility pools make no model
calls and are listed separately. A pool smaller than k evaluates all available
recipients, with its actual size reported.

## Rubric and metrics

The judge rates relevant experience, learning feasibility, knowledge expansion,
and overall suitability from 1–5, with explicit support anchors. Each criterion
can be null for insufficient evidence. Overall null is an abstention and must
list missing evidence. Every assessment requires an explanation and valid
citations, including the candidate's own activity evidence. Unknown IDs,
cross-candidate citations, duplicate/missing candidates, invalid ratings and
inconsistent abstentions are rejected. Citation validation checks references,
not whether a cited fact logically supports the explanation; human review is
needed for that.

Outputs include `summary.json` and `per_case.csv`:

- Mean overall suitability among assessed recipients.
- Fraction rated at least 4 among **all** recommended recipients, retaining
  abstentions in the denominator. At k=3 with three eligible recipients, this
  is the judge-based Precision@3 proxy.
- Fraction rated at least 4 among **assessed** recipients, plus abstention counts.
- Paired component-level differences against random and most-active baselines.
- Explicit pending cases, skipped methods, and empty pools.

Method averages weight components equally. Paired comparisons use only components
available for both methods, separately per metric. Treat shared recipients as
shared evidence, not independent observations. Do not pool different models;
the reporter rejects mixed requested model names. For several repositories,
prepare separate studies and examine repository-level results before pooling.

For a human check, copy a case's `human_review_template.json` outside the prepared
directory, read only its blinded packet, and complete the same rubric before
opening LLM judgments/private mappings. Audit a preselected sample for unsupported
claims and disagreement. Templates are for manual review; the reporter does not
pool human ratings with model ratings. Stronger follow-up evidence could include
independent maintainers or observed learning tasks.

## Recipient readiness experiment

Use `prepare --include-readiness` to include the application's current default
ranking in a standard blinded study.

`python -m evaluation.transfer_readiness tune` compares activity-first scores
with target familiarity, semantic relevance, and different activity exponents.
Pass `--root` for the experiment output and `--captures` for the directory of
tuning studies containing frozen captures. An optional `--cache` points to a
study collection with judgments for identical requests and the same model.
The command saves the candidate selection before held-out scoring. It falls
back to most active unless a variant increases the number of suitable first
picks on the tuning repositories.

Run `python -m evaluation.transfer_readiness heldout` with the same experiment
root and a separate directory of captured repository JSON files. It checks
that the cohorts do not overlap and compares the selected score with the
original three strategies and both baselines on the held-out repositories.

## Verification

```sh
rtk proxy .venv/bin/python -m unittest evaluation.test_transfer_judge -v
```

Tests use synthetic component histories and a fake model transport. They check
real ranking reuse, identity/score blinding, overlapping candidates, missing
semantics, empty pools, citation failures, abstention denominators, paired metrics,
artifact changes, cache/model mismatches, and resumable inference without API calls.
