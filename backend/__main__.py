"""Entry point: ``python -m backend`` (used by run.sh).

Validates configuration before importing the server so bad settings (a
non-loopback host, the reserved port 8000, a remote Ollama URL) never start it.
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from backend.config import ConfigError, load_settings


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend", description="Run the JARVIS backend.")
    parser.add_argument("--check-config", action="store_true",
                        help="validate settings, print 'HOST PORT' and exit")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as error:
        print(f"JARVIS configuration error: {error}", file=sys.stderr)
        return 2

    if args.check_config:
        print(f"{settings.host} {settings.port}")
        return 0

    import uvicorn

    from backend.main import create_app

    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,      # backend.middleware logs requests with request IDs
        server_header=False,
        proxy_headers=False,   # never trust X-Forwarded-* headers
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
