from __future__ import annotations

import atexit
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha1
from fnmatch import fnmatchcase
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import threading
import typing as tp
import uuid
from textwrap import indent

from omegaconf import DictConfig, OmegaConf

log = logging.getLogger("forge")
_run_report: Path | None = None


def _notify_finished(meta_path: Path, meta: dict[str, tp.Any]) -> None:
    command = meta.get("on_finish")
    if command is None or command == []:
        return
    try:
        if not isinstance(command, list) or not all(isinstance(arg, str) for arg in command):
            raise ValueError("forge.on_finish must be a list of command arguments")
        subprocess.run(
            command,
            cwd=meta_path.parent,
            env={**os.environ, "FORGE_RUN_PATH": str(meta_path.parent.resolve()),
                 "FORGE_STATUS": meta["status"]},
            stdin=subprocess.DEVNULL,
            check=True,
        )
    except Exception as error:
        log.warning("forge.on_finish failed for %s: %s", meta_path.parent, error)


def _mark_failed_on_exit(meta_path: Path) -> None:
    """atexit handler: if the run is still 'running' at process exit, mark it 'failed'."""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("status") != "running":
            return
        meta["status"] = "failed"
        meta["finished_on"] = datetime.now(timezone.utc).isoformat()
        meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
    except Exception:
        return  # best-effort; don't let a handler crash obscure the original error
    _notify_finished(meta_path, meta)


def _exit_on_sigterm(signum: int, frame: tp.Any) -> None:
    """Use normal Python shutdown so atexit can finalize unfinished runs."""
    raise SystemExit(128 + signum)


@dataclass(frozen=True)
class Experiment:
    signature: str
    tags: list[str]
    config: DictConfig
    path: Path


