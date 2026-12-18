"""PSX daily picks pilot: reuses the PSX Trader engine bridge, swing rules and day model (copied
from psx_trader/trader) to write next-day suggestions as JSON. No trading automation."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]     # psx_pilot/
ENGINE_DIR = ROOT / "engine"                   # copy of psx_trader/engine
