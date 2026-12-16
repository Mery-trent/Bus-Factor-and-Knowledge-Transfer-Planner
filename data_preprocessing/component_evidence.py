"""Pure snapshot component attribution; no graph or model access."""
from collections import Counter
from datetime import timedelta
from pathlib import PurePosixPath

from data_preprocessing.project_evidence import digest, timestamp, commit_profile
from evaluation.profiles import classify_file

POLICY = 'component-participation-removal-v1'
ROLES = ('source', 'test', 'documentation', 'other')


def path_key(value):
    if not isinstance(value, str) or not value:
        raise ValueError('Missing component file path')
    p = PurePosixPath(value.replace('\\', '/'))
    if p.is_absolute() or '..' in p.parts or str(p) == '.':
        raise ValueError('Component path must remain inside the repository')
    return p.as_posix()


def normalize_partition(partition, metadata, snapshot, tracked):
    if metadata.get('selected_commit') != snapshot:
        raise ValueError('Component partition snapshot mismatch')
    components, membership = [], {}
    def files(node):
        if node.get('@type') == 'item':
            return [path_key(node.get('name'))]
        result = []
        for child in node.get('nested', []): result.extend(files(child))
        return result
    for group in partition.get('structure', []):
        if group.get('@type') != 'group': raise ValueError('Unexpected component structure')
        paths = files(group)
        if not paths: raise ValueError('Empty semantic component')
        if len(set(paths)) != len(paths): raise ValueError('Duplicate path within a component')
        if set(paths) - set(tracked): raise ValueError('Partition contains paths absent at snapshot')
        identifier = 'component:' + digest([snapshot, sorted(paths)])[:20]
        for path in paths:
            if path in membership: raise ValueError('Duplicate membership across components')
            membership[path] = identifier
        components.append({'component_id': identifier, 'label': group.get('label') or group.get('name'),
                           'files': sorted(paths), 'file_count': len(paths),
                           'roles': {r: sum(classify_file(p) == r for p in paths) for r in ROLES}})
    if not components or metadata.get('source_file_count') != len(membership):
        raise ValueError('Partition file count differs from frozen metadata')
    return sorted(components, key=lambda c: c['component_id']), membership


def build_component_evidence(evidence, partition, metadata, tracked):
    if metadata.get('cutoff') is not None and timestamp(metadata['cutoff']) != timestamp(evidence.provenance['cutoff']):
        raise ValueError('Component partition cutoff mismatch')
    components, membership = normalize_partition(partition, metadata, evidence.provenance['snapshot'], tracked)
    recent = timestamp(evidence.provenance['cutoff']) - timedelta(days=365)
    file_records = {path: {'role': classify_file(path), 'component_id': cid, 'implementers': {},
                           'known_bot_commits': {}, 'unattributed_commits': []} for path, cid in sorted(membership.items())}
    implementations, diagnostics = [], []
    for commit in evidence.raw['commits']:
        actor = evidence.identities.resolve(commit_profile(commit))
        bot = actor is not None and evidence.identities.actors[actor]['is_bot'] is True
        paths = sorted({path_key(c['file']) for c in commit.get('changes', [])})
        matched = [p for p in paths if p in membership]
        for path in matched:
            f = file_records[path]
            if actor is None: f['unattributed_commits'].append(commit['commit_hash'])
            elif bot: f['known_bot_commits'].setdefault(actor, []).append(commit['commit_hash'])
            else:
                person = f['implementers'].setdefault(actor, {'commit_ids': [], 'recent_commit_ids': []})
                person['commit_ids'].append(commit['commit_hash'])
                if timestamp(commit['author_date']) >= recent: person['recent_commit_ids'].append(commit['commit_hash'])
        if matched:
            implementations.append({'commit_hash': commit['commit_hash'], 'actor': actor, 'is_bot': bot,
                                    'timestamp': commit['author_date'], 'files': matched})
    scopes = {}
    for pr in evidence.raw['prs']:
        paths = sorted({path_key(c['file']) for commit in pr.get('commits', []) for c in commit.get('changes', [])})
        scopes[str(pr['number'])] = {'pr_id': str(pr['id']), 'paths': paths,
            'mapped_paths': [p for p in paths if p in membership],
            'outside_partition_paths': [p for p in paths if p not in membership],
            'components': sorted({membership[p] for p in paths if p in membership}),
            'scope_status': 'pr_union_possible_exposure' if paths else 'unknown_no_constituent_paths'}
    reviews = []
    for event in evidence.events:
        if event['kind'] != 'reviews': continue
        scope = scopes.get(event['parent'])
        actor = event['actor']
        bot = actor is not None and evidence.identities.actors[actor]['is_bot'] is True
        reviews.append({'review_id': event['id'], 'pr_number': event['parent'], 'actor': actor,
                        'is_bot': bot, 'timestamp': event['timestamp'],
                        'recent': timestamp(event['timestamp']) >= recent,
                        'components': scope['components'] if scope else [],
                        'scope_status': scope['scope_status'] if scope else 'unknown_missing_parent'})
        if not scope or not scope['components']:
            diagnostics.append({'kind': 'review', 'id': event['id'], 'reason': 'no_component_exposure_mapping'})
    result = {'policy': POLICY, 'project_provenance': evidence.provenance, 'components': components,
              'files': file_records, 'actors': evidence.identities.actors,
              'implementation_events': implementations, 'review_events': reviews,
              'pr_exposure_scopes': scopes, 'diagnostics': diagnostics,
              'scope': {'tracked_files': len(tracked), 'partition_files': len(membership),
                        'outside_partition_files': len(set(tracked) - set(membership)),
                        'partition_roles': dict(Counter(classify_file(p) for p in membership))},
              'limitations': ['Implementation participation is not verified expertise or maintainer qualification.',
                  'The semantic partition covers selected source-language files, not every tracked file or a complete architecture.',
                  'Possible PR-union review exposure may include changes added after a review; reviewed files are not known.',
                  'Cross-component review counts overlap and must not be summed as repository totals.']}
    result['evidence_hash'] = digest(result)
    return result


