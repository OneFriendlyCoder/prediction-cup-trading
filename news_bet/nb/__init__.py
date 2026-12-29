"""News-driven trading: an LLM (NVIDIA Nemotron) reads breaking news and trades the races it moves.

Reuses arb_engine/arb for the Super Market API client and order-book helpers.
"""
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
ROOT = PACKAGE_DIR.parent                 # predictions-cup/news_bet
CUP = ROOT.parent                         # predictions-cup
ARB_ENGINE = CUP / "arb_engine"

if str(ARB_ENGINE) not in sys.path:
    sys.path.insert(0, str(ARB_ENGINE))
