"""Shared, offline project evidence. Component/graph import policy is unchanged."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess

from data_preprocessing.developers import account_bot_status, normalize_email

POLICY = 'snapshot-project-evidence-v1'
RECENT_DAYS = 365
SCORE_FIELDS = {'main_commits': 'n_commits', 'prs_opened': 'n_prs_open',
                'prs_closed': 'n_prs_close', 'reviews': 'n_reviews',
                'pr_comments': 'n_comments', 'issue_comments': 'n_issue_comments'}
DEFAULT_WEIGHTS = {'n_commits': 5, 'n_prs_open': 4, 'n_prs_close': 4,
                   'n_reviews': 3, 'n_comments': 2, 'n_issue_comments': 1}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def timestamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def commit_profile(commit):
    return {'id': commit.get('author_github_id'), 'email': commit.get('author_email'),
            'name': commit.get('author_name')}


class IdentityRegistry:
    """Observed IDs and conservative email/noreply links; never merge by names."""
    def __init__(self, observations):
        self.email_ids, self.username_ids = defaultdict(set), defaultdict(set)
        self.actors = {}
        for profile in observations:
            identifier = profile.get('id')
            if identifier is None:
                continue
            identifier = str(identifier)
            if email := normalize_email(profile.get('email')):
                self.email_ids[email].add(identifier)
            if username := profile.get('username') or profile.get('login'):
                self.username_ids[username.casefold()].add(identifier)
        for profile in observations:
            self.observe(profile)

    def resolve(self, profile):
        profile = profile or {}
        identifier = profile.get('id')
        email = normalize_email(profile.get('email'))
        if identifier is not None:
            return f'github:{identifier}'
        if not email:
            return None
        candidates = set(self.email_ids.get(email, set()))
        noreply = re.fullmatch(r'(?:(\d+)\+)?([^@]+)@users\.noreply\.github\.com', email)
        if noreply:
            if noreply[1]:
                candidates.add(noreply[1])
            else:
                candidates.update(self.username_ids.get(noreply[2].casefold(), set()))
        return f'github:{next(iter(candidates))}' if len(candidates) == 1 else f'email:{email}'

    def observe(self, profile):
        key = self.resolve(profile)
        if key is None:
            return None
        identifier = key.removeprefix('github:') if key.startswith('github:') else None
        actor = self.actors.setdefault(key, {
            'actor_id': key, 'github_id': int(identifier) if identifier and identifier.isdecimal() else identifier,
            'name': None, 'username': None, 'email': None, 'emails': [], 'is_bot': None,
            'identity_resolution': 'github_id' if identifier else 'unresolved_email',
        })
        for field in ('name', 'username'):
            if profile.get(field):
                actor[field] = profile[field]
        if profile.get('login') and actor['username'] is None:
            actor['username'] = profile['login']
        if email := normalize_email(profile.get('email')):
            actor['emails'] = sorted(set(actor['emails']) | {email})
            actor['email'] = actor['emails'][0]
        bot = account_bot_status({**profile, 'id': actor['github_id']})
        if bot is True or actor['is_bot'] is None:
            actor['is_bot'] = bot
        return key


@dataclass
class ProjectEvidence:
    raw: dict
    side: dict
    identities: IdentityRegistry
    observations: list
    events: list
    stats: dict
    diagnostics: list
    provenance: dict

    def counts(self, *, include_bots=False):
        entries = []
        for key, actor in self.identities.actors.items():
            if actor['is_bot'] is True and not include_bots:
                continue
            counts = {field: self.stats.get(key, {}).get(kind, 0) for kind, field in SCORE_FIELDS.items()}
            if not any(counts.values()):
                continue
            score = sum(counts[field] * weight for field, weight in DEFAULT_WEIGHTS.items())
            entries.append({**actor, **counts, 'weighted_score': score})
        total = sum(e['weighted_score'] for e in entries)
        return sorted(({**e, 'contribution': e['weighted_score'] / total if total else 0.} for e in entries),
                      key=lambda e: (-e['weighted_score'], e['github_id'] is None,
                                     e['github_id'] or 0, e['email'] or ''))


def build_project_evidence(raw, side, reachable, *, source_hashes=None):
    """Pure event selection given independently verified snapshot membership."""
    raw, side = deepcopy(raw), deepcopy(side)
    metadata = raw.get('metadata') or {}
    snapshot, cutoff = metadata.get('snapshot_sha'), timestamp(metadata.get('cutoff'))
    if not snapshot or cutoff is None:
        raise ValueError('Project evidence requires a frozen snapshot SHA and timezone-aware cutoff')
    if side.get('snapshot_sha', snapshot) != snapshot or timestamp(side.get('cutoff', metadata['cutoff'])) != cutoff:
        raise ValueError('Enrichment snapshot/cutoff differs from repository history')
    recent = cutoff - timedelta(days=RECENT_DAYS)
    diagnostics = []

    def note(kind, identifier, reason, **details):
        diagnostics.append({'kind': kind, 'id': str(identifier), 'reason': reason, **details})

    def eligible(value, kind, identifier):
        date = timestamp(value)
        if date is None or date > cutoff:
            note(kind, identifier, 'missing_or_invalid_timestamp' if date is None else 'after_cutoff')
            return False
        return True

    def dedup(records, key, kind, *, children=(), attribution=()):
        unique = {}
        for record in records:
            identifier = record.get(key)
            if identifier is None:
                raise ValueError(f'Missing {key} in {kind}; cannot safely deduplicate')
            identifier = str(identifier)
            if identifier not in unique:
                unique[identifier] = deepcopy(record)
                continue
            existing = unique[identifier]
            note(kind, identifier, 'duplicate')
            for field in attribution:
                old, new = existing.get(field), record.get(field)
                if old is not None and new is not None and old != new:
                    raise ValueError(f'Conflicting {kind} attribution for {identifier}: {field}')
            for field in children:
                existing[field] = [*existing.get(field, []), *record.get(field, [])]
            for field, value in record.items():
                if existing.get(field) is None:
                    existing[field] = deepcopy(value)
        return list(unique.values())

    main = dedup(raw.get('commits') or [], 'commit_hash', 'main_commit',
                 attribution=('author_github_id', 'author_email', 'author_date'))
    exported = {c['commit_hash'] for c in main}
    if exported != set(reachable):
        raise ValueError(f'Exported history differs from snapshot reachability: {len(exported-set(reachable))} extra, {len(set(reachable)-exported)} missing')
    main = [c for c in main if eligible(c.get('author_date'), 'main_commit', c['commit_hash'])]
    for commit in main:
        authored, committed = timestamp(commit.get('author_date')), timestamp(commit.get('committer_date'))
        if committed is None or committed > cutoff or authored > committed:
            note('main_commit', commit['commit_hash'], 'committer_timestamp_anomaly',
                 author_date=commit.get('author_date'), committer_date=commit.get('committer_date'))
    raw['commits'] = main
    proposals = {}
    for collection in ('prs', 'issues'):
        # Preserve original parent-relative positions before duplicate parent
        # lists are merged. This makes legacy no-ID comment fallback stable.
        for original in raw.get(collection) or []:
            for index, comment in enumerate(original.get('comments') or []):
                if comment.get('id') is None:
                    comment['_evidence_fallback_id'] = f'{original.get("id")}:{index}'
        parents = dedup(raw.get(collection) or [], 'id', collection, children=('comments', 'commits'),
                        attribution=('created_at', 'number'))
        parents = [p for p in parents if eligible(p.get('created_at'), collection, p['id'])]
        for parent in parents:
            comments = []
            for index, comment in enumerate(parent.get('comments') or []):
                comment = deepcopy(comment)
                if comment.get('id') is None:
                    note(collection+'_comment', comment['_evidence_fallback_id'], 'position_id_fallback')
                if eligible(comment.get('created_at'), collection+'_comment', comment.get('id', index)):
                    comments.append(comment)
            # Dedupe fallback IDs consistently when repeated parent copies have
            # identical positional comments; distinct later children stay present.
            parent['comments'] = comments
            kept = []
            for c in parent.get('commits') or []:
                if not c.get('commit_hash'):
                    raise ValueError('Missing commit_hash in PR commit list')
                if eligible(c.get('author_date'), 'pr_commit', c['commit_hash']):
                    kept.append(c)
                    if c['commit_hash'] not in exported:
                        proposals.setdefault(c['commit_hash'], c)
            parent['commits'] = dedup(kept, 'commit_hash', 'pr_commit',
                                      attribution=('author_github_id', 'author_email', 'author_date'))
        raw[collection] = parents
    prs_by_id = {str(pr['id']): pr for pr in raw['prs']}
    prs_by_number = {str(pr['number']): pr for pr in raw['prs']}
    side_prs = dedup(side.get('prs') or [], 'id', 'enriched_pr', children=('reviews',),
                     attribution=('number', 'closed_at', 'merged_at'))
    selected_side = []
    for pr in side_prs:
        # Both IDs and numbers must identify an exported eligible parent.
        parent = prs_by_id.get(str(pr['id']))
        if parent is None or prs_by_number.get(str(pr.get('number'))) is not parent:
            note('enriched_pr', pr['id'], 'outside_eligible_parents')
            continue
        for field in ('closed', 'merged'):
            date_field, actor_field = field+'_at', field+'_by'
            if pr.get(date_field) is not None or pr.get(actor_field):
                if not eligible(pr.get(date_field), 'pr_'+field, pr['id']):
                    pr[date_field], pr[actor_field] = None, None
        reviews = dedup(pr.get('reviews') or [], 'review_id', 'review',
                        attribution=('submitted_at',))
        pr['reviews'] = [r for r in reviews if eligible(r.get('submitted_at'), 'review', r['review_id'])]
        selected_side.append(pr)
    side['prs'] = selected_side

    observations = [commit_profile(c) for c in [*main, *proposals.values()]]
    for parent in [*raw['prs'], *raw['issues']]:
        observations.extend([parent.get('created_by') or {}, *(parent.get('assignees') or [])])
        observations.extend(c.get('author') or {} for c in parent['comments'])
        observations.extend(commit_profile(c) for c in parent.get('commits', []))
    for pr in side['prs']:
        observations.extend([pr.get('closed_by') or {}, pr.get('merged_by') or {}])
        observations.extend(r.get('user') or {} for r in pr['reviews'])
    identities = IdentityRegistry(observations)
    events, seen = [], {}

    def event(kind, identifier, profile, date, parent=None):
        key = (kind, str(identifier))
        record = {'kind': kind, 'id': str(identifier), 'actor': identities.resolve(profile),
                  'timestamp': date, 'parent': str(parent) if parent is not None else None}
        if key in seen:
            if seen[key] != record:
                raise ValueError(f'Conflicting event attribution: {kind} {identifier}')
            note(kind, identifier, 'duplicate')
            return
        seen[key] = record
        events.append(record)
        if record['actor'] is None:
            note(kind, identifier, 'unattributed')
    for commit in main:
        event('main_commits', commit['commit_hash'], commit_profile(commit), commit['author_date'])
    for parent in raw['prs']:
        event('prs_opened', parent['id'], parent.get('created_by'), parent['created_at'])
    for parent in raw['issues']:
        event('issues_opened', parent['id'], parent.get('created_by'), parent['created_at'])
    for kind, collection in (('pr_comments', 'prs'), ('issue_comments', 'issues')):
        for parent in raw[collection]:
            kept = []
            for comment in parent['comments']:
                identifier = comment.get('id') if comment.get('id') is not None else comment['_evidence_fallback_id']
                before = len(events)
                event(kind, identifier, comment.get('author'), comment['created_at'], parent['id'])
                if len(events) > before:
                    kept.append(comment)
            parent['comments'] = kept
    seen_reviews = set()
    for pr in side['prs']:
        for kind, field in (('prs_closed', 'closed'), ('prs_merged', 'merged')):
            if pr.get(field+'_at'):
                event(kind, pr['id'], pr.get(field+'_by'), pr[field+'_at'])
        kept = []
        for review in pr['reviews']:
            event('reviews', review['review_id'], review.get('user'), review['submitted_at'], pr['number'])
            if str(review['review_id']) not in seen_reviews:
                kept.append(review)
                seen_reviews.add(str(review['review_id']))
        pr['reviews'] = kept
    stats = {key: Counter() for key in identities.actors}
    for e in events:
        if e['actor'] is not None:
            stats[e['actor']][e['kind']] += 1
            if timestamp(e['timestamp']) >= recent:
                stats[e['actor']]['recent_'+e['kind']] += 1
    for sha, c in proposals.items():
        note('pr_commit', sha, 'pr_only_excluded', actor=identities.resolve(commit_profile(c)))
    provenance = {
        'policy': POLICY, 'repository': metadata.get('repository'), 'snapshot': snapshot,
        'cutoff': cutoff.isoformat(), 'recent_window_days': RECENT_DAYS,
        'implementation_clock': 'author_date', 'snapshot_reachability_sha256': digest(sorted(reachable)),
        'sources': source_hashes or {}, 'implementation_commits': len(main),
        'pr_only_commits_excluded': len(proposals), 'event_counts': dict(Counter(e['kind'] for e in events)),
        'diagnostic_counts': dict(Counter(d['reason'] for d in diagnostics)),
        'unmerged_noncommit_policy': 'Retained; eligible dated PR/review/discussion events are not gated by merge state.',
        'identity_observations': 'Eligible snapshot and PR observations; PR-only commits supply identity hints only.',
    }
    provenance['evidence_hash'] = digest([provenance, events, identities.actors])
    return ProjectEvidence(raw, side, identities, observations, events, stats, diagnostics, provenance)


def load_project_evidence(repo, *, output_dir=None, dataset_dir=None):
    from config import DATASET_DIR, OUTPUT_DIR
    if not isinstance(repo, str) or not re.fullmatch(r'[\w.-]+', repo) or repo in {'.', '..'}:
        raise ValueError('Invalid dataset name')
    dataset = Path(dataset_dir or DATASET_DIR)
    raw_path = Path(output_dir or OUTPUT_DIR) / f'{repo}.json'
    side_path = dataset / 'enrichment' / f'{repo}.json'
    raw_bytes = raw_path.read_bytes()
    raw = json.loads(raw_bytes)
    side = json.loads(side_path.read_text()) if side_path.exists() else {}
    raw_hash = hashlib.sha256(raw_bytes).hexdigest()
    if side.get('source_sha256', raw_hash) != raw_hash:
        raise ValueError('Enrichment does not match raw repository export')
    snapshot = raw.get('metadata', {}).get('snapshot_sha')
    if not isinstance(snapshot, str) or not re.fullmatch(r'[a-fA-F0-9]{40}', snapshot):
        raise ValueError('Repository export lacks a full frozen snapshot SHA')
    checkout = dataset / 'cohort_checkouts' / repo
    command = subprocess.run(['git', '-C', str(checkout), 'rev-list', snapshot],
                             capture_output=True, text=True, check=False)
    if command.returncode:
        raise ValueError('Local snapshot checkout is unavailable; no fetch or collection was attempted')
    reachable = set(command.stdout.splitlines())
    sources = {str(raw_path.resolve()): raw_hash}
    if side_path.exists():
        sources[str(side_path.resolve())] = hashlib.sha256(side_path.read_bytes()).hexdigest()
    return build_project_evidence(raw, side, reachable, source_hashes=sources)


def compatible_project_cache(data, evidence):
    """A policy label alone is insufficient: the exact inputs must match too."""
    expected = evidence.provenance
    saved = data.get('evidence_provenance') or {}
    return (all(saved.get(k) == expected.get(k) for k in
                ('policy', 'snapshot', 'cutoff', 'evidence_hash', 'sources'))
            and isinstance(data.get('project_contribution_scores'), list))
