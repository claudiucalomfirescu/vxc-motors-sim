"""The simulation: who does what at what time. `python -m sim.run` runs it; see run.py for the parts."""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.environ.get("VXC_RUN_DIR") or os.path.join(ROOT, "logs", "workday")   # the run being recorded


def hm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def mins(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)
