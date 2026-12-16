# Explaining the RepoAtlas Coverage evaluation

RepoAtlas Coverage is competitive with Truck-Factor on this historical benchmark. It has slightly higher developer-identification F1 and precision on the fully resolved common cohort, while Truck-Factor has lower error when estimating the number of critical developers. The evidence supports a promising alternative with inspectable file-level reasoning; it does not establish general superiority.

This explanation concerns the selected RepoAtlas Coverage versus Truck-Factor comparison. Saved data identify them as `knowledge` and `truck_factor`. Earlier experimental records remain available for provenance. The results apply to the Coverage method, not automatically to the application's existing production algorithm.

## What is being evaluated?

The evaluation asks two related questions:

1. **Who is critical?** How closely does each method's selected developer set agree with the benchmark's externally sourced maintainer references?
2. **How many developers are critical?** How close is each method's native bus/truck-factor estimate to the benchmark's reference count?

These are different tasks. Two methods can predict the same number while selecting different people. Conversely, a method can identify the reference people well in a small resolved cohort while estimating counts less accurately across a larger cohort.

The reference names and counts come from the curated historical benchmark, including maintainer responses and published reference material. They are external to RepoAtlas Coverage's removal algorithm. They remain imperfect reference labels: maintainer judgments can be subjective, and the developer-label cohort here was elicited with baseline-prompted questions. The evaluation measures agreement with those references, rather than directly measuring expertise or observing actual project failure after developers leave.

Sources: [reference manifest](../results/evaluation/reference_comparison_v1/reference_manifest.json), [frozen protocol](../results/evaluation/knowledge_coverage_v1/protocol.json).

## How the evaluation works

**Historical inputs.** The collection contains 34 repositories. Evidence preparation succeeded for 32; two were blocked by unidentifiable review authors. Each prepared repository has four snapshot/date scenarios, giving 128 runs. The historical dates are reconstructed; no original-snapshot cohort was verified. Only evidence reachable in the chosen Git history and available by the relevant cutoff is used under the declared rules. Four dates from one repository are sensitivity scenarios, not four independent projects.

**RepoAtlas Coverage.** The method builds a fixed set of qualified developers for each evaluated file. Qualification can come from implementation history or sufficiently verified file-specific review evidence. In the default configuration, implementation qualification generally requires at least two distinct commits and review qualification at least two distinct reviewed PRs, together with a minimum normalized strength of 0.5 in the relevant channel. Strength is log-scaled relative to the strongest contributor in that channel for that file. A narrowly defined single-commit file exception is retained. These are declared knowledge proxies, not validated proof of expertise.

It then simulates removing developers. A file remains covered while at least one qualified developer remains, so another qualified developer can substitute for someone removed. The algorithm greedily chooses the developer whose removal immediately uncovers the most files; deterministic tie-breaks account for shared ownership and file counts. It stops when fewer than half of the fixed eligible files remain covered. The removed set is its critical-developer prediction, and the size of that set is its estimated bus factor. Initial coverage gaps are retained. This greedy procedure is not guaranteed to find the mathematically smallest possible removal set.

**Truck-Factor.** The comparison uses the native Truck-Factor implementation with its recorded configuration, aliases, author groups and file filters. RepoAtlas Coverage's main file universe comes from the native baseline's eligible-file manifest. This aligns the file scope without changing Truck-Factor's algorithm. Both methods use the same selected snapshot/date scenario; identity mapping follows conservative shared rules. Maintainer reference labels are used for scoring, not as input to Coverage's qualification or removal decisions.

**Eligibility and scoring.** The representative result uses the month-midpoint reconstruction. Developer metrics require usable reference identities and sufficiently resolved predictions for both methods, leaving 11 common repositories. Count metrics can still be evaluated without fully resolved developer names, leaving 31 common repositories. These differing sample sizes must accompany the reported results.

For a repository, precision is the fraction of selected developers present in the reference set; recall is the fraction of reference developers selected. F1 combines precision and recall. The reported developer metrics are calculated per repository and then averaged, giving each eligible repository equal weight. Count mean absolute error (MAE) is the average absolute difference between the method's native factor estimate and the reference count.

## Figure 1: overall performance

![Figure 1. Developer identification and count estimation](../results/evaluation/knowledge_coverage_v1/figures/headline.png)

