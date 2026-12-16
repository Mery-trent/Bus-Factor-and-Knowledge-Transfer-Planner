"""Screen new GitHub candidates without running either bus-factor method.

Run with ``python -m repo_selection.selection --help``.
Only the standard library is required; python-dotenv is used when installed.
"""

from __future__ import annotations
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from repo_selection.criteria import DEFAULT_THRESHOLDS, EXTENSIONS, SUPPORTED
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
import argparse
import contextlib
import csv
import hashlib
import json
import os
import random
import re
import shutil
import sys


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timestamps must include a timezone, e.g. 2026-12-01T00:00:00Z")
    return result.astimezone(timezone.utc)


def year_before(value):
    try:
        return value.replace(year=value.year - 1)
    except ValueError:
        return value.replace(year=value.year - 1, day=28)


def repository_name(value):
    value = value.strip().removeprefix("https://github.com/").rstrip("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", value):
        raise ValueError(f"Invalid repository: {value!r}; expected owner/name")
    if value.split("/")[1] in {".", ".."}:
        raise ValueError("Invalid repository name")
    return value


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class GitHub:
    def __init__(self, cache):
        self.cache = cache

    def get(self, path, **params):
        url = "https://api.github.com" + path
        if params:
            url += "?" + urlencode(params)
        cached = self.cache / (hashlib.sha256(url.encode()).hexdigest() + ".json")
        if cached.exists():
            return json.loads(cached.read_text())
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "Repo-Atlas-Selection",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            with urlopen(Request(url, headers=headers), timeout=60) as response:
                result = json.load(response)
        except HTTPError as exc:
            reset = exc.headers.get("X-RateLimit-Reset", "unknown")
            raise ValueError(f"GitHub HTTP {exc.code} for {path}; rate-limit reset epoch: {reset}. "
                             "Check token/access and rerun to resume cached requests.") from None
        except (URLError, TimeoutError) as exc:
            raise ValueError(f"GitHub request failed for {path}: {exc}") from None
        write_json(cached, result)
        return result

    def pages(self, path, **params):
        page = 1
        while True:
            items = self.get(path, **params, per_page=100, page=page)
            if not isinstance(items, list):
                raise ValueError(f"Expected a paginated list at {path}")
            yield from items
            if len(items) < 100:
                return
            page += 1


def is_bot(user):
    return bool(user and (user.get("type") == "Bot" or
                         (user.get("login") or "").lower().endswith("[bot]")))


def commit_metrics(commits, cutoff, thresholds):
    """Count linked human IDs; resolve unlinked occurrences by unambiguous email."""
    counts, recent = Counter(), Counter()
    unresolved = excluded_bots = 0
    dates = []
    # Resolve an unlinked occurrence only when that email maps unambiguously.
    ids_by_email = {}
    bot_ids = set()
    for item in commits:
        email = ((item["commit"].get("author") or {}).get("email") or "").strip().lower()
        user = item.get("author") or {}
        if is_bot(user):
            bot_ids.add(user.get("id"))
        if email and user.get("id") is not None:
            ids_by_email.setdefault(email, set()).add(user["id"])
    for item in commits:
        info, user = item["commit"], item.get("author") or {}
        date = timestamp(info["committer"]["date"])
        dates.append(date)
        email = ((info.get("author") or {}).get("email") or "").strip().lower()
        if is_bot(user) or "[bot]" in email:
            excluded_bots += 1
            continue
        github_id = user.get("id")
        if github_id is None and len(ids_by_email.get(email, ())) == 1:
            github_id = next(iter(ids_by_email[email]))
        if github_id is not None and github_id in bot_ids:
            excluded_bots += 1
            continue
        if github_id is None:
            unresolved += 1
        if github_id is None:
            continue  # An unlinked email cannot establish a human identity.
        identity = f"github:{github_id}"
        counts[identity] += 1
        if year_before(cutoff) <= date <= cutoff:
            recent[identity] += 1
    first = min(dates) if dates else cutoff
    months = (cutoff.year - first.year) * 12 + cutoff.month - first.month
    if (cutoff.day, cutoff.time()) < (first.day, first.time()):
        months -= 1
    return {
        "commit_count": len(commits), "age_months": max(0, months),
        "qualifying_human_committers": sum(n >= thresholds["commits_per_committer"] for n in counts.values()),
        "active_human_contributors": len(recent),
        "top_three_commit_share": sum(n for _, n in recent.most_common(3)) / sum(recent.values()) if recent else None,
        "unresolved_identity_rate": unresolved / len(commits) if commits else 0,
        "excluded_bot_commits": excluded_bots,
    }


