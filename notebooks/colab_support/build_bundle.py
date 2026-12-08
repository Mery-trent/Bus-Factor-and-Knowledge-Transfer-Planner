"""Build the upload ZIP from explicitly selected project files; no credentials."""
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[2]
DEST = ROOT / "output/colab/semarc_colab_bundle.zip"
REPOS = ("sandstorm-io-capnproto", "electron-electron")


def main():
    files = {
        ROOT / "data_preprocessing/generate_clusters.py": "data_preprocessing/generate_clusters.py",
        ROOT / "notebooks/colab_support/run_clustering.py": "colab_support/run_clustering.py",
    }
    semarc = ROOT / "TSE2025SemArc/SemArc"
    for relative in ("SemArc.py", "cluster_project.py", "settings.py",
                     "ext_tools/depends-0.9.7.jar", "ext_tools/mojo.jar",
                     "ext_tools/ctags_linux/ctags", "ext_tools/enre/bash/bash_out_depends.json",
                     "experiment/sentence2matrix.py"):
        files[semarc / relative] = "TSE2025SemArc/SemArc/" + relative
    for directory in ("algorithm", "utils", "stopwords"):
        for path in (semarc / directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and (
                    path.suffix == ".py" or directory == "stopwords"):
                files[path] = path.relative_to(ROOT).as_posix()
    for repo in REPOS:
        for kind in ("metadata", "structures"):
            path = ROOT / "dataset/historical_structures" / kind / f"{repo}.json"
            files[path] = path.relative_to(ROOT).as_posix()
        for path in (ROOT / "dataset/semarc_clusters" / repo).rglob("summary_cache/*.json"):
            files[path] = path.relative_to(ROOT).as_posix()
    DEST.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(DEST, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, relative in sorted(files.items(), key=lambda pair: pair[1]):
            archive.write(path, relative)
    print(f"{DEST}: {len(files)} files, {DEST.stat().st_size / 1024**2:.1f} MiB")


if __name__ == "__main__":
    main()