def fraction(numerator, denominator):
    return numerator / denominator if denominator else None


def simulate(evidence, removed):
    """Fixed-denominator file coverage; review exposure never restores coverage."""
    removed = set(removed)
    rows = []
    for component in evidence['components']:
        paths = component['files']
        before, after, newly, reduced = 0, 0, 0, 0
        actors, remaining, recent_actors = set(), set(), set()
        baseline_commits, remaining_commits, recent_remaining_commits = set(), set(), set()
        role_counts = {r: {'files': 0, 'baseline_covered_files': 0, 'newly_uncovered_files': 0} for r in ROLES}
        for path in paths:
            f = evidence['files'][path];authors = set(f['implementers']);rest = authors - removed
            actors.update(authors);remaining.update(rest)
            baseline_commits.update(sha for a in authors for sha in f['implementers'][a]['commit_ids'])
            remaining_commits.update(sha for a in rest for sha in f['implementers'][a]['commit_ids'])
            recent_remaining_commits.update(sha for a in rest for sha in f['implementers'][a]['recent_commit_ids'])
            recent_actors.update(a for a in rest if f['implementers'][a]['recent_commit_ids'])
            before += bool(authors);after += bool(rest)
            lost = bool(authors) and not rest
            newly += lost;reduced += bool(rest) and rest != authors
            role = role_counts[f['role']];role['files'] += 1
            role['baseline_covered_files'] += bool(authors);role['newly_uncovered_files'] += lost
        reviews = [r for r in evidence['review_events'] if component['component_id'] in r['components']]
        eligible = [r for r in reviews if r['actor'] is not None and not r['is_bot']]
        retained_reviews = [r for r in eligible if r['actor'] not in removed]
        row = {'component_id': component['component_id'], 'file_count': len(paths),
               'baseline_covered_files': before, 'preexisting_coverage_gap_files': len(paths) - before,
               'remaining_covered_files': after, 'newly_uncovered_files': newly, 'reduced_files': reduced,
               'retained_files': after - reduced,
               'loss_fraction_component_files': fraction(newly, len(paths)),
               'loss_fraction_baseline_covered_files': fraction(newly, before),
               'baseline_implementer_ids': sorted(actors), 'remaining_implementer_ids': sorted(remaining),
               'removed_implementer_ids': sorted(actors & removed), 'recent_remaining_implementer_ids': sorted(recent_actors),
               'baseline_main_commits': len(baseline_commits), 'remaining_main_commits': len(remaining_commits),
               'recent_remaining_main_commits': len(recent_remaining_commits),
               'remaining_possible_review_events': len(retained_reviews),
               'recent_remaining_possible_review_events': sum(r['recent'] for r in retained_reviews),
               'removed_possible_review_events': len(eligible) - len(retained_reviews),
               'known_bot_review_events': sum(r['is_bot'] for r in reviews),
               'unattributed_review_events': sum(r['actor'] is None for r in reviews), 'roles': role_counts}
        rows.append(row)
    baseline = sum(r['baseline_covered_files'] for r in rows)
    newly = sum(r['newly_uncovered_files'] for r in rows)
    n = sum(r['file_count'] for r in rows)
    return {'components': rows, 'summary': {'partition_files': n, 'baseline_covered_files': baseline,
        'preexisting_coverage_gap_files': n - baseline, 'newly_uncovered_files': newly,
        'remaining_covered_files': baseline - newly,
        'loss_fraction_partition_files': fraction(newly, n),
        'loss_fraction_baseline_covered_files': fraction(newly, baseline)}}
