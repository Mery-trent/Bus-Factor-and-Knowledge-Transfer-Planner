"""Historical evidence, native Truck-Factor runs, and maintainer-reference scoring."""

from __future__ import annotations

import argparse
import calendar
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
import csv
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from api.server import bus_factor, weighted_entries
from api.truck_factor import parse_output, tool_fingerprint, write_json
from data_preprocessing.developers import account_bot_status
from data_preprocessing.enrich_prs import reconstruct_pr
from data_preprocessing.project_evidence import build_project_evidence, commit_profile, timestamp
from data_preprocessing.project_evidence import digest as evidence_digest
from data_preprocessing.reviews import normalize_reviews, require_review_coverage
from evaluation.bus_factor.source_compat import current_path
from evaluation.common import REFERENCE_WEIGHT_CONFIGURATIONS as CONFIGURATIONS
from evaluation.common import REFERENCE_WEIGHT_KEYS as KEYS
from evaluation.common import checksum, tree_hashes
from evaluation.identities import git_alias, native_author_groups
from evaluation.reference_sources import API, OUTPUT, ROOT, digest, prepare, read, save, sha
from repo_selection.collection import FORMAT, parse_git_log
from repo_selection.github import ACTOR, COMMENT, PAGE, REVIEW, GraphQLGitHub


# Temporal evidence reconstruction

DAY = timedelta(days=1)


def date(value):
    result = value if isinstance(value, datetime) else timestamp(value)
    if result is None or result.tzinfo is None:
        raise ValueError('Missing or timezone-naive event timestamp')
    return result.astimezone(timezone.utc)


def profile(value):
    """Retain explicit IDs; discard retrospective public email/name/assignees."""
    if not value:
        return {}
    return {k: value[k] for k in ('id', 'username', 'type') if value.get(k) is not None}


def coverage(raw, side, source_hash):
    require_review_coverage(side)
    if raw.get('metadata', {}).get('status') != 'complete' or side.get('status') != 'complete':
        raise ValueError('Raw or enrichment collection is not declared complete')
    if side.get('source_sha256') != source_hash:
        raise ValueError('Enrichment/raw hash mismatch')
    if side.get('snapshot_sha') != raw['metadata'].get('snapshot_sha') or date(side['cutoff']) != date(raw['metadata']['cutoff']):
        raise ValueError('Enrichment/raw snapshot or cutoff mismatch')
    for records in (raw['prs'], side['prs']):
        if len({p['id'] for p in records}) != len(records) or len({p['number'] for p in records}) != len(records):
            raise ValueError('Duplicate PR collection records')
    if {(p['id'], p['number']) for p in raw['prs']} != {(p['id'], p['number']) for p in side['prs']}:
        raise ValueError('PR enrichment population mismatch')
    if side.get('eligible_prs') != len(raw['prs']):
        raise ValueError('PR coverage count mismatch')
    for pr in side['prs']:
        if not isinstance(pr.get('timeline_events'), list):
            raise ValueError('Missing dated PR timeline')
        for review in pr['reviews']:
            date(review['submitted_at'])
    return {'basis': 'complete collection declarations, reconciled PR IDs/counts, source hash, schema-v3 submitted reviews',
            'limitations': 'Surviving API records only; deleted events and historical force-pushed PR versions cannot be recovered.'}


def reconstruct(raw, side, snapshot, reachable, cutoff, *, strict=False):
    """Build production-scoring evidence with all observations bounded by cutoff."""
    cutoff = date(cutoff)
    raw_commits = {c['commit_hash']: c for c in raw['commits']}
    if set(reachable) - raw_commits.keys():
        raise ValueError('Historical reachable commits absent from export')
    commits = []
    for sha in sorted(reachable):
        c = raw_commits[sha]
        if date(c['committer_date']) > cutoff:
            raise ValueError('Reachable commit has post-prediction committer time')
        if date(c['author_date']) > cutoff:
            raise ValueError('Prediction commit clock contradiction: post-date author time')
        commits.append({k: c.get(k) for k in ('commit_hash', 'author_name', 'author_email', 'author_date', 'committer_date')}
                       | {'author_github_id': None if strict else c.get('author_github_id'), 'changes': []})
    parents = {}
    for collection in ('prs', 'issues'):
        kept = []
        for parent in raw.get(collection, []):
            if date(parent['created_at']) > cutoff:
                continue
            comments = [{'id': c.get('id', f'{parent["id"]}:{i}'), 'created_at': c['created_at'],
                         'author': profile(c.get('author'))} for i, c in enumerate(parent.get('comments', []))
                        if date(c['created_at']) <= cutoff]
            kept.append({'id': parent['id'], 'number': parent['number'], 'created_at': parent['created_at'],
                         'created_by': profile(parent.get('created_by')), 'comments': comments,
                         'assignees': [], 'commits': []})
        parents[collection] = kept
    old_side = {p['id']: p for p in side['prs']}
    enriched = []
    for pr in parents['prs']:
        source = old_side[pr['id']]
        item = {'createdAt': pr['created_at'], 'databaseId': source.get('github_pr_id', pr['id']),
                'github_issue_id': source.get('github_issue_id')}
        historical = reconstruct_pr(pr, item, source['timeline_events'], cutoff)
        historical['reviews'] = [{'review_id': r['review_id'], 'submitted_at': r['submitted_at'],
                                  'user': profile(r.get('user'))} for r in source['reviews']
                                 if date(r['submitted_at']) <= cutoff]
        for field in ('closed_by', 'merged_by'):
            historical[field] = profile(historical.get(field))
        enriched.append(historical)
    historical_raw = {'metadata': {'repository': raw['metadata']['repository'], 'snapshot_sha': snapshot,
                                  'cutoff': cutoff.isoformat()}, 'commits': commits, **parents}
    historical_side = {'snapshot_sha': snapshot, 'cutoff': cutoff.isoformat(), 'prs': enriched}
    result = build_project_evidence(historical_raw, historical_side, set(reachable))
    return result


def activity_stream(raw, side, visibility=None):
    """Dated surviving events; no identity fitting or prediction-time inference."""
    events = []
    def add(kind, key, time, actor):
        events.append({'kind': kind, 'id': str(key), 'timestamp': date(time).isoformat(), 'profile': actor or {}})
    for c in raw['commits']:
        # A commit is observable in repository activity at committer time, not a
        # backdated author clock. This distinction is explicit in the protocol.
        observed = max(date(c['committer_date']), date(visibility[c['commit_hash']])) if visibility else date(c['committer_date'])
        add('main_commits', c['commit_hash'], observed, commit_profile(c))
    for collection, kind in (('prs', 'prs_opened'), ('issues', 'issues_opened')):
        for parent in raw.get(collection, []):
            add(kind, parent['id'], parent['created_at'], profile(parent.get('created_by')))
            for i, c in enumerate(parent.get('comments', [])):
                add('pr_comments' if collection == 'prs' else 'issue_comments',
                    c.get('id', f'{parent["id"]}:{i}'), c['created_at'], profile(c.get('author')))
    for pr in side['prs']:
        for event in pr['timeline_events']:
            if event['__typename'] not in ('ClosedEvent', 'MergedEvent', 'ReopenedEvent'):
                continue
            actor = event.get('actor') or {}
            add('timeline_' + event['__typename'], event['id'], event['createdAt'],
                {'id': actor.get('databaseId'), 'username': actor.get('login'), 'type': actor.get('__typename')})
        for review in pr['reviews']:
            add('reviews', review['review_id'], review['submitted_at'], profile(review.get('user')))
    unique = {}
    for e in events:
        key = (e['kind'], e['id'])
        if key in unique and unique[key] != e:
            raise ValueError('Conflicting activity event')
        unique[key] = e
    return sorted(unique.values(), key=lambda e: (e['timestamp'], e['kind'], e['id']))


def fixed_actor(value, identities):
    """Resolve against the frozen registry; never learn from future profiles."""
    value = value or {}
    direct = f'github:{value["id"]}' if value.get('id') is not None else None
    email = identities.resolve({'email': value.get('email')})
    candidates = {a for a in (direct, email) if a in identities.actors}
    if len(candidates) > 1:
        return None, sorted(candidates)
    return (next(iter(candidates)), []) if candidates else (None, [])


