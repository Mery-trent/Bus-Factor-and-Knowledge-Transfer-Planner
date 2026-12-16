import json
import math
from pathlib import Path

from config import repository_results

from config import DATASET_DIR, OUTPUT_DIR, ROOT
from data_preprocessing.developers import (account_bot_status, account_profiles,
                                          gather_authors, normalize_email)
from data_preprocessing.reviews import require_review_coverage
from utils import connect_to_db

# python -m coverage.coverage

def _github_usernames(repo: str) -> dict:
    """Resolve GitHub IDs using profile observations in the repository export."""
    with (Path(OUTPUT_DIR) / f"{repo}.json").open(encoding="utf-8") as source:
        data = json.load(source)
    usernames = {}
    for item in [*(data.get("prs") or []), *(data.get("issues") or [])]:
        profiles = [item.get("created_by") or {}]
        profiles.extend(comment.get("author") or {}
                        for comment in item.get("comments") or [])
        profiles.extend(item.get("assignees") or [])
        for profile in profiles:
            if profile.get("id") is not None and profile.get("username"):
                usernames[profile["id"]] = profile["username"]
    return usernames


def component_bus_factor(repo: str, component: str,p: float = 0.5) -> tuple[int, list[str]]:
    """
    Return the fewest top contributors whose cumulative contribution exceeds p.

    Scores are the original normalized fractions from weighted_degree; removals
    are simulated without changing the graph or renormalizing scores. p must be
    in [0, 1). Ties use GitHub ID order. Components without positive scores return
    (0, []). Save the result to the dataset's results/component/<component>.json
    and print the same JSON to the terminal. Contributor identifiers use each
    developer's name, falling back to email and then GitHub username.
    """
    if not math.isfinite(p) or not 0 <= p < 1:
        raise ValueError("p must be a finite contribution fraction in [0, 1)")
    for name, value in (("repo", repo), ("component", component)):
        if not value or value in {".", ".."} or any(c in value for c in "/\\"):
            raise ValueError(f"{name} must be a name, not a path")

    driver = connect_to_db()
    try:
        metadata, _, _ = driver.execute_query("""
            MATCH (c:Component {name: $component})
            WHERE EXISTS { MATCH (c)-[:HAS]->(f:File) WHERE f.id STARTS WITH $repo_prefix }
            RETURN $repo IN coalesce(c.review_repositories, []) AS collected
        """, component=component, repo=repo, repo_prefix=f"{repo}:")
        if not metadata:
            raise ValueError("Component not found in the selected repository.")
        records, _, _ = driver.execute_query("""
            MATCH (d:Developer)-[r:CONTRIBUTES_TO]->(c:Component {name: $component})
            WHERE EXISTS {
                MATCH (c)-[:HAS]->(f:File)
                WHERE f.id STARTS WITH $repo_prefix
            }
            RETURN d.id AS github_id, d.username AS username,
                   d.name AS name, d.email AS email,
                   r.normalized_score AS contribution
            ORDER BY contribution DESC, github_id ASC, email ASC
        """, component=component, repo_prefix=f"{repo}:")
    finally:
        driver.close()

    selected = []
    scores = []
    for record in records:
        score = record["contribution"]
        if score is None or score == 0:
            continue
        if not math.isfinite(score) or not 0 < score <= 1:
            raise ValueError("Contribution scores must be finite fractions in [0, 1]")
        selected.append(record)
        scores.append(score)
        if math.fsum(scores) > p:
            break

    if selected and math.fsum(scores) <= p:
        raise ValueError("Available contribution scores do not exceed p; recompute centrality")

    usernames_by_id = (
        _github_usernames(repo)
        if any(not (record["name"] or record["email"] or record["username"])
               for record in selected) else {}
    )
    contributors = []
    developers = []
    for record in selected:
        username = record["username"] or usernames_by_id.get(record["github_id"])
        identifier = record["name"] or record["email"] or username
        if not identifier:
            raise ValueError(f"No name, email, or GitHub username found for developer {record['github_id']}")
        contributors.append(identifier)
        developers.append({
            "github_id": record["github_id"],
            "username": username,
            "name": record["name"],
            "email": record["email"],
            "contribution": record["contribution"],
        })

    result = {
        "repo": repo,
        "component": component,
        "p": p,
        "bus_factor": len(contributors),
        "truck_factor_contributors": contributors,
        "developers": developers,
        "contribution_loss": math.fsum(scores),
        "reviews_collected": all(row["collected"] for row in metadata),
    }
    destination = repository_results(ROOT, repo) / "component" / f"{component}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    result_json = json.dumps(result, indent=2, ensure_ascii=False)
    destination.write_text(result_json + "\n", encoding="utf-8")
    print(result_json)
    return len(contributors), contributors


def project_contribution_scores(repo: str, *, output_dir=None, dataset_dir=None,
                                include_bots=False, evidence=None) -> list[dict]:
    """Score snapshot-reachable implementation and eligible dated participation.

    Unmerged PR reviews/discussions remain eligible; PR-only commits supply no
    implementation credit. The same project evidence feeds judge profiles.
    """
    from data_preprocessing.project_evidence import load_project_evidence
    evidence = evidence or load_project_evidence(repo, output_dir=output_dir, dataset_dir=dataset_dir)
    return evidence.counts(include_bots=include_bots)


def project_bus_factor(repo: str, p: float = 0.5) -> tuple[int, list[str]]:
    """Print and save project scores and greedy bus factor to the dataset's project.json."""
    if not math.isfinite(p) or not 0 <= p < 1:
        raise ValueError("p must be a finite contribution fraction in [0, 1)")
    from data_preprocessing.project_evidence import load_project_evidence
    evidence = load_project_evidence(repo)
    entries = project_contribution_scores(repo, evidence=evidence)
    # Preserve truthful provenance for older API processes reading new results.
    # This flag does not gate scoring when collection is missing or incomplete.
    reviews_collected = False
    try:
        enrichment_path = Path(DATASET_DIR) / "enrichment" / f"{repo}.json"
        require_review_coverage(json.loads(enrichment_path.read_text()))
        reviews_collected = True
    except (FileNotFoundError, ValueError):
        pass
    selected = []
    for entry in entries:
        selected.append(entry)
        if math.fsum(item["contribution"] for item in selected) > p:
            break
    contributors = [entry["name"] or entry["email"] or entry["username"]
                    or str(entry["github_id"]) for entry in selected]
    result = {
        "repo": repo, "p": p, "bus_factor": len(selected),
        "truck_factor_contributors": contributors, "developers": selected,
        "contribution_loss": math.fsum(entry["contribution"] for entry in selected),
        "weights": {"commits": 5, "prs_open": 4, "prs_close": 4,
                    "comments": 2, "issue_comments": 1, "reviews": 3},
        "reviews_available": any(entry["n_reviews"] > 0 for entry in entries),
        "reviews_collected": reviews_collected,
        "project_contribution_scores": entries,
        "evidence_provenance": evidence.provenance,
    }
    destination = repository_results(ROOT, repo) / "project.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    result_json = json.dumps(result, indent=2, ensure_ascii=False)
    destination.write_text(result_json + "\n", encoding="utf-8")
    print(result_json)
    return len(selected), contributors


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Calculate project or component bus factor")
    parser.add_argument("repo", help="Repository dataset name")
    parser.add_argument("--component", help="Component name; omit for project-wide scores")
    parser.add_argument("--p", type=float, default=0.5, help="Contribution loss fraction (default: 0.5)")
    args = parser.parse_args()
    if args.component:
        component_bus_factor(args.repo, args.component, args.p)
    else:
        project_bus_factor(args.repo, args.p)
