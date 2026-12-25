"""Zero-dependency Matrix Swarm SDK modules (MCP client, daemon, GPU lease CLI)."""

import sys
from . import matrix_lease, matrix_swarm, matrix_swarmd

sys.modules["matrix_swarmd"] = matrix_swarmd
sys.modules["matrix_lease"] = matrix_lease

__all__ = ["matrix_lease", "matrix_swarm", "matrix_swarmd"]