def observe_inactivity(events, evidence, t0):
    t0 = date(t0)
    before, after, later, uncertain = defaultdict(list), defaultdict(list), defaultdict(list), set()
    for e in events:
        time = date(e['timestamp'])
        if not t0-180*DAY < time <= t0+180*DAY:
            continue
        actor, ambiguous = fixed_actor(e['profile'], evidence.identities)
        if t0 < time <= t0+90*DAY:
            uncertain.update(ambiguous)
        if actor is None:
            continue
        (before if time <= t0 else after if time <= t0+90*DAY else later)[actor].append(e)
    result = {}
    for actor, info in evidence.identities.actors.items():
        observed = before[actor]
        recent = [e for e in observed if date(e['timestamp']) > t0-30*DAY]
        days = {date(e['timestamp']).date().isoformat() for e in observed}
        eligible = info['is_bot'] is not True and len(observed) >= 3 and len(days) >= 2 and bool(recent)
        result[actor] = {'actor_id': actor, 'eligible': eligible, 'prior_event_count': len(observed),
            'prior_active_days': len(days), 'recent_event_count': len(recent),
            'confirmation_event_ids': [e['kind']+':'+e['id'] for e in after[actor]],
            'confirmation_event_count': len(after[actor]), 'identity_ambiguous': actor in uncertain,
            'inactive': bool(eligible and not after[actor]) if actor not in uncertain else None,
            'returned_after_confirmation': bool(eligible and not after[actor] and later[actor]),
            'first_return_at': min(e['timestamp'] for e in later[actor]) if eligible and not after[actor] and later[actor] else None,
            'is_bot': info['is_bot'], 'unknown_bot_status': info['is_bot'] is None}
    return result


def alert(selection, inactivity):
    if selection.get('status') != 'completed' or selection.get('unresolved_units'):
        return {'status': 'unavailable', 'alert': None, 'reason': 'method_or_identity_unavailable'}
    actors = sorted({a for u in selection['units'] for a in u['actor_ids']})
    if any(a not in inactivity or inactivity[a]['identity_ambiguous'] for a in actors):
        return {'status': 'unavailable', 'alert': None, 'reason': 'selected_identity_unassessable'}
    eligible = [a for a in actors if inactivity[a]['eligible']]
    inactive = [a for a in eligible if inactivity[a]['inactive']]
    return {'status': 'available', 'alert': bool(inactive), 'reason': '',
            'selected_actor_ids': actors,
            'native_unit_count': len(selection['units']), 'selected_actor_count': len(actors),
            'eligible_actor_count': len(eligible), 'ineligible_actor_count': len(actors)-len(eligible),
            'eligible_actor_ids': eligible, 'inactive_actor_ids': inactive,
            'inactive_fraction': len(inactive)/len(eligible) if eligible else None}


def review_trace(raw, side):
    side_by = {p['id']: p for p in side['prs']}
    result = []
    for pr in raw['prs']:
        created = date(pr['created_at'])
        author = (pr.get('created_by') or {}).get('id')
        success, unknown, excluded = [], [], []
        for r in side_by[pr['id']]['reviews']:
            submitted = date(r['submitted_at'])
            if not created <= submitted <= created+14*DAY:
                continue
            reviewer = r.get('user') or {}
            if account_bot_status(reviewer) is True or reviewer.get('id') == author and author is not None:
                excluded.append(r['review_id'])
            elif author is not None and reviewer.get('id') is not None and account_bot_status(reviewer) is False:
                success.append(r['review_id'])
            else:
                unknown.append(r['review_id'])
        merges = [e['createdAt'] for e in side_by[pr['id']]['timeline_events'] if e['__typename'] == 'MergedEvent']
        result.append({'pr_id': pr['id'], 'pr_number': pr['number'], 'created_at': created.isoformat(),
            'review_deadline': (created+14*DAY).isoformat(), 'success': bool(success),
            'uncertain': bool(unknown) and not success, 'qualifying_review_ids': sorted(success),
            'uncertain_review_ids': sorted(unknown), 'excluded_self_bot_review_ids': sorted(excluded),
            'merged_at': min(merges) if merges else None})
    return result


def rate(traces, start, end, observed_until, *, horizon=14, endpoint='review'):
    records = [r for r in traces if start < date(r['created_at']) <= end]
    if end+horizon*DAY > observed_until:
        return {'status': 'unavailable', 'reason': 'incomplete_endpoint_horizon', 'pr_count': len(records)}
    if endpoint == 'review':
        lower = sum(r['success'] for r in records)
        uncertain = sum(r['uncertain'] for r in records)
    else:
        lower = sum(bool(r['merged_at']) and date(r['merged_at']) <= date(r['created_at'])+30*DAY for r in records)
        uncertain = 0
    n = len(records)
    return {'status': 'available', 'reason': '', 'pr_count': n, 'assessable_pr_count': n-uncertain,
            'successes': lower, 'uncertain_pr_count': uncertain,
            'rate_lower': lower/n if n else None, 'rate_upper': (lower+uncertain)/n if n else None,
            'pr_ids': [r['pr_id'] for r in records]}


def endpoint(traces, t0, observed_until, *, minimum=20, threshold=.20, kind='review'):
    t0, observed_until = date(t0), date(observed_until)
    horizon = 14 if kind == 'review' else 30
    before = rate(traces, t0-(90+horizon)*DAY, t0-horizon*DAY, observed_until, horizon=horizon, endpoint=kind)
    after = rate(traces, t0+90*DAY, t0+180*DAY, observed_until, horizon=horizon, endpoint=kind)
    result = {'kind': kind, 'minimum_prs': minimum, 'threshold': threshold, 'baseline': before, 'outcome': after}
    if any(r['status'] != 'available' for r in (before, after)):
        return {**result, 'status': 'unavailable', 'reason': 'incomplete_endpoint_horizon', 'deteriorated': None}
    if any(r['assessable_pr_count'] < minimum for r in (before, after)):
        return {**result, 'status': 'unavailable', 'reason': 'insufficient_pr_opportunities', 'deteriorated': None}
    low, high = before['rate_lower']-after['rate_upper'], before['rate_upper']-after['rate_lower']
    label = True if low >= threshold-1e-12 else False if high < threshold-1e-12 else None
    return {**result, 'status': 'available' if label is not None else 'unavailable',
            'reason': '' if label is not None else 'identity_uncertainty_crosses_threshold',
            'deteriorated': label, 'decline_lower': low, 'decline_upper': high}


# Native Truck-Factor and cached output transport

def command(args, *, cwd=None, timeout=300):
    args = [str(current_path(arg)) if Path(arg).name == 'KnowledgeManifest.java' else arg for arg in args]
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', LC_ALL='C', TERM='xterm',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=timeout)
    if result.returncode:
        raise RuntimeError(f'{args[0]} failed (exit {result.returncode}): {result.stderr[-1500:]}')
    return result


def git_text(checkout, *args):
    return command(['git', '-C', str(checkout), *args]).stdout


def historical_snapshot(checkout, frozen_sha, t0):
    history = git_text(checkout, 'log', '--first-parent', '--format=%H%x09%cI', frozen_sha)
    for line in history.splitlines():
        sha, committed = line.split('\t')
        if date(committed) <= t0:
            reachable = set(git_text(checkout, 'rev-list', sha).splitlines())
            return sha, reachable
    raise ValueError('No reference-branch snapshot before prediction date')


def commit_visibility(checkout, frozen_sha):
    """First-parent integration time; branch commits cannot act before integration."""
    chain = [line.split('\t') for line in git_text(checkout, 'log', '--first-parent', '--format=%H%x09%cI', frozen_sha).splitlines()]
    parents = {fields[0]: fields[1:] for line in git_text(checkout, 'rev-list', '--parents', frozen_sha).splitlines()
               if (fields := line.split())}
    visible = {}
    for sha, committed in reversed(chain):
        stack = [sha]
        while stack:
            current = stack.pop()
            if current in visible:
                continue
            visible[current] = date(committed).isoformat()
            stack.extend(parents[current])
    return visible


def java_executable():
    candidates = [Path(os.environ['JAVA_HOME'])/'bin/java'] if os.getenv('JAVA_HOME') else []
    candidates += [Path('/opt/homebrew/opt/openjdk/bin/java'), Path('/usr/local/opt/openjdk/bin/java')]
    candidates += [Path(shutil.which('java'))] if shutil.which('java') else []
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.resolve())
    raise ValueError('No installed Java runtime available for the offline baseline')


def fingerprint(tool):
    jar = tool/'target/gittruckfactor-1.0.jar'
    if not jar.is_file():
        raise ValueError('Built Truck-Factor JAR unavailable; offline mode cannot build/download it')
    libraries = {str(p.resolve()): checksum(p) for p in sorted((tool/'target/lib').glob('*.jar'))}
    java = java_executable()
    return {'tool': tool_fingerprint(tool), 'jar': checksum(jar), 'libraries': libraries,
            'java_executable': java, 'java_launcher_sha256': checksum(java),
            'configuration': (tool/'config.properties').read_text(),
            'policy': 'unchanged PrunedGreedyTruckFactor; local clone; snapshot mailmap; fixed upstream aliases/filters; Linguist disabled'}


