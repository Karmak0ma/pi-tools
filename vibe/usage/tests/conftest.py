from pathlib import Path
import sys

# The extension is a package named after its folder, as Vibe loads it.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
