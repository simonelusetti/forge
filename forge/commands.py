from __future__ import annotations

from datetime import datetime, timezone
import importlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
from subprocess import CalledProcessError, Popen, TimeoutExpired
import sys
from tempfile import TemporaryDirectory
import threading

from omegaconf import OmegaConf

from .core import ExperimentRun, ExperimentStore, _exit_on_sigterm, _mark_failed_on_exit
from .matching import Selection, compose_cfg, query


class GridRunError(RuntimeError):
    def __init__(self, runs: list[ExperimentRun],
                 failures: list[tuple[list[str], Exception]]):
        self.runs = runs
        self.failures = failures
        super().__init__(f"{len(failures)} grid run(s) failed")


def _load_module(package: str | None, main_module: str):
    if package:
        return importlib.import_module(f"{package}.{main_module}")
    module_path = Path.cwd() / f"{main_module}.py"
    if not module_path.exists():
        raise FileNotFoundError(
            f"Module file {module_path} not found. "
            f"Run from the project directory or pass -M / -P."
        )
    spec = importlib.util.spec_from_file_location(main_module, module_path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    cwd_str = str(Path.cwd())
    if cwd_str not in sys.path:
        sys.path.insert(0, cwd_str)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def run(
    package: str | None,
    overrides: list[str],
    *,
    main_module: str = "train",
    config_dir: str | None = None,
    config_name: str = "config",
) -> int:
    cfg = compose_cfg(package, overrides, config_dir=config_dir, config_name=config_name)
    module = _load_module(package, main_module)
    return int(module.main(cfg) or 0)


def _run_subprocess(cfg, package: str | None, main_module: str) -> tuple[Popen, list[ExperimentRun]]:
    with TemporaryDirectory(prefix="forge-grid-") as scratch:
        config_path = Path(scratch) / "config.yaml"
        report_dir = Path(scratch) / "runs"
        report_dir.mkdir()
        OmegaConf.save(cfg, config_path, resolve=True)
        command = [sys.executable, "-m", "forge._worker", str(config_path),
                   str(report_dir), package or "", main_module]
        previous_handler = signal.getsignal(signal.SIGTERM)
        handle_term = (threading.current_thread() is threading.main_thread()
                       and previous_handler == signal.SIG_DFL)
        if handle_term:
            signal.signal(signal.SIGTERM, _exit_on_sigterm)
        try:
            process = Popen(command, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
            try:
                process.wait()
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except TimeoutExpired:
                        process.kill()
                        process.wait()
        finally:
            if handle_term:
                signal.signal(signal.SIGTERM, previous_handler)
            paths = [Path(json.loads(p.read_text(encoding="utf-8")))
                     for p in sorted(report_dir.glob("*.json"))]
            for path in paths:
                _mark_failed_on_exit(path / "meta.json")
        runs = [ExperimentStore(path.parents[2]).load_run(path.parent.name, path.name)
                for path in paths]
        return process, runs


def grid(
    package: str | None,
    global_overrides: list[str],
    direct: list[list[str]],
    product: dict[str, list],
    *,
    main_module: str = "train",
    config_dir: str | None = None,
    config_name: str = "config",
    subprocess: bool = False,
) -> list[ExperimentRun]:
    runs_overrides = [global_overrides + r for r in direct]

    if product:
        keys = list(product.keys())
        value_lists = [[str(v) for v in product[k]] for k in keys]
        for combo in itertools.product(*value_lists):
            combo_overrides = [f"{k}={v}" for k, v in zip(keys, combo)]
            runs_overrides.append(global_overrides + combo_overrides)

    if not runs_overrides:
        runs_overrides.append(list(global_overrides))

    original_cwd = Path.cwd()
    results: list[ExperimentRun] = []
    failures: list[tuple[list[str], Exception]] = []

    for overrides in runs_overrides:
        iteration_store = None
        previous_runs: set[str] = set()
        created: list[ExperimentRun] = []
        failure = None
        try:
            cfg = compose_cfg(package, overrides, config_dir=config_dir,
                              config_name=config_name)
            if subprocess:
                process, created = _run_subprocess(cfg, package, main_module)
                if process.returncode:
                    raise CalledProcessError(process.returncode, process.args)
                if any(r.status == "failed" for r in created):
                    raise RuntimeError("job left unfinished or failed runs")
            else:
                iteration_store = ExperimentStore(root=OmegaConf.select(cfg, "forge.store", default=None))
                previous_runs = {r.signature for r in iteration_store.list_runs()}
                exit_code = run(package, overrides, main_module=main_module,
                                config_dir=config_dir, config_name=config_name)
                if exit_code:
                    raise RuntimeError(f"entry point returned exit code {exit_code}")
        except Exception as error:
            failure = error
            failures.append((list(overrides), error))
        finally:
            os.chdir(original_cwd)
        if iteration_store is not None:
            created = [r for r in iteration_store.list_runs()
                       if r.signature not in previous_runs]
            if failure is not None:
                for recorded in created:
                    if recorded.status == "running":
                        _mark_failed_on_exit(recorded.path / "meta.json")
                created = [iteration_store.load_run(*r.signature.split("/", 1))
                           for r in created]
        results.extend(created)

    if failures:
        raise GridRunError(results, failures)
    return results


def artifacts(selections: list[Selection], artifact_glob: str) -> list[tuple]:
    results = []
    for selection in selections:
        runs = selection.runs if selection.runs is not None else ExperimentStore(root=selection.experiment.path.parents[1]).list_runs(selection.experiment.signature)
        for run in runs:
            files = sorted(run.path.glob(artifact_glob))
            if files:
                results.append((run, files))
    return results


def failed_runs(*, store: ExperimentStore | None = None,
                package: str | None = None, config_dir: str | None = None,
                config_name: str = "config") -> list[Selection]:
    selections = store.all_selections() if store is not None else query(
        [], package=package, config_dir=config_dir, config_name=config_name)
    return [
        Selection(sel.experiment, [r for r in (sel.runs or []) if r.status == "failed"])
        for sel in selections
        if any(r.status == "failed" for r in (sel.runs or []))
    ]


def purge(targets: list[Selection]) -> None:
    for target in targets:
        if target.runs is None:
            shutil.rmtree(target.experiment.path)
        else:
            for run in target.runs:
                shutil.rmtree(run.path)
            xp_path = target.experiment.path
            if xp_path.exists() and not any(p.is_dir() for p in xp_path.iterdir()):
                shutil.rmtree(xp_path)


def store_targets(targets: list[Selection], *, root: Path | str | None = None) -> Path:
    root = Path(root) if root else targets[0].experiment.path.parents[1]
    destination = root / "stored" / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    for target in targets:
        if target.runs is None:
            shutil.copytree(target.experiment.path, destination / "xps" / target.experiment.signature)
            shutil.rmtree(target.experiment.path)
        else:
            xp_dir = destination / "xps" / target.experiment.signature
            xp_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target.experiment.path / "config.yaml", xp_dir / "config.yaml")
            for run in target.runs:
                shutil.copytree(run.path, xp_dir / run.signature.split("/", 1)[1])
                shutil.rmtree(run.path)
    return destination