def run_baseline(checkout, repository, snapshot, tool, cache):
    tool, cache = Path(tool).resolve(), Path(cache)
    identity = {'repository': repository, 'snapshot': snapshot, **fingerprint(tool)}
    key = evidence_digest(identity)
    folder = cache/key
    if (folder/'result.json').exists():
        result = read(folder/'result.json')
        if result['identity'] != identity:
            raise ValueError('Historical baseline cache identity mismatch')
        if result['status'] in ('completed', 'failed'):
            for name in ('stdout.txt', 'stderr.txt'):
                if checksum(folder/name) != result['logs'][name]:
                    raise ValueError('Historical baseline cache log changed')
            return result
        # Failed operations remain immutable evidence; a new experiment can retry.
    folder.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    stdout, stderr = '', ''
    try:
        with tempfile.TemporaryDirectory(prefix='repoatlas-historical-tf-') as temp:
            isolated = Path(temp)/'checkout'
            command(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--quiet', '--shared', '--no-checkout',
                     '--', str(Path(checkout).resolve()), str(isolated)])
            command(['git', '-C', str(isolated), '-c', 'core.hooksPath=/dev/null', 'checkout', '--quiet', '--detach', snapshot])
            if git_text(isolated, 'rev-parse', 'HEAD').strip() != snapshot:
                raise ValueError('Isolated baseline snapshot differs')
            command(['bash', '-e', 'commit_log_script.sh', str(isolated)], cwd=tool/'scripts')
            for name in ('commitinfo.log', 'commitfileinfo.log', 'filelist.log'):
                if not (isolated/name).is_file():
                    raise ValueError('Missing baseline extraction file: ' + name)
            java = java_executable()
            execution = command([java, '-Duser.language=en', '-Duser.country=US', '-jar',
                                 str(tool/'target/gittruckfactor-1.0.jar'), str(isolated), repository], cwd=tool)
            stdout, stderr = execution.stdout, execution.stderr
            parsed = parse_output(stdout)
        result = {'status': 'completed', 'identity': identity, **parsed}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        result = {'status': 'failed', 'identity': identity, 'error': str(error)[:1800]}
        stderr += str(error)
    (folder/'stdout.txt').write_text(stdout)
    (folder/'stderr.txt').write_text(stderr)
    result.update(elapsed_seconds=time.monotonic()-started, cache_key=key,
                  logs={n: checksum(folder/n) for n in ('stdout.txt', 'stderr.txt')})
    write_json(folder/'result.json', result)
    return result


def map_selection(baseline, evidence, checkout, snapshot, repository, alias_path):
    if baseline['status'] != 'completed':
        return {'status': 'failed', 'units': [], 'unresolved_units': [], 'reason': baseline.get('error')}
    registry = native_author_groups(str(checkout), snapshot, repository, str(alias_path))
    commits = {c['commit_hash']: c for c in evidence.raw['commits']}
    units, unresolved = [], []
    for developer in baseline['developers']:
        groups = registry.get(git_alias(developer['name']), [])
        if len(groups) != 1:
            unresolved.append({'name': developer['name'], 'reason': 'ambiguous_or_absent_native_group'})
            continue
        group = groups[0]
        members = {evidence.identities.resolve(commit_profile(commits[h])) for h in group['commits'] if h in commits}
        if not members or None in members or not members <= set(evidence.identities.actors):
            unresolved.append({'name': developer['name'], 'reason': 'unresolved_native_group_member'})
            continue
        units.append({'unit_id': 'native:'+evidence_digest(group['commits'])[:24], 'actor_ids': sorted(members),
                      'name': developer['name'], 'native_group': group})
    return {'status': 'completed', 'native_bus_factor': baseline['bus_factor'], 'units': units,
            'unresolved_units': unresolved, 'snapshot': snapshot, 'baseline_cache_key': baseline['cache_key']}


def run_reference_baseline(checkout, repository, snapshot, tool, cache):
    """Preserve original logs and rerun lossy output with explicit UTF-8 stdout.

    This changes console encoding only. Numeric outputs and author file counts
    must agree with the original run; no name is guessed from a question mark.
    """
    cache, tool = Path(cache), Path(tool).resolve()
    original = run_baseline(checkout, repository, snapshot, tool, cache)
    names = [d['name'] for d in original.get('developers', [])]
    stdout = (cache/original['cache_key']/'stdout.txt').read_text()
    lossy = any('?' in n or '\ufffd' in n for n in names)
    lossy |= original['status'] != 'completed' and 'TF authors' in stdout and ('?' in stdout or '\ufffd' in stdout)
    if not lossy:
        return original
    identity = {**original['identity'], 'console_encoding': 'UTF-8', 'original_cache_key': original['cache_key']}
    key = digest(identity)
    destination = cache/key
    path = destination/'result.json'
    if path.exists():
        result=read(path)
        if result['identity']!=identity or any(sha(destination/name)!=expected for name,expected in result['logs'].items()):
            raise ValueError('UTF-8 baseline cache fingerprint differs')
        return result
    destination.mkdir(parents=True,exist_ok=True)
    started=time.monotonic(); out='';err=''
    try:
        with tempfile.TemporaryDirectory(prefix='repoatlas-reference-utf8-') as temp:
            isolated=Path(temp)/'checkout'
            command(['git','-c','core.hooksPath=/dev/null','clone','--quiet','--shared','--no-checkout',
                     '--',str(Path(checkout).resolve()),str(isolated)])
            command(['git','-C',str(isolated),'-c','core.hooksPath=/dev/null','checkout','--quiet','--detach',snapshot])
            if command(['git','-C',str(isolated),'rev-parse','HEAD']).stdout.strip()!=snapshot:
                raise ValueError('UTF-8 baseline snapshot differs')
            command(['bash','-e','commit_log_script.sh',str(isolated)],cwd=tool/'scripts')
            execution=command([java_executable(),'-Duser.language=en','-Duser.country=US',
                               '-Dstdout.encoding=UTF-8','-Dstderr.encoding=UTF-8',
                               '-jar',str(tool/'target/gittruckfactor-1.0.jar'),str(isolated),repository],cwd=tool)
            out,err=execution.stdout,execution.stderr
            parsed=parse_output(out)
            if original['status']=='completed':
                old_counts=[(d['files'],d['file_percentage']) for d in original['developers']]
                new_counts=[(d['files'],d['file_percentage']) for d in parsed['developers']]
                if parsed['bus_factor']!=original['bus_factor'] or new_counts!=old_counts:
                    raise ValueError('Console encoding correction changed native numeric outputs')
            result={'status':'completed','identity':identity,**parsed,
                    'encoding_correction':{'original_cache_key':original['cache_key'],
                      'original_names':names,'utf8_names':[d['name'] for d in parsed['developers']],
                      'native_numeric_outputs_unchanged':original['status']=='completed'}}
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:
        result={'status':'failed','identity':identity,'error':str(error)[:1800]};err+=str(error)
    (destination/'stdout.txt').write_text(out)
    (destination/'stderr.txt').write_text(err)
    result.update(cache_key=key,elapsed_seconds=time.monotonic()-started,
                  logs={name:sha(destination/name) for name in ['stdout.txt','stderr.txt']})
    save(path,result)
    return result


# Historical reference recovery

def git(checkout, *args, timeout=1200):
    result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(checkout), *args],
                            capture_output=True, timeout=timeout,
                            env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
    if result.returncode:
        raise ValueError(f'Git {args[0]} failed: {result.stderr.decode(errors="replace")[-500:]}')
    return result.stdout


