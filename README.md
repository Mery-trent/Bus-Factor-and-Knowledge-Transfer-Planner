# Repo Atlas

Repo Atlas builds a knowledge graph from GitHub activity and source-code components. Use it to estimate project and component bus factors, explore the effect of losing key contributors, and identify candidates for knowledge transfer.

## Repository structure

| Path | Contents |
| --- | --- |
| [`repo_selection/`](repo_selection/) | Screens GitHub repositories and collects evaluation cohorts. |
| [`data_preprocessing/`](data_preprocessing/) | Enriches pull requests, resolves developers, and prepares source clusters and component similarities. |
| [`graph_construction/`](graph_construction/) and [`coverage/`](coverage/) | Import the Neo4j graph and calculate contribution scores and bus factors for the dashboard. |
| [`evaluation/`](evaluation/) | Historical bus-factor comparisons, signal ablations, knowledge-transfer judging, and the frozen replay workflow. |
| [`api/`](api/) and [`frontend/`](frontend/) | Python API and React dashboard. |
| [`docker/`](docker/) and [`compose.yaml`](compose.yaml) | API container, SemArc worker, and Neo4j stack. |
| `TSE2025SemArc/` and `Truck-Factor/` | Separate checkouts for source clustering and the baseline tool. |
| `dataset/` and `results/` | Local exports, prepared data, evaluation inputs, and generated results. Both directories are gitignored. |

[`run_pipeline.py`](run_pipeline.py) is the entry point for frozen evaluation replay and historical dataset processing. The [pipeline reference](docs/pipeline-reference.md) covers individual preprocessing steps, graph relationships, and scoring details.

## Setup

### Clone the repositories

Install Git, then run these commands. The Docker build expects both tool checkouts inside the Repo Atlas checkout at the paths shown.

```sh
git clone https://github.com/RahfayS/Bus-Factor-and-Knowledge-Transfer-Planner.git
cd Bus-Factor-and-Knowledge-Transfer-Planner
git clone https://github.com/RahfayS/TSE2025SemArc.git TSE2025SemArc
git clone https://github.com/aserg-ufmg/Truck-Factor.git Truck-Factor
```

The SemArc fork supplies the clustering code under `TSE2025SemArc/SemArc/`. Truck-Factor supplies the baseline that the API image builds with Maven. To replay only the frozen evaluations, clone Repo Atlas and obtain the evaluation ZIP.

### Configure credentials

From the Repo Atlas root, copy [`.env.example`](.env.example) on first setup. Set the values needed for your workflow in `.env`.

```sh
cp -n .env.example .env
```

| Variable | When to set it |
| --- | --- |
| `GITHUB_TOKEN` (or `GH_TOKEN`) | Collect a GitHub repository or fetch uncached pull request and review evidence. |
| `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) | Generate source summaries and component labels with Gemini, or run a fresh knowledge-transfer judge. |
| `GROQ_API_KEY` | Generate source summaries and component labels with Groq. |
| `NEO4J_PASSWORD` | Start the Compose database. Use a local password of at least eight characters. Compose sets the username to `neo4j`. |

Choose one summarization provider when processing a repository. Local Ollama can summarize and label source with `qwen2.5:0.5b` without a cloud key. Frozen evaluation replay uses archived evidence and judgments, so it requires no credentials or database.

## The three evaluations

### Bus factor

The bus factor estimates how many key developers need to leave before coverage or contribution falls past a defined threshold. The historical study compares predicted counts and developer sets with historical reference labels. **Repo Atlas Coverage** uses implementation and verified file-level review evidence to identify who knows each file, then removes developers until fewer than half the eligible files remain covered. The study compares Coverage with the commit-authorship-based **Truck-Factor** baseline on the same snapshots. The historical comparison also reports the dashboard's weighted-activity estimator. Developer-set F1 and count error capture different aspects of agreement with the reference.

### Signal ablation

The ablation measures how much each activity signal changes the bus-factor estimates. It covers commits, PR openings, PR closures, submitted PR reviews, PR discussion comments, and issue comments. The dashboard experiment drops one weight at a time and measures changes in developer-set F1 and count error. The file-level experiment compares full Coverage with each signal removed and with each signal used alone. It uses prepared evidence that maps activity to files.

### LLM-as-a-judge knowledge transfer

The judge rates whether eligible developers are plausible recipients of knowledge about a target component. Gemini sees evidence for each candidate with strategy names and rankings hidden. It cites supporting evidence or abstains when evidence is insufficient. The study compares recipient readiness, contribution gain, relative coverage growth, and semantic similarity plus coverage growth with random and most-active eligible baselines. Repository-level tuning and held-out splits support evaluation on separate projects. The ratings measure plausibility from the available evidence. Actual transfer outcomes would require observing developers after a transfer.

## Run the evaluation pipeline

Install [uv](https://docs.astral.sh/uv/) and use Python 3.12 or newer. Obtain the frozen `evaluation-inputs.zip` that matches this checkout. The ZIP is distributed separately and expands to about 3 GB. Place it at `results/evaluation-inputs.zip`, or give `--archive` its local path or HTTP(S) URL.

From the repository root, install the plotting dependencies and replay all three evaluations.

```sh
uv sync --locked --no-install-project --extra evaluation-plots
uv run --no-sync python run_pipeline.py reproduce-evaluations --archive results/evaluation-inputs.zip
```

The pipeline verifies the ZIP's SHA-256 checksum, restores the inputs to `results/evaluation_inputs/`, and checks regenerated results against archived outputs. Look in `results/reproduced_evaluations/` for:

| Output directory | Contents |
| --- | --- |
| `knowledge_coverage/` and `reference_comparison/` | Coverage scores, historical comparisons, tables, and figures. |
| `rq2_signal_ablation/` | Dashboard ablation tables and file-level scores, report, and figures in `coverage/`. |
| `transfer_readiness/` | Reports from the archived tuning and held-out judgments. |

To replay an individual study, pass `--study coverage`, `--study historical`, `--study rq2`, or `--study transfer`. The `rq2` option runs both ablations. Choose a new `--output` directory for each replay. Verified inputs are reused.

```sh
uv run --no-sync python run_pipeline.py reproduce-evaluations \
  --archive results/evaluation-inputs.zip --study rq2 --output results/reproduced-rq2
