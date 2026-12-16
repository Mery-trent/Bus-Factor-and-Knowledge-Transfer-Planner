"""Run the unmodified Truck-Factor baseline and write dataset comparisons.

Backfill an existing dataset: python -m api.truck_factor <dataset-name>
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path

from config import repository_results
import re
import subprocess
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
BUILD_LOCK = threading.Lock()
SCHEMA = 1
COMPARISON_SCHEMA = 2


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def command(args, cwd=None, timeout=1800):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C", TERM="xterm")
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        # Avoid persisting arbitrary subprocess output or credentials in errors.
        raise RuntimeError(f"{args[0]} failed (exit {result.returncode}); check the tool installation and repository access.")
    return result.stdout


def tool_fingerprint(tool):
    files = [tool / "pom.xml", tool / "config.properties"]
    for directory in ("src", "scripts", "repo_info"):
        files.extend(sorted((tool / directory).rglob("*")))
    digest = hashlib.sha256()
    for path in files:
        if path.is_file():
            digest.update(str(path.relative_to(tool)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def ensure_jar(tool):
    jar = tool / "target/gittruckfactor-1.0.jar"
    with BUILD_LOCK:
        fingerprint = tool_fingerprint(tool)
        marker = tool / "target/repo-atlas-build.sha256"
        if not jar.is_file() or not marker.is_file() or marker.read_text().strip() != fingerprint:
            command(["mvn", "-B", "-DskipTests", "package"], cwd=tool)
            if not jar.is_file():
                raise RuntimeError("Maven did not produce the Truck-Factor JAR.")
            marker.write_text(fingerprint + "\n")
    return jar


def parse_output(output):
    match = re.search(r"^TF = (\d+) \(coverage = ([\d.,]+)%\)$", output, re.MULTILINE)
    if not match or "TF authors (Developer;Files;Percentage):" not in output:
        raise ValueError("Truck-Factor did not return a valid result; it may have logged an internal analysis error.")
    factor = int(match[1])
    coverage = float(match[2].replace(",", ".")) / 100
    developers = []
    for line in output.split("TF authors (Developer;Files;Percentage):", 1)[1].splitlines():
        if not line.strip():
            continue
        parts = line.rsplit(";", 2)
        if len(parts) != 3:
            raise ValueError("Invalid Truck-Factor developer output.")
        developers.append({"name": parts[0], "files": int(parts[1]),
                           "file_percentage": float(parts[2].replace(",", "."))})
    if len(developers) != factor or not math.isfinite(coverage) or not 0 <= coverage <= 1:
        raise ValueError("Inconsistent Truck-Factor result.")
    return {"bus_factor": factor, "remaining_file_coverage": coverage, "developers": developers}


def validate(dataset, metadata):
    if not re.fullmatch(r"[\w.-]+", dataset) or dataset in {".", ".."}:
        raise ValueError("Invalid dataset name.")
    repository = metadata.get("github_repository", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repository) or repository.split("/")[-1] in {".", ".."}:
        raise ValueError("Metadata must identify a public GitHub repository.")
    if not re.fullmatch(r"[a-fA-F0-9]{40}", metadata.get("selected_commit", "")):
        raise ValueError("Metadata must contain a full snapshot commit SHA.")
    return repository, metadata["selected_commit"]


def baseline(dataset, metadata, root=ROOT):
    root = Path(root)
    repository, snapshot = validate(dataset, metadata)
    tool = root / "Truck-Factor/gittruckfactor"
    if not (tool / "pom.xml").is_file():
        raise RuntimeError("Truck-Factor/gittruckfactor is missing. Include the Truck-Factor checkout in the project.")
    fingerprint = tool_fingerprint(tool)
    identity = {"schema_version": SCHEMA, "repository": repository, "snapshot": snapshot,
                "tool_sha256": fingerprint, "file_filtering": "all tracked files plus upstream repo_info filters; Linguist disabled",
                "aliases": "upstream repo_info/alias.txt and Git mailmap behavior"}
    destination = root / "dataset/truck_factor" / dataset / snapshot
    path = destination / "baseline.json"
    if path.is_file():
        saved = json.loads(path.read_text())
        if saved.get("identity") == identity and saved.get("status") == "completed":
            return saved
    jar = ensure_jar(tool)
    with tempfile.TemporaryDirectory(prefix="truck-factor-") as work:
        checkout = Path(work) / "checkout"
        command(["git", "clone", "--quiet", "--no-checkout", "--", f"https://github.com/{repository}.git", str(checkout)])
        command(["git", "-C", str(checkout), "checkout", "--quiet", "--detach", snapshot])
        if command(["git", "-C", str(checkout), "rev-parse", "HEAD"]).strip() != snapshot:
            raise ValueError("Truck-Factor checkout does not match the selected snapshot.")
        command(["bash", "-e", "commit_log_script.sh", str(checkout)], cwd=tool / "scripts")
        for name in ("commitinfo.log", "commitfileinfo.log", "filelist.log"):
            if not (checkout / name).is_file():
                raise ValueError(f"Truck-Factor extraction did not produce {name}.")
        java = str(Path(os.environ["JAVA_HOME"]) / "bin/java") if os.getenv("JAVA_HOME") else "java"
        output = command([java, "-Duser.language=en", "-Duser.country=US", "-jar", str(jar), str(checkout), repository], cwd=tool)
    result = {"status": "completed", "identity": identity, "generated_at": datetime.now(timezone.utc).isoformat(),
              "algorithm": "PrunedGreedyTruckFactor", "effective_remaining_coverage_threshold": 0.5,
              "configuration": (tool / "config.properties").read_text(), **parse_output(output)}
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "stdout.txt").write_text(output, encoding="utf-8")
    write_json(path, result)
    return result


def compare(dataset, metadata, project=None, root=ROOT):
    """Baseline failures are recorded without aborting the main analysis."""
    root = Path(root)
    repository, snapshot = validate(dataset, metadata)
    try:
        result = baseline(dataset, metadata, root)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        message = str(error)
        for key in ("GITHUB_TOKEN", "GH_TOKEN", "NEO4J_PASSWORD", "GROQ_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
            if secret := os.getenv(key):
                message = message.replace(secret, "[redacted]")
        result = {"status": "failed", "error": message[:1800]}
    return save_comparison(dataset, metadata, result, project, root)


def comparison_project(dataset, project, root):
    """Separate project selections from per-component bus-factor selections."""
    if project is None:
        return {"status": "pending", "project_truck_factor_contributors": [],
                "component_contributors": [], "component_contributors_status": "pending"}
    output = dict(project)
    output["project_truck_factor_contributors"] = output.pop(
        "truck_factor_contributors", output.get("project_truck_factor_contributors", []))
    p = project.get("p", .5)
    weights = project.get("weights")
    weight_keys = {"commits": "commit_weight", "prs_open": "pr_weight_open", "prs_close": "pr_weight_close",
                   "reviews": "review_weight", "comments": "comment_weight", "issue_comments": "issue_weight"}
    default_weights = {"commits": 5, "prs_open": 4, "prs_close": 4, "reviews": 3, "comments": 2, "issue_comments": 1}
    analysis_weights = {weight_keys.get(key, key): value for key, value in (weights or default_weights).items()}
    components = []
    saved = repository_results(root, dataset) / "analysis.json"
    if saved.is_file():
        data = json.loads(saved.read_text())
        if data.get("p") == p and data.get("weights") == analysis_weights:
            components = data.get("components", [])
    if not components and (weights is None or weights == default_weights):
        for path in sorted((repository_results(root, dataset) / "component").glob("*.json")):
            data = json.loads(path.read_text())
            if data.get("p") == p:
                components.append({**data, "source": "Saved component result (default weights)"})
    # The API already calculates component bus factors from Neo4j activities.
    # Reuse it when no saved analysis exists, without requiring a live database.
    if not components and root.resolve() == ROOT.resolve():
        try:
            from api.server import analysis
            components = analysis(dataset, p, analysis_weights).get("components", [])
        except Exception:
            components = []
    selections = []
    for component in components:
        developers = component.get("developers", [])
        names = component.get("truck_factor_contributors")
        if names is None:
            names = [entry.get("name") or entry.get("email") or entry.get("username")
                     or str(entry.get("developer_id", entry.get("github_id"))) for entry in developers]
        selections.append({"component": component.get("name") or component.get("component") or component.get("id"),
                           "bus_factor": component["bus_factor"], "contributors": names,
                           "developers": developers, "source": component.get("source", "Saved analysis")})
    output["component_contributors"] = selections
    output["component_contributors_status"] = "available" if selections else "unavailable"
    return output


def save_comparison(dataset, metadata, result, project=None, root=ROOT):
    root = Path(root)
    repository, snapshot = validate(dataset, metadata)
    report = {"schema_version": COMPARISON_SCHEMA, "dataset": dataset, "repository": repository,
              "snapshot": snapshot, "cutoff": metadata.get("cutoff"),
              "generated_at": datetime.now(timezone.utc).isoformat(), "truck_factor": result,
              "repo_atlas": comparison_project(dataset, project, root),
              "bus_factor_difference": (project["bus_factor"] - result["bus_factor"]
                                        if project is not None and result["status"] == "completed" else None),
              "notes": ["Difference is Repo Atlas minus Truck-Factor; neither method is ground truth.",
                        "Truck-Factor uses commit authorship and file coverage; Repo Atlas uses weighted activities.",
                        "The baseline uses full history reachable from the selected commit. Repo Atlas also uses exported PR activity; commit populations and identity resolution can differ.",
                        "Truck-Factor's default pruned algorithm hardcodes remaining coverage < 0.5; tfCoverage does not control it.",
                        "Linguist is disabled. Upstream file filters and aliases are retained and included in the tool fingerprint."]}
    write_json(root / "dataset/comparisons" / dataset / f"{snapshot}.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", help="Existing dataset name")
    args = parser.parse_args()
    # Validate before using the dataset name in a path.
    if not re.fullmatch(r"[\w.-]+", args.dataset) or args.dataset in {".", ".."}:
        parser.error("Invalid dataset name")
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    metadata = json.loads((ROOT / "dataset/historical_structures/metadata" / f"{args.dataset}.json").read_text())
    os.chdir(ROOT)
    from coverage.coverage import project_bus_factor
    project_bus_factor(args.dataset)
    project = json.loads((repository_results(ROOT, args.dataset) / "project.json").read_text())
    report = compare(args.dataset, metadata, project)
    print(ROOT / "dataset/comparisons" / args.dataset / f"{metadata['selected_commit']}.json")
    return int(report["truck_factor"]["status"] != "completed")


if __name__ == "__main__":
    raise SystemExit(main())