@dataclass(frozen=True)
class ExperimentRun:
    experiment: Experiment
    signature: str
    tags: list[str]
    launched_on: str
    config: DictConfig
    path: Path
    finished_on: str | None = None
    metrics: dict[str, float] | None = None
    status: str = "running"  # "running" | "done" | "failed"

    def push_log(self, values: dict[str, float], *, step: int | None = None) -> None:
        entry: dict[str, tp.Any] = {"t": datetime.now(timezone.utc).isoformat(), "values": values}
        if step is not None:
            entry["step"] = step
        with (self.path / "logs.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def finish(self, metrics: dict[str, float] | None = None) -> ExperimentRun:
        finished_on = datetime.now(timezone.utc).isoformat()
        meta_path = self.path / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        was_running = meta.get("status") == "running"
        meta["finished_on"] = finished_on
        meta["status"] = "done"
        if metrics is not None:
            (self.path / "metrics.json").write_text(
                json.dumps(metrics, indent=2, sort_keys=True), encoding="utf-8"
            )
        meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
        if was_running:
            _notify_finished(meta_path, meta)
        return replace(self, finished_on=finished_on, metrics=metrics, status="done")


@dataclass(frozen=True)
class Selection:
    experiment: Experiment
    runs: list[ExperimentRun] | None


def flatten_config(cfg: DictConfig) -> list[tuple[str, tp.Any]]:
    container = OmegaConf.to_container(cfg, resolve=True)

    def _walk(obj: tp.Any, prefix: str = "") -> tp.Iterator[tuple[str, tp.Any]]:
        if isinstance(obj, dict):
            if prefix and not obj:
                yield prefix, {}
            for key in sorted(obj.keys(), key=str):
                path = f"{prefix}.{key}" if prefix else str(key)
                yield from _walk(obj[key], path)
        elif isinstance(obj, list):
            if prefix and not obj:
                yield prefix, []
            for index, value in enumerate(obj):
                path = f"{prefix}.{index}" if prefix else str(index)
                yield from _walk(value, path)
        elif prefix:
            yield prefix, obj

    return list(_walk(container)) if isinstance(container, (dict, list)) else []


def forge_exclude(cfg: DictConfig) -> set[str]:
    """Return the set of config keys to exclude for experiment identity."""
    keys = [k for k, _ in flatten_config(cfg)]
    exclude: set[str] = set()
    for key in list(OmegaConf.select(cfg, "forge.exclude", default=[])):
        exclude.update(match for match in keys if fnmatchcase(match, key))
    return exclude


def canonical_config(cfg: DictConfig, exclude: set[str] | None = None) -> list[tuple[str, tp.Any]]:
    """Flatten *cfg* and remove any keys present in *exclude*."""
    items = [(k, v) for k, v in flatten_config(cfg)
             if k not in {"run", "runtime", "forge"}
             and not k.startswith(("run.", "runtime.", "forge."))]
    return [(k, v) for k, v in items if k not in exclude] if exclude else items


def canonical_signature(cfg: DictConfig) -> str:
    """Hash included values together with their container types and positions."""
    keys = {k for k, _ in canonical_config(cfg, forge_exclude(cfg))}

    def _walk(obj: tp.Any, prefix: str = "") -> tp.Any:
        if isinstance(obj, (dict, list)):
            entries = (sorted(obj.items(), key=lambda item: (type(item[0]).__name__, str(item[0])))
                       if isinstance(obj, dict) else enumerate(obj))
            children = []
            for key, value in entries:
                path = f"{prefix}.{key}" if prefix else str(key)
                child = _walk(value, path)
                if child is not None:
                    children.append((key, child))
            return (type(obj).__name__, children) if children or prefix in keys or not prefix else None
        return ("value", obj) if prefix in keys else None

    return sha1(
        json.dumps(_walk(OmegaConf.to_container(cfg, resolve=True)), sort_keys=True, default=str).encode()
    ).hexdigest()[:8]



class ExperimentStore:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else Path.cwd() / "outputs"
        self.xps_dir = self.root / "xps"

    def start_run(self, cfg: DictConfig, *, verbose: bool = True) -> ExperimentRun:
        signature = canonical_signature(cfg)

        if OmegaConf.select(cfg, "forge.attach", default=False):
            done = [r for r in self.list_runs(signature) if r.status == "done"]
            if not done:
                raise RuntimeError(
                    f"forge.attach is set but no done run exists for experiment {signature!r}"
                )
            run = max(done, key=lambda r: r.launched_on)
            os.chdir(run.path)
            if verbose:
                log.info(f"attach: {run.signature}")
            return run

        tags = list(OmegaConf.select(cfg, "forge.tags", default=[]) or [])
        runtime_cfg = OmegaConf.select(cfg, "runtime") or OmegaConf.create({})

        exp_dir = (self.xps_dir / signature).resolve()
        exp_dir.mkdir(parents=True, exist_ok=True)

        run_signature = str(uuid.uuid4())[:8]
        run_dir = (exp_dir / run_signature).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        launched_on = datetime.now(timezone.utc).isoformat()
        on_finish = OmegaConf.select(cfg, "forge.on_finish")
        if OmegaConf.is_config(on_finish):
            on_finish = OmegaConf.to_container(on_finish, resolve=True)

        OmegaConf.save(cfg, exp_dir / "config.yaml", resolve=True)
        OmegaConf.save(runtime_cfg, run_dir / "runtime.yaml", resolve=True)
        meta_path = run_dir / "meta.json"
        meta_path.write_text(
            json.dumps({"launched_on": launched_on, "finished_on": None, "status": "running",
                        "on_finish": on_finish},
                       indent=2, sort_keys=True),
            encoding="utf-8",
        )
        atexit.register(_mark_failed_on_exit, meta_path)
        if _run_report is not None:
            report = _run_report / f"{signature}-{run_signature}.json"
            temporary = report.with_suffix(".tmp")
            temporary.write_text(json.dumps(str(run_dir)), encoding="utf-8")
            temporary.replace(report)
        if (threading.current_thread() is threading.main_thread()
                and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL):
            signal.signal(signal.SIGTERM, _exit_on_sigterm)
        os.chdir(run_dir)

        experiment = Experiment(signature=signature, tags=tags, config=cfg, path=exp_dir)
        run = ExperimentRun(
            experiment=experiment,
            signature=f"{signature}/{run_signature}",
            tags=tags,
            launched_on=launched_on,
            config=runtime_cfg,
            path=run_dir,
            status="running",
        )
        
        logging.basicConfig(
            level=logging.INFO,
            format=f"{experiment.signature}/{run_signature} - %(asctime)s - %(levelname)s - %(message)s"
        )

        if verbose:
            log.info(f"run: {experiment.signature}/{run_signature} launched={launched_on}")
            log.info("xp config:")
            log.info(indent(OmegaConf.to_yaml(experiment.config, resolve=True).rstrip(), "    "))
            log.info("run config:")
            log.info(indent(OmegaConf.to_yaml(run.config, resolve=True).rstrip(), "    "))

        return run

    def all_selections(self) -> list[Selection]:
        experiments: dict[str, Experiment] = {}
        runs: dict[str, list[ExperimentRun]] = {}
        for run in self.list_runs():
            sig = run.experiment.signature
            experiments[sig] = run.experiment
            runs.setdefault(sig, []).append(run)
        return [Selection(exp, runs[sig]) for sig, exp in experiments.items()]

    def list_runs(self, signature: str | None = None) -> list[ExperimentRun]:
        if not self.xps_dir.exists():
            return []
        pattern = f"{signature}/*/meta.json" if signature else "*/*/meta.json"
        return [
            self.load_run(*p.relative_to(self.xps_dir).parts[:2])
            for p in sorted(self.xps_dir.glob(pattern))
        ]

    def load_run(self, signature: str, run_signature: str) -> ExperimentRun:
        exp_dir = (self.xps_dir / signature).resolve()
        run_dir = (exp_dir / run_signature).resolve()

        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        experiment_config = OmegaConf.load(exp_dir / "config.yaml")
        runtime_config = OmegaConf.load(run_dir / "runtime.yaml")
        metrics_file = run_dir / "metrics.json"
        metrics = json.loads(metrics_file.read_text(encoding="utf-8")) if metrics_file.exists() else None

        experiment = Experiment(
            signature=signature,
            tags=list(OmegaConf.select(experiment_config, "forge.tags", default=[]) or []),
            config=experiment_config,
            path=exp_dir,
        )
        
        return ExperimentRun(
            experiment=experiment,
            signature=f"{signature}/{run_signature}",
            tags=experiment.tags,
            launched_on=meta["launched_on"],
            finished_on=meta["finished_on"],
            config=runtime_config,
            path=run_dir,
            metrics=metrics,
            status=meta["status"],
        )


def start_run(cfg: DictConfig, *, store: ExperimentStore | None = None) -> ExperimentRun:
    store_root = OmegaConf.select(cfg, "forge.store", default=None)
    verbose = bool(OmegaConf.select(cfg, "forge.verbose", default=True))
    return (store or ExperimentStore(root=store_root)).start_run(cfg, verbose=verbose)
