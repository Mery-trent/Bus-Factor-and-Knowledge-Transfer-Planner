"""Recover native Git author groups without inventing human identity merges."""
from collections import defaultdict
from functools import lru_cache
import hashlib
from pathlib import Path
import subprocess
import unicodedata


def git_alias(value):
    value = unicodedata.normalize('NFD', value or '')
    return ''.join(c for c in value if not '\u0300' <= c <= '\u036f').replace('ł', 'l').replace('Ł', 'L').replace(';', '&').casefold()


@lru_cache(maxsize=64)
def native_author_groups(checkout, snapshot, repository, alias_path):
    """Replay upstream exact-email/name unions at the immutable Git snapshot.

    These are the baseline's author units, not independently verified people.
    No fuzzy matching, volume-based choice, or cross-account ownership inference.
    """
    checkout, alias_path = Path(checkout), Path(alias_path)
    prefix = ['git', '--git-dir='+str(checkout/'.git'), '-c', 'core.bare=true',
              '-c', 'mailmap.file=/dev/null', '-c', 'mailmap.blob='+snapshot+':.mailmap']
    raw = subprocess.check_output(prefix+['log', snapshot, '--format=%H%x00%aN%x00%aE%x00%cN%x00%cE%x00'], stderr=subprocess.DEVNULL)
    fields = raw.decode('utf-8', errors='replace').split('\0')
    records, parent = [], {}
    def find(key):
        parent.setdefault(key, key)
        while parent[key] != key:
            parent[key] = parent[parent[key]]; key = parent[key]
        return key
    def union(a, b):
        a, b = find(a), find(b)
        if a != b:
            parent[max(a, b)] = min(a, b)
    for offset in range(0, len(fields)-1, 5):
        sha, name, email, committer, committer_email = fields[offset:offset+5]
        sha = sha.strip()
        if not name and not email:
            name, email = committer, committer_email
        n, e = git_alias(name), git_alias(email)
        if not n and not e:
            continue
        key = 'email:'+e if e else 'name:'+n
        find(key)
        if n:
            union(key, 'name:'+n)
        records.append((sha, name, email, key))
    alias_bytes = alias_path.read_bytes() if alias_path.exists() else b''
    for line in alias_bytes.decode('utf-8', errors='replace').splitlines():
        parts = line.split(';')
        if len(parts) >= 3 and parts[0] == repository:
            a, b = 'name:'+git_alias(parts[1]), 'name:'+git_alias(parts[2])
            if a in parent and b in parent:
                union(a, b)
    groups = defaultdict(lambda: {'commits': set(), 'names': set(), 'emails': set()})
    for sha, name, email, key in records:
        group = groups[find(key)]
        group['commits'].add(sha); group['names'].add(name)
        if email:
            group['emails'].add(email)
    lookup = defaultdict(list)
    for group in groups.values():
        group = {key: sorted(values) for key, values in group.items()}
        group['snapshot'] = snapshot
        group['alias_rules_sha256'] = hashlib.sha256(alias_bytes).hexdigest()
        group['git_author_records_sha256'] = hashlib.sha256(raw).hexdigest()
        for name in {git_alias(n) for n in group['names']}:
            lookup[name].append(group)
    return dict(lookup)
