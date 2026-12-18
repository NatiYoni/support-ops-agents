import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from opsagent.web import make_vercel_handler  # noqa: E402

handler = make_vercel_handler("/api/customers")
