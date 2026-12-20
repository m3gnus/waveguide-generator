"""Exercise the real confined STEP child with an explicit OCC mode."""

import sys

from server.cadlink.intake import child_main


def run(parallel: bool) -> int:
    child_main._OCC_PARALLEL_QUALIFIED_PLATFORMS = frozenset({sys.platform} if parallel else ())
    open_session = child_main._open_gmsh_session

    def checked_session():
        gmsh = open_session()
        if gmsh.option.getNumber("Geometry.OCCParallel") != int(parallel):
            raise RuntimeError(f"Expected Geometry.OCCParallel={int(parallel)}")
        return gmsh

    child_main._open_gmsh_session = checked_session
    return child_main.main()


if __name__ == "__main__":
    sys.exit(run(True))