def collect_candidate(api, repository, cutoff, thresholds, evidence_path, project_type):
    base = "/repos/" + repository
    meta = api.get(base)
    record = {
        "repository": meta["full_name"], "url": meta["html_url"],
        "cutoff_at": cutoff.isoformat(), "project_type": project_type,
        "eligible": False, "selected": False, "exclusion_reasons": [],
        "selection_reason": None, "reviews_collection_status": "partial",
        "enrichment_collection_status": "partial", "pagination_complete": False,
        "cutoff_validated": False, "history_complete": False,
        "limitations": [
            "GitHub exposes surviving records; deleted events cannot be recovered.",
            "Review bodies/states and account metadata are observed values, not historical reconstructions.",
            "Human committers require a linked GitHub ID; unlinked emails are excluded from human counts. Custom bots require manual audit.",
            "Source-file counts use extensions and can include tests, generated and vendored code.",
            "Project type requires manual classification with --project-types; unknown types are excluded.",
            "PR timeline references are collected; this does not establish complete issue-link history.",
            "Enrichment completeness covers PR reviews, PR issue-comments and dated PR timeline events only; standalone issues and inline review comments are outside selection scope.",
            "History completeness means SHA-reachable API commit enumeration, not an audit of history resets.",
        ],
    }
    # Check cheap metadata first, but always save an explicit rejected record.
    if meta.get("private") or meta.get("fork") or meta.get("mirror_url"):
        record["exclusion_reasons"].append("Private repository, fork, or mirror")
    if project_type != "software":
        record["exclusion_reasons"].append("Project type is not manually confirmed as software")
    if record["exclusion_reasons"]:
        return record

    snapshots = api.get(base + "/commits", sha=meta["default_branch"], until=cutoff.isoformat(), per_page=1)
    if not snapshots:
        raise ValueError("No default-branch commit exists at or before the cutoff")
    sha = snapshots[0]["sha"]
    record["snapshot_sha"] = sha
    record["reference_branch"] = meta["default_branch"]
    tree = api.get(base + f"/git/trees/{sha}", recursive="1")
    if tree.get("truncated"):
        raise ValueError("Truncated source tree; cannot establish source scope")
    languages = Counter()
    for entry in tree["tree"]:
        if entry["type"] != "blob" or entry.get("mode") not in {"100644", "100755"}:
            continue
        suffix = Path(entry["path"]).suffix.lower()
        for language, extensions in EXTENSIONS.items():
            if suffix in extensions:
                languages[language] += 1
                break
    language = min(languages, key=lambda key: (-languages[key], key), default=None)
    record.update(primary_language=language, source_file_count=sum(languages[k] for k in SUPPORTED))
    print(f"  {repository}: collecting pinned commit history", file=sys.stderr, flush=True)
    commits = list(api.pages(base + "/commits", sha=sha))
    if len({c["sha"] for c in commits}) != len(commits):
        raise ValueError("Duplicate commit records in paginated history; refresh the cache")
    if any(timestamp(c["commit"]["committer"]["date"]) > cutoff for c in commits):
        raise ValueError("Pinned history contains post-cutoff commit timestamps")
    record.update(commit_metrics(commits, cutoff, thresholds), history_complete=True)

    enriched = []
    merged = reviewed = recent_merged = recent_reviewed = 0
    reviewers = set()
    eligible_prs = 0
    unavailable_pr_authors = 0
    seen_prs = set()
    for raw in api.pages(base + "/pulls", state="all", sort="created", direction="asc"):
        if timestamp(raw["created_at"]) > cutoff:
            continue
        eligible_prs += 1
        number = raw["number"]
        if number in seen_prs:
            raise ValueError("Duplicate PR in paginated results; refresh the cache")
        seen_prs.add(number)
        print(f"  {repository}: enriching PR #{number}", file=sys.stderr, flush=True)
        pr = api.get(base + f"/pulls/{number}")
        pr_author = pr.get("user") or {}
        author_known = pr_author.get("id") is not None
        unavailable_pr_authors += not author_known
        reviews = []
        for review in api.pages(base + f"/pulls/{number}/reviews"):
            if review.get("state", "").upper() == "PENDING" or not review.get("submitted_at"):
                continue
            if timestamp(review["submitted_at"]) > cutoff:
                continue
            if (review.get("user") or {}).get("id") is None:
                raise ValueError(f"PR #{number} contains an unidentifiable submitted reviewer")
            reviews.append(review)
        comments = [c for c in api.pages(base + f"/issues/{number}/comments")
                    if timestamp(c["created_at"]) <= cutoff]
        timeline = [e for e in api.pages(base + f"/issues/{number}/timeline")
                    if e.get("created_at") and timestamp(e["created_at"]) <= cutoff]
        merged_at = pr.get("merged_at")
        is_merged = bool(merged_at and timestamp(merged_at) <= cutoff)
        # Only reviews submitted before merge qualify as development review evidence.
        human_reviews = [r for r in reviews if is_merged and author_known and not is_bot(r["user"])
                         and r["user"]["id"] != pr_author["id"]
                         and timestamp(r["submitted_at"]) <= timestamp(merged_at)]
        if is_merged and author_known and not is_bot(pr_author):
            merged += 1
            reviewed += bool(human_reviews)
            reviewers.update(r["user"]["id"] for r in human_reviews)
            if timestamp(merged_at) >= year_before(cutoff):
                recent_merged += 1
                recent_reviewed += bool(human_reviews)
        enriched.append({"number": number, "id": pr["id"], "created_at": pr["created_at"],
                         "author": pr.get("user"), "merged_at": merged_at if is_merged else None,
                         "reviews": reviews, "comments": comments, "timeline_events": timeline})
    record.update(
        merged_pr_count=merged, reviewed_merged_pr_count=reviewed,
        human_reviewer_count=len(reviewers), eligible_pr_count=eligible_prs,
        unavailable_pr_author_count=unavailable_pr_authors,
        successfully_enriched_pr_count=len(enriched), review_intensity=recent_reviewed / recent_merged if recent_merged else None,
        recent_merged_pr_count=recent_merged, recent_reviewed_merged_pr_count=recent_reviewed,
        reviews_collection_status="complete", enrichment_collection_status="complete",
        pagination_complete=True, cutoff_validated=True,
        collected_at=datetime.now(timezone.utc).isoformat(),
    )
    if unavailable_pr_authors:
        record["limitations"].append(
            f"{unavailable_pr_authors} PRs have unavailable authors and are excluded from human merged-PR and independent-review counts.")
    write_json(evidence_path, {"repository": repository, "snapshot_sha": sha,
                              "cutoff_at": cutoff.isoformat(), "prs": enriched})
    record["evidence_path"] = str(evidence_path)
    if language not in SUPPORTED:
        record["exclusion_reasons"].append("Unsupported snapshot primary language")
    for key, minimum in thresholds.items():
        if key != "commits_per_committer" and record[key] < minimum:
            record["exclusion_reasons"].append(f"{key}={record[key]} below minimum {minimum}")
    if record["review_intensity"] is None or record["top_three_commit_share"] is None:
        record["exclusion_reasons"].append("No merged PRs or human commits in the preceding 12 months")
    record["eligible"] = not record["exclusion_reasons"]
    return record


