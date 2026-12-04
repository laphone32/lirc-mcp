"""Runs lirc-mcp with `python -m lirc_mcp`."""

# pylint: disable=invalid-name  # the module must be called __main__

import sys

from lirc_mcp.server import main

sys.exit(main())
