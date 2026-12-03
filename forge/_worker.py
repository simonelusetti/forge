"""Private entry point for one process-isolated grid job."""

from pathlib import Path
import sys

from omegaconf import OmegaConf

from . import core
from .commands import _load_module


def main() -> int:
    config_path, report_dir, package, main_module = sys.argv[1:]
    core._run_report = Path(report_dir)
    cfg = OmegaConf.load(config_path)
    module = _load_module(package or None, main_module)
    return int(module.main(cfg) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
