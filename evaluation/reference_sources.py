"""Source-backed reference ledger. Collection never treats local names as verified."""
from __future__ import annotations

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'results/evaluation/reference_comparison_v1'
PAPER = 'https://homepages.dcc.ufmg.br/~mtov/pub/2019-sqj.pdf'


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')
    temp.replace(path)


def sha(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            result.update(block)
    return result.hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class API:
    """Checkpoint successful public responses; keep credentials out of artifacts."""
    def __init__(self, cache):
        self.cache = Path(cache)

    def get(self, path, **params):
        url = 'https://api.github.com' + path + ('?' + urlencode(params) if params else '')
        file = self.cache / (digest(url) + '.json')
        if file.exists():
            return read(file)
        headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'RepoAtlas-Reference-Evaluation'}
        token = os.getenv('GITHUB_TOKEN') or os.getenv('GH_TOKEN')
        if token:
            headers['Authorization'] = 'Bearer ' + token
        for attempt in range(3):
            try:
                with urlopen(Request(url, headers=headers), timeout=45) as response:
                    result = json.load(response)
                save(file, result)
                return result
            except HTTPError as error:
                retryable = error.code in (429, 500, 502, 503, 504) or (error.code == 403 and error.headers.get('Retry-After'))
                if retryable and attempt < 2:
                    time.sleep(min(60, max(2, int(error.headers.get('Retry-After', '5')))))
                    continue
                raise ValueError(f'GitHub HTTP {error.code}: {path}; retry resumes cached requests') from None
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise ValueError(f'GitHub connection unavailable: {path}') from None
                time.sleep(2 ** attempt)

    def pages(self, path, **params):
        result, seen, page = [], set(), 1
        while True:
            batch = self.get(path, **params, per_page=100, page=page)
            if not isinstance(batch, list):
                raise ValueError('Expected paginated list: ' + path)
            for item in batch:
                identifier = item.get('id')
                if identifier is None or identifier in seen:
                    raise ValueError('Missing/duplicate paginated identity: ' + path)
                seen.add(identifier)
            result.extend(batch)
            if len(batch) < 100:
                return result
            page += 1


def prepare(output=OUTPUT):
    output = Path(output).resolve()
    if output == ROOT or output.is_relative_to(ROOT/'dataset') or output.is_relative_to(ROOT/'.git'):
        raise ValueError('Reference outputs must be isolated from existing datasets and Git metadata')
    if output.exists() and any(output.iterdir()) and not (output/'reference_manifest.json').exists():
        raise ValueError('Use a fresh reference experiment directory; refusing unrelated existing artifacts')
    catalog = ROOT / 'dataset/truck_factors.json'
    rows = []
    for project in read(catalog)['projects']:
        name = project['name']
        metadata = read(ROOT / 'dataset/historical_structures/metadata' / (name+'.json'))
        names = project['truck_factor_contributors']
        rows.append({
            'name': name, 'repository': metadata['github_repository'],
            'original_numeric_label': project['truck_factor'],
            'numeric_label': 4 if name == 'junit-team-junit4' else project['truck_factor'],
            'numeric_source': PAPER + '#page=13',
            'numeric_status': 'verified_publication_table_2',
            'numeric_correction': 'Local 9 conflicts with publication Table 2 (4); original retained.' if name == 'junit-team-junit4' else None,
            'original_developer_names': names, 'reference_people': [],
            'developer_status': 'missing_reference_list' if not names else 'pending_original_source_verification',
            'elicitation': 'independent' if project['extension_target'] else 'baseline_prompted',
            'published_snapshot_month': '2016-09' if project['extension_target'] else '2015-08',
            'snapshot_provenance': 'reconstructed', 'original_snapshot_sha': None,
            'local_snapshot': metadata,
            'survey_status': 'pending', 'survey_issues': [],
        })
    manifest = {'schema_version': 1, 'catalog_sha256': sha(catalog), 'publication': PAPER,
                'primary_method': 'production_defaults', 'primary_developer_metric': 'macro_f1',
                'p': .5, 'repositories': rows, 'model_calls': 0}
    destination = output/'reference_manifest.json'
    if destination.exists():
        existing = read(destination)
        if existing['catalog_sha256'] != manifest['catalog_sha256']:
            raise ValueError('Catalog changed after reference preparation')
        return existing
    save(destination, manifest)
    return manifest


