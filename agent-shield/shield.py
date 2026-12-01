#!/usr/bin/env python3
"""Point d'entrée : `python3 agent-shield/shield.py {pre|post|scan|audit|taint|policy}`."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agentshield.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