def quantile(values, fraction):
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def select_sample(records, seed, per_stratum):
    eligible = sorted((r for r in records if r["eligible"]), key=lambda r: r["repository"].lower())
    if not eligible:
        return {"boundaries": None, "strata": {}, "warnings": ["No eligible repositories"]}
    lo, hi = [quantile([r["review_intensity"] for r in eligible], p) for p in (1 / 3, 2 / 3)]
    median = quantile([r["top_three_commit_share"] for r in eligible], .5)
    groups = {f"{c}/{v}": [] for c in ("low", "high") for v in ("low", "medium", "high")}
    for record in eligible:
        value = record["review_intensity"]
        review_group = "low" if value <= lo else "medium" if value <= hi else "high"
        concentration = "low" if record["top_three_commit_share"] <= median else "high"
        record.update(review_intensity_group=review_group, commit_concentration_group=concentration)
        groups[f"{concentration}/{review_group}"].append(record)
    rng = random.Random(seed)
    warnings, counts = [], {}
    for group, candidates in groups.items():
        picks = rng.sample(candidates, min(per_stratum, len(candidates)))
        for record in picks:
            record.update(selected=True, selection_reason=f"Seeded random selection in {group}")
        counts[group] = {"eligible": len(candidates), "selected": len(picks)}
        if len(picks) < per_stratum:
            warnings.append(f"{group}: selected {len(picks)} of target {per_stratum}; no automatic replacement")
    return {"boundaries": {"review_tertiles": [lo, hi], "commit_share_median": median},
            "tie_rule": "Equal values stay together in the lower group; groups may be empty.",
            "strata": counts, "warnings": warnings}


