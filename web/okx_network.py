from pathlib import Path
import os

def okx_options():
    file = Path(__file__).resolve().parents[1] / "data" / "okx-proxy.txt"
    proxy = os.getenv("OKX_PROXY") or (file.read_text().strip() if file.exists() else "")
    return {"proxy": proxy} if proxy else {}
