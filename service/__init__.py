"""The calling service. The call itself still lives in trial/phone.py until it moves here."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "trial"))
