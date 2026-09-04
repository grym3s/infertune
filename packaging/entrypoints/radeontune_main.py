"""PyInstaller entry point for the `radeontune` GUI executable.

`client/app.py` uses package-relative imports (`from .ipc_client import
...`), so it can't be run directly as a PyInstaller script (which executes
it as `__main__` outside any package). This thin wrapper imports the real
package entry point and calls it instead.
"""

import sys

from client.app import main

if __name__ == "__main__":
    sys.exit(main())