def collect_one(row, api):
    # Repository metadata resolves current owner/name while retaining the label-era name.
    canonical = api.get('/repos/'+row['repository'])['full_name']
    query = f'repo:{canonical} "truck factor" in:title is:issue'
    search = api.get('/search/issues', q=query, per_page=100)
    if search.get('incomplete_results') or search.get('total_count', 0) > 100:
        raise ValueError('Incomplete survey issue search')
    if not search['items']:
        query = f'repo:{canonical} "truck factor" in:body is:issue created:<2017-02-01'
        search = api.get('/search/issues', q=query, per_page=100)
        if search.get('incomplete_results') or search.get('total_count', 0) > 100:
            raise ValueError('Incomplete survey body search')
    if not search['items']:
        query = f'repo:{canonical} factor in:title is:issue created:<2017-02-01'
        search = api.get('/search/issues', q=query, per_page=100)
        if search.get('incomplete_results') or search.get('total_count', 0) > 100:
            raise ValueError('Incomplete broader survey search')
    surveys = []
    for item in search['items']:
        issue = api.get(f'/repos/{canonical}/issues/{item["number"]}')
        comments = api.pages(f'/repos/{canonical}/issues/{item["number"]}/comments')
        if len(comments) != issue['comments']:
            raise ValueError('Survey comment count changed or incomplete')
        surveys.append({'issue': issue, 'comments': comments})
    return {'status': 'complete' if surveys else 'not_found', 'repository': canonical,
            'search_query': query, 'surveys': surveys,
            'retrieved_at': datetime.now(timezone.utc).isoformat()}


def collect(output=OUTPUT):
    output = Path(output)
    manifest = prepare(output)
    api = API(output/'source_cache')
    # Search API has a lower rate limit than normal REST; one sequential request stream.
    for row in manifest['repositories']:
        path = output/'sources'/(row['name']+'.json')
        if path.exists() and read(path)['status'] in ('complete', 'not_found'):
            continue
        try:
            result = collect_one(row, api)
        except (ValueError, OSError) as error:
            result = {'status': 'blocked', 'error': str(error)}
        save(path, result)
        print(row['name'], result['status'], flush=True)
        time.sleep(2.1)
    return manifest


def verify(output=OUTPUT):
    """Apply documented extraction decisions only when cited responses exist."""
    output = Path(output)
    manifest = prepare(output)
    decisions_path = ROOT/'evaluation/bus_factor/reference_decisions.json'
    decisions = read(decisions_path)['repositories']
    api = API(output/'source_cache')
    for row in manifest['repositories']:
        path = output/'sources'/(row['name']+'.json')
        source = read(path) if path.exists() else {'status': 'not_collected'}
        row['survey_status'] = source['status']
        row['survey_issues'] = [s['issue']['html_url'] for s in source.get('surveys', [])]
        row['source_file'] = str(path) if path.exists() else None
        row['source_sha256'] = sha(path) if path.exists() else None
        decision = decisions.get(row['name'])
        if not decision:
            row['developer_status'] = 'missing_reference_list' if not row['original_developer_names'] else 'original_source_not_recovered'
            continue
        comments = {c['id']: c for s in source.get('surveys', []) for c in s['comments']}
        if not set(decision['comments']) <= comments.keys():
            raise ValueError('Cited reference response unavailable: '+row['name'])
        row['developer_basis'] = decision['basis']
        row['developer_source_urls'] = [comments[i]['html_url'] for i in decision['comments']]
        if decision.get('status'):
            row['developer_status'] = decision['status']
            continue
        names = decision.get('names', row['original_developer_names'])
        logins = decision.get('logins')
        if logins and len(names) != len(logins):
            raise ValueError('Reference names/login slots differ: '+row['name'])
        people = []
        for i, name in enumerate(names):
            person = {'name': name, 'aliases': [name], 'github_id': None, 'github_login': None}
            if logins and logins[i]:
                login = logins[i]
                # A cited maintainer's explicit login is a source-backed label crosswalk;
                # public profile names/emails do not enter prediction-time identity fitting.
                account = api.get('/users/'+login)
                person.update(github_id=account['id'], github_login=account['login'],
                              account_source=account['html_url'])
                person['aliases'].extend([login, account['login']])
            people.append(person)
        row['reference_people'] = people
        row['developer_status'] = 'verified_source_extraction'
        if names != row['original_developer_names']:
            row['developer_correction'] = {'original': row['original_developer_names'], 'verified': names,
                                           'basis': decision['basis']}
    manifest['decisions_sha256'] = sha(decisions_path)
    save(output/'reference_manifest.json', manifest)
    fields = ['name','repository','original_numeric_label','numeric_label','numeric_status',
              'original_developer_names','verified_developer_names','developer_status','elicitation',
              'published_snapshot_month','local_cutoff','snapshot_provenance','numeric_source','developer_source_urls']
    with (output/'reference_manifest.csv').open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader()
        for row in manifest['repositories']:
            flat={k:row.get(k) for k in fields}
            flat.update(verified_developer_names=[p['name'] for p in row['reference_people']],local_cutoff=row['local_snapshot']['cutoff'])
            writer.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,list) else v for k,v in flat.items()})
    return manifest


def main():
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['prepare', 'collect', 'verify'])
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    {'collect': collect, 'prepare': prepare, 'verify': verify}[args.command](args.output)


if __name__ == '__main__':
    main()
