"""Audit the newest experiment's dependency closure, not unrelated archives.

The scope is sealed explicitly once from the existing frozen records. Normal
audits never create or refresh expected hashes and never recover missing inputs.
"""
from __future__ import annotations
import argparse
from collections import Counter
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys
import tempfile
import zipfile

from evaluation.bus_factor.source_compat import current_path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT/'results/evaluation/knowledge_coverage_v1'
SOURCE = ROOT/'results/evaluation/reference_comparison_v1'
CONTRACT = OUTPUT/'audit_scope.json'


def read(path):
    return json.loads(Path(path).read_text())


def checksum(path):
    h = hashlib.sha256()
    with current_path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def relative(path, root=ROOT):
    root = Path(root).resolve()
    path = Path(path)
    absolute = path if path.is_absolute() else root/path
    if '..' in path.parts or not absolute.resolve().is_relative_to(root):
        raise ValueError('Audit path leaves workspace: '+str(path))
    name = absolute.relative_to(root).as_posix()
    if name.startswith('results_archive/'):
        raise ValueError('Historical archive is outside the newest audit scope: '+name)
    return name


def verify_files(files, root=ROOT):
    """Fail on missing and changed required files; no fallback or rebaselining."""
    for name, expected in files.items():
        relative(name, root)
        path = current_path(Path(root)/name)
        if not path.is_file():
            raise ValueError('Required newest-evaluation file missing: '+name)
        if checksum(path) != expected:
            raise ValueError('Required newest-evaluation file changed: '+name)


def check_population(expected, actual):
    actual = list(actual)
    if len(set(actual)) != len(actual) or set(expected) != set(actual):
        raise ValueError('Comparison population differs: missing, unexpected, or duplicate run')


def verify_scoring_sources(frozen, actual, presentation_sources=None):
    """A declared renderer revision never authorizes changes to scoring code."""
    presentation_sources = presentation_sources or {}
    if set(presentation_sources)-{'evaluation/knowledge_report.py'}:
        raise ValueError('Only the report renderer can have a presentation revision')
    if set(actual) != set(frozen):
        raise ValueError('Frozen scoring source population changed')
    for name, original in frozen.items():
        if actual[name] != presentation_sources.get(name,original):
            raise ValueError('Frozen scoring or declared presentation source changed: '+name)


def environment():
    result = {'python':sys.version.split()[0]}
    for name in ('numpy','matplotlib','pandas','neo4j','python-dotenv'):
        try:result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:result[name] = None
    return result


def live_sources():
    # Import the full current workflow before collecting its loaded source files.
    from evaluation.bus_factor import knowledge
    paths = set()
    for name, module in list(sys.modules.items()):
        if name.startswith(('evaluation.latest.test_', 'unittest')):
            continue
        loader = getattr(module, '__loader__', None)
        path = getattr(loader, 'physical', None) or getattr(module, '__file__', None)
        if not path:
            continue
        path = Path(path)
        try:name_in_root = path.resolve().relative_to(ROOT)
        except ValueError:continue
        if name_in_root.parts[0] in ('.venv','results_archive') or path.suffix != '.py':
            continue
        paths.add(path)
    paths.update(ROOT/p for p in knowledge.CODE)
    paths.update(ROOT/p for p in ('config.py','pyproject.toml','uv.lock',
        'evaluation/__init__.py','evaluation/__main__.py','evaluation/latest/__main__.py',
        'evaluation/latest/source_compat.py','evaluation/latest/relocations.json'))
    paths.add(Path(__file__))
    return {relative(p):checksum(p) for p in sorted(paths)}


def expected_runs(eligibility, references, ledger):
    names = [r['name'] for r in references['repositories']]
    check_population(names, (e['name'] for e in eligibility))
    check_population(names, ledger)
    result = {}
    for entry in eligibility:
        bundle = ledger[entry['name']]
        if entry['status'] != 'prepared':
            if not entry.get('reason'):
                raise ValueError('Excluded repository needs an explicit reason')
            continue
        if bundle['status'] != 'complete' or entry['runs_prepared'] != len(bundle['runs']):
            raise ValueError('Prepared cohort differs from completed historical inputs')
        for run in bundle['runs']:
            key = entry['name']+'/'+run['label']
            if key in result:
                raise ValueError('Duplicate declared snapshot run')
            result[key] = run
    return result