def save_report(output, records, cutoff, thresholds, seed, per_stratum, *, complete=True):
    sampling = (select_sample(records, seed, per_stratum) if complete else
                {"boundaries": None, "strata": {}, "warnings": ["Screening is still in progress; no final sample selected"]})
    report = {"schema_version": 1, "cutoff_at": cutoff.isoformat(),
              "screening_complete": complete,
              "sampling_window_start": year_before(cutoff).isoformat(),
              "thresholds": thresholds, "seed": seed, "per_stratum": per_stratum,
              "sampling": sampling, "repositories": records}
    write_json(output / "selection.json", report)
    fields = sorted({key for record in records for key in record})
    with (output / "selection.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in records:
            writer.writerow({key: json.dumps(value) if isinstance(value, (list, dict)) else value
                             for key, value in record.items()})
    (output / "selected_repositories.txt").write_text("".join(
        r["repository"] + "\n" for r in records if r["selected"]))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", action="append", default=[], help="Candidate owner/name; repeatable")
    parser.add_argument("--candidates", type=Path, help="Text file, one owner/name per line; # comments allowed")
    parser.add_argument("--cutoff", required=True, help="Common timezone-aware ISO timestamp")
    parser.add_argument("--output", type=Path, default=Path("results/repo_selection/screening"))
    parser.add_argument("--thresholds", type=Path, help="JSON object overriding default minimums")
    parser.add_argument("--project-types", type=Path, help='JSON mapping owner/name to "software" or an exclusion type')
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--per-stratum", type=int, default=2)
    parser.add_argument("--transport", choices=("rest", "graphql"), default="rest",
                        help="Batched GraphQL PR collection reduces requests; same selection criteria")
    parser.add_argument("--workers", type=int, default=1, help="Concurrent repositories, 1 to 4 (default: 1)")
    args = parser.parse_args(argv)
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    except ImportError:
        pass
    try:
        cutoff = timestamp(args.cutoff)
        if cutoff > datetime.now(timezone.utc):
            raise ValueError("Cutoff must not be in the future")
        if args.per_stratum < 1:
            raise ValueError("--per-stratum must be positive")
        if not 1 <= args.workers <= 4:
            raise ValueError("--workers must be between 1 and 4")
        thresholds = dict(DEFAULT_THRESHOLDS)
        if args.thresholds:
            overrides = json.loads(args.thresholds.read_text())
            if not isinstance(overrides, dict) or set(overrides) - set(thresholds):
                raise ValueError("Thresholds must be an object containing only known threshold names")
            thresholds.update(overrides)
        if any(type(value) is not int or value < 0 for value in thresholds.values()):
            raise ValueError("Thresholds must be nonnegative integers")
        names = list(args.repo)
        if args.candidates:
            names.extend(line.split("#", 1)[0].strip() for line in args.candidates.read_text().splitlines()
                         if line.split("#", 1)[0].strip())
        candidates = {repository_name(name).lower(): repository_name(name) for name in names}
        if not candidates:
            raise ValueError("Provide --repo or --candidates")
        project_types = json.loads(args.project_types.read_text()) if args.project_types else {}
        if not isinstance(project_types, dict) or any(not isinstance(v, str) for v in project_types.values()):
            raise ValueError("Project types must be a JSON object mapping repository names to strings")
        project_types = {repository_name(k).lower(): v for k, v in project_types.items()}
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    args.output.mkdir(parents=True, exist_ok=True)
    # A cutoff-scoped request cache resumes interruptions without mixing cutoffs.
    cache_key = hashlib.sha256(cutoff.isoformat().encode()).hexdigest()[:16]
    client = GitHub
    if args.transport == "graphql":
        from repo_selection.github import GraphQLGitHub
        client = GraphQLGitHub
    records, failed = [], False
    save_report(args.output, records, cutoff, thresholds, args.seed, args.per_stratum, complete=False)

    def screen(key, name):
        api = client(args.output / "cache" / cache_key)
        print(f"Screening {name}", file=sys.stderr, flush=True)
        try:
            record = collect_candidate(api, name, cutoff, thresholds,
                                       args.output / "evidence" / (key.replace("/", "--") + ".json"),
                                       project_types.get(key, "unknown"))
        except (ValueError, OSError, KeyError, TypeError) as exc:
            record = {"repository": name, "cutoff_at": cutoff.isoformat(), "eligible": False,
                      "selected": False, "reviews_collection_status": "failed",
                      "enrichment_collection_status": "failed", "pagination_complete": False,
                      "exclusion_reasons": [f"Collection failed: {exc}"]}
            print(f"  Failed: {exc}", file=sys.stderr)
        record["collection_transport"] = args.transport
        return record

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(screen, key, name) for key, name in sorted(candidates.items())]
        for future in as_completed(futures):
            record = future.result()
            failed |= record["reviews_collection_status"] == "failed"
            records.append(record)
            records.sort(key=lambda item: item["repository"].lower())
            save_report(args.output, records, cutoff, thresholds, args.seed, args.per_stratum, complete=False)
    report = save_report(args.output, records, cutoff, thresholds, args.seed, args.per_stratum)
    print(f"Screened {len(records)}; eligible {sum(r['eligible'] for r in records)}; "
          f"selected {sum(r['selected'] for r in records)}. Reports: {args.output}")
    for warning in report["sampling"]["warnings"]:
        print("Warning: " + warning, file=sys.stderr)
    return int(failed)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'results/repo_selection/cohort_30'
