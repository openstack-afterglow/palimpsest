"""Run as `python scripts/benchmarks/image_vs_layer COMMAND ...`; see docs/benchmarks.md."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Python put this directory first, which would expose its modules as top-level names.
sys.path[0] = str(HERE.parent)
sys.path.insert(1, str(HERE.parents[2] / "src"))

from image_vs_layer.cli import main  # noqa: E402

sys.exit(main(sys.argv[1:]))
