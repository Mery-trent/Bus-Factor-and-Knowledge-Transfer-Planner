"""Restore the checksum-pinned evaluation bundle and replay its studies."""
import argparse
import csv
from pathlib import Path, PurePosixPath
import shutil
import stat
from statistics import mean
import tempfile
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from evaluation.common import bindings, checksum, compare_csv_projection, compare_exports
from evaluation.reference_sources import read, save

BUNDLE_SHA256 = "6f2469240a35c5e3d36bbadf36745bd6e5e9e4512f0965d01cd00d13ea79a235"


def restore(archive, destination, expected):
    if checksum(archive) != expected:
        raise ValueError("Evaluation bundle SHA-256 does not match this checkout")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".restore-") as work:
        extracted = Path(work) / "inputs"
        extracted.mkdir()
        with ZipFile(archive) as package:
            for member in package.infolist():
                path = PurePosixPath(member.filename)
                kind = stat.S_IFMT(member.external_attr >> 16)
                if (not path.parts or path.is_absolute() or ".." in path.parts
                        or "\\" in member.filename or kind not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    raise ValueError(f"Invalid bundle member {member.filename}")
                target = extracted.joinpath(*path.parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.open(member) as source, target.open("xb") as stream:
                    shutil.copyfileobj(source, stream)
        (extracted / ".bundle-sha256").write_text(expected + "\n")
        extracted.rename(destination)


def fetch(source, destination, expected):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if (destination / ".bundle-sha256").read_text().strip() != expected:
            raise ValueError(f"Use an empty destination for this bundle version ({destination})")
        print(f"Evaluation inputs already restored at {destination}")
        return
    if urlsplit(source).scheme in {"http", "https"}:
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".download-") as work:
            archive = Path(work) / "inputs.zip"
            with urlopen(source, timeout=60) as response, archive.open("xb") as stream:
                shutil.copyfileobj(response, stream)
            restore(archive, destination, expected)
    else:
        archive = Path(source)
        if not archive.is_file():
            raise ValueError("Evaluation bundle missing. Supply its ZIP path or URL with --archive.")
        restore(archive, destination, expected)
    print(f"Verified and restored evaluation inputs to {destination}")


def historical(inputs, output, *, dashboard, appendix):
    from api.server import bus_factor, weighted_entries
    from evaluation.bus_factor import reference
    from evaluation.signal_abalation import signal as signals

    benchmark = inputs / "reference_comparison"
    records = {}

    def check_snapshot(record, counts):
        if not appendix:
            return
        metrics = {}
        for method, selection in record["selections"].items():
            if method in reference.CONFIGURATIONS:
                weights = dict(zip(reference.KEYS, reference.CONFIGURATIONS[method]))
                native = bus_factor(weighted_entries(counts, weights), .5)
                selection = {"native_bus_factor": native["bus_factor"], "unresolved_units": [],
                             "units": [{"actor_ids": [p["actor_id"]]} for p in native["developers"]]}
            metrics[method] = reference.selection_metrics(selection, record["reference"], record["numeric_label"])
        name, date = record["name"], record["run"]["label"]
        if metrics != record["metrics"]:
            raise ValueError(f"Historical weights or reference metrics differ for {name}/{date}")
        records[name, date] = {**record, "metrics": metrics}

    rows = signals.replay_dashboard(benchmark, reachability=benchmark / "reachability",
                                    check_snapshot=check_snapshot)
    if len(rows) != 128 * len(signals.SIGNALS):
        raise ValueError("Expected 128 dashboard benchmark snapshots")
    if dashboard:
        summary = signals.summarize_dashboard(rows)
        destination = output / "rq2_signal_ablation"
        reference.write_csv(destination / "dashboard/dashboard_per_repository.csv", rows, rows[0])
        reference.write_csv(destination / "dashboard_summary.csv", summary, summary[0])
        saved = inputs / destination.name
        compare_exports(saved, destination, ("dashboard/dashboard_per_repository.csv", "dashboard_summary.csv"))
        for name in ("signal_contributions.png", "dashboard/signal_contributions.pdf"):
            shutil.copyfile(saved / name, destination / name)
    if appendix:
        manifest = read(benchmark / "reference_manifest.json")
        ledger = read(benchmark / "recovery_ledger.json")
        ordered = [records[row["name"], run["label"]] for row in manifest["repositories"]
                   for run in ledger[row["name"]].get("runs", [])
                   if ledger[row["name"]]["status"] == "complete"]
        reference.completion_gate(manifest, ledger, ordered)
        destination = output / benchmark.name
        destination.mkdir()
        for name in ("reference_manifest.json", "recovery_ledger.json"):
            shutil.copyfile(benchmark / name, destination / name)
        reference.tables(destination, manifest, ordered, ledger)
        compare_exports(benchmark, destination, ("summary.json", "summary.csv", "per_repository.csv",
                                                  "activity_coverage.csv", "eligibility.csv"))
    print(f"Verified {len(rows) // len(signals.SIGNALS)} historical snapshots", flush=True)


def coverage(inputs, output):
    from evaluation.bus_factor import knowledge
    from evaluation.bus_factor.knowledge import LABELS
    from evaluation.bus_factor.reference import write_csv
    from evaluation.bus_factor.knowledge import chart_data, render

    saved = inputs / "knowledge_coverage"
    destination = output / saved.name
    eligibility = read(saved / "replay/eligibility.json")
    allowed = {e["name"]: e["runs_prepared"] for e in eligibility if e["status"] == "prepared"}
    records = []
    paths = sorted((saved / "evidence").glob("*/*.json"))
    if len(paths) != 128 or len(allowed) != 32:
        raise ValueError("Expected 128 Coverage snapshots across 32 prepared repositories")
    if sum(allowed.values()) != len(paths) or set(allowed) != {path.parent.name for path in paths}:
        raise ValueError("Coverage evidence population differs from the eligibility ledger")
    for path in paths:
        archived = read(saved / "comparisons" / path.relative_to(saved / "evidence"))
        recalculated = knowledge.evaluate(read(path))
        if (archived["evidence_sha256"] != checksum(path)
                or any(archived[key] != value for key, value in recalculated.items())):
            raise ValueError(f"Coverage prediction or metrics differ for {path.parent.name}/{path.stem}")
        records.append(recalculated)
    with bindings((knowledge, {"OUTPUT": destination})):
        results = knowledge.tables(records)
    compare_exports(saved, destination, ("summary.csv", "tables/summary.json"))
    for name in ("per_repository.csv", "matched_size.csv", "review_ablation.csv"):
        compare_csv_projection(saved / "tables" / name, destination / "tables" / name)
    headline = next(r for r in results if (r["comparison"], r["date_label"], r["elicitation"]) ==
                    ("knowledge_vs_tf", "month_midpoint", "all"))
    names = set(headline["developer_repositories"])
    with (destination / "tables/per_repository.csv").open(newline="") as stream:
        pairs = [{**r, "method": LABELS[r["method"]]} for r in csv.DictReader(stream)
                 if r["name"] in names and r["date_label"] == "month_midpoint"
                 and r["method"] in ("knowledge", "truck_factor")]
    paired = destination / "tables/repoAtlas_v_truckFactor.csv"
    write_csv(paired, pairs, list(pairs[0]))
    compare_csv_projection(saved / "tables" / paired.name, paired)
    summary = []
    for method in ("knowledge", "truck_factor"):
        group = [row for row in pairs if row["method"] == LABELS[method]]
        n = len(group)
        exact_developers = sum(row["exact_set"] == "True" for row in group)
        exact_counts = sum(row["numeric_exact"] == "True" for row in group)
        summary.append(dict(method=method, repositories=n, macro_f1=mean(float(r["f1"]) for r in group),
                            macro_recall=mean(float(r["recall"]) for r in group),
                            exact_developer_sets=exact_developers, exact_developer_set_accuracy=exact_developers / n,
                            exact_counts=exact_counts, exact_count_accuracy=exact_counts / n,
                            count_mae=mean(float(r["numeric_absolute_error"]) for r in group)))
    write_csv(destination / "tables/repoAtlas_v_truckFactor_summary.csv", summary, list(summary[0]))
    compare_exports(saved, destination, ("tables/repoAtlas_v_truckFactor_summary.csv",))
    render(chart_data(paired), destination / "figures/repoAtlas_v_truckFactor")
    print(f"Verified {len(records)} Coverage snapshots", flush=True)


def transfer(inputs, output):
    from evaluation.knowledge_transfer import transfer_judge as judge, transfer_readiness as readiness

    saved = inputs / "transfer_readiness"
    destination = output / saved.name
    for stage in ("tune", "heldout"):
        studies = sorted((saved / stage).glob("*/manifest.json"))
        if len(studies) != 5:
            raise ValueError(f"Expected five archived {stage} transfer studies")
        with tempfile.TemporaryDirectory(dir=output, prefix=".judgments-") as work:
            work = Path(work)
            for manifest in studies:
                study = manifest.parent.name
                generated = shutil.copytree(manifest.parent, work / study,
                                            ignore=shutil.ignore_patterns("summary.json", "per_case.csv"))
                judge.report(generated)
                compare_exports(manifest.parent, generated, ("summary.json", "per_case.csv"))
                out = destination / stage / study
                out.mkdir(parents=True)
                for name in ("summary.json", "per_case.csv"):
                    shutil.copyfile(generated / name, out / name)
            summary = readiness.aggregate(work, allow_pending=stage == "heldout")
        save(destination / stage / "summary.json", summary)
        compare_exports(saved / stage, destination / stage, ("summary.json",))
        if stage == "tune":
            selection = readiness.select(summary)
            save(destination / "selection.json", selection)
            compare_exports(saved, destination, ("selection.json",))
    readiness.render(destination / "heldout/summary.json", destination / "heldout_comparison.png")
    print(f"Verified transfer tuning and held-out judgments ({summary['methods']['readiness']['components']} held-out components)", flush=True)


def run(inputs, output, study):
    from evaluation.signal_abalation.signal import replay_file_level

    if output.exists():
        raise ValueError(f"Replay output already exists. Choose another --output directory ({output})")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".reproduce-") as work:
        stage = Path(work) / "results"
        stage.mkdir()
        if study in ("all", "historical", "rq2"):
            historical(inputs, stage, dashboard=study != "historical", appendix=study != "rq2")
        for name, replay in (("coverage", coverage), ("rq2", replay_file_level), ("transfer", transfer)):
            if study in ("all", name):
                print(f"Replaying {name}", flush=True)
                replay(inputs, stage)
        stage.rename(output)
    print(f"Verified evaluation results written to {output}", flush=True)


def main(root, command, argv):
    parser = argparse.ArgumentParser(prog=f"run_pipeline.py {command}")
    parser.add_argument("--inputs", type=Path, default=root / "results/evaluation_inputs")
    parser.add_argument("--archive", default=str(root / "results/evaluation-inputs.zip"),
                        help="Path or HTTP(S) URL of the frozen evaluation ZIP")
    if command == "reproduce-evaluations":
        parser.add_argument("--output", type=Path, default=root / "results/reproduced_evaluations")
        parser.add_argument("--study", choices=("all", "historical", "coverage", "rq2", "transfer"),
                            default="all", help="Study to replay. rq2 includes dashboard and file-level ablations.")
    args = parser.parse_args(argv)
    args.inputs = args.inputs.resolve()
    try:
        fetch(args.archive, args.inputs, BUNDLE_SHA256)
        if command == "reproduce-evaluations":
            run(args.inputs, args.output.resolve(), args.study)
    except FileNotFoundError as error:
        parser.exit(1, f"Missing evaluation file {error.filename}. Restore the archive into an empty --inputs directory.\n")
    except (OSError, URLError, BadZipFile, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    return 0