| Metric | RepoAtlas Coverage | Truck-Factor | Interpretation |
|---|---:|---:|---|
| Macro developer F1, 11 repositories | 0.879 | 0.848 | Coverage has a 0.0303 absolute advantage, approximately 3.03 percentage points on a 0–100 scale. |
| Macro precision, same 11 | 0.909 | 0.864 | Coverage has fewer nonreference selections on average by this metric. |
| Macro recall, same 11 | 0.864 | 0.864 | Both recover the same proportion of reference developers on average. |
| Exact developer-set matches, same 11 | 9/11 | 8/11 | Coverage exactly matches the reference set in one additional repository. |
| Count MAE, 31 repositories | 0.548 | 0.484 | Truck-Factor is closer to the reference count overall. |
| Exact count matches, same 31 | 19/31 | 19/31 | Both get the count exactly right equally often; their remaining error magnitudes differ. |

In the left panel, higher bars are better. In the right panel, lower bars are better. An F1 of 0.879 does not mean that 87.9% of repositories were completely correct. A count MAE of 0.548 means approximately 0.55 developers of absolute error per repository on average; it is not a 54.8% error rate.

The data therefore show a tradeoff: Coverage slightly improves agreement about developer identities, while Truck-Factor estimates the count more accurately across the larger count cohort. The count error difference is approximately 0.065 developers per repository.

Source: [summary.json](../results/evaluation/knowledge_coverage_v1/summary.json), selecting `comparison=knowledge_vs_tf`, `date_label=month_midpoint`, `elicitation=all`.

## Figure 2: where the difference comes from

![Figure 2. Per-repository developer F1](../results/evaluation/knowledge_coverage_v1/figures/developer_heatmap.png)

Each row is one repository, and each column is a method. A value of 1.00 means the selected developer set exactly matches the reference set. Zero means there is no overlap with that reference set, not that the repository has no knowledgeable developers. Intermediate values represent partial agreement.

Coverage wins on one repository, ties on ten, and loses on none in this fully resolved cohort. The sole F1 improvement is **Mailpile**: Coverage selects Bjarni R. Einarsson, matching the reference identity for Bjarni Runar Einarsson; Truck-Factor selects that developer plus Brennan Novak. Coverage has precision, recall and F1 of 1.0 there. Truck-Factor has precision 0.5, recall 1.0 and F1 approximately 0.667. The extra selection is a false positive relative to this reference, not proof that the developer lacks useful project knowledge.

This single repository explains the mean F1 advantage: `(1 − 2/3) / 11 ≈ 0.0303`. The heatmap therefore supports a specific improvement, rather than broad gains across many projects. Both methods also score zero on dropwizard-metrics, exposing a shared disagreement with the reference.

The paired repository bootstrap interval for the average F1 difference is approximately **[0.000, 0.091]**, based on 2,000 resamples. It includes zero. With only one non-tied repository, a statistically established or generalizable superiority claim is not supported. Conservative identity uncertainty bounds across 23 repositories range from approximately −0.223 to +0.461; these are not confidence intervals and do not establish an advantage when unresolved identities are included.

Sources: [per-repository metrics](../results/evaluation/knowledge_coverage_v1/per_repository.csv), [Mailpile comparison](../results/evaluation/knowledge_coverage_v1/comparisons/mailpile-Mailpile/month_midpoint.json), [summary data](../results/evaluation/knowledge_coverage_v1/summary.json).

## Figure 3: contribution of review evidence

![Figure 3. Review ablation](../results/evaluation/knowledge_coverage_v1/figures/review_ablation.png)

An ablation disables one part of the method to see whether that part changes results. Here the full Coverage method is compared with its implementation-only variant on the same 17-repository developer cohort. Both have macro F1 approximately **0.851**, with a difference of zero. That score should not be compared directly with Figure 1's 0.879, because the cohorts differ.

Only two midpoint repositories have surviving submitted reviews, four verified inline file proofs are available, and there are zero owner/file pairs qualified through reviews alone. Most usable file-knowledge qualification therefore comes from implementation history. These results do not demonstrate a review-derived accuracy improvement. They also do not establish that reviews are useless in more recent, review-rich repositories. Review support is a capability of the method whose empirical benefit remains unproven here.

Sources: [review ablation exports](../results/evaluation/knowledge_coverage_v1/review_ablation.csv), `review_ablation` rows in [summary.json](../results/evaluation/knowledge_coverage_v1/summary.json).

## Figure 4: sensitivity to the fixed rules

