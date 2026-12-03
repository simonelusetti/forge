# forge

Minimal experiment management for Python projects using [Hydra](https://hydra.cc/) and [OmegaConf](https://omegaconf.readthedocs.io/).

Forge tracks experiments by hashing their config, stores run metadata and metrics on disk, and provides a CLI to query, compare, and manage results — without requiring a server or database.

## Installation

```bash
pip install -e /path/to/forge
```

Optional Bash completion:

```bash
echo 'eval "$(register-python-argcomplete forge)"' >> ~/.bashrc
source ~/.bashrc
```

## Project layout

Forge expects a `conf/` directory with a Hydra config and a `train.py` (or any entry-point module) at the root of your project:

```
myproject/
  conf/
    config.yaml
  train.py
  outputs/         # created automatically
```

## Quickstart

**1. Create `conf/config.yaml`:**

```yaml
model:
  hidden_size: 64
  optim:
    lr: 0.001
train:
  epochs: 5
  steps_per_epoch: 100
data:
  dataset: toy
runtime:
  seed: 0
```

**2. Create `train.py`:**

Forge composes the Hydra config and calls `main(cfg)`. Replace the example loss
calculation with your training code.

```python
from forge import start_run

def main(cfg):
    run = start_run(cfg)           # registers the run, chdirs into its output dir
    for epoch in range(cfg.train.epochs):
        loss = 1.0 / (epoch + 1)    # replace with your training step
        run.push_log({"loss": loss}, step=epoch)
    run.finish({"loss": loss})     # marks run as done, persists final metrics
    return 0
```

Resolve project-relative input paths before `start_run()`, since it changes the
working directory to the run folder.

**3. Run an experiment:**

```bash
cd myproject
forge run
forge run model.optim.lr=0.01 train.epochs=10
```

By default, each run is stored under `outputs/xps/<experiment-sig>/<run-id>/` and contains:

| File | Contents |
|---|---|
| `meta.json` | `launched_on`, `finished_on`, `status` |
| `runtime.yaml` | Runtime config snapshot |
| `logs.jsonl` | Per-step metrics written by `push_log` |
| `metrics.json` | Final metrics written by `finish` |

The experiment's `config.yaml` is saved one level above the run directory.

## Configuration

Add optional Forge settings to your config:

```yaml
forge:
  store: null        # path to outputs dir; defaults to ./outputs
  tags: null         # list of string tags attached to every run
  attach: false      # reuse the latest done run; error if none exists
  on_finish: null    # optional command argument list; see Completion commands below
  exclude:           # glob patterns for config keys excluded from the experiment signature hash
    - train.steps_per_epoch
```

Launch and management commands use `forge.store`, defaulting to `./outputs` when
it is missing or `null`. Relative store paths use the launch directory.
`runtime`, `run`, and `forge` settings are excluded from experiment identity;
`forge.exclude` excludes additional matching fields. Config snapshots save
resolved values, with `runtime` saved separately for each run.

Run commands from your project root. For custom locations, put global options
before the command, for example:

```bash
forge --config-dir settings --config-name experiment -M experiment run
forge -P mypackage run              # uses mypackage/conf and mypackage.train
```

Use `forge <command> --help` for command options. Hydra's `+key=value` syntax adds
fields that are not declared in your config.

## Commands

Commands selecting existing runs automatically detect the selection mode:

| Mode | Pattern format |
|---|---|
| Config | Hydra overrides: `key=value`, or `~key` for absent fields |
| Signature | Case-insensitive hex prefixes: `abc123` or `abc123/def456` |
| Tag | Other string patterns, such as `baseline` |

With no patterns, the default selection matches all runs.
For `info`, `-S` / `--sigs-only` controls output and prints only signatures.

---

### `forge run [overrides...]`

Launch a single experiment.

```bash
forge run
forge run model.hidden_size=64 model.optim.lr=0.01
```

---

### `forge info [patterns...]`

Inspect matching experiments and their runs.

```bash
forge info                          # all experiments
forge info model.optim.lr=0.01      # experiments with lr=0.01
forge info abc123                   # experiment and runs by signature prefix
forge info my-tag                   # experiments with a specific tag
forge info '~model'                 # experiments with no model field
forge info --sigs-only              # print only signatures
forge info --xps-only               # skip per-run details
```

Explicit leaf filters such as `model.optim.lr=0.01` apply even when they equal
the current default. Other differences produced by Hydra composition also act
as constraints; config group selections filter on those differences.
For config queries, `--strict` also matches unspecified defaults. Value filters
ignore `runtime`, `run`, `forge`, and fields matched by `forge.exclude`.

`~key` filters check actual field absence in saved configs; a field set to `null`
is present. Nested paths such as `~model.dropout` work too, and absence filters
can be combined with value filters and `--strict`.

---

### `forge metrics [patterns...]`

Compare metrics across runs in a table.

```bash
forge metrics                       # all runs, compact table
forge metrics model.optim.lr=0.01
forge metrics abc123 --long         # full table with launched/status columns
```

The compact view groups varying config values under `overrides`.
Pass `--long` / `-l` for separate config columns, launch times, and statuses.

---

### `forge grid [globals...] [--run ...] [--sweep ...] [--file YAML] [--subprocess]`

Launch a grid of experiments and print an outcome table.
By default, jobs run sequentially in the current Python process. Ordinary
exceptions and nonzero return codes are reported, unfinished runs are marked
`failed`, and the grid continues. An in-process `sys.exit()` stops the grid.

Add `--subprocess` for a fresh Python process per job, using the current
interpreter. Jobs still run sequentially; process exits and child failures are
reported before continuing. The command exits nonzero if any job fails.

```bash
# Cartesian product: 6 runs (3 lr × 2 epochs)
forge grid --sweep model.optim.lr=0.001,0.01,0.1 --sweep train.epochs=3,5

# Fresh process per experiment; failures continue to the next job
forge grid --subprocess --sweep model.optim.lr=0.001,0.01,0.1

# Explicit runs
forge grid --run data.dataset=toy-text --run data.dataset=toy-image

# Global overrides apply to every run
forge grid model.hidden_size=64 --sweep model.optim.lr=0.001,0.01

# Load spec from a YAML file (auto-detected if first arg has no =)
forge grid sweep.yaml
forge grid --file sweep.yaml
```

**Grid YAML format:**

```yaml
globals:
  - model.hidden_size=64

direct:
  - [data.dataset=toy-text, train.epochs=1]
  - [data.dataset=toy-image, train.epochs=3]

product:
  model.optim.lr: [0.001, 0.01, 0.1]
  train.epochs: [1, 3, 5]
```

`direct` and `product` are independent — they do not cross-product with each other.

Subprocess jobs receive resolved configs and inherit the launch directory and
Python import paths. Output and tracebacks stream normally. Ctrl+C stops the
grid and its active child; default SIGTERM handling does the same on the main
thread. The grid process must remain alive to supervise its child.

---

### `forge artifact [patterns...] <glob>`

List artifact files inside matching run directories. The last argument is always the artifact glob (relative to the run folder); everything before it selects runs.

```bash
forge artifact "*.pt"               # all .pt files in every run
forge artifact "data/*"             # contents of data/ in every run
forge artifact model.optim.lr=0.01 "checkpoints/*"
forge artifact abc123 "logs.jsonl"
```

---

### `forge purge [patterns...]`

Delete matching experiments or runs (with confirmation).

```bash
forge purge model.optim.lr=0.001    # delete runs matching override
forge purge abc123                 # delete an entire experiment
forge purge abc123/def456          # delete only this run; preserve sibling runs
forge purge --force abc123/def456  # same scope, skip confirmation
```

Without `--force`, Forge asks you to confirm the displayed paths before deleting.
Run-specific signatures select only those runs and preserve siblings.

---

### `forge clean [-F]`

Delete all runs with `status = failed`.

```bash
forge clean
forge clean --force
```

---

### `forge store [patterns...]`

Move matching whole experiments to a timestamped snapshot under
`<store>/stored/` (`outputs/stored/` by default). A run-specific selector also
archives its entire experiment.

```bash
forge store                         # archive everything
forge store model.optim.lr=0.01
```

---

## Run status

Every run has a `status` field in `meta.json`:

| Status | Meaning |
|---|---|
| `running` | Set at launch |
| `done` | Set by `run.finish()` |
| `failed` | Unfinished at normal shutdown, or finalized as failed by a grid |

Failures receive a `finished_on` timestamp. Main-thread runs handle `SIGTERM`
through normal shutdown when its default handler is active; existing custom or
ignored handlers are preserved. `SIGKILL` can leave a standalone run marked
`running`; a surviving `--subprocess` grid finalizes its registered child runs.

## Completion commands

```yaml
forge:
  on_finish: ["/home/me/scripts/experiment-finished"]
```

After saving results, Forge runs this command with `FORGE_RUN_PATH` (absolute run
folder) and `FORGE_STATUS` (`done` or `failed`) in its environment. Arguments are
passed directly, without a shell. Use an absolute script path or a command on
`PATH`; it runs synchronously in the run folder and should return promptly.

Errors produce warnings without changing results; repeated `finish()` calls do
not resend the command. `null` or `[]` disables it.

---

## Programmatic API

Launch grids and query artifacts from Python using the same project config:

```python
from forge import artifacts, grid, query

runs = grid(None, [], [], {"model.optim.lr": [0.001, 0.01]}, subprocess=True)

# Find all checkpoint files in runs where lr=0.001
for run, files in artifacts(query(["model.optim.lr=0.001"]), "checkpoints/*.pt"):
    print(run.signature, files)
```

## Common patterns

Snippets using `run` belong inside your entry point after `start_run(cfg)`.

### Isolated jobs, priorities, readiness, and stopping

For process isolation alone, use `forge grid --subprocess`. For custom job order
and readiness checks, a client-side loop can use the existing CLI:

Run this from your project root. Higher priorities run first; equal priorities
keep their input order. Replace `ready` with your project's resource check.
Create `STOP` to finish the active job and prevent further launches.

```python
import subprocess
import sys
import time
from pathlib import Path

jobs = [(10, ["model.optim.lr=0.001"]), (0, ["model.optim.lr=0.01"])]
stop = Path("STOP")

def ready(overrides):
    return True  # Project-specific resource check; True needs no waiting.

for _, overrides in sorted(jobs, key=lambda job: -job[0]):
    while not stop.exists() and not ready(overrides):
        time.sleep(5)
    if stop.exists():
        break
    result = subprocess.run([sys.executable, "-m", "forge.cli", "run", *overrides])
    print(overrides, result.returncode)
```

This simple loop waits for each job in order.

### Preview configs without executing them

Use `forge info` for saved-run inventory. To preview configurations and signatures
for proposed experiments, compose them without calling the entry point:

```python
from forge import canonical_signature, compose_cfg

for lr in [0.001, 0.01]:
    overrides = [f"model.optim.lr={lr}"]
    cfg = compose_cfg(None, overrides)
    print(canonical_signature(cfg), overrides)
```

### Reuse a completed run

Declare `forge.attach: false` in your config, then opt in with
`forge run forge.attach=true`. In your entry point, skip work when `start_run`
returns an existing completed run:

```python
from forge import start_run

def main(cfg):
    run = start_run(cfg)
    if run.status == "done":
        return 0
    # ... produce outputs ...
    run.finish()
    return 0
```

Attach selects the latest completed run and raises if none exists. The project
can inspect its outputs before returning.

### Validate outputs before declaring success

After writing outputs, check your project's requirements before `finish()`.
An uncaught exception leaves the run unfinished, so Forge marks it failed and
invokes any configured completion command with `FORGE_STATUS=failed`.

```python
for name in ["checkpoint.pt", "results.json"]:
    if not (run.path / name).is_file():
        raise RuntimeError(f"Missing output: {name}")
run.finish(metrics)
```

### Write and discover arbitrary artifacts

Files under `run.path` are artifacts automatically. Write any JSON-compatible
payload with Python's JSON API, then find it with `forge artifact "results.json"`
or the `artifacts()` API above:

```python
import json

payload = {"scores": [0.8, 0.9], "examples_processed": 1000}
(run.path / "results.json").write_text(json.dumps(payload), encoding="utf-8")
```

For atomic replacement, write to a unique temporary file in the same directory:

```python
from pathlib import Path
from tempfile import NamedTemporaryFile

with NamedTemporaryFile("w", dir=run.path, encoding="utf-8", delete=False) as tmp:
    json.dump(payload, tmp)
Path(tmp.name).replace(run.path / "results.json")
```
