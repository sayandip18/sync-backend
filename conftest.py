"""Load .env for direct `pytest` runs (make already exports it). Real environment variables win."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

for _k, _v in dotenv_values(Path(__file__).parent / ".env").items():
    if _v is not None:
        os.environ.setdefault(_k, _v)