def candidates(row):
    """Predeclare all dates from source uncertainty, independently of scores."""
    if row.get('snapshot_provenance') == 'verified' and row.get('original_snapshot_sha') and row.get('assessment_cutoff'):
        return [{'label': 'verified', 'cutoff': row['assessment_cutoff'], 'class': 'primary',
                 'snapshot': row['original_snapshot_sha']}]
    year, month = map(int, row['published_snapshot_month'].split('-'))
    days = calendar.monthrange(year, month)[1]
    result = [{'label': label, 'cutoff': datetime(year, month, day, 23, 59, 59, tzinfo=timezone.utc).isoformat(),
               'class': 'reconstructed'} for label, day in [('month_start', 1), ('month_midpoint', (days+1)//2), ('month_end', days)]]
    legacy = row['local_snapshot']['cutoff']
    if date(legacy) not in {date(c['cutoff']) for c in result}:
        result.append({'label': 'legacy_cutoff', 'cutoff': legacy, 'class': 'reconstructed_legacy'})
    return result


def resolve_project_identity(api, row):
    """A reused namespace can point to a fork created after the benchmark."""
    requested=api.get('/repos/'+row['repository'])
    latest=max(date(r['cutoff']) for r in candidates(row))
    resolved=requested;reason='repository_existed_before_assessment'
    if date(requested['created_at'])>latest:
        ancestor=requested.get('source') or requested.get('parent')
        if not requested.get('fork') or not ancestor:
            raise ValueError('Repository namespace was created after the benchmark; original identity unresolved')
        resolved=api.get('/repos/'+ancestor['full_name'])
        if date(resolved['created_at'])>latest:
            raise ValueError('Fork source also postdates the benchmark')
        reason='later_fork_reused_original_namespace; using_older_source_project'
    fields=('id','full_name','created_at','fork','html_url')
    return {'requested':{k:requested.get(k) for k in fields},
            'resolved':{k:resolved.get(k) for k in fields},
            'canonical_repository':resolved['full_name'],'reason':reason,
            'api_sources':['https://api.github.com/repos/'+row['repository'],
                           'https://api.github.com/repos/'+resolved['full_name']]}


def recovery_actor_profile(actor):
    if not actor:
        return None
    return {'id': actor.get('databaseId',actor.get('id')), 'username': actor.get('login',actor.get('username')),
            'type': actor.get('__typename',actor.get('type'))}


COMMENT_META='id databaseId createdAt'


def legacy_comment_index(row, output):
    source=ROOT/'dataset/output'/(row['name']+'.json')
    destination=Path(output)/'recovery'/row['name']/'legacy_comment_index.json'
    expected=sha(source)
    if destination.exists():
        previous=read(destination)
        if previous['source_sha256']!=expected:raise ValueError('Archived comment source changed')
        return previous
    legacy=read(source)
    index={}
    for parent in [*legacy.get('prs',[]),*legacy.get('issues',[])]:
        for comment in parent.get('comments',[]):
            if comment.get('id') is None:continue
            entry={'created_at':comment['created_at'],'author':recovery_actor_profile(comment.get('author'))}
            key=str(comment['id'])
            if key in index and index[key]!=entry:raise ValueError('Conflicting archived comment identity')
            index[key]=entry
    result={'source_file':str(source),'source_sha256':expected,'comments':index}
    save(destination,result)
    return result


def supplement_comment_authors(api, comments, archived):
    missing=[]
    for comment in comments:
        if 'author' in comment:continue
        prior=archived.get(str(comment['databaseId']))
        if prior:
            if date(prior['created_at'])!=date(comment['createdAt']):
                raise ValueError('Archived/API comment timestamp differs')
            if prior['author'] and prior['author'].get('id') is not None:
                comment['author']=prior['author'];continue
        missing.append(comment)
    if missing:
        query='query($ids:[ID!]!) { nodes(ids:$ids) { ... on IssueComment { id databaseId createdAt author { '+ACTOR+' } } } }'
        for start in range(0,len(missing),100):
            batch=missing[start:start+100]
            nodes=api.graphql(query,{'ids':[c['id'] for c in batch]})['nodes']
            if len(nodes)!=len(batch):raise ValueError('Missing comment author lookup population')
            for original,node in zip(batch,nodes):
                if node is not None and (node['id']!=original['id'] or node['databaseId']!=original['databaseId'] or date(node['createdAt'])!=date(original['createdAt'])):
                    raise ValueError('Comment author lookup identity changed')
                original['author']=node.get('author') if node else None
    return comments


def finalize_comment_authors(api, parents, archived):
    """Batch missing authors across parent boundaries, then drop scratch metadata."""
    comments=[comment for parent in parents for comment in parent['comments']]
    evidence=[comment['_evidence'] for comment in comments]
    supplement_comment_authors(api,evidence,archived)
    for comment in comments:
        original=comment.pop('_evidence')
        comment['author']=recovery_actor_profile(original.get('author'))


TIMELINE = '''__typename ... on ClosedEvent { id createdAt actor { ACTOR } }
 ... on ReopenedEvent { id createdAt actor { ACTOR } }
 ... on MergedEvent { id createdAt actor { ACTOR } }'''.replace('ACTOR', ACTOR)


class RecoveryAPI(GraphQLGitHub):
    request_lock = threading.Lock()
    last_request = 0.0
    cooldown_until = 0.0

    def graphql(self, query, variables):
        import hashlib
        import json
        body = json.dumps({'query': query, 'variables': variables}, sort_keys=True).encode()
        cached = self.cache/('graphql-'+hashlib.sha256(body).hexdigest()+'.json')
        # Retain already completed larger pages; smaller uncached pages reduce
        # secondary CPU throttling without discarding or truncating any items.
        if not cached.exists() and ('pullRequests(first:30' in query or 'issues(first:30' in query):
            smaller = query.replace('first:30,after:$after', 'first:10,after:$after')
            smaller_body=json.dumps({'query':smaller,'variables':variables},sort_keys=True).encode()
            smaller_path=self.cache/('graphql-'+hashlib.sha256(smaller_body).hexdigest()+'.json')
            if smaller_path.exists():
                query,body,cached=smaller,smaller_body,smaller_path
        if not cached.exists():
            # Counts need dated IDs/actors, not discussion/review text or URLs.
            # Check old cache forms first so earlier successful pages stay usable.
            stripped = re.sub(r'\b(body|authorAssociation|url)\b', '', query).replace('commit { oid }', '')
            stripped_body=json.dumps({'query':stripped,'variables':variables},sort_keys=True).encode()
            stripped_path=self.cache/('graphql-'+hashlib.sha256(stripped_body).hexdigest()+'.json')
            if stripped_path.exists():
                query,body,cached=stripped,stripped_body,stripped_path
            else:
                query=query.replace(COMMENT,COMMENT_META)
                query=re.sub(r'\b(body|authorAssociation|url)\b','',query).replace('commit { oid }','')
                body=json.dumps({'query':query,'variables':variables},sort_keys=True).encode()
                cached=self.cache/('graphql-'+hashlib.sha256(body).hexdigest()+'.json')
        if cached.exists():
            return read(cached)
        token=os.getenv('GITHUB_TOKEN') or os.getenv('GH_TOKEN')
        if not token:
            raise ValueError('GraphQL recovery requires GITHUB_TOKEN or GH_TOKEN')
        headers={'Authorization':'Bearer '+token,'Content-Type':'application/json','User-Agent':'RepoAtlas-Reference-Evaluation'}
        interval=.3 if 'history(first:100' in query else 1.0
        for attempt in range(4):
            with self.request_lock:
                now=time.monotonic()
                scheduled=max(now,RecoveryAPI.last_request,RecoveryAPI.cooldown_until)
                RecoveryAPI.last_request=scheduled+interval
            while True:
                with self.request_lock:
                    now=time.monotonic()
                    if RecoveryAPI.cooldown_until>scheduled:
                        scheduled=max(RecoveryAPI.cooldown_until,RecoveryAPI.last_request,now)
                        RecoveryAPI.last_request=scheduled+interval
                    delay=scheduled-now
                if delay<=0:break
                time.sleep(min(60,delay))
            try:
                with urlopen(Request('https://api.github.com/graphql',data=body,headers=headers),timeout=60) as response:
                    payload=json.load(response)
            except HTTPError as error:
                try: message=json.load(error).get('message','')
                except (ValueError,AttributeError): message=''
                retryable=error.code in (429,500,502,503,504) or error.code==403 and ('limit' in message.lower() or error.headers.get('Retry-After'))
                if not retryable or attempt==3:
                    raise ValueError(f'GitHub GraphQL HTTP {error.code}: {message[:350]}; cached recovery can resume') from None
                delay=max(60,float(error.headers.get('Retry-After','60')))*(attempt+1) if error.code in (403,429) else 2**(attempt+1)
                if error.headers.get('X-RateLimit-Remaining')=='0':
                    delay=max(delay,float(error.headers.get('X-RateLimit-Reset','0'))-time.time()+2)
                with self.request_lock:
                    RecoveryAPI.cooldown_until=max(RecoveryAPI.cooldown_until,time.monotonic()+delay)
                print(f'GitHub HTTP {error.code}: {message[:180]}; all recovery workers back off {delay:.0f}s',flush=True)
                continue
            except (URLError,TimeoutError):
                if attempt==3:raise ValueError('GitHub GraphQL connection unavailable; cached recovery can resume') from None
                time.sleep(2**(attempt+1));continue
            if payload.get('errors') or not isinstance(payload.get('data'),dict):
                message='; '.join(e.get('message','') for e in payload.get('errors',[]))
                raise ValueError('Incomplete GraphQL evidence: '+message[:600])
            save(cached,payload['data'])
            return payload['data']

    def get(self, path, **params):
        if not params and re.fullmatch(r'/repos/[^/]+/[^/]+',path):
            previous=self.cache.parent.parent/'source_cache'/(digest('https://api.github.com'+path)+'.json')
            if previous.exists():return read(previous)
        return API(self.cache).get(path, **params)

    def connection(self, repository, kind, number, field, selection, initial, arguments=''):
        nodes, page, seen = list(initial['nodes']), initial['pageInfo'], set()
        # GitHub timeline totalCount includes types excluded by itemTypes.
        # For filtered timelines pageInfo plus unique event IDs is the coverage gate.
        expected = None if field == 'timelineItems' else initial.get('totalCount')
        while page['hasNextPage']:
            cursor = page['endCursor']
            if not cursor or cursor in seen:
                raise ValueError('Connection cursor did not advance')
            seen.add(cursor)
            query = '''query($owner:String!,$repo:String!,$number:Int!,$after:String) {
              repository(owner:$owner,name:$repo) { item:KIND(number:$number) {
                FIELD(first:100,after:$after ARGUMENTS) { totalCount nodes { SELECTION } PAGE }
              } } }'''.replace('KIND', kind).replace('FIELD', field).replace('ARGUMENTS', arguments).replace('SELECTION', selection).replace('PAGE', PAGE)
            owner, repo = repository.split('/')
            data = self.graphql(query, dict(owner=owner, repo=repo, number=number, after=cursor))
            batch = data['repository']['item'][field]
            nodes.extend(batch['nodes']); page = batch['pageInfo']
        if any(n is None for n in nodes) or (expected is not None and len(nodes) != expected):
            raise ValueError(f'Incomplete {kind} #{number} {field}')
        identifiers = [n.get('databaseId', n.get('id')) for n in nodes]
        if len(set(identifiers)) != len(identifiers) or any(i is None for i in identifiers):
            raise ValueError(f'Duplicate/missing {field} identity')
        return nodes

    def historical_items(self, repository, kind, cutoff):
        is_pr = kind == 'pullRequest'
        collection = 'pullRequests' if is_pr else 'issues'
        extra = ('''reviews(first:100) { totalCount nodes { REVIEW } PAGE }
           timelineItems(first:100,itemTypes:[CLOSED_EVENT,REOPENED_EVENT,MERGED_EVENT]) {
             totalCount nodes { TIMELINE } PAGE }''' if is_pr else '')
        query = '''query($owner:String!,$repo:String!,$after:String) {
          repository(owner:$owner,name:$repo) {
            COLLECTION(first:30,after:$after,orderBy:{field:CREATED_AT,direction:ASC}) {
              totalCount PAGE nodes { databaseId number createdAt author { ACTOR }
                comments(first:100) { totalCount nodes { COMMENT } PAGE } EXTRA
              } } } }'''.replace('COLLECTION', collection).replace('EXTRA', extra).replace('REVIEW', REVIEW).replace('TIMELINE', TIMELINE).replace('COMMENT', COMMENT).replace('ACTOR', ACTOR).replace('PAGE', PAGE)
        owner, repo = repository.split('/')
        cursor, seen, ids, last = None, set(), set(), None
        while True:
            data = self.graphql(query, dict(owner=owner, repo=repo, after=cursor))
            batch = data['repository'][collection]
            for item in batch['nodes']:
                if item is None or item['databaseId'] in ids:
                    raise ValueError('Duplicate/unavailable historical item')
                created = date(item['createdAt'])
                if last and created < last:
                    raise ValueError('Historical item creation order changed')
                last = created
                if created > cutoff:
                    return  # Ordered first post-cutoff record proves temporal pagination boundary.
                ids.add(item['databaseId'])
                yield item
            page = batch['pageInfo']
            if not page['hasNextPage']:
                if len(ids) != batch['totalCount']:
                    raise ValueError('Historical item totalCount mismatch')
                return
            cursor = page['endCursor']
            if not cursor or cursor in seen:
                raise ValueError('Historical item pagination did not advance')
            seen.add(cursor)

    def commit_ids(self, repository, snapshot, expected):
        query = '''query($owner:String!,$repo:String!,$oid:GitObjectID!,$after:String) {
          repository(owner:$owner,name:$repo) { object(oid:$oid) { ... on Commit {
            history(first:100,after:$after) { totalCount PAGE nodes {
              oid author { user { databaseId login } } } }
          } } } }'''.replace('PAGE', PAGE)
        owner, repo = repository.split('/')
        cursor, seen, result = None, set(), {}
        while True:
            data = self.graphql(query, dict(owner=owner, repo=repo, oid=snapshot, after=cursor))
            batch = data['repository']['object']['history']
            for node in batch['nodes']:
                if node is None or node['oid'] in result:
                    raise ValueError('Duplicate/missing API commit')
                result[node['oid']] = ((node.get('author') or {}).get('user') or {}).get('databaseId')
            if len(result) % 5000 == 0:
                print(repository, 'verified API commits', len(result), '/', len(expected), flush=True)
            page = batch['pageInfo']
            if not page['hasNextPage']:
                if set(result) != set(expected) or len(result) != batch['totalCount']:
                    raise ValueError('API commit history differs from full Git reachability')
                return result
            cursor = page['endCursor']
            if not cursor or cursor in seen:
                raise ValueError('Commit pagination did not advance')
            seen.add(cursor)


def recover_one(row, output):
    output = Path(output)
    destination = output/'recovery'/row['name']
    api = RecoveryAPI(output/'api_cache'/row['name'])
    identity=resolve_project_identity(api,row)
    save(output/'repository_identities'/(row['name']+'.json'),identity)
    complete = destination/'bundle.json'
    if complete.exists():
        old = read(complete)
        declared = lambda runs: [(r['label'], r['cutoff'], r['class']) for r in runs]
        requested=candidates(row)
        snapshots_match=all(not new.get('snapshot') or new['snapshot']==prior['snapshot'] for new,prior in zip(requested,old['runs']))
        if old['repository']==identity['canonical_repository'] and declared(old['runs']) == declared(requested) and snapshots_match and (Path(old['checkout'])/'.git').is_dir() and all(sha(path) == value for path, value in old['files'].items()):
            return old
        raise ValueError('Recovered bundle identity or input hash changed')
    repository = identity['canonical_repository']
    checkout = output/'checkouts'/row['name']
    checkout.parent.mkdir(parents=True, exist_ok=True)
    if not (checkout/'.git').is_dir():
        print(row['name'], 'cloning Git history', flush=True)
        result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--quiet', '--single-branch',
                                 '--no-checkout', '--', 'https://github.com/'+repository+'.git', str(checkout)],
                                capture_output=True, timeout=1200,
                                env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
        if result.returncode:
            raise ValueError('Public Git clone failed: '+result.stderr.decode(errors='replace')[-400:])
    if git(checkout, 'rev-parse', '--is-shallow-repository').strip() != b'false':
        raise ValueError('Incomplete/shallow Git history')
    branch = git(checkout, 'symbolic-ref', 'refs/remotes/origin/HEAD').decode().strip()
    runs = candidates(row)
    for run in runs:
        run['snapshot'] = run.get('snapshot') or git(checkout, 'rev-list', '-1', '--first-parent', '--before='+run['cutoff'], branch).decode().strip()
        if not run['snapshot']:
            raise ValueError('No historical snapshot before '+run['cutoff'])
    latest = max(runs, key=lambda r: date(r['cutoff']))
    snapshot, cutoff = latest['snapshot'], date(latest['cutoff'])
    print(row['name'], 'recovering dated activity through', cutoff.date(), flush=True)
    archived=legacy_comment_index(row,output)
    commits = parse_git_log(git(checkout, 'log', snapshot, '--format='+FORMAT))
    reachable = set(git(checkout, 'rev-list', snapshot).decode().splitlines())
    if set(commits) != reachable:
        raise ValueError('Git metadata differs from snapshot reachability')
    accounts = api.commit_ids(repository, snapshot, reachable)
    for oid, commit in commits.items():
        commit['author_github_id'] = accounts[oid]
    prs, issues, enriched = [], [], []
    for kind in ('pullRequest', 'issue'):
        for index, item in enumerate(api.historical_items(repository, kind, cutoff), 1):
            number = item['number']
            comments = api.connection(repository, kind, number, 'comments', COMMENT, item['comments'])
            comments=[c for c in comments if date(c['createdAt'])<=cutoff]
            parent = {'id': item['databaseId'], 'number': number, 'created_at': item['createdAt'],
                      'created_by': recovery_actor_profile(item['author']), 'commits': [], 'assignees': [],
                      'comments': [{'id': c['databaseId'], 'created_at': c['createdAt'],
                                    '_evidence':{k:c[k] for k in ['id','databaseId','createdAt','author'] if k in c}}
                                   for c in comments if date(c['createdAt']) <= cutoff]}
            if kind == 'pullRequest':
                timeline = api.connection(repository, kind, number, 'timelineItems', TIMELINE,
                    item['timelineItems'], ',itemTypes:[CLOSED_EVENT,REOPENED_EVENT,MERGED_EVENT]')
                reviews = api.connection(repository, kind, number, 'reviews', REVIEW, item['reviews'])
                reviews = [{'id': r['databaseId'], 'state': r['state'], 'submitted_at': r['submittedAt'],
                            'user': recovery_actor_profile(r['author'])} for r in reviews]
                entry = reconstruct_pr(parent, {'createdAt': item['createdAt'], 'databaseId': item['databaseId'],
                                               'github_issue_id': None}, timeline, cutoff)
                entry['reviews'] = normalize_reviews(reviews, cutoff)
                enriched.append(entry); prs.append(parent)
            else:
                issues.append(parent)
            if index % 200 == 0:
                print(row['name'], kind, index, flush=True)
    print(row['name'],'reconciling comment author identities',flush=True)
    finalize_comment_authors(api,[*prs,*issues],archived['comments'])
    raw = {'metadata': {'status': 'complete', 'schema_version': 1, 'repository': repository,
                       'snapshot_sha': snapshot, 'cutoff': cutoff.isoformat(),
                       'coverage_notes': ['Surviving API records only; account associations are retrospective.',
                          'Archived comment authors reused only after matching API comment IDs and creation timestamps.',
                          'Historical ordered pagination stopped at first item after cutoff or verified totalCount.',
                          'No PR-only commit identity hints, public profile email/name, or assignee attribution.']},
           'commits': list(commits.values()), 'prs': prs, 'issues': issues}
    raw_path, side_path = destination/'raw.json', destination/'enrichment.json'
    save(raw_path, raw)
    side = {'schema_version': 3, 'status': 'complete', 'reviews_collected': True,
            'snapshot_sha': snapshot, 'cutoff': cutoff.isoformat(), 'source_sha256': sha(raw_path),
            'eligible_prs': len(prs), 'eligible_issues': len(issues), 'prs': enriched}
    save(side_path, side)
    provenance = coverage(raw, side, sha(raw_path))
    result = {'name': row['name'], 'repository': repository, 'status': 'complete',
              'reference_row_hash': digest(row), 'checkout': str(checkout), 'reference_branch': branch,
              'repository_identity':identity,
              'raw_path': str(raw_path), 'side_path': str(side_path), 'runs': runs,
              'files': {str(p): sha(p) for p in (raw_path, side_path)}, 'coverage': provenance,
              'archived_comment_source':{archived['source_file']:archived['source_sha256']},
              'commits': len(commits), 'prs': len(prs), 'issues': len(issues)}
    save(complete, result)
    return result


def recover(output=OUTPUT, repos=None, workers=2):
    output = Path(output)
    manifest = prepare(output)
    rows = [r for r in manifest['repositories'] if not repos or r['name'] in repos]
    if repos and set(repos) - {r['name'] for r in rows}:
        raise ValueError('Unknown repository filter')
    ledger_path = output/'recovery_ledger.json'
    ledger = read(ledger_path) if ledger_path.exists() else {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(recover_one, row, output): row for row in rows}
        for job in as_completed(jobs):
            row = jobs[job]
            try:
                result = job.result()
            except Exception as error:
                result = {'name': row['name'], 'status': 'blocked', 'error': str(error)[:1200]}
                for field in ('GITHUB_TOKEN', 'GH_TOKEN'):
                    if os.getenv(field):
                        result['error'] = result['error'].replace(os.getenv(field), '[redacted]')
            ledger[row['name']] = result
            save(ledger_path, ledger)
            print(row['name'], result['status'], result.get('error', ''), flush=True)
    return ledger


def recovery_main():
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--repo', action='append')
    parser.add_argument('--workers', type=int, choices=range(1, 5), default=2)
    args = parser.parse_args()
    recover(args.output.resolve(), args.repo, args.workers)


# Reference scoring, reports, and integrity checks

TOOL = ROOT/'Truck-Factor/gittruckfactor'
SETTINGS = {'primary_method': 'default', 'p': .5, 'seed': 3060, 'bootstrap_replicates': 2000,
            'primary_metric': 'macro_developer_f1', 'representative_reconstruction': 'month_midpoint',
            'numeric_reference': 'publication_table_2', 'developer_reference': 'verified_source_extraction',
            'identity': 'source-backed account IDs and exact source names; no fuzzy matching',
            'date_sensitivity': ['month_start', 'month_midpoint', 'month_end', 'legacy_cutoff'],
            'configurations': CONFIGURATIONS}
CODE = (
    'evaluation/bus_factor/reference.py', 'evaluation/bus_factor/reference_decisions.json',
    'evaluation/common.py', 'evaluation/reference_sources.py',
)


def write_csv(path, rows, fields):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                         for k, v in row.items() if k in fields} for row in rows)


