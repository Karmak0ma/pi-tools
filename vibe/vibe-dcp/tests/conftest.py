import sys
from pathlib import Path

# The package is used from its source tree: there is no install step.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