def baseline_files(key):
    """Both original and corrected console caches belong to a native result."""
    files = set(); pending = [key]; seen = set()
    while pending:
        key = pending.pop()
        if key in seen:continue
        seen.add(key)
        folder = SOURCE/'baseline_cache'/key
        result = read(folder/'result.json')
        files.update(folder/name for name in ('result.json','stdout.txt','stderr.txt'))
        parent = result.get('identity', {}).get('original_cache_key')
        if parent:pending.append(parent)
    return files


def seal():
    """Explicit one-time migration; old recorded hashes anchor the input files."""
    if CONTRACT.exists() or CONTRACT.with_suffix('.sha256').exists():
        raise ValueError('Newest audit scope already sealed; restore it instead of rebaselining')
    from evaluation.bus_factor.knowledge import freeze
    from evaluation.bus_factor.knowledge import code_hashes
    from evaluation.reference_sources import digest
    freeze()
    protocol = read(OUTPUT/'protocol.json')
    refs = read(SOURCE/'reference_manifest.json')
    ref_protocol = read(SOURCE/'protocol.json')
    if checksum(SOURCE/'reference_manifest.json') != protocol['reference_manifest_sha256']:
        raise ValueError('Original frozen references changed')
    if checksum(SOURCE/'protocol.json') != protocol['source_protocol_sha256']:
        raise ValueError('Original reference protocol changed')
    ledger = read(SOURCE/'recovery_ledger.json'); eligibility = read(OUTPUT/'eligibility.json')
    runs = expected_runs(eligibility, refs, ledger)
    code = code_hashes(); files = {}; roles = {}; cases = []

    def add(path, role, expected=None):
        name = relative(path)
        actual = checksum(ROOT/name)
        if expected is not None and actual != expected:
            raise ValueError('Existing frozen input/output hash differs: '+name)
        if name in files and files[name] != actual:
            raise ValueError('Input changed during scope migration')
        files[name] = actual; roles.setdefault(role, []).append(name)

    for key, run in sorted(runs.items()):
        result_path = OUTPUT/'comparisons'/(key+'.json')
        evidence_path = OUTPUT/'evidence'/(key+'.json')
        saved = read(result_path)
        if saved['name']+'/'+saved['run']['label'] != key or saved['run'] != run or saved['code'] != code:
            raise ValueError('Existing frozen execution differs: '+key)
        add(evidence_path, 'prepared_evidence', saved['evidence_sha256'])
        if saved['identity'] != digest([checksum(evidence_path),checksum(OUTPUT/'protocol.json'),code]):
            raise ValueError('Existing execution identity differs: '+key)
        add(result_path, 'predictions')
        for path, h in saved['source_files'].items():add(path, 'source_input', h)
        data = read(evidence_path)
        if data['source_files'] != saved['source_files']:
            raise ValueError('Prepared evidence provenance differs')
        for p in baseline_files(data['comparators']['truck_factor']['baseline_cache_key']):add(p,'baseline_cache')
        native = data['manifest']
        cache_key = digest([run['snapshot'],saved['name'],checksum(ROOT/'evaluation/KnowledgeManifest.java'),native['baseline_cache_key']])
        add(OUTPUT/'native_manifests'/(cache_key+'.json'), 'native_file_manifest')
        cases.append(key)
    check_population(cases, (p.parent.name+'/'+p.stem for p in (OUTPUT/'comparisons').glob('*/*.json')))
    for row in refs['repositories']:
        if row.get('source_file'):add(row['source_file'],'reference_source',row['source_sha256'])
    for path, h in ref_protocol['reference_sources'].items():add(path,'reference_source',h)
    for path in (OUTPUT/'protocol.json',OUTPUT/'implementation.json',SOURCE/'protocol.json',SOURCE/'reference_manifest.json',
                 SOURCE/'recovery_ledger.json',ROOT/'dataset/truck_factors.json',ROOT/'evaluation/reference_decisions.json',
                 OUTPUT/'eligibility.json',OUTPUT/'eligibility.csv',OUTPUT/'reference_manifest.json',OUTPUT/'reference_manifest.csv',
                 OUTPUT/'report_artifacts.json',OUTPUT/'report_package.zip'):
        add(path,'protocol_or_catalog')
    if checksum(ROOT/'dataset/truck_factors.json') != refs['catalog_sha256']:
        raise ValueError('Frozen catalog changed')
    if checksum(ROOT/'evaluation/reference_decisions.json') != refs['decisions_sha256']:
        raise ValueError('Reference curation changed')
    for path, h in read(OUTPUT/'report_artifacts.json').items():add(path,'report_or_table',h)
    sources = live_sources()
    for path,h in sources.items():add(path,'live_source',h)
    contract = {'schema_version':1,'scope':'newest-knowledge-coverage-evaluation',
                'files':dict(sorted(files.items())),'roles':{k:sorted(set(v)) for k,v in roles.items()},
                'expected_runs':runs,'frozen_scoring_code':code,'environment':environment(),
                'excluded_dependencies':['unrelated experiments','historical preservation source files','results_archive/'],
                'baseline_policy':'verify pinned native output/log caches and replay native group mapping; no network or automatic reruns',
                'migration_anchor':'existing protocol, execution identities, source-file hashes, and report artifact hashes'}
    CONTRACT.write_text(json.dumps(contract,indent=2)+'\n')
    CONTRACT.with_suffix('.sha256').write_text(checksum(CONTRACT)+'\n')
    print('Sealed newest audit scope:',len(files),'required files;',len(cases),'snapshot runs',flush=True)