def set_metrics(predicted, reference):
    predicted, reference = set(predicted), set(reference)
    if not reference:
        raise ValueError('Missing/empty critical-developer reference is unavailable, not a zero-label task')
    tp, fp, fn = len(predicted & reference), len(predicted-reference), len(reference-predicted)
    return {'tp': tp, 'fp': fp, 'fn': fn, 'precision': tp/len(predicted) if predicted else 0.,
            'recall': tp/len(reference), 'f1': 2*tp/(2*tp+fp+fn),
            'exact_set': predicted == reference,
            'true_positives': sorted(predicted & reference), 'false_positives': sorted(predicted-reference),
            'false_negatives': sorted(reference-predicted)}


def resolve_reference(row, evidence):
    """Resolve labels without inspecting predictions. Unobserved known people remain FN."""
    if row['developer_status'] != 'verified_source_extraction' or not row['reference_people']:
        return {'eligible': False, 'reason': row['developer_status'], 'people': []}
    by_name = defaultdict(set)
    for c in evidence.raw['commits']:
        actor = evidence.identities.resolve({'id': c.get('author_github_id'), 'email': c.get('author_email')})
        if actor and c.get('author_name'):
            by_name[git_alias(c['author_name']).strip()].add(actor)
    for actor, profile in evidence.identities.actors.items():
        for field in ('name', 'username'):
            if profile.get(field):
                by_name[git_alias(profile[field]).strip()].add(actor)
    people, alias_map, ambiguous = [], {}, []
    for person in row['reference_people']:
        if person.get('github_id') is not None:
            identifier = 'github:'+str(person['github_id'])
            matches = {identifier} if identifier in evidence.identities.actors else set()
        else:
            matches = set().union(*(by_name[git_alias(n).strip()] for n in person['aliases']))
            identifier = next(iter(matches)) if len(matches) == 1 else 'reference:'+digest(person['name'])[:20]
            if len(matches) > 1:
                ambiguous.append({'name': person['name'], 'candidates': sorted(matches)})
            elif not matches:
                ambiguous.append({'name':person['name'],'reason':'name_only_reference_identity_not_linked'})
        for actor in matches:
            if actor in alias_map and alias_map[actor] != identifier:
                ambiguous.append({'actor': actor, 'reason': 'overlapping_reference_people'})
            alias_map[actor] = identifier
        people.append({**person, 'person_id': identifier, 'observed': bool(matches)})
    if len({p['person_id'] for p in people}) != len(people):
        ambiguous.append({'reason': 'duplicate_reference_person'})
    return {'eligible': not ambiguous, 'reason': 'ambiguous_reference_identity' if ambiguous else None,
            'people': people, 'actor_to_person': alias_map, 'ambiguities': ambiguous}


