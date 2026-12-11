"""Replace one route-owned chain in serialized Shape state before the core renders it."""
from math import dist
from fastapi import HTTPException


def set_position(node, point, transform):
    x, y = point
    node.update(position=[x, y], x=transform["x"] + (x - 600) / transform["scale"],
                y=transform["y"] + (400 - y) / transform["scale"])


def replace_path(state, edit):
    shape = state["shape"]
    route = next((r for r in shape["routes"] if r["id"] == edit["routeId"]), None)
    old, source = edit["nodeIds"], edit["sourceNodes"]
    if not route or len(old) < 2 or len(source) < 2:
        raise HTTPException(422, "Choose a route path with two endpoints")
    nodes = {n["id"]: n for n in shape["nodes"]}
    edges = {e["id"]: e for e in shape["segments"]}
    by_pair = {frozenset((edges[e]["a"], edges[e]["b"])): e for e in route["segmentIds"]}
    removed = []
    for a, b in zip(old, old[1:]):
        edge = by_pair.get(frozenset((a, b)))
        if edge is None:
            raise HTTPException(409, "The selected target path has changed")
        removed.append(edge)
    old_edges = set(removed)
    retained = {eid for r in shape["routes"] for eid in r["segmentIds"]
                if r is not route or eid not in old_edges}
    for eid in old_edges - retained:
        del edges[eid]
    used_nodes = {uid for edge in edges.values() for uid in (edge["a"], edge["b"])}
    for uid in set(old[1:-1]) - used_nodes - {old[0], old[-1]}:
        if not nodes[uid]["isStation"]:
            del nodes[uid]

    def available(preferred, prefix, items):
        if preferred and preferred not in items:
            return preferred
        while True:
            uid = prefix + str(state["nextId"])
            state["nextId"] += 1
            if uid not in items:
                return uid

    internal_id = max(n["internalId"] for n in nodes.values()) + 1
    chain = []
    aliases = {}
    for i, item in enumerate(source):
        if i == 0 or i == len(source) - 1:
            uid = old[0] if i == 0 else old[-1]
        elif item["id"] in aliases:
            uid = aliases[item["id"]]
        elif item["id"] in nodes and nodes[item["id"]]["position"] == item["position"]:
            uid = item["id"]
        else:
            uid = available(item["id"], "n", nodes)
            nodes[uid] = {"id": uid, "internalId": internal_id, "type": 1, "name": "",
                          "stationId": "", "isStation": False, "routeIds": [route["id"]]}
            internal_id += 1
        aliases[item["id"]] = uid
        set_position(nodes[uid], item["position"], state["transform"])
        chain.append(uid)

    existing = {frozenset((e["a"], e["b"])): eid for eid, e in edges.items()}
    new_edges = []
    source_edges = edit.get("sourceSegments", [])
    for i, (a, b) in enumerate(zip(chain, chain[1:])):
        pair = frozenset((a, b))
        if pair not in existing:
            eid = available(source_edges[i] if i < len(source_edges) else None, "e", edges)
            edges[eid] = {"id": eid, "a": a, "b": b, "routeIds": [route["id"]]}
            existing[pair] = eid
        new_edges.append(existing[pair])
    result = []
    inserted = False
    for eid in route["segmentIds"]:
        if eid not in old_edges:
            result.append(eid)
        elif not inserted:
            result.extend(new_edges)
            inserted = True
    route["segmentIds"] = list(dict.fromkeys(result))
    shape["nodes"], shape["segments"] = list(nodes.values()), list(edges.values())

    # Subdivide or contract the directed visits along the same oriented chain.
    # Preserve the route, direction, pattern and visit order for each record.
    slices = {}
    for i, (a, b) in enumerate(zip(old, old[1:])):
        lo = i * len(new_edges) // len(removed)
        hi = (i + 1) * len(new_edges) // len(removed)
        section = chain[lo:hi + 1]
        slices[a, b], slices[b, a] = section, section[::-1]
    directions = []
    for record in state.get("routeTraversals", []):
        section = slices.get((record["from"], record["to"])) if record["routeId"] == route["id"] else None
        if section is None:
            directions.append(record)
        else:
            directions.extend({**record, "from": a, "to": b} for a, b in zip(section, section[1:]))
    state["routeTraversals"] = directions
    state["shapeRevision"] = state.get("shapeRevision", 0) + 1
    for key in ("shapeTraversals", "regionBaseline", "regionAppliedGeometry", "cityRegions"):
        state.pop(key, None)


def commit_region_preview(state, preview, baseline=None):
    """Materialize the canvas polylines, sharing inserted bends across route owners."""
    shape = state["shape"]
    nodes = {n["id"]: n for n in shape["nodes"]}
    edges = {frozenset((e["a"], e["b"])): e for e in shape["segments"]}
    baselines = state.get("cityRegions", {}).copy()
    for uid, point in preview["positions"]:
        set_position(nodes[uid], point, state["transform"])
    bends = []
    for change in preview["chains"]:
        old = change["nodeIds"]
        edge = edges[frozenset(old[:2])]
        source = [nodes[old[0]]]
        for point in change["points"]:
            uid = "n" + str(state["nextId"])
            state["nextId"] += 1
            source.append({"id": uid, "position": point})
        source.append(nodes[old[-1]])
        if baseline is not None:
            # Give temporary detour vertices a reference position along the original path.
            coords = [baseline[uid] for uid in old]
            lengths = [dist(a, b) for a, b in zip(coords, coords[1:])]
            span = sum(lengths)
            start = 0
            j = 0
            for i, item in enumerate(source[1:-1], 1):
                along = span * i / (len(source) - 1)
                while j + 1 < len(lengths) and along > start + lengths[j]:
                    start += lengths[j]
                    j += 1
                t = (along - start) / lengths[j] if lengths[j] else 0
                baseline[item["id"]] = [a + (b-a)*t for a,b in zip(coords[j], coords[j+1])]
            bends.append([item["id"] for item in source[1:-1]])
        for owner in edge["routeIds"]:
            replace_path(state, {"routeId": owner, "nodeIds": old, "sourceNodes": source})

    cities = set(preview["cities"])
    for feature in state["obstacles"]["features"]:
        if feature["properties"].get("networkId", "") in cities:
            feature.pop("regionDraft", None)
    # Other cities' saved coordinates follow the same node order as the new graph.
    state["cityRegions"] = {}
    for city, saved in baselines.items():
        if city in cities or "regionBaseline" not in saved:
            continue
        old_nodes = {n["id"]: n for n in saved["regionBaseline"]["nodes"]}
        state["cityRegions"][city] = {"regionBaseline": {
            **shape, "nodes": [old_nodes.get(n["id"], n) for n in shape["nodes"]]}}
    if preview["positions"] or preview["chains"]:
        state["nativeGeometry"] = True
        state.pop("shapeTraversals", None)
        state["shapeRevision"] = state.get("shapeRevision", 0) + 1
    return bends