```

For a fresh cohort, use `uv run --no-sync python -m repo_selection --help` to see the screening and collection commands. Once you have repository exports and snapshot metadata, follow the [historical dataset pipeline](docs/pipeline-reference.md#run-the-complete-dataset-pipeline) to build and score graphs. Use `uv run --no-sync python -m evaluation.knowledge_transfer.transfer_judge --help` for the live judge's capture, prepare, run, and report commands. Live judging requires the `genai` Python extra and a Gemini key.

## Run the web application

Start Docker Desktop or Docker Engine with Docker Compose v2.24+, and install Node.js with npm for the frontend. Compose starts **Neo4j** with Graph Data Science, the **SemArc** worker, and the **Python API**. The SemArc image targets `linux/amd64`, including when Docker runs it on Apple Silicon.

With both tool checkouts in place and `NEO4J_PASSWORD` set in `.env`, run these commands from the project root.

```sh
docker compose up --build -d --wait
npm ci --prefix frontend
npm run dev --prefix frontend
```

| Service | Default address |
| --- | --- |
| Dashboard | [http://127.0.0.1:5173](http://127.0.0.1:5173), or the Local URL printed by Vite |
| API health check | [http://127.0.0.1:8000/api/health](http://127.0.0.1:8000/api/health) |
| Neo4j Browser | [http://127.0.0.1:7474](http://127.0.0.1:7474), with username `neo4j` and your `NEO4J_PASSWORD` |
| Neo4j Bolt | `bolt://127.0.0.1:7687` |

On a fresh database, the dashboard shows a sample graph. To import a repository, set the GitHub token and your chosen provider credentials, then select **Add repository**, choose the repository and source-summary provider, and click **Process repository**. When the job completes, open its graph or bus-factor analysis. For Ollama, run it on the host, use `ollama pull qwen2.5:0.5b`, and make its listener reachable from Docker. Compose uses `http://host.docker.internal:11434` by default. Set `COMPOSE_OLLAMA_BASE_URL` in `.env` if your listener uses another address.

The API reads `.env` when its container starts. After editing credentials, recreate it with `docker compose up -d --force-recreate api`. If you change `API_PORT`, update the Vite proxy in [`frontend/vite.config.ts`](frontend/vite.config.ts) to match. To inspect or stop the stack, run the following commands. `docker compose down` retains the Neo4j volumes.

```sh
docker compose ps
docker compose logs --tail=100 api semarc neo4j
docker compose down
```

## AI disclosure

The generative AI coding tool GPT-6.2 Sol was used to implement Repo Atlas, specifically for the development of source code.
