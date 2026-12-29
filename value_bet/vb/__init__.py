"""Outside-forecast value betting: bet where Super Market prices disagree with Kalshi.

Reuses arb_engine/arb for the Super Market API client, tournament lookup and order-book helpers.
"""
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
ROOT = PACKAGE_DIR.parent                 # predictions-cup/value_bet
CUP = ROOT.parent                         # predictions-cup
ARB_ENGINE = CUP / "arb_engine"
MARKET_MAKER = CUP / "market_maker"

if str(ARB_ENGINE) not in sys.path:
    sys.path.insert(0, str(ARB_ENGINE))
