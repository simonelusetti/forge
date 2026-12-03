from __future__ import annotations

import importlib.util
from pathlib import Path
import re

from hydra import compose, initialize_config_dir
from hydra.core.override_parser.overrides_parser import OverridesParser
from omegaconf import DictConfig, OmegaConf

from .core import Experiment, ExperimentRun, ExperimentStore, Selection, canonical_config, flatten_config, forge_exclude




def _resolve_config_dir(package: str | None, config_dir: str | None) -> Path:
    if config_dir:
        return Path(config_dir)
    if package:
        spec = importlib.util.find_spec(package)
        if spec is None or not spec.submodule_search_locations:
            raise ModuleNotFoundError(
                f"Package {package!r} not found. "
                f"Run from the project directory or pass --config-dir."
            )
        return Path(next(iter(spec.submodule_search_locations))) / "conf"
    cwd_conf = Path.cwd() / "conf"
    if not cwd_conf.is_dir():
        raise FileNotFoundError(
            f"No config directory found. Expected {cwd_conf} to exist, "
            f"or pass --config-dir / -P <package>."
        )
    return cwd_conf


def compose_cfg(
    package: str | None,
    overrides: list[str],
    *,
    config_dir: str | None = None,
    config_name: str = "config",
) -> DictConfig:
    resolved = _resolve_config_dir(package, config_dir)
    with initialize_config_dir(config_dir=str(resolved.resolve()), version_base=None):
        return compose(config_name=config_name, overrides=overrides)



_SIG_RE = re.compile(r"^[0-9a-f]+(/[0-9a-f]+)?$", re.IGNORECASE)


def detect_mode(patterns: list[str]) -> str:
    """Infer matching mode from *patterns*.

    - Any pattern containing ``=`` or starting with ``~`` → ``"overrides"``
    - All patterns look like hex signatures → ``"sigs"``
    - Otherwise → ``"tags"``
    """
    if not patterns or any("=" in p or p.startswith("~") for p in patterns):
        return "overrides"
    if all(_SIG_RE.match(p) for p in patterns):
        return "sigs"
    return "tags"


def query(
    patterns: list[str],
    *,
    package: str | None = None,
    config_dir: str | None = None,
    config_name: str = "config",
    store: ExperimentStore | None = None,
    strict: bool = False,

    whole_xps: bool = False,
) -> list[Selection]:
    mode = detect_mode(patterns)
    parsed = OverridesParser.create().parse_overrides(patterns) if mode == "overrides" else []
    if any(override.is_delete() and "=" in override.input_line for override in parsed):
        raise ValueError("Absence queries use ~key without a value")
    absent_keys = {override.key_or_group for override in parsed if override.is_delete()}
    overrides = [pattern for pattern in patterns if not pattern.startswith("~")]
    cfg = None
    if store is None:
        cfg = compose_cfg(package, overrides if mode == "overrides" else [],
                          config_dir=config_dir, config_name=config_name)
        store = ExperimentStore(root=OmegaConf.select(cfg, "forge.store", default=None))
    if mode == "sigs":
        matches = select_signatures(patterns, store=store)
    elif mode == "tags":
        matches = tag_matches(patterns, store=store, strict=strict)
    else:
        base_cfg = compose_cfg(package, [], config_dir=config_dir, config_name=config_name)
        target_cfg = cfg if cfg is not None else compose_cfg(
            package, overrides, config_dir=config_dir, config_name=config_name)
        explicit_keys = {
            override.key_or_group
            for override in parsed
            if not override.is_delete()
        }
        matches = config_matches(base_cfg, target_cfg, store=store, strict=strict,
                                 explicit_keys=explicit_keys, absent_keys=absent_keys)
    return whole_experiments(matches) if whole_xps else matches



def config_matches(
    base_cfg: DictConfig,
    target_cfg: DictConfig,
    *,
    store: ExperimentStore | None = None,
    strict: bool = False,
    explicit_keys: set[str] | None = None,
    absent_keys: set[str] | None = None,
) -> list[Selection]:
    exclude = forge_exclude(target_cfg)
    if strict:
        constraints = canonical_config(target_cfg, exclude)
    else:
        base_items = dict(canonical_config(base_cfg, exclude))
        constraints = [(k, v) for k, v in canonical_config(target_cfg, exclude)
                       if base_items.get(k) != v or k in (explicit_keys or ())]
    constraints = [(k, v) for k, v in constraints
                   if not any(k == key or k.startswith(key + ".") for key in (absent_keys or ()))]
    return [
        match for match in (store or ExperimentStore()).all_selections()
        if all(OmegaConf.select(match.experiment.config, k) == v for k, v in constraints)
        and (not absent_keys or not any(
            k == key or k.startswith(key + ".")
            for k, _ in flatten_config(match.experiment.config) for key in absent_keys))
    ]


def tag_matches(
    tags: list[str],
    *,
    store: ExperimentStore | None = None,
    strict: bool = False,
) -> list[Selection]:
    check = all if strict else any
    selected = []
    for match in (store or ExperimentStore()).all_selections():
        xp_matches = check(tag in match.experiment.tags for tag in tags)
        runs = [run for run in match.runs or [] if xp_matches or check(tag in run.tags for tag in tags)]
        if xp_matches or runs:
            selected.append(Selection(match.experiment, runs))
    return selected


def whole_experiments(matches: list[Selection]) -> list[Selection]:
    return [Selection(match.experiment, None) for match in matches]


def select_signatures(
    signatures: list[str],
    *,
    store: ExperimentStore | None = None,

) -> list[Selection]:
    all_matches = (store or ExperimentStore()).all_selections()
    selected: dict[str, tuple[Experiment, list[ExperimentRun] | None]] = {}
    for signature in signatures:
        signature = signature.lower()
        for match in all_matches:
            xp = match.experiment
            if "/" not in signature and xp.signature.startswith(signature):
                selected[xp.signature] = (xp, None)
            elif "/" in signature:
                xp_sig, run_sig = signature.split("/", 1)
                if xp.signature.startswith(xp_sig):
                    runs = [run for run in match.runs or [] if run.signature.split("/", 1)[1].startswith(run_sig)]
                    if runs:
                        existing = selected.get(xp.signature)
                        if existing is None:
                            selected[xp.signature] = (xp, runs)
                        elif existing[1] is None:
                            continue
                        else:
                            seen = {r.signature for r in existing[1]}
                            selected[xp.signature] = (xp, [*existing[1], *(r for r in runs if r.signature not in seen)])
    return [Selection(xp, runs) for xp, runs in selected.values()]


