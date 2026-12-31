"""Starts the connector with this package's brand. All the code is in the intelligence-cloud package."""
import sys
from pathlib import Path

from intelligence_cloud.connector import main

sys.exit(main(["--brand", str(Path(__file__).resolve().parent / "brand.json"), "serve"]))
