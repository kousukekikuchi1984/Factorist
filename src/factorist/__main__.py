"""Allow ``python3 -m factorist`` to run the command boundary CLI."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
