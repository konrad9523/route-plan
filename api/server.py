"""G4 navigation API entry point."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.path_planning.navigation_server import main  # noqa: E402

if __name__ == "__main__":
    main()