CANDIDATES = [
    'python-attrs/attrs', 'python-attrs/cattrs', 'dateutil/dateutil', 'tkem/cachetools',
    'theskumar/python-dotenv', 'cpburnz/python-pathspec', 'pytest-dev/iniconfig',
    'pallets-eco/blinker', 'pallets/itsdangerous', 'pallets/werkzeug', 'pallets/jinja',
    'pypa/pyproject-hooks', 'pypa/installer', 'pypa/virtualenv', 'pypa/filelock',
    'tox-dev/platformdirs', 'tox-dev/pyproject-api', 'python/typing_extensions',
    'agronholm/exceptiongroup', 'agronholm/anyio', 'python-trio/outcome',
    'python-trio/sniffio', 'python-trio/trio', 'encode/httpcore', 'encode/httpx',
    'urllib3/urllib3', 'psf/requests', 'psf/black', 'pytest-dev/pytest',
    'sqlalchemy/sqlalchemy', 'marshmallow-code/marshmallow', 'jazzband/inflection',
    'getmoto/moto', 'pydantic/pydantic', 'python-poetry/tomlkit', 'pypa/twine',
    'tox-dev/tox', 'davidhalter/parso', 'davidhalter/jedi', 'gristlabs/asttokens',
    'alexmojaki/executing', 'alexmojaki/pure_eval', 'Textualize/rich',
    'AssertJ/assertj-core', 'mockito/mockito', 'junit-team/junit5',
    'checkstyle/checkstyle', 'spotbugs/spotbugs', 'google/error-prone',
    'vavr-io/vavr', 'apache/commons-lang', 'apache/commons-io', 'jhy/jsoup',
    'json-path/JsonPath', 'FasterXML/jackson-core', 'FasterXML/jackson-databind',
    'stleary/JSON-java', 'jOOQ/jOOL', 'qos-ch/slf4j', 'qos-ch/logback',
    'jhalterman/typetools', 'jopt-simple/jopt-simple', 'greenrobot/EventBus',
    'catchorg/Catch2', 'gabime/spdlog', 'nlohmann/json', 'USCiLab/cereal',
    'yhirose/cpp-httplib', 'Tessil/robin-map', 'Tessil/ordered-map',
    'foonathan/memory', 'pybind/pybind11', 'doctest/doctest',
    'martinus/robin-hood-hashing', 'abseil/abseil-cpp', 'BLAKE3-team/BLAKE3',
    'python-jsonschema/jsonschema', 'pydantic/pydantic-settings', 'pydantic/pydantic-extra-types',
    'aio-libs/frozenlist', 'aio-libs/multidict', 'aio-libs/yarl', 'omnilib/aiosqlite',
    'python-semver/python-semver', 'python-babel/babel', 'resilience4j/resilience4j',
    'apache/commons-cli', 'apache/commons-csv', 'apache/commons-text', 'apache/commons-codec',
    'sanic-org/sanic',
]
QUERY = '''query($owner:String!,$name:String!) {
 repository(owner:$owner,name:$name) {
  nameWithOwner description url isPrivate isFork isMirror isArchived createdAt
  primaryLanguage { name }
  defaultBranchRef { name target { ... on Commit { history { totalCount } } } }
  pullRequests { totalCount }
  merged:pullRequests(states:MERGED) { totalCount }
  recent:pullRequests(last:30,states:MERGED,orderBy:{field:CREATED_AT,direction:ASC}) {
   nodes { reviews(first:30) { totalCount nodes { author { login } } } }
  }
 }
 rateLimit { remaining resetAt }
}'''


