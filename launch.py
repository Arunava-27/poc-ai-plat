"""Starts one of the tools: python launch.py agent|tunnel|monitor|bench [options]"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

TOOLS = {"agent": "app.cli", "tunnel": "app.tunnel", "monitor": "app.monitor", "bench": "app.bench"}

if len(sys.argv) < 2 or sys.argv[1] not in TOOLS:
    sys.exit(__doc__)
name = sys.argv.pop(1)
sys.exit(__import__(TOOLS[name], fromlist=["main"]).main())
