import os
import json
from pathlib import Path
import re

ROOT = os.getcwd()
DATASET_DIR = os.path.join(ROOT,"dataset")
OUTPUT_DIR = os.path.join(DATASET_DIR,"output")
AUTHOR_DIR = os.path.join(DATASET_DIR,"authors")
COMPONENTS_DIR = os.path.join(DATASET_DIR,"semarc_clusters")


def repository_results(root, dataset):
    """Keep frozen cohort scoring beside its judge result; preserve other datasets."""
    root = Path(root)
    if not isinstance(dataset, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", dataset) or dataset in {".", ".."}:
        raise ValueError("Dataset must be a name, not a path")
    catalogs = [root / "dataset/selected_cohort_2026-12-01.json"]
    catalogs.extend(sorted((root / "dataset/evaluation_cohorts").glob("*.json")))
    for catalog in catalogs:
        if not catalog.is_file():
            continue
        for project in json.loads(catalog.read_text())["projects"]:
            if project["name"] == dataset:
                repository = project["github_repository"]
                if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or any(
                        part in {".", ".."} for part in repository.split("/")):
                    raise ValueError(f"Invalid repository name: {repository}")
                return root / "results/evaluation" / repository.replace("/", "--")
    if dataset.startswith("eval-20261201-"):
        raise ValueError(f"Evaluation dataset is missing from the frozen cohort catalog: {dataset}")
    return root / "results" / dataset
