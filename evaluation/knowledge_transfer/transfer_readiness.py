"""Run the RepoAtlas readiness experiment on frozen repository captures."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import shutil
from statistics import mean
import sys
import time

from evaluation.knowledge_transfer import transfer_judge as judge

MODEL = "gemini-3.1-flash-lite"
RESULTS = Path("results/evaluation/transfer_readiness")
SETTINGS = dict(k=1, threshold=.1, seed=42, similarity_weight=1, coverage_weight=1)
VARIANTS = {
    "readiness_target_light": [.15, 0],
    "readiness_target_strong": [.4, 0],
    "readiness_target_semantic": [.15, .25],
    "readiness_local": [1, 0, .5],
    "readiness_balanced": [.4, .6, .35],
    "readiness_relevance": [.8, .8, .15],
}


def cached_judgments(directories):
    records = {}
    for directory in directories:
        for path in sorted(directory.glob("*/*/judgment.json")):
            saved = judge.read(path)
            if saved["model"] == MODEL:
                records[saved["request_sha256"]] = path
    return records


def evaluate(sources, output, variants, caches, rpm):
    if not sources:
        raise ValueError("No repository captures were supplied")
    saved = cached_judgments(caches)
    for source in sorted(sources):
        data = judge.read(source)
        study = output / data["repo"]
        if not (study / "manifest.json").exists():
            judge.prepare(data, study, **SETTINGS, readiness_variants=variants, use_rating_sentinel=True)
        protocol = judge.read(study / "protocol.json")
        if protocol["settings"] != {**SETTINGS, "readiness_variants": variants} or protocol["source_hash"] != judge.digest(data):
            raise ValueError(f"Study settings or capture changed: {study}")
        print(f"Scoring {study.name}", flush=True)
        for case_path in study.glob("case-*"):
            request = judge.read(case_path / "request.json")
            cache_path = saved.get(judge.digest(request))
            destination = case_path / "judgment.json"
            if cache_path and not destination.exists():
                judge.checked_judgment(cache_path, judge.read(case_path / "packet.json"), request, MODEL)
                shutil.copyfile(cache_path, destination)
        previous_pending = None
        retries = 0
        while True:
            try:
                judge.run(study, MODEL, rpm)
                break
            except Exception as error:
                pending = tuple(judge.report(study)["pending_cases"])
                retries = retries + 1 if pending == previous_pending else 1
                previous_pending = pending
                if retries == 3:
                    raise
                print(f"{study.name}: {type(error).__name__}; retrying at {pending[:1]}", flush=True)
                time.sleep(5)
        print(f"{study.name}: {len(judge.report(study)['pending_cases'])} pending", flush=True)


def aggregate(directory, *, allow_pending=False):
    grouped = defaultdict(list)
    repositories = {}
    pending_cases = {}
    for path in sorted(directory.glob("*/summary.json")):
        summary = judge.read(path)
        repo = path.parent.name
        if summary["models"] != [MODEL] or (summary["pending_cases"] and not allow_pending):
            raise ValueError(f"Incomplete or incompatible study: {path}")
        if summary["pending_cases"]:
            pending_cases[repo] = summary["pending_cases"]
        repositories[repo] = {
            "empty_components": len(summary["no_eligible_candidates"]),
            "methods": summary["methods"],
        }
        for row in summary["per_case"]:
            grouped[row["method"]].append(row)
    if not repositories:
        raise ValueError(f"No completed repositories in {directory}")
    metrics = {}
    for method, rows in sorted(grouped.items()):
        scores = [row["mean_suitability"] for row in rows if row["mean_suitability"] is not None]
        metrics[method] = {
            "components": len(rows),
            "suitable": sum(int(row["suitable_fraction_all"]) for row in rows),
            "mean_suitability": mean(scores) if scores else None,
            "abstentions": sum(row["abstentions"] for row in rows),
        }
    result = {"repositories": repositories, "methods": metrics}
    if pending_cases:
        result["pending_cases"] = pending_cases
    return result


def select(tuning):
    methods = tuning["methods"]
    baseline = methods["most_active"]
    for name in VARIANTS:
        if methods[name]["components"] != baseline["components"]:
            raise ValueError(f"Tuning cohorts differ: {name}")
    improved = (name for name in VARIANTS if methods[name]["suitable"] > baseline["suitable"])
    chosen = max(improved, key=lambda name: (methods[name]["suitable"], methods[name]["mean_suitability"]),
                 default="most_active")
    return {"method": chosen, "weights": VARIANTS.get(chosen, [0, 0, 1]),
            "rule": "Improve suitable first picks over most active, using mean suitability to break ties."}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["plot"]:
        plot_main(argv[1:])
        return
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use plot --help to render the held-out figure.")
    parser.add_argument("stage", choices=["tune", "heldout"])
    parser.add_argument("--root", type=Path, default=RESULTS)
    parser.add_argument("--captures", type=Path)
    parser.add_argument("--cache", type=Path, action="append", default=[])
    parser.add_argument("--rpm", type=float, default=18)
    parser.add_argument("--report-only", action="store_true",
                        help="Validate saved held-out judgments and rebuild the aggregate offline")
    args = parser.parse_args(argv)
    output = args.root / args.stage
    selection_path = args.root / "selection.json"
    if args.report_only:
        if args.stage != "heldout":
            parser.error("--report-only requires the heldout stage")
        for manifest in sorted(output.glob("*/manifest.json")):
            judge.report(manifest.parent)
        summary = aggregate(output, allow_pending=True)
        judge.write(output / "summary.json", summary)
        print(json.dumps(summary, indent=2))
        return

    captures = args.captures
    if args.stage == "tune" and captures is None:
        parser.error("the tune stage requires --captures")
    if args.stage == "tune":
        sources = sorted(captures.glob("*/capture.json"))
    else:
        sources = sorted((captures or args.root / "captures").glob("*.json"))
    if args.stage == "tune":
        variants = VARIANTS
    else:
        selection = judge.read(selection_path)
        tuning = aggregate(args.root / "tune")
        if selection != select(tuning):
            raise ValueError("Frozen selection differs from tuning results")
        if {judge.read(source)["repo"] for source in sources} & tuning["repositories"].keys():
            raise ValueError("Held-out repositories overlap with tuning repositories")
        variants = {"readiness": selection["weights"]}
    evaluate(sources, output, variants, args.cache, args.rpm)
    summary = aggregate(output)
    judge.write(output / "summary.json", summary)
    if args.stage == "tune":
        selection = select(summary)
        if selection_path.exists() and selection != judge.read(selection_path):
            raise ValueError("Tuning results differ from the frozen selection")
        judge.write(selection_path, selection)
    print(json.dumps(summary["methods"], indent=2))


# Held-out comparison figure

READINESS_COLOR = "#00786d"
TEXT_COLOR = "#172638"
MUTED_COLOR = "#475569"
METHODS = {
    "readiness": ("Recipient readiness", READINESS_COLOR),
    "random": ("Seeded random", "#63758a"),
    "coverage": ("Relative coverage growth", "#6c4a8b"),
    "combined": ("Similarity + coverage growth", "#9a601b"),
}
REPOSITORY_LABELS = {
    "eval-20261201-CLIUtils-CLI11": "CLI11",
    "eval-20261201-TooTallNate-Java-WebSocket": "Java-WebSocket",
    "eval-20261201-pypa-build": "pypa-build",
    "eval-20261201-pallets-click": "click",
    "eval-20261201-python-poetry-poetry-core": "poetry-core",
}


def render(summary_path: Path, output: Path) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import PercentFormatter

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    methods = summary["methods"]
    repositories = summary["repositories"]
    total = methods["readiness"]["components"]

    height = 4.8 + .65 * max(0, len(repositories) - 3)
    figure = Figure(figsize=(12, height), dpi=180, facecolor="white")
    FigureCanvasAgg(figure)
    bars = figure.add_axes((.22, .15, .30437, .60))
    by_repo = figure.add_axes((.69052, .19, .24948, .56))

    # Keep ties in the order defined above.
    ordered_methods = sorted(
        METHODS, key=lambda method: methods[method]["suitable"] / methods[method]["components"],
        reverse=True,
    )
    for row, method in enumerate(ordered_methods):
        label, color = METHODS[method]
        suitable = methods[method]["suitable"]
        components = methods[method]["components"]
        rate = suitable / components
        bars.barh(row, rate, height=.57, color=color)
        bars.text(rate + .018, row, f"{suitable}/{components} · {rate:.1%}",
                  va="center", fontsize=9, color=TEXT_COLOR)
    bars.set_yticks(range(len(ordered_methods)), [METHODS[m][0] for m in ordered_methods])
    bars.set_ylim(len(ordered_methods) - .35, -.65)
    bars.set_xlim(0, .85)
    bars.tick_params(axis="y", labelsize=9, labelcolor=MUTED_COLOR, pad=4)
    bars.set_title("All held-out components", loc="left", fontweight="bold", pad=12)

    for index, method in enumerate(ordered_methods):
        label, color = METHODS[method]
        offset = (index - (len(ordered_methods) - 1) / 2) * .18
        results = [repo["methods"][method] for repo in repositories.values()]
        rates = [result["suitable_fraction_all"] for result in results]
        positions = [row + offset for row in range(len(repositories))]
        by_repo.scatter(rates, positions, label=label, color=color, s=38,
                        edgecolors="white", linewidths=.7, zorder=3)
        for rate, position, result in zip(rates, positions, results):
            cases = result["cases"]
            by_repo.annotate(
                f"{round(rate * cases)}/{cases}", (rate, position), xytext=(6, 0),
                textcoords="offset points", va="center", fontsize=8, color=TEXT_COLOR,
            )
    by_repo.set_yticks(range(len(repositories)),
                       [REPOSITORY_LABELS.get(repo, repo) for repo in repositories])
    by_repo.set_ylim(len(repositories) - .4, -.55)
    by_repo.set_xlim(-.045, .90)
    by_repo.tick_params(axis="y", labelsize=9, pad=10)
    by_repo.set_title("Suitability by repository", loc="left", fontweight="bold", pad=12)
    by_repo.legend(loc="upper center", bbox_to_anchor=(.5, -.115), ncols=2,
                   fontsize=8, frameon=False, handletextpad=.3, columnspacing=1)

    for axis in (bars, by_repo):
        axis.set_xticks([0, .25, .5, .75])
        axis.xaxis.set_major_formatter(PercentFormatter(xmax=1, decimals=0))
        axis.tick_params(axis="both", length=0)
        axis.tick_params(axis="x", labelsize=10, labelcolor=MUTED_COLOR, pad=7)
        axis.set_axisbelow(True)
        axis.grid(axis="x", color="#e2e8f0", linewidth=.8)
        for spine in axis.spines.values():
            spine.set_visible(False)

    figure.text(.055, .91, "Knowledge transfer first-pick suitability",
                fontsize=20, fontweight="bold", color=TEXT_COLOR)
    figure.text(.055, .84, (f"Blinded top-1 evaluation  •  {len(repositories)} held-out repositories"
                           f"  •  {total} components"), fontsize=11, color=MUTED_COLOR)
    output.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(output)


def plot_main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Recreate the held-out readiness figure from its saved summary.")
    parser.add_argument("--summary", type=Path, default=RESULTS / "heldout" / "summary.json")
    parser.add_argument("--output", type=Path, default=RESULTS / "heldout_comparison.png")
    args = parser.parse_args(argv)
    render(args.summary, args.output)


if __name__ == "__main__":
    module_name = __spec__.name.rsplit(".", 1)[-1] if __spec__ else ""
    if module_name == "transfer_readiness_plot":
        plot_main()
    else:
        main()
