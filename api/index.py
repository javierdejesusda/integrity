"""Vercel serverless entrypoint for the INTEGRITY audit stream.

Vercel's Python runtime serves the ASGI ``app`` it finds in this module. The
forensic package lives under ``src/`` and the web layer under ``app/``; neither
is installed as a distribution here, so both directory roots are placed on the
import path before the application module is imported.
"""

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
for _root in (_ROOT, _ROOT / "src"):
    _entry = str(_root)
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from app.server import app  # noqa: E402

__all__ = ["app"]