![Figure 4. Configuration sensitivity](../results/evaluation/knowledge_coverage_v1/figures/sensitivity.png)

The plotted Coverage variants all have developer F1 approximately **0.879** in their displayed common cohorts. Changing the relative qualification threshold, review minimum, or file universe does not improve that aggregate developer score in this experiment. Flat bars can reflect similar selections and sparse review evidence; they do not show that configuration never matters.

The count results do change: the default MAE is **0.548**, compared with **0.645** at a relative threshold of 0.25 and **0.677** at 0.75. Thus the developer F1 measure is stable across these variants while the factor estimate remains sensitive to the rules. Some variant count cohorts differ, so compare sample sizes before interpreting their averages. The variants were fixed for the experiment; the benchmark had already informed the method's design, so this is not an untouched holdout evaluation.

Source: the planned-variants table in [the report](../results/evaluation/knowledge_coverage_v1/report.md), backed by [summary.json](../results/evaluation/knowledge_coverage_v1/summary.json).

## Figure 5: sensitivity to historical dates

![Figure 5. Date sensitivity](../results/evaluation/knowledge_coverage_v1/figures/dates.png)

The vertical axis is Coverage F1 minus Truck-Factor F1. Positive values favor Coverage; zero indicates a tie in the aggregate. The difference is approximately **0.0303** at month start and midpoint, and **0.0333** at month end and the legacy cutoff.

The same direction across these reconstructions is useful evidence that the small observed difference does not disappear at the tested dates. It is not four independent confirmations: the runs reuse repositories, and the fully resolved cohort falls from 11 to 10. The relative count performance also changes with date; at the legacy cutoff the count MAE values tie at approximately 0.407 on 27 repositories.

Source: `knowledge_vs_tf`, `elicitation=all` rows for the four dates in [summary.json](../results/evaluation/knowledge_coverage_v1/summary.json).

## How to justify RepoAtlas in the course report

The empirical justification is that Coverage achieves comparable reference agreement to an established baseline, with a small observed developer-identification advantage. Its conceptual contribution is an inspectable representation of file knowledge and substitutes: the saved evidence identifies who qualifies for each file, which files lose all qualified owners at each removal step, and how remaining coverage changes. Those traces support explanations of the method's own estimate. They are not an independent test that its estimate represents actual maintenance risk better.

The strongest defensible claims are:

- Coverage is competitive with Truck-Factor on the evaluated historical data.
- It has higher observed macro developer F1 and precision on the 11-repository fully resolved common cohort, with equal macro recall.
- Its one additional exact developer-set match comes from Mailpile; most projects tie.
- It provides file-level ownership, substitution and removal evidence that can be inspected alongside its estimate.
- Its results and scoring can be reproduced from the retained inputs without an LLM judge.

The report should also state that Truck-Factor has lower overall count MAE, that review evidence produced no measured gain here, and that the small reconstructed benchmark does not prove general superiority. All 11 developer-label cases in the headline cohort are baseline-prompted. The independent-reference stratum has no eligible developer-set comparisons; on its five count cases, Coverage's MAE is **1.2** versus Truck-Factor's **0.6**. That small stratum reinforces the need for independent validation rather than selective emphasis on the headline F1.

The audit passed for 128 snapshot runs and 1,152 recorded method/variant metric replays, verifying 1,071 required files. This supports computational reproducibility, not the validity of every historical label or the realism of the simulated departures. The 1,152 replays include retained experimental variants; they are not 1,152 independent comparisons of Coverage with Truck-Factor. See [audit.json](../results/evaluation/knowledge_coverage_v1/audit.json).

Suggested report wording:

> RepoAtlas Coverage was evaluated against Truck-Factor using reconstructed historical repository snapshots and externally sourced maintainer references. On the 11 repositories eligible for a fully resolved paired developer comparison, Coverage achieved macro F1 of 0.879 versus 0.848 and precision of 0.909 versus 0.864, with equal recall of 0.864. It tied Truck-Factor on ten repositories and improved on one. Truck-Factor had lower count MAE across 31 repositories, at 0.484 versus 0.548. These exploratory results support Coverage as a competitive and inspectable approach to estimating developer knowledge concentration, while leaving its broader accuracy advantage, review contribution and ability to predict real maintenance deterioration unestablished.

Further evaluation should use new repositories with independently elicited labels, verified snapshot dates and richer review evidence. Claims about actual maintenance risk would additionally require a separate outcome-based study of real departures and subsequent maintenance behavior.
