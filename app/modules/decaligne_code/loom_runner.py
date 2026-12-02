"""Compatibility entry point for the standalone and original LOOM pipelines."""
import os
from .original_loom import run_original_layout
def run_octi(graph):
    from .edit_sessions import core_call
    session = core_call({"op": "session", "map": graph, "deferRender": True})
    result = (run_original_layout(core_call, session["state"])
              if os.environ.get("VIZAPI_ORIGINAL_LOOM") == "1"
              else core_call({"op": "loom", "state": session["state"]}))
    return core_call({"op": "export", "state": result["state"]})["map"]