def selection_metrics(selection, reference, numeric_label):
    result = {'native_bus_factor': selection['native_bus_factor'],
              'numeric_error': selection['native_bus_factor']-numeric_label,
              'numeric_absolute_error': abs(selection['native_bus_factor']-numeric_label),
              'numeric_exact': selection['native_bus_factor'] == numeric_label}
    actors = set().union(*(set(u['actor_ids']) for u in selection['units'])) if selection['units'] else set()
    people = {reference.get('actor_to_person', {}).get(a, a) for a in actors}
    unverified_emails = sorted(a for a in actors if a.startswith('email:') and a not in reference.get('actor_to_person', {}))
    result.update(selected_actor_ids=sorted(actors), selected_person_ids=sorted(people),
                  selected_identity_count=len(people), selected_person_count=len(people) if not unverified_emails and not selection['unresolved_units'] else None,
                  unresolved=selection['unresolved_units'], unresolved_email_identities=unverified_emails)
    result['person_count_absolute_error'] = abs(len(people)-numeric_label) if result['selected_person_count'] is not None else None
    if not reference['eligible']:
        result.update(developer_eligible=False, developer_reason=reference['reason'])
    elif selection['unresolved_units'] or unverified_emails:
        result.update(developer_eligible=False, developer_reason='unresolved_predicted_native_group' if selection['unresolved_units'] else 'unverified_selected_email_identity')
        # Bounds keep uncertainty visible; they are never substituted for the primary point score.
        truth = {p['person_id'] for p in reference['people']}
        known_people = people-set(unverified_emails)
        known = set_metrics(known_people, truth)
        m = len(selection['unresolved_units'])
        result['developer_bounds'] = {'known_resolved_metrics': known,
            'f1_lower': 0., 'f1_upper': 2*len(truth)/(2*len(truth)+len(known_people-truth)),
            'unresolved_native_groups': m,
            'unverified_email_identities': unverified_emails,
            'note': 'Conservative bounds: native groups can contain several people; no assumed one-person cap.'}
    else:
        result.update(developer_eligible=True, **set_metrics(people, {p['person_id'] for p in reference['people']}))
    return result


def freeze(output=OUTPUT):
    output = Path(output)
    manifest_path = output/'reference_manifest.json'
    manifest = read(manifest_path)
    if 'decisions_sha256' not in manifest:
        raise ValueError('Verify original source labels before freezing references')
    record = {'protocol': 'maintainer-reference-comparison-v1', 'settings': SETTINGS,
              'reference_sha256': sha(manifest_path), 'decisions_sha256': sha(ROOT/'evaluation/reference_decisions.json'),
              'reference_sources': {r['source_file']: r['source_sha256'] for r in manifest['repositories'] if r.get('source_file')},
              'tool': fingerprint(TOOL), 'model_calls': 0}
    record = json.loads(json.dumps(record))
    path = output/'protocol.json'
    if path.exists():
        if read(path) != record:
            raise ValueError('Frozen reference/protocol changed; create a new experiment')
    else:
        save(path, record)
    return manifest, record


