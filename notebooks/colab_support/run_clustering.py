"""Run the project's clustering pipeline on Linux without Docker."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from data_preprocessing import generate_clusters as pipeline

REPOS = ("sandstorm-io-capnproto", "electron-electron")


def stage_source(url, commit, language, checkout, source):
    """Fetch only the selected snapshot rather than Electron's entire history."""
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "fetch", "--quiet", "--depth=1", url, commit], check=True)
    subprocess.run(["git", "-C", str(checkout), "checkout", "--quiet", "--detach", "FETCH_HEAD"], check=True)
    resolved = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    if resolved != commit:
        raise ValueError(f"Snapshot mismatch: {resolved} != {commit}")
    tree = subprocess.check_output(["git", "-C", str(checkout), "ls-tree", "-rz", commit])
    files = []
    for record in tree.split(b"\0"):
        if not record:
            continue
        entry, filename = record.split(b"\t", 1)
        path = Path(os.fsdecode(filename))
        if entry.split()[0] not in (b"100644", b"100755") or path.suffix not in pipeline.LANGUAGE_EXTENSIONS[language]:
            continue
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(checkout / path, target)
        files.append(path.as_posix())
    if not files:
        raise RuntimeError("No eligible source files in the selected snapshot")
    return sorted(files)


def run_semarc(work, project, language):
    semarc = ROOT / "TSE2025SemArc/SemArc"
    python = os.environ["SEMARC_PYTHON"]
    source = work / "source" / project
    deps = work / "deps"
    deps.mkdir(exist_ok=True)
    subprocess.run([
        "java", "-Xmx2g", "-jar", "ext_tools/depends-0.9.7.jar",
        "--detail", "--output-self-deps", "-f=json", "-s", "-p", "/",
        "-d", str(deps), "--auto-include", "cpp", str(source), "depends",
    ], cwd=semarc, check=True)
    graphs = sorted(deps.glob("*.json"))
    if len(graphs) != 1:
        raise RuntimeError(f"Expected one Depends graph; found {len(graphs)}")
    subprocess.run([
        python, "SemArc.py", str(source), "--dependency-json", str(graphs[0]),
        "-s", "stopwords/stopwords.txt", "-c", str(work / "CodeSem.json"),
        "--cache_dir", str(work / "cache"), "-o", str(work / "results"), "--no_fig",
    ], cwd=semarc, check=True)
    result = work / "results" / project / "cluster_result.json"
    if not result.is_file():
        raise RuntimeError("SemArc did not produce cluster_result.json; inspect its log above.")
    return pipeline.read_json(result)


class TransientRetries:
    def invoke_prompt(self, system_prompt, prompt, *, task):
        # The ordinary pipeline already retries 429. Also retry transient server
        # failures, which interrupted the original runs of these two projects.
        for attempt in range(6):
            try:
                return super().invoke_prompt(system_prompt, prompt, task=task)
            except RuntimeError as error:
                cause = error.__cause__
                code = getattr(cause, "code", None) or getattr(cause, "status_code", None)
                if code not in (500, 502, 503, 504) or attempt == 5:
                    raise
                delay = min(2 ** (attempt + 1), 60)
                print(f"Temporary provider error {code}; retrying in {delay}s", flush=True)
                time.sleep(delay)


class ColabGemini(TransientRetries, pipeline.GenAI):
    pass


class ColabGroq(TransientRetries, pipeline.Groq):
    pass


class LocalGPU(pipeline.SourceSummarizer):
    """Run source summaries and component labels entirely on Colab's CUDA GPU."""
    provider = "local_gpu"

    def __init__(self, model="Qwen/Qwen2.5-Coder-3B-Instruct"):
        self.model = model
        self.network = None

    def check_model(self):
        if self.network is not None:
            return
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        if not torch.cuda.is_available():
            raise RuntimeError("No CUDA GPU. In Colab choose Runtime > Change runtime type > T4 GPU.")
        self.tokenizer = AutoTokenizer.from_pretrained(self.model)
        self.network = AutoModelForCausalLM.from_pretrained(
            self.model, torch_dtype=torch.float16, device_map={"": 0},
            attn_implementation="sdpa").eval()
        if any(parameter.device.type != "cuda" for parameter in self.network.parameters()):
            raise RuntimeError("The model must be fully loaded on the GPU.")
        print(f"Local model: {self.model}; CUDA device: {torch.cuda.get_device_name(0)}", flush=True)
        self.calls = 0

    def invoke_prompt(self, system_prompt, prompt, *, task):
        import torch
        self.check_model()
        text = self.tokenizer.apply_chat_template([
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ], tokenize=False, add_generation_prompt=True)
        inputs = self.tokenizer([text], return_tensors="pt", add_special_tokens=False).to("cuda:0")
        length = inputs["input_ids"].shape[1]
        budget = 64 if system_prompt == pipeline.LABEL_SYSTEM_PROMPT else 160
        limit = min(int(self.network.config.max_position_embeddings), 24576)
        if length + budget > limit:
            raise RuntimeError(f"{task} needs {length + budget} tokens (GPU limit {limit}); "
                               "input was not truncated. Clusters/checkpoints remain saved.")
        with torch.inference_mode():
            generated = self.network.generate(
                **inputs, max_new_tokens=budget, do_sample=False, use_cache=True,
                pad_token_id=self.tokenizer.eos_token_id)
        result = self.tokenizer.decode(generated[0, length:], skip_special_tokens=True).strip()
        self.calls += 1
        if self.calls == 1 or self.calls % 25 == 0:
            print(f"GPU generations: {self.calls}; peak allocated VRAM: "
                  f"{torch.cuda.max_memory_allocated() / 1024**3:.2f} GiB", flush=True)
        return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", choices=REPOS, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--provider", choices=("local_gpu", "genai", "groq"), default="local_gpu")
    parser.add_argument("--model")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    metadata = pipeline.read_json(
        ROOT / "dataset/historical_structures/metadata" / f"{args.repo}.json")
    result_dir = output / args.repo / metadata["selected_commit"]
    # Reuse completed clusters, and allow a failed labeling step to resume
    # without running dependency extraction and clustering again.
    defaults = {"local_gpu": "Qwen/Qwen2.5-Coder-3B-Instruct", "genai": pipeline.GENAI_MODEL,
                "groq": pipeline.GROQ_MODEL}
    model = args.model or defaults[args.provider]
    summarizer = {"local_gpu": LocalGPU, "genai": ColabGemini, "groq": ColabGroq}[args.provider](model)
    if (result_dir / "cluster_result.json").is_file():
        clusters = pipeline.read_json(result_dir / "cluster_result.json")
        if all(group.get("label") for group in clusters["structure"]):
            print(f"Already complete: {result_dir}")
            return
        checkpoint = pipeline.SummaryCheckpoint(result_dir, summarizer)
        pipeline.create_cluster_labels(result_dir / "cluster_result.json", summarizer,
                                       summary_cache_path=checkpoint.path)
        print(f"Labels completed: {result_dir}")
        return
    pipeline.run_semarc = run_semarc
    pipeline.stage_source = stage_source
    # This notebook exports clusters and labels only. Recommendation embeddings
    # can be prepared later using the project's --prepare-similarity command.
    pipeline.prepare_similarities = lambda *args: print("Recommendation embeddings skipped (clustering only).")
    result = pipeline.process_repo(args.repo, metadata, "C/C++", output, summarizer)
    print(result)


if __name__ == "__main__":
    main()
