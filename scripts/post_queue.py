"""Post queue CLI for the scheduled posting runs. The code lives in src/clipbot/post_queue.py (see its docstring)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from clipbot.post_queue import main  # noqa: E402

main()