def execute(row, bundle, run, output):
    raw, side = read(bundle['raw_path']), read(bundle['side_path'])
    coverage(raw, side, sha(bundle['raw_path']))
    for path, expected in bundle['files'].items():
        if sha(path) != expected:
            raise ValueError('Recovered input fingerprint changed')
    checkout = Path(bundle['checkout'])
    reachable = set(git(checkout, 'rev-list', run['snapshot']).decode().splitlines())
    evidence = reconstruct(raw, side, run['snapshot'], reachable, run['cutoff'])
    reference = resolve_reference(row, evidence)
    baseline = run_reference_baseline(checkout, row['repository'], run['snapshot'], TOOL, output/'baseline_cache')
    selection = map_selection(baseline, evidence, checkout, run['snapshot'], row['repository'], TOOL/'repo_info/alias.txt')
    if selection['status'] != 'completed':
        raise ValueError('Truck-Factor failed: '+selection.get('reason', 'unavailable'))
    selections = {'truck_factor': selection}
    counts = evidence.counts()
    if not counts:
        raise ValueError('No attributable production activity')
    for method, weights in CONFIGURATIONS.items():
        native = bus_factor(weighted_entries(counts, dict(zip(KEYS, weights))), .5)
        selections[method] = {'native_bus_factor': native['bus_factor'], 'unresolved_units': [],
            'units': [{'unit_id': p['actor_id'], 'actor_ids': [p['actor_id']]} for p in native['developers']],
            'developers': native['developers']}
    metrics = {m: selection_metrics(s, reference, row['numeric_label']) for m, s in selections.items()}
    return {'name': row['name'], 'repository': bundle['repository'], 'baseline_repository_alias': row['repository'],
            'status': 'complete', 'run': run, 'elicitation': row['elicitation'],
            'numeric_label': row['numeric_label'], 'reference': reference,
            'evidence_provenance': evidence.provenance, 'actors': evidence.identities.actors,
            'diagnostics': evidence.diagnostics, 'selections': selections, 'metrics': metrics,
            'baseline_encoding_correction':baseline.get('encoding_correction'),
            'source_files': {**bundle['files'],str(output/'repository_identities'/(row['name']+'.json')):sha(output/'repository_identities'/(row['name']+'.json'))},
            'baseline_cache_key': baseline['cache_key']}


def mean(values):
    return math.fsum(values)/len(values) if values else None


def f1_interval(metric):
    if metric['developer_eligible']:
        return metric['f1'], metric['f1']
    if 'developer_bounds' in metric:
        bounds = metric['developer_bounds']
        return bounds['f1_lower'], bounds['f1_upper']
    return None


def paired_summary(records, method, *, classification, label=None, elicitation=None):
    cases = [r for r in records if r['status'] == 'complete' and r['run']['class'] == classification
             and (label is None or r['run']['label'] == label)
             and (elicitation is None or r['elicitation'] == elicitation)]
    cases.sort(key=lambda r:r['name'])
    # Each stratum contains one date per repository. Never bootstrap sensitivity dates as new repos.
    if len({r['name'] for r in cases}) != len(cases):
        raise ValueError('Summary must choose one sensitivity date per repository')
    paired = [r for r in cases if all(r['metrics'][m]['developer_eligible'] for m in (method, 'truck_factor'))]
    deltas = [r['metrics'][method]['f1']-r['metrics']['truck_factor']['f1'] for r in paired]
    intervals = []
    for record in cases:
        a,b=f1_interval(record['metrics'][method]),f1_interval(record['metrics']['truck_factor'])
        if a is not None and b is not None:
            intervals.append((a[0]-b[1],a[1]-b[0]))
    ci = None
    if len(deltas) >= 2:
        rng = random.Random(3060)
        samples = sorted(mean(rng.choices(deltas, k=len(deltas))) for _ in range(2000))
        ci = [samples[49], samples[1949]]
    return {'method': method, 'class': classification, 'date_label': label, 'elicitation': elicitation or 'all',
            'numeric_paired_repositories': len(cases), 'developer_paired_repositories': len(paired),
            'repoatlas_macro_f1': mean([r['metrics'][method]['f1'] for r in paired]),
            'truck_factor_macro_f1': mean([r['metrics']['truck_factor']['f1'] for r in paired]),
            'macro_f1_delta': mean(deltas), 'paired_bootstrap_95ci': ci,
            'wins': sum(d > 1e-12 for d in deltas), 'ties': sum(abs(d) <= 1e-12 for d in deltas),
            'losses': sum(d < -1e-12 for d in deltas),
            'bounded_developer_repositories':len(intervals),
            'macro_f1_difference_bounds':[mean([v[0] for v in intervals]),mean([v[1] for v in intervals])],
            'repoatlas_wins_established_by_bounds':sum(v[0]>1e-12 for v in intervals),
            'truck_factor_wins_established_by_bounds':sum(v[1]<-1e-12 for v in intervals),
            'exact_ties_established_by_bounds':sum(abs(v[0])<=1e-12 and abs(v[1])<=1e-12 for v in intervals),
            'inconclusive_by_bounds':sum(not(v[0]>1e-12 or v[1]<-1e-12 or abs(v[0])<=1e-12 and abs(v[1])<=1e-12) for v in intervals),
            'repoatlas_mae': mean([r['metrics'][method]['numeric_absolute_error'] for r in cases]),
            'truck_factor_mae': mean([r['metrics']['truck_factor']['numeric_absolute_error'] for r in cases]),
            'repoatlas_numeric_exact_rate': mean([r['metrics'][method]['numeric_exact'] for r in cases]),
            'truck_factor_numeric_exact_rate': mean([r['metrics']['truck_factor']['numeric_exact'] for r in cases]),
            'developer_repositories': [r['name'] for r in paired],
            'warning': 'Descriptive estimates; degenerate intervals do not prove equivalence. Survey labels are subjective.'}


def summarize(records):
    result = []
    for method in CONFIGURATIONS:
        for elicitation in (None, 'independent', 'baseline_prompted'):
            result.append(paired_summary(records, method, classification='primary', elicitation=elicitation))
            for label in ('month_start', 'month_midpoint', 'month_end', 'legacy_cutoff'):
                result.append(paired_summary(records, method, classification='reconstructed_legacy' if label == 'legacy_cutoff' else 'reconstructed',
                                            label=label, elicitation=elicitation))
    return result


def tables(output, manifest, records, ledger):
    summary = summarize(records)
    save(output/'summary.json', summary)
    metrics = []
    for record in records:
        if record['status'] != 'complete':
            continue
        for method, values in record['metrics'].items():
            metrics.append({'name': record['name'], 'elicitation': record['elicitation'],
                'class': record['run']['class'], 'date_label': record['run']['label'],
                'cutoff': record['run']['cutoff'], 'snapshot': record['run']['snapshot'], 'method': method,
                'numeric_label': record['numeric_label'],
                'reference_developer_names':[p['name'] for p in record['reference']['people']],
                'selected_observed_names':{a:(record['actors'].get(a,{}).get('name') or record['actors'].get(a,{}).get('username') or a) for a in values['selected_actor_ids']},
                **values})
    fields = ['name','elicitation','class','date_label','cutoff','snapshot','method','numeric_label',
              'reference_developer_names','selected_observed_names',
              'native_bus_factor','numeric_error','numeric_absolute_error','numeric_exact','selected_person_count','selected_identity_count',
              'person_count_absolute_error','developer_eligible','developer_reason','precision','recall','f1',
              'tp','fp','fn','exact_set','selected_person_ids','true_positives','false_positives','false_negatives','unresolved','unresolved_email_identities','developer_bounds']
    write_csv(output/'per_repository.csv', metrics, fields)
    write_csv(output/'summary.csv', summary, list(summary[0]))
    roles=['main_commits','prs_opened','prs_closed','reviews','pr_comments','issue_comments']
    activity=[{'name':r['name'],'class':r['run']['class'],'date_label':r['run']['label'],
               **{role:r['evidence_provenance']['event_counts'].get(role,0) for role in roles}}
              for r in records if r['status']=='complete']
    write_csv(output/'activity_coverage.csv',activity,['name','class','date_label',*roles])
    eligibility = []
    for row in manifest['repositories']:
        own = [r for r in records if r['name'] == row['name']]
        info = ledger.get(row['name'], {})
        eligibility.append({'name': row['name'], 'elicitation': row['elicitation'],
            'numeric_status': row['numeric_status'], 'developer_status': row['developer_status'],
            'snapshot_provenance': row['snapshot_provenance'], 'recovery_status': info.get('status','not_attempted'),
            'recovery_error': info.get('error'), 'runs_complete': sum(r['status']=='complete' for r in own),
            'developer_paired_runs': sum(r['status']=='complete' and all(r['metrics'][m]['developer_eligible'] for m in ('default','truck_factor')) for r in own),
            'developer_exclusions': [{'label':r['run']['label'],'reasons':{m:r['metrics'][m].get('developer_reason') for m in ('default','truck_factor') if not r['metrics'][m]['developer_eligible']}}
                                     for r in own if r['status']=='complete' and not all(r['metrics'][m]['developer_eligible'] for m in ('default','truck_factor'))],
            'run_errors': [{'label':r['run']['label'],'reason':r['error']} for r in own if r['status']!='complete']})
    save(output/'eligibility.json', eligibility)
    write_csv(output/'eligibility.csv', eligibility, list(eligibility[0]))
    return summary


