"""Program entry point for the packaged app (PyInstaller starts here)."""

import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from filekeeper.cli import main

    sys.exit(main())
