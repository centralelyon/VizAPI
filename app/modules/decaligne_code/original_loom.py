"""Opt-in upstream LOOM -> OCTI baseline for VizAPI editing APIs.

This invokes the original upstream CLI, not the embedded transitmap_loom library.
The existing C++ core handles map export and re-import. Single-network
comparisons should be validated against direct CLI output before publication.
"""
import json
import os
import subprocess
from fastapi import HTTPException


def run_original_layout(core, state):
    exported = core({"op": "loom-export", "state": state})
    graph = exported["map"]
    if graph.get("type") != "FeatureCollection":
        raise HTTPException(502, "C++ LOOM exporter did not return GeoJSON")
    content = json.dumps(graph, allow_nan=False, separators=(",", ":"))
    for binary, env_name in (("/usr/local/bin/loom", "VIZAPI_LOOM_BIN"),
                             ("/usr/local/bin/octi", "VIZAPI_OCTI_BIN")):
        cmd = os.environ.get(env_name, binary)
        try:
            proc = subprocess.run([cmd], input=content, text=True,
                                  capture_output=True, timeout=600, check=False)
        except FileNotFoundError as exc:
            raise HTTPException(503, f"Original LOOM tool not installed: {cmd}") from exc
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(504, f"Original LOOM tool timed out: {cmd}") from exc
        if proc.returncode != 0:
            raise HTTPException(422, f"Original LOOM tool failed ({cmd}): {proc.stderr[-1500:]}")
        content = proc.stdout
    try:
        optimized = json.loads(content)
    except ValueError as exc:
        raise HTTPException(502, "Original LOOM pipeline returned invalid GeoJSON") from exc
    if optimized.get("type") != "FeatureCollection":
        raise HTTPException(502, "Original LOOM pipeline returned unexpected output")
    return core({"op": "loom-apply", "state": state, "map": optimized})
