"""
Shared helpers for the reconnaissance probes.
Reads proxy credentials from ../.env or environment variables. Same conventions
as the main scraper: BW_PROXY_USERNAME / BW_PROXY_PASSWORD win over anything else.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env():
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


_load_env()

PROXY_HOST = os.environ.get("BW_PROXY_HOST", "rs.geekproxy.io")
PROXY_ROTATING_PORT = int(os.environ.get("BW_PROXY_ROTATING_PORT", "823"))
PROXY_STICKY_PORT = int(os.environ.get("BW_PROXY_STICKY_PORT", "10000"))
PROXY_COUNTRY = os.environ.get("BW_PROXY_COUNTRY", "us")
_PROXY_USER_BASE = os.environ.get("BW_PROXY_USERNAME", "")
PROXY_PASS = os.environ.get("BW_PROXY_PASSWORD", "")

if not _PROXY_USER_BASE or not PROXY_PASS:
    raise RuntimeError(
        "Probes need residential proxy credentials. "
        "Set BW_PROXY_USERNAME and BW_PROXY_PASSWORD in .env at the repo root "
        "(see .env.example)."
    )

PROXY_USER = (f"{_PROXY_USER_BASE}__cr.{PROXY_COUNTRY}"
              if PROXY_COUNTRY else _PROXY_USER_BASE)

UA_CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def sticky_proxy_url(port: int = PROXY_STICKY_PORT) -> str:
    return f"http://{PROXY_USER}:{PROXY_PASS}@{PROXY_HOST}:{port}"


def rotating_proxy_url() -> str:
    return f"http://{PROXY_USER}:{PROXY_PASS}@{PROXY_HOST}:{PROXY_ROTATING_PORT}"


def patchright_proxy(port: int = PROXY_STICKY_PORT) -> dict:
    return {
        "server": f"http://{PROXY_HOST}:{port}",
        "username": PROXY_USER,
        "password": PROXY_PASS,
    }
