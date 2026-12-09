"""Cross-cutting infrastructure: config, logging, shared clients, utilities."""
from __future__ import annotations

from pathlib import Path

# Repo root: src/agentic/core/__init__.py -> parents[3] == project root.
# Runtime config (config/*.properties) and prompts/ live at the root, OUTSIDE the import
# path, so ops can edit them without touching source. Resolved from __file__ so it works
# the same in local dev and in the container (editable install keeps __file__ under src/).
PROJECT_ROOT = Path(__file__).resolve().parents[3]
