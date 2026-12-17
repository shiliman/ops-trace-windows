from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if (HERE / "src").is_dir():
    sys.path.insert(0, str(HERE / "src"))

from ops_trace.app import main

if __name__ == "__main__":
    raise SystemExit(main())
