"""Run enrichment, component preparation, Neo4j import and bus-factor comparisons.

Run from the host or API container: python run_pipeline.py --provider genai
The batch pipeline uses local raw exports and historical snapshot metadata.
Use reproduce-evaluations to restore frozen inputs and verify every study.
Use fetch-evaluation-data to restore the inputs separately.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path

from config import repository_results
import re
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent
PROVIDERS = ("genai", "groq", "ollama")
STAGES = ("enrichment", "authors", "cluster", "similarity", "graph", "centrality", "analysis", "comparison")


def now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def safe_error(error):
    message = str(error)
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GROQ_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "NEO4J_PASSWORD"):
        if secret := os.getenv(key):
            message = message.replace(secret, "[redacted]")
    return message[:1800] or type(error).__name__


def select_projects(dataset, names=None):
    projects = read_json(dataset)["projects"]
    seen = set()
    for project in projects:
        name = project["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[\w.-]+", name) or name in {".", ".."}:
            raise ValueError("The dataset contains an invalid repository name.")
        if name in seen:
            raise ValueError(f"Duplicate dataset repository: {name}")
        seen.add(name)
    if names:
        unknown = set(names) - seen
        if unknown:
            raise ValueError("Repository not found in the dataset: " + ", ".join(sorted(unknown)))
        projects = [project for project in projects if project["name"] in names]
    if not projects:
        raise ValueError("No repositories selected.")
    return projects


def inspect_project(root, project):
    # Imports happen after main loads .env, so SemArc routing uses that environment.
    from data_preprocessing.generate_clusters import DEPENDS_LANGUAGES, LANGUAGE_EXTENSIONS, primary_language
    repo = project["name"]
    dataset = root / "dataset"
    metadata = read_json(dataset / "historical_structures/metadata" / f"{repo}.json")
    commit = metadata["selected_commit"]
    if not isinstance(commit, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", commit):
        raise ValueError(f"Invalid snapshot commit for {repo}.")
    structure = read_json(dataset / "historical_structures/structures" / f"{repo}.json")
    language = primary_language(structure)
    if language not in DEPENDS_LANGUAGES:
        return {"repo": repo, "language": language, "skip": f"Unsupported primary language: {language or 'unknown'}"}
    source = dataset / "output" / f"{repo}.json"
    if not source.is_file():
        raise ValueError(f"Missing {source}. Prepare the raw repository export first.")
    files = {path for paths in structure.values() for path in paths if Path(path).suffix in LANGUAGE_EXTENSIONS[language]}
    return {"repo": repo, "project": project, "metadata": metadata, "language": language,
            "source": source, "files": files, "cluster_dir": dataset / "semarc_clusters" / repo / commit}


def enrich(context, args, root):
    from data_preprocessing.enrich_prs import GraphQLClient, enrich_repository, prepare
    from data_preprocessing.reviews import review_coverage_complete
    metadata, eligible = prepare(context["project"], root / "dataset/output")
    destination = root / "dataset/enrichment" / f"{context['repo']}.json"
    if destination.is_file() and not args.refresh_enrichment:
        cached = read_json(destination)
        if (cached.get("status") == "complete" and review_coverage_complete(cached)
                and all(cached.get(key) == metadata[key] for key in
                        ("source_sha256", "cutoff", "github_repository"))):
            return "reused"
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if not token:
        raise ValueError("Set GITHUB_TOKEN or GH_TOKEN for enrichment, or use --skip-enrichment to use existing data.")
    enrich_repository(GraphQLClient(token), metadata, eligible, destination.parent, args.refresh_enrichment)


def resolve_authors(context, args, root):
    from data_preprocessing.developers import gather_authors
    authors, _ = gather_authors(read_json(context["source"]))
    write_json(root / "dataset/authors" / f"{context['repo']}_authors.json", authors)


def prepare_clusters(context, args, root):
    from data_preprocessing.generate_clusters import check_semarc, process_repo, validate_clusters, GenAI, Groq, Ollama
    path = context["cluster_dir"] / "cluster_result.json"
    if path.is_file() and not args.recluster:
        saved = read_json(path)
        validate_clusters(saved, context["files"])
        if not all(group.get("label") for group in saved["structure"]):
            raise ValueError("Existing components have no labels. Use --recluster to regenerate and label them.")
        return "reused"
    check_semarc()
    summarizer_class = {"genai": GenAI, "groq": Groq, "ollama": Ollama}[args.provider]
    summarizer = summarizer_class(args.model) if args.model else summarizer_class()
    summarizer.check_model()
    output = root / "dataset/semarc_clusters"
    output.mkdir(parents=True, exist_ok=True)
    process_repo(context["repo"], context["metadata"], context["language"], output, summarizer,
                 summary_workers=context["project"].get("summary_workers", 1),
                 requests_per_minute=context["project"].get("summary_requests_per_minute"))


def prepare_similarity(context, args, root):
    from data_preprocessing.component_similarity import read_artifact
    from data_preprocessing.generate_clusters import prepare_similarities
    directory, repo, commit = context["cluster_dir"], context["repo"], context["metadata"]["selected_commit"]
    try:
        read_artifact(directory, repo, commit)
        return "reused"
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        prepare_similarities(directory, repo, commit)


def build_graph(context, args, root):
    from graph_construction.build_graph import build_knowledge_graph
    build_knowledge_graph(context["repo"])


def score_contributions():
    from graph_construction.graph_centrality import weighted_degree
    from utils import connect_to_db
    driver = connect_to_db()
    try:
        weighted_degree(driver)
    finally:
        driver.close()


def analyze(context, args, root):
    from coverage.coverage import project_bus_factor
    from api.server import analysis
    project_bus_factor(context["repo"], args.p)
    result = analysis(context["repo"], args.p)
    if result["project"] is None or not result["components"]:
        raise ValueError("Analysis could not read project and component scores. " + " ".join(result["notes"]))
    if any("Saved component result" in component.get("source", "") for component in result["components"]):
        raise ValueError("Component analysis fell back to saved results; reconnect to Neo4j and retry.")
    write_json(repository_results(root, context["repo"]) / "analysis.json", result)
    return {"project_bus_factor": result["project"]["bus_factor"], "components": len(result["components"])}


def compare_methods(context, args, root):
    from api.truck_factor import compare
    repo, metadata = context["repo"], context["metadata"]
    # Analysis just saved both project scores and component selections at args.p.
    # The adapter reads that saved analysis instead of querying Neo4j again.
    project = read_json(repository_results(root, repo) / "project.json")
    if project.get("p") != args.p:
        raise ValueError("Project result does not match the selected comparison threshold.")
    report = compare(repo, metadata, project, root=root)
    destination = root / "dataset/comparisons" / repo / f"{metadata['selected_commit']}.json"
    baseline = report["truck_factor"]
    if baseline["status"] != "completed":
        raise RuntimeError(f"Truck-Factor baseline failed: {baseline.get('error', 'unknown error')}. Comparison saved to {destination}")
    return {"comparison_path": str(destination), "truck_factor": baseline["bus_factor"],
            "bus_factor_difference": report["bus_factor_difference"]}


def dry_run(projects, args, root):
    """Read inputs only. Do not create clients, write reports or connect to Neo4j."""
    failures = 0
    for project in projects:
        try:
            context = inspect_project(root, project)
            if context.get("skip"):
                print(f"[SKIP] {project['name']}: {context['skip']}", flush=True)
                continue
            cluster = context["cluster_dir"] / "cluster_result.json"
            action = "reuse validated clusters if available" if cluster.exists() and not args.recluster else "generate clusters"
            enrichment = "skip enrichment" if args.skip_enrichment else "enrich or reuse matching enrichment"
            print(f"[PLAN] {project['name']} ({context['language']}): {enrichment}; resolve authors; {action}; prepare similarities; build graph; score; analyze; compare with Truck-Factor", flush=True)
        except (OSError, ValueError, KeyError, TypeError) as error:
            failures += 1
            print(f"[FAILED] {project['name']}: {safe_error(error)}", flush=True)
    return int(failures > 0)


def run_batch(projects, args, root=ROOT):
    root = Path(root)
    if args.dry_run:
        return dry_run(projects, args, root)
    # Avoid overlapping an explicitly running UI import with a batch graph write.
    for path in (root / "results/.pipeline/jobs").glob("*.json"):
        if read_json(path).get("status") in {"running", "queued"}:
            raise ValueError("A dashboard processing job is active. Finish it before running the batch pipeline.")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    directory = root / "results/.pipeline" / f"batch-{run_id}"
    summary_path = directory / "summary.json"
    report = {"id": run_id, "status": "running", "started_at": now(), "provider": args.provider,
              "model": args.model, "p": args.p, "repositories": []}
    contexts = {}

    def save():
        report["updated_at"] = now()
        write_json(summary_path, report)

    def stage(outcome, name, function, context, optional=False):
        outcome.update(status="running", stage=name)
        save()
        print(f"[{outcome['name']}] {name}", flush=True)
        try:
            with Path(outcome["log"]).open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                result = function(context, args, root)
        except Exception as error:
            if not optional:
                raise
            message = safe_error(error)
            outcome["warnings"].append(f"{name}: {message}")
            print(f"[{outcome['name']}] WARNING: {name}: {message}", flush=True)
            save()
            return
        outcome["completed_stages"].append(name)
        if result == "reused":
            outcome["reused_stages"].append(name)
            print(f"[{outcome['name']}] {name}: reused", flush=True)
        elif isinstance(result, dict):
            outcome.update(result)
        save()

    def fail(outcome, error):
        outcome.update(status="failed", error=safe_error(error))
        print(f"[{outcome['name']}] FAILED at {outcome['stage']}: {outcome['error']}", flush=True)
        save()

    save()
    print(f"Run summary: {summary_path}", flush=True)
    try:
        for project in projects:
            repo = project["name"]
            outcome = {"name": repo, "status": "running", "stage": "validate", "completed_stages": [],
                       "reused_stages": [], "skipped_stages": [], "warnings": [], "log": str(directory / f"{repo}.log")}
            report["repositories"].append(outcome)
            save()
            try:
                context = inspect_project(root, project)
                outcome["language"] = context["language"]
                if context.get("skip"):
                    outcome.update(status="skipped", reason=context["skip"])
                    print(f"[{repo}] SKIPPED: {context['skip']}", flush=True)
                    save()
                    continue
                outcome["snapshot"] = context["metadata"]["selected_commit"]
                if args.skip_enrichment:
                    outcome["skipped_stages"].append("enrichment")
                else:
                    stage(outcome, "enrichment", enrich, context)
                stage(outcome, "authors", resolve_authors, context)
                stage(outcome, "cluster", prepare_clusters, context)
                stage(outcome, "similarity", prepare_similarity, context, optional=True)
                stage(outcome, "graph", build_graph, context)
                outcome["status"] = "graph_ready"
                contexts[repo] = context
                save()
            except Exception as error:
                fail(outcome, error)

        ready = [item for item in report["repositories"] if item["status"] == "graph_ready"]
        if ready:
            for outcome in ready:
                outcome.update(status="running", stage="centrality")
            save()
            print("[batch] Scoring component contributions across the imported graphs", flush=True)
            try:
                with (directory / "centrality.log").open("w", encoding="utf-8") as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                    score_contributions()
            except Exception as error:
                for outcome in ready:
                    fail(outcome, error)
            else:
                for outcome in ready:
                    outcome["completed_stages"].append("centrality")
                    try:
                        stage(outcome, "analysis", analyze, contexts[outcome["name"]])
                        stage(outcome, "comparison", compare_methods, contexts[outcome["name"]], optional=True)
                        outcome["status"] = "completed"
                        print(f"[{outcome['name']}] COMPLETED: project bus factor {outcome['project_bus_factor']}, {outcome['components']} components", flush=True)
                        save()
                    except Exception as error:
                        fail(outcome, error)
    except KeyboardInterrupt:
        for outcome in report["repositories"]:
            if outcome["status"] in {"running", "graph_ready"}:
                outcome["status"] = "interrupted"
        report["status"] = "interrupted"
        save()
        print(f"Interrupted. Completed artifacts and logs remain in {directory}", flush=True)
        return 130
    report["counts"] = {status: sum(item["status"] == status for item in report["repositories"])
                        for status in ("completed", "skipped", "failed")}
    report["status"] = "completed_with_errors" if report["counts"]["failed"] else "completed"
    report["finished_at"] = now()
    save()
    print(f"Finished: {report['counts']}. Summary: {summary_path}", flush=True)
    return int(report["counts"]["failed"] > 0)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in {"fetch-evaluation-data", "reproduce-evaluations"}:
        from evaluation.replay_bundle import main as evaluation_command
        return evaluation_command(ROOT, argv[0], argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", action="append", help="Exact dataset name; repeat to select several, omit for all")
    parser.add_argument("--dataset", type=Path, default=ROOT / "dataset/truck_factors.json", help="Repository catalog JSON")
    parser.add_argument("--provider", choices=PROVIDERS, default="genai", help="Summary/label provider (default: genai)")
    parser.add_argument("--model", help="Override the selected provider's summary model")
    parser.add_argument("--p", type=float, default=.5, help="Contribution-loss threshold, 0 <= p < 1 (default: 0.5)")
    enrichment = parser.add_mutually_exclusive_group()
    enrichment.add_argument("--skip-enrichment", action="store_true", help="Use existing enrichment if present; allow it to be absent")
    enrichment.add_argument("--refresh-enrichment", action="store_true", help="Fetch a new enrichment cache generation")
    parser.add_argument("--recluster", action="store_true", help="Rerun clustering and labels, retaining reusable summary checkpoints")
    parser.add_argument("--dry-run", action="store_true", help="Inspect local inputs only, without network, graph writes or report files")
    args = parser.parse_args(argv)
    if not math.isfinite(args.p) or not 0 <= args.p < 1:
        parser.error("--p must be finite and satisfy 0 <= p < 1")
    if args.model is not None and not args.model.strip():
        parser.error("--model must be nonempty")
    args.dataset = args.dataset.resolve()
    # Legacy graph/scoring modules resolve config paths relative to the cwd.
    os.chdir(ROOT)
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    try:
        return run_batch(select_projects(args.dataset, args.repo), args)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, safe_error(error) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
