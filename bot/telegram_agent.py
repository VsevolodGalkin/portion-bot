#!/usr/bin/env python3
"""Порция — точка входа моста. Вся логика разнесена по модулям: bridge, agent, scenario, db."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bridge  # noqa: E402

if __name__ == "__main__":
    bridge.main()
