"""Serial control for the parallel OCC test even after a platform qualifies."""

import sys

from server.tests.parallel_occ_child import run


if __name__ == "__main__":
    sys.exit(run(False))