def load_contract():
    if not CONTRACT.is_file() or not CONTRACT.with_suffix('.sha256').is_file():
        raise ValueError('Newest audit scope is missing; restore audit_scope.json and audit_scope.sha256')
    if checksum(CONTRACT) != CONTRACT.with_suffix('.sha256').read_text().strip():
        raise ValueError('Newest audit scope checksum differs')
    contract = read(CONTRACT)
    if contract.get('schema_version') != 1 or contract.get('scope') != 'newest-knowledge-coverage-evaluation':
        raise ValueError('Unsupported audit scope')
    return contract


def check_baseline(data, evidence, bundle, tool_fingerprint):
    from api.truck_factor import parse_output
    from evaluation.bus_factor.reference import map_selection
    selected = data['comparators']['truck_factor']; key = selected['baseline_cache_key']
    cached = read(SOURCE/'baseline_cache'/key/'result.json'); identity = cached['identity']
    if cached['status'] != 'completed' or cached['cache_key'] != key:
        raise ValueError('Native baseline did not complete')
    if identity['snapshot'] != data['run']['snapshot'] or identity['repository'] != bundle['baseline_alias']:
        raise ValueError('Native baseline snapshot/alias differs')
    if any(identity.get(k) != v for k,v in tool_fingerprint.items()):
        raise ValueError('Native baseline tool/configuration differs')
    for name,h in cached['logs'].items():
        if checksum(SOURCE/'baseline_cache'/key/name) != h:raise ValueError('Native baseline log differs')
    parsed = parse_output((SOURCE/'baseline_cache'/key/'stdout.txt').read_text())
    if any(cached[k] != v for k,v in parsed.items()):raise ValueError('Native output parsing differs')
    mapped = map_selection(cached,evidence,Path(bundle['checkout']),data['run']['snapshot'],
                           bundle['baseline_alias'],ROOT/'Truck-Factor/gittruckfactor/repo_info/alias.txt')
    if mapped != selected:raise ValueError('Native author-group selection replay differs')
    return cached


