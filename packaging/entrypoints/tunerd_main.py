"""PyInstaller entry point for the `tunerd` daemon executable.

`daemon/tunerd.py` uses package-relative imports, so it can't be run
directly as a PyInstaller script; this thin wrapper imports the real
package entry point and calls it instead.
"""

import sys

from daemon.tunerd import main

if __name__ == "__main__":
    sys.exit(main())
