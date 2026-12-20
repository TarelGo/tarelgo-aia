#!/usr/bin/env python3
"""Temple Issuer entrypoint — env-driven, fail-closed on missing key.

    ISSUER_API_KEY   required, >= 16 chars (the Bearer key for Nest and
                     the temple instances)
    ISSUER_DB        default ./data/issuer.db
    ISSUER_HOST      default 127.0.0.1 (loopback only — never expose)
    ISSUER_PORT      default 9100
    ISSUER_LOG_FILE  default ./data/issuer.log (rotated 5 MB x 3)
    ISSUER_LOG_LEVEL default INFO
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import uvicorn  # noqa: E402

from issuer.main import create_app  # noqa: E402


def main():
    key = os.environ.get("ISSUER_API_KEY", "").strip()
    if len(key) < 16:
        raise SystemExit("ISSUER_API_KEY missing or too short (>= 16 chars) "
                         "— refusing to boot")
    db_path = os.environ.get("ISSUER_DB", "./data/issuer.db")
    log_file = os.environ.get("ISSUER_LOG_FILE", "./data/issuer.log")
    app = create_app(db_path=db_path, api_key=key, log_file=log_file,
                     log_level=os.environ.get("ISSUER_LOG_LEVEL", "INFO"))
    uvicorn.run(app, host=os.environ.get("ISSUER_HOST", "127.0.0.1"),
                port=int(os.environ.get("ISSUER_PORT", "9100")),
                log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