def rebuild_evidence(data, raw, side, bundle, history, references, tool_fingerprint):
    from api.server import weighted_entries, bus_factor, DEFAULT_WEIGHTS
    from evaluation.bus_factor.reference import git, reconstruct, resolve_reference
    from evaluation.bus_factor.knowledge import implementation, reviews_at, tracked
    from evaluation.reference_sources import digest
    run = data['run'];checkout = Path(bundle['checkout'])
    if not checkout.resolve().is_relative_to((SOURCE/'checkouts').resolve()):
        raise ValueError('Git checkout is outside the latest input collection')
    reachable = set(git(checkout,'rev-list',run['snapshot']).decode().splitlines())
    evidence = reconstruct(raw,side,run['snapshot'],reachable,run['cutoff'])
    row = references[data['name']]
    if data['reference'] != resolve_reference(row,evidence) or data['numeric_label'] != row['numeric_label']:
        raise ValueError('Reference/identity reconstruction differs')
    if data['actors'] != evidence.identities.actors:raise ValueError('Prepared identity registry differs')
    proof = read(SOURCE/'repository_identities'/(data['name']+'.json'))
    if proof['canonical_repository'] != data['repository'] or data['repository'] != bundle['repository']:
        raise ValueError('Historical repository identity differs')
    native = bus_factor(weighted_entries(evidence.counts(),DEFAULT_WEIGHTS),.5)
    current = {'native_bus_factor':native['bus_factor'],'unresolved_units':[],
               'units':[{'unit_id':p['actor_id'],'actor_ids':[p['actor_id']]} for p in native['developers']],
               'developers':native['developers']}
    if current != data['comparators']['default']:raise ValueError('Current RepoAtlas selection replay differs')
    ranked = sorted(weighted_entries(evidence.counts(),DEFAULT_WEIGHTS),key=lambda e:(
        -e['contribution'],e.get('github_id') is None,e.get('github_id') or 0,e.get('email') or ''))
    if [p['actor_id'] for p in ranked if p['contribution']>0] != data['current_ranking']:
        raise ValueError('Current RepoAtlas ranking replay differs')
    baseline = check_baseline(data,evidence,bundle,tool_fingerprint)
    manifest = data['manifest'];tree = tracked(checkout,run['snapshot'])
    key = digest([run['snapshot'],data['name'],checksum(ROOT/'evaluation/KnowledgeManifest.java'),manifest['baseline_cache_key']])
    if read(OUTPUT/'native_manifests'/(key+'.json')) != manifest:
        raise ValueError('Prepared native file manifest differs from its recorded extraction')
    if manifest['snapshot'] != run['snapshot'] or manifest['repository'] != data['repository']:
        raise ValueError('Native file manifest scope differs')
    if tree != manifest['tree_modes'] or sorted(p for p,m in tree.items() if m in ('100644','100755')) != manifest['all_regular_files']:
        raise ValueError('Snapshot tracked-file universe differs')
    files = manifest['files']
    if len(set(files)) != len(files) or len(files) != manifest['file_count'] or not set(files)<=set(tree):
        raise ValueError('Native eligible-file universe differs')
    for developer in baseline['developers']:
        if abs(100*developer['files']/len(files)-developer['file_percentage'])>.00501:
            raise ValueError('Native file denominator differs from baseline output')
    impl,diagnostics = implementation(evidence,history,set(files)|set(manifest['all_regular_files']))
    if impl != data['implementation'] or diagnostics != data['diagnostics']:
        raise ValueError('Git-derived file knowledge evidence differs')
    recovered = read(OUTPUT/'reviews'/(data['name']+'.json'))
    if reviews_at(evidence,recovered,run['cutoff']) != data['reviews']:
        raise ValueError('Review-to-file evidence replay differs')


