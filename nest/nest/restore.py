#!/usr/bin/env python3
"""python3 -m nest.restore <slug> <archive.tar.gz> — restore one instance
data_dir from a Nest backup (spec 3.11: backup -> restore on a clean host)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nest import backup  # noqa: E402
from nest.config import Config  # noqa: E402
from nest.logutil import setup_logger  # noqa: E402


def main():
    if len(sys.argv) != 3:
        print("usage: python3 -m nest.restore <slug> <archive.tar.gz>")
        return 2
    slug, archive = sys.argv[1], sys.argv[2]
    cfg = Config(os.environ.get("NEST_CONFIG"))
    dest = backup.restore_instance(cfg, slug, archive)
    setup_logger("nest-restore")
    print("restored %s -> %s" % (slug, dest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
