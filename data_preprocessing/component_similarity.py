"""Snapshot-bound semantic artifacts. Heavy model dependencies load only in the worker."""
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import tempfile

MODEL = "sentence-transformers/all-MiniLM-L6-v2"
REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
MODEL_PATH = "/opt/component-embedding-model"
ARTIFACT = "component_similarity.json"
VERSION = 1


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def inputs(directory):
    directory = Path(directory)
    summaries = json.loads((directory / "CodeSem.json").read_text())["summary"]
    groups = json.loads((directory / "cluster_result.json").read_text())["structure"]
    texts = {}
    for item in summaries:
        path, text = item["file"], item["Functionality"]
        if path in texts or not isinstance(text, str) or not text.strip():
            raise ValueError("Missing or duplicated file functionality summaries.")
        texts[path] = text.strip()
    components, assigned = [], set()
    for group in groups:
        files = sorted(item["name"] for item in group["nested"])
        if not files or len(set(files)) != len(files) or assigned.intersection(files) or not set(files) <= texts.keys():
            raise ValueError("Component membership and file summaries do not match.")
        assigned.update(files)
        components.append({"id": str(group["name"]), "label": group["label"], "files": files})
    components.sort(key=lambda c: c["id"])
    if not components or len({c["id"] for c in components}) != len(components) or assigned != texts.keys():
        raise ValueError("Semantic inputs have incomplete component coverage.")
    return texts, components


def provenance(repo, commit, texts, components):
    return {"version": VERSION, "repo": repo, "commit": commit, "model": MODEL,
            "revision": REVISION, "summaries_hash": digest(texts), "membership_hash": digest(components)}


def build_artifact(directory, repo, commit, encode):
    """Encode sorted summaries in a shared space, then average normalized vectors."""
    import numpy as np
    texts, components = inputs(directory)
    paths = sorted(texts)
    vectors = np.asarray(encode([texts[path] for path in paths]), dtype=float)
    if vectors.ndim != 2 or vectors.shape[0] != len(paths) or vectors.shape[1] == 0 or not np.isfinite(vectors).all():
        raise ValueError("The embedding model returned invalid file vectors.")
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if (norms <= 0).any():
        raise ValueError("The embedding model returned empty file vectors.")
    vectors /= norms
    lookup = dict(zip(paths, vectors))
    pooled = np.asarray([np.mean([lookup[f] for f in c["files"]], axis=0) for c in components])
    norms = np.linalg.norm(pooled, axis=1, keepdims=True)
    if (norms <= 0).any():
        raise ValueError("A component has an empty semantic vector.")
    pooled /= norms
    matrix = np.clip(pooled @ pooled.T, 0, 1)
    return {**provenance(repo, commit, texts, components), "components": components, "similarities": matrix.tolist()}


@lru_cache(maxsize=16)
def _read_artifact(directory, repo, commit, stamps):
    # File stamps invalidate this bounded cache when source/artifact files change.
    texts, components = inputs(directory)
    artifact = json.loads((Path(directory) / ARTIFACT).read_text())
    if any(artifact.get(k) != v for k, v in provenance(repo, commit, texts, components).items()):
        raise ValueError("Semantic data is stale. Reprocess this repository to prepare it again.")
    if artifact.get("components") != components:
        raise ValueError("Semantic component mapping is incomplete.")
    matrix = artifact["similarities"]
    n = len(components)
    if len(matrix) != n or any(len(row) != n for row in matrix):
        raise ValueError("Semantic data has an invalid matrix shape.")
    for i, row in enumerate(matrix):
        for j, value in enumerate(row):
            if not isinstance(value, (float, int)) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Semantic data has invalid similarity scores.")
            if abs(value - matrix[j][i]) > 1e-6 or (i == j and abs(value - 1) > 1e-6):
                raise ValueError("Semantic data has an invalid similarity matrix.")
    return artifact


def read_artifact(directory, repo, commit):
    directory = Path(directory).resolve()
    stamps = tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in
                   (directory / "CodeSem.json", directory / "cluster_result.json", directory / ARTIFACT))
    return _read_artifact(str(directory), repo, commit, stamps)


def prepare(directory, repo, commit):
    directory = Path(directory)
    try:
        read_artifact(directory, repo, commit)
        return
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    if json.loads((Path(MODEL_PATH) / "provenance.json").read_text()) != {"model": MODEL, "revision": REVISION}:
        raise ValueError("Rebuild the SemArc image to install the expected embedding model.")
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_PATH, device="cpu", local_files_only=True)
    result = build_artifact(directory, repo, commit,
                            lambda texts: model.encode(texts, batch_size=32, show_progress_bar=False))
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(result, file)
            file.close()
            temporary.replace(directory / ARTIFACT)
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("repo")
    parser.add_argument("commit")
    args = parser.parse_args()
    prepare(args.directory, args.repo, args.commit)
