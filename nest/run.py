#!/usr/bin/env python3
"""Nest entrypoint — env-driven, fail-closed on missing secrets.

    NEST_CONFIG      path to nest.yaml (optional)
    NEST_SSO_KEY     SSO JWT signing key (openssl rand -hex 32)
    NEST_ISSUER_KEY  Temple Issuer Bearer key (same as ISSUER_API_KEY)
    NEST_DB_PATH     default /srv/nest/data/nest.db
    NEST_HOST        default 127.0.0.1 (behind the proxy)
    NEST_PORT        default 9000
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import uvicorn  # noqa: E402

from nest.main import create_app  # noqa: E402


def main():
    app = create_app()
    port = int(os.environ.get("NEST_PORT", "9000"))
    host = os.environ.get("NEST_HOST", "127.0.0.1")
    uvicorn.run(app, host=host, port=port, log_level="warning",
                access_log=False)


if __name__ == "__main__":
    main()