def run(output=OUTPUT, repos=None):
    output = Path(output)
    manifest, protocol = freeze(output)
    ledger = read(output/'recovery_ledger.json') if (output/'recovery_ledger.json').exists() else {}
    code = {str(ROOT/path): sha(ROOT/path) for path in CODE}
    records = []
    for row in manifest['repositories']:
        bundle = ledger.get(row['name'], {})
        if bundle.get('status') != 'complete':
            continue
        proof_path=output/'repository_identities'/(row['name']+'.json')
        if not proof_path.exists() or read(proof_path)['canonical_repository']!=bundle['repository']:
            continue
        for candidate in bundle['runs']:
            path = output/'comparisons'/row['name']/(candidate['label']+'.json')
            identity = digest([sha(output/'protocol.json'), bundle['files'], sha(proof_path), candidate, code])
            if path.exists() and read(path).get('identity') == identity:
                records.append(read(path)); continue
            if repos and row['name'] not in repos:
                continue
            try:
                record = execute(row, bundle, candidate, output)
            except Exception as error:
                record = {'name': row['name'], 'run': candidate, 'status': 'blocked', 'error': str(error)[:1800]}
            record.update(identity=identity, code=code)
            save(path, record); records.append(record)
            print(row['name'], candidate['label'], record['status'], record.get('error',''), flush=True)
    tables(output, manifest, records, ledger)
    return records


def completion_gate(manifest, ledger, records):
    expected={r['name'] for r in manifest['repositories']}
    if set(ledger)!=expected:
        raise ValueError(f'Recovery has not accounted for the full cohort: {len(expected-set(ledger))} pending')
    if any(r['status'] not in ('complete','blocked') for r in ledger.values()):
        raise ValueError('Recovery jobs are still pending')
    attempted={(r['name'],r['run']['label']) for r in records}
    needed={(name,r['label']) for name,bundle in ledger.items() if bundle['status']=='complete' for r in bundle['runs']}
    if not needed<=attempted:
        raise ValueError(f'Recovered comparisons remain unattempted: {len(needed-attempted)}')
    return {'repositories_attempted':len(ledger),'recovered_repositories':sum(v['status']=='complete' for v in ledger.values()),
            'blocked_repositories':sum(v['status']!='complete' for v in ledger.values())}


def audit(output=OUTPUT):
    output = Path(output)
    manifest, protocol = freeze(output)
    for path, expected in protocol['reference_sources'].items():
        if sha(path) != expected:
            raise ValueError('Original survey artifact changed: '+path)
    protected = read(output/'preservation.json')
    for path, expected in protected['files'].items():
        if sha(path) != expected:
            raise ValueError('Protected source/input changed: '+path)
    for path, expected in protected['trees'].items():
        if tree_hashes(Path(path)) != expected:
            raise ValueError('Earlier experiment changed: '+path)
    records = [read(path) for path in sorted((output/'comparisons').glob('*/*.json'))]
    execution=completion_gate(manifest,read(output/'recovery_ledger.json'),records)
    code = {str(ROOT/path): sha(ROOT/path) for path in CODE}
    for record in records:
        if record['code'] != code:
            raise ValueError('Comparison source changed; rerun: '+record['name'])
        if record['status'] != 'complete':
            continue
        identity=read(output/'repository_identities'/(record['name']+'.json'))
        if identity['canonical_repository']!=record['repository']:
            raise ValueError('Comparison uses a reused namespace instead of the historical project')
        for path, expected in record['source_files'].items():
            if sha(path) != expected:
                raise ValueError('Recovered input changed')
        bundle = read(output/'recovery'/record['name']/'bundle.json')
        raw, side = read(bundle['raw_path']), read(bundle['side_path'])
        reachable = set(git(Path(bundle['checkout']), 'rev-list', record['run']['snapshot']).decode().splitlines())
        evidence = reconstruct(raw, side, record['run']['snapshot'], reachable, record['run']['cutoff'])
        if evidence.provenance != record['evidence_provenance']:
            raise ValueError('Activity provenance replay differs')
        row = next(r for r in manifest['repositories'] if r['name']==record['name'])
        if resolve_reference(row, evidence) != record['reference']:
            raise ValueError('Reference identity replay differs')
        for method, weights in CONFIGURATIONS.items():
            native = bus_factor(weighted_entries(evidence.counts(), dict(zip(KEYS, weights))), .5)
            selected = [p['actor_id'] for p in native['developers']]
            actual = [u['actor_ids'][0] for u in record['selections'][method]['units']]
            if native['bus_factor'] != record['selections'][method]['native_bus_factor'] or selected != actual:
                raise ValueError('Production selection replay differs')
        baseline = run_reference_baseline(Path(bundle['checkout']), row['repository'], record['run']['snapshot'], TOOL, output/'baseline_cache')
        mapped = map_selection(baseline, evidence, Path(bundle['checkout']), record['run']['snapshot'], row['repository'], TOOL/'repo_info/alias.txt')
        if mapped != record['selections']['truck_factor']:
            raise ValueError('Baseline cache/group replay differs')
        for method, selection in record['selections'].items():
            expected = selection_metrics(selection, record['reference'], record['numeric_label'])
            if expected != record['metrics'][method]:
                raise ValueError('Metric replay failed')
        if record['run']['class'] == 'primary':
            row = next(r for r in manifest['repositories'] if r['name']==record['name'])
            if row['snapshot_provenance'] != 'verified':
                raise ValueError('Reconstruction leaked into primary cohort')
    expected = summarize(records)
    if expected != read(output/'summary.json'):
        raise ValueError('Summary replay differs')
    eligibility = read(output/'eligibility.json')
    if {r['name'] for r in eligibility} != {r['name'] for r in manifest['repositories']}:
        raise ValueError('Eligibility ledger does not account for all repositories')
    with (output/'reference_manifest.csv').open() as stream:
        reference_rows=list(csv.DictReader(stream))
    if len(reference_rows)!=len(manifest['repositories']):
        raise ValueError('Reference CSV population differs')
    for row in manifest['repositories']:
        flat=next(r for r in reference_rows if r['name']==row['name'])
        if int(flat['numeric_label'])!=row['numeric_label'] or json.loads(flat['verified_developer_names'])!=[p['name'] for p in row['reference_people']]:
            raise ValueError('Reference CSV differs from frozen labels')
    with (output/'per_repository.csv').open() as f:
        rows = list(csv.DictReader(f))
    complete = [r for r in records if r['status']=='complete']
    if len(rows) != len(complete)*(len(CONFIGURATIONS)+1):
        raise ValueError('CSV population differs')
    for record in complete:
        for method, metric in record['metrics'].items():
            csv_row = next(r for r in rows if r['name']==record['name'] and r['date_label']==record['run']['label'] and r['method']==method)
            for key in ('f1','precision','recall','native_bus_factor','numeric_absolute_error'):
                actual, target = csv_row.get(key), metric.get(key)
                if target is None and actual != '' or target is not None and float(actual) != float(target):
                    raise ValueError('CSV metric differs: '+key)
    for path,expected in read(output/'report_artifacts.json').items():
        if sha(path)!=expected:
            raise ValueError('Report artifact or source table changed; regenerate report: '+path)
    result = {'status':'passed','repositories_accounted_for':len(manifest['repositories']),
              **execution,
              'completed_snapshot_comparisons':len(complete),'blocked_runs':len(records)-len(complete),
              'metrics_replayed':len(complete)*(len(CONFIGURATIONS)+1),'model_calls':0,
              'code':code,'protocol_sha256':sha(output/'protocol.json'),
              'preservation_sha256':sha(output/'preservation.json')}
    save(output/'audit.json', result)
    print(json.dumps({k:v for k,v in result.items() if k not in ('code',)},indent=2))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['freeze','run','audit','report','recover'])
    parser.add_argument('--output', type=Path, help='Result directory')
    parser.add_argument('--repo', action='append')
    parser.add_argument('--workers', type=int, choices=range(1, 5), default=2)
    args = parser.parse_args()
    output = (args.output or OUTPUT).resolve()
    if args.command == 'recover':
        from dotenv import load_dotenv
        load_dotenv(ROOT/'.env')
        recover(output, args.repo, args.workers)
    elif args.command == 'run': run(output,args.repo)
    elif args.command == 'freeze': freeze(output)
    elif args.command == 'audit': audit(output)
    else:
        if args.output is None and not (output/'report.md').is_file():
            output = OUTPUT.with_name('reference_comparison')
        path = output/'report.md'
        try:
            print(path.read_text(), end='')
        except FileNotFoundError:
            parser.exit(1, f'Saved reference report is missing: {path}\n')


if __name__ == '__main__':
    module_name = __spec__.name.rsplit('.', 1)[-1] if __spec__ else 'reference'
    if module_name == 'reference_recovery':
        recovery_main()
    else:
        main()