def audit():
    contract = load_contract()
    verify_files(contract['files'])
    if environment() != contract['environment']:raise ValueError('Audit runtime environment changed')
    from evaluation.bus_factor.knowledge import freeze, TOOL
    from evaluation.bus_factor.reference import coverage, fingerprint, git
    from evaluation.reference_sources import digest
    from evaluation.bus_factor.knowledge import parse_raw_log
    from evaluation.bus_factor import knowledge as model
    freeze()
    verify_scoring_sources(contract['frozen_scoring_code'],model.code_hashes(),contract.get('presentation_sources'))
    execution = read(OUTPUT/'implementation.json')
    if execution['code'] != contract['frozen_scoring_code'] or execution['rules_frozen_sha256'] != checksum(OUTPUT/'protocol.json'):
        raise ValueError('Execution provenance differs from frozen rules/code')
    tool = fingerprint(TOOL)
    if tool != read(OUTPUT/'protocol.json')['tool']:raise ValueError('Frozen native tool changed')
    refs = read(SOURCE/'reference_manifest.json'); rows = {r['name']:r for r in refs['repositories']}
    ledger = read(SOURCE/'recovery_ledger.json'); eligibility = read(OUTPUT/'eligibility.json')
    expected = expected_runs(eligibility,refs,ledger)
    if expected != contract['expected_runs']:raise ValueError('Frozen evaluation cohort changed')
    paths = sorted((OUTPUT/'comparisons').glob('*/*.json'))
    check_population(expected,(p.parent.name+'/'+p.stem for p in paths))
    check_population(expected,(p.parent.name+'/'+p.stem for p in (OUTPUT/'evidence').glob('*/*.json')))
    records = []; prepared_names = sorted({key.split('/')[0] for key in expected})
    for name in prepared_names:
        bundle = {**ledger[name],'baseline_alias':rows[name]['repository']}
        raw,side = read(bundle['raw_path']),read(bundle['side_path'])
        coverage(raw,side,checksum(bundle['raw_path']))
        history = read(OUTPUT/'histories'/(name+'.json'))
        tip = max(bundle['runs'],key=lambda r:r['cutoff'])['snapshot']
        log = git(Path(bundle['checkout']),'log','--no-merges','--root','--raw','--no-abbrev','--no-renames',
                  '-z','--format=COMMIT%x00%H%x00',tip,'--')
        if history['tip'] != tip or history['events'] != parse_raw_log(log) or history['raw_log_sha256'] != digest(log.hex()):
            raise ValueError('Git file-history replay differs: '+name)
        for run in bundle['runs']:
            saved = read(OUTPUT/'comparisons'/name/(run['label']+'.json'))
            data = read(OUTPUT/'evidence'/name/(run['label']+'.json'))
            if saved['run'] != run or data['run'] != run or saved['code'] != contract['frozen_scoring_code']:
                raise ValueError('Run snapshot/date/code differs')
            if data['source_files'] != saved['source_files']:raise ValueError('Evidence provenance differs')
            identity = digest([checksum(OUTPUT/'evidence'/name/(run['label']+'.json')),
                               checksum(OUTPUT/'protocol.json'),saved['code']])
            if saved['identity'] != identity:raise ValueError('Frozen execution identity differs')
            rebuild_evidence(data,raw,side,bundle,history,rows,tool)
            replay = model.evaluate(data)
            if any(saved[k] != v for k,v in replay.items()):raise ValueError('Model/metric replay differs: '+name)
            records.append(saved)
        print(name, 'Git, inputs, comparators, and all variants verified',flush=True)
    records.sort(key=lambda r:(r['name'],r['run']['label']))
    if model.summaries(records) != read(OUTPUT/'summary.json'):raise ValueError('Aggregate summary differs')
    with tempfile.TemporaryDirectory(prefix='repoatlas-current-audit-') as tmp:
        temp = Path(tmp)
        previous = model.OUTPUT;model.OUTPUT = temp
        try:model.tables(records)
        finally:model.OUTPUT = previous
        for filename in ('summary.json','summary.csv','per_repository.csv','matched_size.csv','review_ablation.csv'):
            if (temp/filename).read_bytes() != (OUTPUT/filename).read_bytes():
                raise ValueError('Regenerated export differs: '+filename)
        from evaluation.bus_factor import knowledge as renderer
        (temp/'comparisons').symlink_to(OUTPUT/'comparisons',target_is_directory=True)
        (temp/'evidence').symlink_to(OUTPUT/'evidence',target_is_directory=True)
        (temp/'eligibility.json').write_bytes((OUTPUT/'eligibility.json').read_bytes())
        previous = renderer.OUTPUT;renderer.OUTPUT = temp
        try:renderer.report()
        finally:renderer.OUTPUT = previous
        if (temp/'report.md').read_bytes() != (OUTPUT/'report.md').read_bytes():raise ValueError('Regenerated report differs')
        if (temp/'method_labels.json').read_bytes() != (OUTPUT/'method_labels.json').read_bytes():raise ValueError('Regenerated method labels differ')
        for png in (OUTPUT/'figures').glob('*.png'):
            if checksum(temp/'figures'/png.name) != checksum(png):raise ValueError('Regenerated figure differs')
    with zipfile.ZipFile(OUTPUT/'report_package.zip') as package:
        if package.testzip() is not None:raise ValueError('Report package CRC failure')
        for name in ('report.md','method_labels.json','summary.json','summary.csv','per_repository.csv','matched_size.csv','review_ablation.csv'):
            if package.read(name) != (OUTPUT/name).read_bytes():raise ValueError('Report package export differs: '+name)
    result = {'status':'passed','scope':contract['scope'],'audit_schema_version':1,
              'required_files_verified':len(contract['files']),'repositories_accounted_for':len(eligibility),
              'repositories_prepared':len(prepared_names),'snapshot_runs':len(records),
              'model_metric_replays':sum(len(r['metrics']) for r in records),'raw_evidence_rebuilt':True,
              'repoatlas_comparator_replayed':True,'truck_factor_native_cache_and_groups_verified':True,
              'tables_report_and_figures_regenerated':True,'historical_archive_files_required':0,'model_calls':0,
              'scope_manifest_sha256':checksum(CONTRACT),'protocol_sha256':checksum(OUTPUT/'protocol.json'),
              'presentation_sources':contract.get('presentation_sources',{}),
              'frozen_scoring_code':contract['frozen_scoring_code']}
    (OUTPUT/'audit.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2),flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('seal','run'))
    args = parser.parse_args()
    seal() if args.command == 'seal' else audit()


if __name__ == '__main__':main()
