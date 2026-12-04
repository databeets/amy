"""CLI entrypoint for `python -m amy_docs`."""

import sys

from amy_docs.cli import main

if __name__ == "__main__":
    sys.exit(main())