def discover(output):
    from repo_selection.github import GraphQLGitHub
    api = GraphQLGitHub(output / 'discovery_cache')
    results = {}
    path = output / 'discovery.json'
    if path.exists():
        results = json.loads(path.read_text())
    for name in CANDIDATES:
        if name in results:
            continue
        owner, repo = name.split('/')
        try:
            data = api.graphql(QUERY, {'owner': owner, 'name': repo})
        except ValueError as error:
            if 'Could not resolve to a Repository' not in str(error):
                raise
            data = {'repository': None, 'discovery_error': 'Repository unavailable'}
        results[name] = data
        write_json(path, results)
        item = data.get('repository')
        if item:
            history = ((item.get('defaultBranchRef') or {}).get('target') or {}).get('history', {}).get('totalCount', 0)
            reviews = sum(pr['reviews']['totalCount'] for pr in item['recent']['nodes'])
            print(f"{item['nameWithOwner']}: commits={history}, PRs={item['pullRequests']['totalCount']}, merged={item['merged']['totalCount']}, recent reviews={reviews}; {item['description']}", flush=True)
        else:
            print(name + ': unavailable', flush=True)
    return results


def screen(output, workers, limit):
    discovery = json.loads((output / 'discovery.json').read_text())
    types = json.loads((output / 'project_types.json').read_text())
    path = output / 'screening.json'
    records = json.loads(path.read_text()).get('repositories', []) if path.exists() else []
    existing = {r['repository'].lower() for r in records}
    cutoff = timestamp('2026-12-01T00:00:00+00:00')
    key = hashlib.sha256(cutoff.isoformat().encode()).hexdigest()[:16]
    candidates = {}
    for data in discovery.values():
        item = data.get('repository')
        if not item or item['isPrivate'] or item['isFork'] or item['isMirror']:
            continue
        history = ((item.get('defaultBranchRef') or {}).get('target') or {}).get('history', {}).get('totalCount', 0)
        if history < DEFAULT_THRESHOLDS['commit_count'] or item['merged']['totalCount'] < DEFAULT_THRESHOLDS['merged_pr_count']:
            continue  # Discovery leads cannot meet the existing minimums even now.
        if item['nameWithOwner'].lower() not in existing and types.get(item['nameWithOwner']) == 'software':
            candidates[item['nameWithOwner']] = item
    names = sorted(candidates, key=lambda n: (candidates[n]['pullRequests']['totalCount'], n.lower()))
    if limit:
        names = names[:limit]

    def save():
        write_json(path, {'cutoff_at': cutoff.isoformat(), 'thresholds': DEFAULT_THRESHOLDS,
                         'repositories': sorted(records, key=lambda r: r['repository'].lower())})

    def run(name):
        print(f'Screening {name}', flush=True)
        try:
            from repo_selection.github import GraphQLGitHub
            api = GraphQLGitHub(output / 'screening_cache' / key)
            record = collect_candidate(api, name, cutoff, DEFAULT_THRESHOLDS,
                                       output / 'evidence' / (name.lower().replace('/', '--') + '.json'), types[name])
            record['collection_transport'] = 'graphql'
            return record
        except Exception as error:
            message = str(error)
            for variable in ('GITHUB_TOKEN', 'GH_TOKEN'):
                if secret := os.getenv(variable):
                    message = message.replace(secret, '[redacted]')
            return {'repository': name, 'eligible': False, 'selected': False,
                    'reviews_collection_status': 'failed', 'exclusion_reasons': [message[:1000]]}

    save()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(run, name): name for name in names}
        for job in as_completed(jobs):
            record = job.result()
            records.append(record)
            save()
            print(f"[{record['repository']}] eligible={record['eligible']} {record.get('exclusion_reasons', [])}", flush=True)
    print(f"Screened {len(records)} additional candidates; eligible={sum(r['eligible'] for r in records)}", flush=True)


