"""``python3 -m factory_kit`` — the ``factorykit`` CLI (issue #175)."""

import sys

from .cli.main import main

if __name__ == "__main__":
    sys.exit(main())
