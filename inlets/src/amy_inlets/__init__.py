"""Amy Inlets — read-only signal ingestion and recurrence daemon for Kaban."""

from amy_inlets.models import InletItem, InletRunStats

__version__ = "0.8.0"

__all__ = ["InletItem", "InletRunStats", "__version__"]