def freeze(output, target=30, seed=42):
    original = json.loads((ROOT / 'results/repo_selection/2026-12-01/screening/selection.json').read_text())
    additional = json.loads((output / 'screening.json').read_text())['repositories']
    for batch in sorted((output / 'batches').glob('*/screening.json')):
        additional.extend(json.loads(batch.read_text())['repositories'])
    records = {r['repository'].lower(): r for r in original['repositories']}
    records.update({r['repository'].lower(): r for r in additional})
    boundaries = original['sampling']['boundaries']
    low, high = boundaries['review_tertiles']
    concentration = boundaries['commit_share_median']
    original_selected = {r['repository'].lower() for r in original['repositories'] if r.get('selected')}
    groups = {f'{c}/{v}': [] for c in ('low', 'high') for v in ('low', 'medium', 'high')}
    for record in records.values():
        record['selected'] = record['repository'].lower() in original_selected
        if not record.get('eligible'):
            continue
        c = 'low' if record['top_three_commit_share'] <= concentration else 'high'
        v = 'low' if record['review_intensity'] <= low else 'medium' if record['review_intensity'] <= high else 'high'
        record.update(commit_concentration_group=c, review_intensity_group=v)
        groups[f'{c}/{v}'].append(record)
    if target % 6:
        raise ValueError('Balanced cohort size must be divisible by six')
    per_group = target // 6
    counts = {g: len(candidates) for g, candidates in groups.items()}
    write_json(output / 'eligibility_status.json', {'target': target, 'eligible_per_stratum': counts,
               'needed_per_stratum': per_group, 'eligible_total': sum(counts.values())})
    missing = {g: per_group - n for g, n in counts.items() if n < per_group}
    if sum(counts.values()) < target:
        raise ValueError(f'Cannot freeze {target}-repository cohort; additional eligible repositories needed: {target - sum(counts.values())}; stratum gaps: {missing}')
    rng = random.Random(seed)
    warnings = []
    for group, candidates in groups.items():
        already = [r for r in candidates if r['selected']]
        available = sorted((r for r in candidates if not r['selected']), key=lambda r: r['repository'].lower())
        for record in rng.sample(available, min(len(available), per_group - len(already))):
            record.update(selected=True, selection_reason=f'Seeded expansion in frozen {group} stratum; original cohort retained')
    if missing:
        warnings.append(f'Original frozen strata cannot all supply five eligible repositories: {missing}. Eligibility thresholds are unchanged; the fixed target of 30 uses explicitly recorded seeded redistribution.')
    while sum(r['selected'] for r in records.values()) < target:
        available_groups = [g for g, rs in groups.items() if any(not r['selected'] for r in rs)]
        smallest = min(sum(r['selected'] for r in groups[g]) for g in available_groups)
        group = rng.choice(sorted(g for g in available_groups if sum(r['selected'] for r in groups[g]) == smallest))
        choices = sorted((r for r in groups[group] if not r['selected']), key=lambda r: r['repository'].lower())
        record = rng.choice(choices)
        record.update(selected=True, selection_reason=f'Explicit seeded redistribution into {group}; all eligibility criteria passed')
    selection = {**{k: v for k, v in original.items() if k not in ('repositories', 'sampling', 'per_stratum')},
                 'per_stratum': per_group, 'seed': seed, 'repositories': sorted(records.values(), key=lambda r: r['repository'].lower()),
                 'expansion': {'target': target, 'original_repositories_retained': len(original_selected),
                               'stopping_rule': 'Freeze after at least 30 repositories have complete eligibility records; no method scores are used.',
                               'candidate_pool_is_exhaustive': False,
                               'selection_code_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
                 'sampling': {'boundaries': boundaries, 'strata': {g: {'eligible': len(rs), 'selected': sum(r['selected'] for r in rs)} for g, rs in groups.items()},
                              'warnings': warnings, 'rule': 'Retain original 10; target five per original frozen stratum, then explicitly redistribute unfillable quotas with seed 42. No bus-factor scores used.'}}
    projects = [{'name': 'eval-20261201-' + r['repository'].replace('/', '-'),
                 'github_repository': r['repository'], 'cutoff': r['cutoff_at'], 'selected_commit': r['snapshot_sha']}
                for r in selection['repositories'] if r['selected']]
    assert len(projects) == target
    for path, value in ((output / 'selection.json', selection),
                        (ROOT / 'dataset/evaluation_cohorts/cohort_30.json', {'projects': projects})):
        if path.exists() and json.loads(path.read_text()) != value:
            raise ValueError(f'Frozen cohort already exists with different contents: {path}')
        write_json(path, value)
    print(f'Frozen {len(projects)} repositories, including the original 10; strata: {selection["sampling"]["strata"]}', flush=True)


def collect_cohort(output, workers):
    from repo_selection.collection import collect
    selection_path = output / 'selection.json'
    selection = json.loads(selection_path.read_text())
    records = [r for r in selection['repositories'] if r['selected']]
    if len(records) != 30:
        raise ValueError('Collection requires a frozen 30-repository selection')
    # The established collector looks for screening responses in selection.parent/cache.
    if (output / 'screening_cache').exists():
        shutil.copytree(output / 'screening_cache', output / 'cache', dirs_exist_ok=True)
    for cache in (output / 'batches').glob('*/screening_cache'):
        shutil.copytree(cache, output / 'cache', dirs_exist_ok=True)
    report = {'status': 'running', 'selection': str(selection_path), 'repositories': []}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(collect, record, selection_path, output): record for record in records}
        for job in as_completed(futures):
            record = futures[job]
            try:
                result = job.result()
            except Exception as error:
                result = {'repository': record['repository'], 'status': 'failed', 'error_type': type(error).__name__}
                detail = str(error) if isinstance(error, (ValueError, AssertionError)) else type(error).__name__
                for name in ('GITHUB_TOKEN', 'GH_TOKEN'):
                    if value := os.getenv(name):
                        detail = detail.replace(value, '[redacted]')
                result['detail'] = detail[:1000]
                print(f"[{record['repository']}] Collection failed: {detail[:1000]}", flush=True)
            report['repositories'].append(result)
            write_json(output / 'collection.json', report)
    report['status'] = 'complete' if all(r['status'] == 'complete' for r in report['repositories']) else 'completed_with_errors'
    write_json(output / 'collection.json', report)
    if report['status'] != 'complete':
        raise ValueError('Some collection jobs failed; rerun collect to resume cached requests')


