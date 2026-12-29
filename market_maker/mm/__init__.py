"""Inventory-aware passive market maker for the Predictions Cup.

Reuses:
  - arb_engine/arb      API client (auth, rate limits, retries), tournament lookup, grouping
  - mm/feed.py, mm/rtbooks.py   realtime feed (Phoenix over websockets) and versioned book store
"""
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
ROOT = PACKAGE_DIR.parent                 # predictions-cup/market_maker
CUP = ROOT.parent                         # predictions-cup
ARB_ENGINE = CUP / "arb_engine"

if str(ARB_ENGINE) not in sys.path:
    sys.path.insert(0, str(ARB_ENGINE))