def merge_collection_repairs(output):
    current = json.loads((output / 'collection.json').read_text())
    path = output / 'collection_repairs.json'
    if current['status'] == 'running' or not path.exists():
        return current
    repairs = json.loads(path.read_text())
    if repairs['selection_sha256'] != hashlib.sha256((output / 'selection.json').read_bytes()).hexdigest():
        raise ValueError('Collection repairs belong to another selection')
    merged = {r['repository']: r for r in current['repositories']}
    for row in repairs['repositories']:
        if row['status'] == 'complete':
            merged[row['repository']] = row
    current['repositories'] = sorted(merged.values(), key=lambda r: r['repository'].lower())
    current['status'] = 'complete' if len(merged) == 30 and all(r['status'] == 'complete' for r in merged.values()) else 'completed_with_errors'
    write_json(output / 'collection.json', current)
    return current


def repair_collection(output, workers):
    from repo_selection.collection import collect
    selection_path = output / 'selection.json'
    selection = json.loads(selection_path.read_text())
    current = json.loads((output / 'collection.json').read_text())
    failed = {r['repository'] for r in current['repositories'] if r['status'] == 'failed'}
    records = [r for r in selection['repositories'] if r['selected'] and r['repository'] in failed]
    report = {'status': 'running', 'selection_sha256': hashlib.sha256(selection_path.read_bytes()).hexdigest(), 'repositories': []}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(collect, record, selection_path, output): record for record in records}
        for job in as_completed(futures):
            record = futures[job]
            try:
                result = job.result()
            except Exception as error:
                detail = str(error)
                for name in ('GITHUB_TOKEN', 'GH_TOKEN'):
                    if value := os.getenv(name):
                        detail = detail.replace(value, '[redacted]')
                result = {'repository': record['repository'], 'status': 'failed', 'error_type': type(error).__name__, 'detail': detail[:1000]}
            report['repositories'].append(result)
            write_json(output / 'collection_repairs.json', report)
            print(f"[{record['repository']}] Repair {result['status']}", flush=True)
    report['status'] = 'complete' if all(r['status'] == 'complete' for r in report['repositories']) else 'completed_with_errors'
    write_json(output / 'collection_repairs.json', report)
    merge_collection_repairs(output)
    if report['status'] != 'complete':
        raise ValueError('Some repair jobs failed; inspect collection_repairs.json')


def expand_main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', choices=['discover', 'screen', 'freeze', 'collect', 'repair'], default='discover')
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--workers', type=int, default=3)
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--allow-partial', action='store_true', help='Compare only complete exports while collection continues')
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env')
    os.chdir(ROOT)
    args.output.mkdir(parents=True, exist_ok=True)
    if not 1 <= args.workers <= 4:
        parser.error('Workers must be between one and four')
    if args.stage == 'discover':
        discover(args.output)
    elif args.stage == 'screen':
        screen(args.output, args.workers, args.limit)
    elif args.stage == 'freeze':
        freeze(args.output)
    elif args.stage == 'collect':
        collect_cohort(args.output, args.workers)
    elif args.stage == 'repair':
        repair_collection(args.output, args.workers)
