"""Revision-checked edit sessions backed by the shared TransitMap C++ core.

SQLite compare-and-swap permits multiple VizAPI workers. Core/LOOM work runs
outside the transaction; a concurrent writer wins at most once. Failed commands
leave the persisted Shape, style, and revision unchanged.
"""
from .original_loom import run_original_layout
from .path_edit import commit_region_preview, replace_path
from . import timeline, networks, transfers, mega_layout
from contextlib import contextmanager
import json
import logging
import math
import os
logger = logging.getLogger(__name__)
from pathlib import Path
import sqlite3
import subprocess
import time
import uuid

from fastapi import HTTPException
from app.modules.decaligne_code.crossing_geometry import add_crossings

from app.modules.decaligne_code import storage, evaluation, comments as map_comments

MAX_BODY = 16 * 1024 * 1024
CORE_TIMEOUT = 45
SESSION_TTL = 2 * 60 * 60
MAX_SESSIONS = 128


def core_call(payload):
    prepared = networks.prepare(payload)
    if payload.get('op') == 'append-map': payload['map'] = prepared['map']
    payload = prepared
    started = time.perf_counter()
    binary = os.environ.get("TRANSITMAP_CORE_BIN", "/usr/local/bin/transitmap-core")
    try:
        result = subprocess.run(
            [binary], input=json.dumps(payload, allow_nan=False, separators=(",", ":")),
            text=True, capture_output=True, timeout=600 if payload.get("op") == "loom" else CORE_TIMEOUT, check=False,
        )
    except FileNotFoundError as exc:
        raise HTTPException(503, "TransitMap C++ core is not installed. Set TRANSITMAP_CORE_BIN.") from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "TransitMap geometry computation timed out; current map was kept.") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(502, "Could not run TransitMap C++ core.") from exc
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        raise HTTPException(502, "TransitMap core returned an invalid response.") from exc
    if result.returncode != 0 or "error" in data:
        raise HTTPException(422, data.get("error", "TransitMap core failed."))
    try:
        geometry_done = time.perf_counter()
        result = networks.finish(add_crossings(data, payload), payload)
        logger.info("TransitMap op=%s core=%.3fs crossings=%.3fs nodes=%d routes=%d",
                    payload.get("op"), geometry_done-started, time.perf_counter()-geometry_done,
                    len(data.get("shape", {}).get("nodes", [])), len(data.get("shape", {}).get("routes", [])))
        return result
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def geographic_map(source, state):
    """OSM tile transform in the same screen coordinates as the editable Shape."""
    if source.get("inputType") == "trajectory" or source.get("coordinateSystem") == "planar" or state.get("planar"):
        return None
    transform = state.get("transform", {})
    x, y, camera_scale = (transform.get(k) for k in ("x", "y", "scale"))
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in (x, y, camera_scale)) or camera_scale <= 0:
        return None
    # C++ uses Web Mercator metres, screen centre (600,400), and Y down.
    circumference = 2 * math.pi * 6378137
    scale = circumference * camera_scale
    return {"origin": [0.5 + x / circumference - 600 / scale,
                       0.5 - y / circumference - 400 / scale], "scale": scale}


class EditSessions:
    def __init__(self, database=None, core=core_call):
        self.database = database
        self.core = core

    @contextmanager
    def connect(self):
        path = Path(
            self.database
            or os.environ.get(
                "TRANSITMAP_SESSION_DB",
                storage.data_root() / "runtime" / "transitmap-sessions.sqlite3",
            )
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS edit_sessions (id TEXT PRIMARY KEY, revision INTEGER NOT NULL, touched REAL NOT NULL, state TEXT NOT NULL)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS edit_checkpoints (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                created REAL NOT NULL,
                state TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_edit_checkpoints_session
            ON edit_checkpoints(session_id)
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS map_comments (id TEXT NOT NULL, session_id TEXT NOT NULL, created REAL NOT NULL, data TEXT NOT NULL, PRIMARY KEY(session_id, id))")
        # Upgrade the first annotation table: imported maps may retain the same IDs.
        columns = conn.execute("PRAGMA table_info(map_comments)").fetchall()
        if sum(bool(column[5]) for column in columns) == 1:
            conn.execute("ALTER TABLE map_comments RENAME TO map_comments_old")
            conn.execute("CREATE TABLE map_comments (id TEXT NOT NULL, session_id TEXT NOT NULL, created REAL NOT NULL, data TEXT NOT NULL, PRIMARY KEY(session_id, id))")
            conn.execute("INSERT INTO map_comments SELECT * FROM map_comments_old")
            conn.execute("DROP TABLE map_comments_old")
        conn.execute("CREATE TABLE IF NOT EXISTS map_comment_counters (session_id TEXT PRIMARY KEY, next_index INTEGER NOT NULL)")
        conn.commit()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def public(self, result, session_id, revision):
        response = {**{k: v for k, v in result.items() if k != "state"}, "sessionId": session_id, "revision": revision}
        if "shape" in result:
            response["geographicMap"] = geographic_map(result.get("state", {}).get("original", {}), result.get("state", {}))
        if "shape" in result:
            with self.connect() as conn:
                response["comments"] = [map_comments.display(c, result["state"]) for c in map_comments.records(conn, session_id, result["state"])]
        return response

    def create(self, body):
        if not isinstance(body.get("map"), dict):
            raise HTTPException(422, "map must be a GeoJSON object")
        # UI-only metadata is already applied by the browser; do not copy it into
        # every geometry subprocess and every undo checkpoint.
        source = {k: v for k, v in body["map"].items() if k not in ("transitMapCanvasState", "transitMapStyle")}
        source["transitMapMapId"] = storage.map_identity(source)
        result = self.core({"op": "session", **{k: body[k] for k in ("obstacles", "styles", "style", "bidirectionalRoutes", "deferRender", "inputName") if k in body}, "map": source})
        source["transitMapNetworks"] = result["state"].get("transitNetworks", {})
        result["state"]["original"] = body.get("originalMap", source)
        sid = uuid.uuid4().hex
        checkpoint_id = uuid.uuid4().hex
        now = time.time()

        state_json = json.dumps(
            result["state"],
            allow_nan=False,
        )

        with self.connect() as conn:
            conn.execute(
                "DELETE FROM edit_sessions WHERE touched < ?",
                (now - SESSION_TTL,),
            )

            conn.execute("DELETE FROM edit_checkpoints WHERE session_id NOT IN (SELECT id FROM edit_sessions)")
            conn.execute("DELETE FROM map_comments WHERE session_id NOT IN (SELECT id FROM edit_sessions)")
            conn.execute("DELETE FROM map_comment_counters WHERE session_id NOT IN (SELECT id FROM edit_sessions)")

            if conn.execute(
                "SELECT COUNT(*) FROM edit_sessions"
            ).fetchone()[0] >= MAX_SESSIONS:
                raise HTTPException(
                    429,
                    "Too many active edit sessions",
                )

            conn.execute(
                "INSERT INTO edit_sessions VALUES (?, 1, ?, ?)",
                (
                    sid,
                    now,
                    state_json,
                ),
            )

            conn.execute(
                """
                INSERT INTO edit_checkpoints
                    (id, session_id, created, state)
                VALUES (?, ?, ?, ?)
                """,
                (
                    checkpoint_id,
                    sid,
                    now,
                    state_json,
                ),
            )

            map_comments.seed(conn, sid, body["map"].get("transitMapComments"))

        response = self.public(
            result,
            sid,
            1,
        )

        response["checkpointId"] = checkpoint_id

        return response

    def read(self, body):
        sid, revision = body.get("sessionId"), body.get("revision")
        if not isinstance(sid, str) or type(revision) is not int or revision < 1:
            raise HTTPException(422, "sessionId and integer revision are required")
        with self.connect() as conn:
            row = conn.execute("SELECT revision, touched, state FROM edit_sessions WHERE id=?", (sid,)).fetchone()
        if row is None or row[1] < time.time() - SESSION_TTL:
            raise HTTPException(404, "Edit session expired or does not exist. Reload the map.")
        if row[0] != revision:
            raise HTTPException(409, {"message": "Stale edit revision; reload the session before editing.", "revision": row[0]})
        return sid, revision, json.loads(row[2])

    def apply(self, operation, body):
        if operation == "session":
            participant = body.get("participantId")

            if participant is not None:
                evaluation.validate_id(participant)

            result = self._apply(operation, body)

            if participant is not None:
                try:
                    evaluation.bind(
                        participant,
                        result["sessionId"],
                    )

                    input_svg = body.get("inputSvg")

                    if input_svg is not None:
                        evaluation.save_svg(
                            participant,
                            result["sessionId"],
                            "input",
                            input_svg,
                        )

                except OSError as exc:
                    raise HTTPException(
                        503,
                        "Could not initialize evaluation logging"
                    ) from exc

            return result
        sid = body.get("sessionId")
        participant = body.get("participantId")
        with evaluation.session_lock(sid, participant) as path:
            if operation == "evaluation":
                if path is None:
                    raise HTTPException(409, "Session was created without an evaluation participant")
                _, revision, _ = self.read(body)
                events = evaluation.ui_events(body)
                for event in events:
                    if event["action"] in ("undo", "redo"):
                        # Only visual-only history can be reported by the UI endpoint.
                        event["fromRevision"] = revision
                        event["toRevision"] = revision
                try:
                    evaluation.append(path, participant, sid, revision, events)
                except OSError as exc:
                    raise HTTPException(503, "Evaluation log could not be written") from exc
                return {"logged": True, "sessionId": sid, "revision": revision}
            if path is not None and body.get('uiEvents'):
                _, event_revision, _ = self.read(body)
                evaluation.append(path, participant, sid, event_revision, evaluation.ui_events({'events':body['uiEvents']}))
            needs_event = operation in evaluation.OPERATIONS or (operation == "render-geometry" and "bidirectionalRoutes" in body)
            history = body.get("historyAction") if operation == "checkout" else None
            if history is not None and history not in ("undo", "redo"):
                raise HTTPException(422, "Invalid history action")
            if path is not None and (needs_event or history):
                evaluation.validate_id(body.get("eventId"))
                try:
                    _, old_revision, before = self.read(body)
                except HTTPException as exc:
                    with self.connect() as conn:
                        row = conn.execute("SELECT revision, state FROM edit_sessions WHERE id=?", (sid,)).fetchone()
                    current_revision, current_state = (row[0], json.loads(row[1])) if row else (None, {})
                    event = evaluation.operation_event(operation, body, current_state, None, 0, failed=True)
                    if history:
                        event = {"eventId":body["eventId"],"action":history,"status":"failed"}
                    if event:
                        event["errorStatus"] = exc.status_code
                        evaluation.warning_append(path, participant, sid, current_revision, [event])
                    raise
            else:
                old_revision, before = body.get("revision"), {}
            started = time.monotonic()
            try:
                result = self._apply(operation, body)
            except HTTPException as exc:
                if path is not None and (needs_event or history):
                    event = evaluation.operation_event(operation, body, before, None, time.monotonic()-started, failed=True)
                    if history:
                        event = {"eventId":body["eventId"],"action":history,"status":"failed",
                                 "fromRevision":old_revision,"toRevision":old_revision,
                                 "toCheckpointId":body.get("checkpointId")}
                    if event:
                        event["errorStatus"] = exc.status_code
                        evaluation.warning_append(path, participant, sid, old_revision, [event])
                raise
            if path is not None and (needs_event or history):
                event = evaluation.operation_event(
                    operation,
                    body,
                    before,
                    result,
                    time.monotonic() - started,
                )

                if history:
                    event = {
                        "eventId": body["eventId"],
                        "action": history,
                        "status": "success",
                        "fromRevision": old_revision,
                        "toRevision": result["revision"],
                        "fromCheckpointId": body.get(
                            "fromCheckpointId"
                        ),
                        "toCheckpointId": result.get(
                            "checkpointId"
                        ),
                        "side": (
                            body.get("evaluationContext") or {}
                        ).get("side"),
                    }

                if event:
                    warning = evaluation.warning_append(
                        path,
                        participant,
                        sid,
                        result["revision"],
                        [event],
                    )

                    if warning:
                        result["evaluationWarning"] = warning

                # Upload successfully committed:
                # save the final rendered canvas and close this evaluation task.
                if operation == "upload":
                    try:
                        input_svg = body.get(
                            "inputSvg"
                        )

                        output_svg = body.get(
                            "uploadSvg"
                        )

                        if input_svg is None:
                            raise HTTPException(
                                422,
                                "Upload is missing input SVG",
                            )

                        if output_svg is None:
                            raise HTTPException(
                                422,
                                "Upload is missing output SVG",
                            )

                        evaluation.save_svg(
                            participant,
                            sid,
                            "input",
                            input_svg,
                        )

                        evaluation.save_svg(
                            participant,
                            sid,
                            "output",
                            output_svg,
                        )

                        evaluation.close(
                            sid,
                            participant,
                        )

                    except (
                        OSError,
                        ValueError,
                        HTTPException,
                    ):
                        logger.exception(
                            "Could not finalize evaluation "
                            "artifacts for session %s",
                            sid,
                        )

                        result["evaluationWarning"] = (
                            "Upload succeeded, but evaluation "
                            "artifacts could not be finalized."
                        )
            return result

    def _apply(self, operation, body):
        if operation == "timeline":
            if body.get("versionMap"):
                document = body["versionMap"]
                state = self.core({"op":"session","map":document,"deferRender":True})["state"]
                state["original"] = document
            elif body.get("versionId"):
                directory = storage.version_directory(body["participantId"], body["versionId"])
                _, state = storage.version_state(str(directory))
            else:
                _, _, state = self.read(body)
            from . import live_timeline
            eligible = live_timeline.provider_routes(state) if body.get("realTime", True) else {}
            if eligible:
                return live_timeline.build(state,body["geometry"],body["mode"],eligible,body.get("geographical",False))
            return timeline.build(state, body["geometry"], body["mode"])
        if operation == "save-version":
            sid, revision, state = self.read(body)
            source_version = body.get("sourceVersionId")
            if source_version:
                directory = storage.version_directory(body.get("participantId"), source_version)
                _, state = storage.version_state(str(directory))
            exported = self.core({"op": "export", "state": state})
            with self.connect() as conn:
                exported["map"]["transitMapComments"] = (storage.version_state(str(directory))[0].get("transitMapComments", {"version": 1, "coordinateSystem": "map-world", "items": [], "nextIndex": 1})
                    if source_version else map_comments.exported(conn, sid, state))
            timeline.preserve(exported["map"], state)
            exported["map"]["transitMapMapId"] = storage.map_identity(state["original"])
            return {"sessionId": sid, "revision": revision,
                    "version": storage.save_version(exported["map"], body, state)}
        if operation == "select-nearby-nodes":
            sid, revision, state = self.read(body)
            nodes = [n for n in state["shape"]["nodes"] if not n["isStation"]]
            anchor = next((n for n in nodes if n["id"] == body.get("anchorId")), None)
            if anchor is None:
                raise HTTPException(422, "Select a shape point first")
            route_ids = set(anchor["routeIds"])
            nodes = [n for n in nodes if n["id"] == anchor["id"] or route_ids.intersection(n["routeIds"])]
            nodes.sort(key=lambda n: ((n["x"]-anchor["x"])**2+(n["y"]-anchor["y"])**2, n["id"]))
            ordered = [anchor["id"]] + [n["id"] for n in nodes if n["id"] != anchor["id"]]
            count = len(set(body.get("nodeIds", [])) & set(ordered))
            for event in body.get("wheelEvents", []):
                if event["delta"]:
                    count = max(1, min(len(ordered), count + (1 if event["delta"] < 0 else -1)))
            return {"sessionId": sid, "revision": revision, "nodes": ordered[:max(1, count)], "segments": []}

        if operation == "move-background-image":
            sid, revision, _ = self.read(body)
            values = [body.get(k) for k in ("x", "y", "fromX", "fromY", "toX", "toY")]
            if any(type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 1e7 for v in values):
                raise HTTPException(422, "Invalid image drag coordinates")
            x, y, ax, ay, bx, by = values
            return {"sessionId": sid, "revision": revision, "position": [x + bx - ax, y + by - ay]}
        if operation == "viewport-geometry":
            scale = body.get("spacingScale")
            if type(scale) not in (int, float) or not math.isfinite(scale) or not 0.1 <= scale <= 10000:
                raise HTTPException(422, "spacingScale must be between 0.1 and 10000")
            sid, revision, state = self.read(body)
            result = self.core({"op": "render-geometry", "state": state, "spacingScale": scale})
            # Do not persist result.state, create checkpoints, or advance revision.
            # The stored map and style stay authoritative for edits and export.
            return {"sessionId": sid, "revision": revision, "spacingScale": scale,
                    "renderGeometries": result["renderGeometries"]}
        if operation == "upload":
            sid, revision, state = self.read(body)

            eid = evaluation.evaluation_id(
                sid
            )

            exported = self.core({
                "op": "export",
                "state": state,
            })

            with self.connect() as conn:
                exported["map"]["transitMapComments"] = map_comments.exported(conn, sid, state)
            if body.get("canvasState") is not None:
                exported["map"]["transitMapCanvasState"] = {"version": 1, **body["canvasState"]}
            timeline.preserve(exported["map"], state)
            return storage.save_upload(
                exported["map"],
                body,
                sid,
                revision,
                eid,
            )
        if operation == "snapshot":
            sid = body.get("sessionId")

            if not isinstance(sid, str):
                raise HTTPException(422, "sessionId is required")

            with self.connect() as conn:
                row = conn.execute(
                    "SELECT revision, touched, state "
                    "FROM edit_sessions WHERE id=?",
                    (sid,),
                ).fetchone()

            if row is None or row[1] < time.time() - SESSION_TTL:
                raise HTTPException(
                    404,
                    "Edit session expired or does not exist. Reload the map.",
                )

            revision = row[0]
            state = json.loads(row[2])

            checkpoint_id = uuid.uuid4().hex

            with self.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO edit_checkpoints
                        (id, session_id, created, state)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        checkpoint_id,
                        sid,
                        time.time(),
                        json.dumps(state, allow_nan=False),
                    ),
                )

            result = self.core({
                "op": "render-geometry",
                "state": state,
            })

            response = self.public(result, sid, revision)
            response["checkpointId"] = checkpoint_id

            return response

        if operation == "session":
            return self.create(body)

        if operation == "checkout":
            sid, revision, current_state = self.read(body)

            checkpoint_id = body.get("checkpointId")

            if not isinstance(checkpoint_id, str):
                raise HTTPException(
                    422,
                    "checkpointId is required",
                )

            with self.connect() as conn:
                row = conn.execute(
                    """
                    SELECT state
                    FROM edit_checkpoints
                    WHERE id=? AND session_id=?
                    """,
                    (checkpoint_id, sid),
                ).fetchone()

            if row is None:
                raise HTTPException(
                    404,
                    "Checkpoint does not exist for this session.",
                )

            checkpoint_state = json.loads(row[0])

            # Keep the original input map belonging to this session.
            checkpoint_state["original"] = current_state["original"]

            payload = {
                "op": "render-geometry",
                "state": checkpoint_state,
                "spacingScale": body.get("spacingScale", 1),
            }

            # Undo/redo may restore a different visual/geometry style state.
            if "styles" in body:
                payload["styles"] = body["styles"]

            result = self.core(payload)
            result["state"]["original"] = current_state["original"]

            with self.connect() as conn:
                updated = conn.execute(
                    """
                    UPDATE edit_sessions
                    SET revision=revision+1,
                        touched=?,
                        state=?
                    WHERE id=? AND revision=?
                    """,
                    (
                        time.time(),
                        json.dumps(result["state"], allow_nan=False),
                        sid,
                        revision,
                    ),
                ).rowcount


            if updated != 1:
                raise HTTPException(
                    409,
                    "Session changed while checking out checkpoint; "
                    "the stale result was discarded.",
                )

            response = self.public(
                result,
                sid,
                revision + 1,
            )

            response["checkpointId"] = checkpoint_id

            return response
        sid, revision, state = self.read(body)

        if operation == "close":
            with self.connect() as conn:
                deleted = conn.execute(
                    "DELETE FROM edit_sessions WHERE id=? AND revision=?",
                    (sid, revision),
                ).rowcount

                if deleted:
                    conn.execute(
                        "DELETE FROM edit_checkpoints WHERE session_id=?",
                        (sid,),
                    )

            if not deleted:
                raise HTTPException(
                    409,
                    "Session changed while closing",
                )

            return {
                "sessionId": sid,
                "revision": revision,
                "closed": True,
            }
            if not deleted:
                raise HTTPException(409, "Session changed while closing")
            return {"sessionId": sid, "revision": revision, "closed": True}

        allowed = ("members", "method", "kind", "rotate", "priorityGroups", "priorityLevel", "beforeNodeId", "networkId", "cityName", "inputName", "fromNodeId", "toNodeId", "crossingEdit", "spacingScale", "map", "wheelEvents", "viewport", "deltaMode", "preset", "center", "size", "wheelDelta", "edgeIndex", "vertexIndex", "featureId", "from", "to", "nodeId", "nodeIds", "segmentId", "segmentIds", "routeId", "routeIds", "routes", "x", "y", "snap", "orthogonal", "axis", "name", "stationId", "offset", "styles", "style", "bidirectionalRoutes", "points", "pickRadius", "color", "width")
        payload = {k: body[k] for k in allowed if k in body}
        if "stylesPatch" in body: payload["styles"] = transfers.apply(state.get("styles", {}), body["stylesPatch"])
        payload.update(op=operation, state=state)
        if operation == "replace-path":
            replace_path(state, body)
            payload["op"] = "render-geometry"
        if operation in ("mega-layout", "mega-remove"):
            try:
                if operation == "mega-layout": mega_layout.optimize(state, body)
                else: mega_layout.remove(state,body.get('containerId'))
            except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
                raise HTTPException(422, str(exc)) from exc
            payload["op"] = "render-geometry"
        if operation == "restore":
            payload.update(op="replace-map", map=state["original"], obstacles=state["obstacles"])
        # DO NOT CHANGE: VizAPI uses upstream LOOM/OCTI for one network.
        # Multi-network maps and the standalone VM use the integrated layout.
        metadata = state.get("transitNetworks", {})
        if operation == "loom" and len(metadata.get("cities", [])) <= 1 and not metadata.get("composite"):
            result = run_original_layout(self.core, state)
        elif operation in ("apply-feature-edit-batch", "optimize-region-preview", "commit-region-preview"):
            # Publish one revision only after all edits and cell solves succeed.
            working = state
            cities = set()
            deleted = []
            if operation == "apply-feature-edit-batch" and not body.get("operations"):
                raise HTTPException(422, "Expected feature edits")
            for edit in body["operations"]:
                op = edit["operation"]
                if op not in ("move-node", "move-region-feature", "reshape-region-feature", "scale-region-feature", "delete-region-feature"):
                    raise HTTPException(422, "Unknown feature edit")
                params = {k: v for k, v in edit.items() if k in allowed}
                if op != "move-node":
                    original = int(params["featureId"])
                    index = original - sum(i < original for i in deleted)
                    if original in deleted:
                        continue
                    params["featureId"] = str(index)
                    cities.add(working["obstacles"]["features"][index]["properties"].get("networkId", ""))
                    if op == "delete-region-feature":
                        deleted.append(original)
                result = self.core({**payload, **params, "state": working, "op": op})
                working = result["state"]
            if operation == "optimize-region-preview":
                preview = body["preview"]
                if not preview["cities"]:
                    raise HTTPException(422, "Select a region to preview")
                if body.get("renderOnly"):
                    commit_region_preview(working, preview)
                    result = self.core({**payload, "op": "render-geometry", "state": working})
                    return {"frame": self.public(result, sid, revision), "preview": preview}
                baseline = {n["id"]: [n["x"], n["y"]] for n in working["shape"]["nodes"]}
                bends = commit_region_preview(working, preview, baseline)
                before = {n["id"]: n["position"] for n in working["shape"]["nodes"]}
                for city in preview["cities"]:
                    result = self.core({**payload, "op": "apply-regions", "state": working,
                                        "networkId": city, "previewBaseline": baseline})
                    working = result["state"]
                after = {n["id"]: n["position"] for n in result["shape"]["nodes"]}
                inserted = {uid for chain in bends for uid in chain}
                positions = dict(preview["positions"])
                positions.update((uid, p) for uid, p in after.items() if uid not in inserted and p != before[uid])
                for chain, ids in zip(preview["chains"], bends):
                    chain["points"] = [after[uid] for uid in ids]
                preview["positions"] = list(positions.items())
                return {"frame": self.public(result, sid, revision), "preview": preview}
            if operation == "commit-region-preview":
                commit_region_preview(working, body["preview"])
                result = self.core({**payload, "state": working, "op": "render-geometry"})
            else:
                for city in sorted(cities):
                    if any(f["properties"].get("featureKind") == "region" and f["properties"].get("networkId", "") == city
                           for f in working["obstacles"]["features"]):
                        result = self.core({**payload, "state": working, "op": "apply-regions", "networkId": city})
                        working = result["state"]
        else:
            result = self.core(payload)
        if state.get("transitNetworks",{}).get("composite") and operation in ("replace-path","move-node","add-station","merge-stations","split-station","draw-route","add-route","apply-regions","apply-feature-edit-batch","commit-region-preview"):
            try: mega_layout.validate_edit(result["state"])
            except ValueError as exc: raise HTTPException(422,str(exc)) from exc
        if operation == "loom" and state.get("transitNetworks", {}).get("composite"):
            new_state=result["state"]
            try: mega_layout.optimize(new_state, {}, after_octi=True, before=state)
            except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
                raise HTTPException(422, str(exc)) from exc
            result=self.core({"op":"render-geometry","state":new_state})
        if operation == "export":
            timeline.preserve(result["map"], state)
            result["map"]["transitMapMapId"] = storage.map_identity(state["original"])
            with self.connect() as conn:
                result["map"]["transitMapComments"] = map_comments.exported(conn, sid, state)
            if body.get("includeOriginal"):
                result["originalMap"] = state["original"]
            # Export is a snapshot at the requested revision, not a mutation.
            return self.public(result, sid, revision)
        result["state"]["original"] = state["original"]
        aliases = dict(state.get("timelineRouteSources", state["original"].get("transitMapTimetable", {}).get("routeSources", {})))
        for old, children in result.get("routeReplacements", {}).items():
            for child in children:
                aliases[child["id"]] = aliases.get(old, old)
        if aliases:
            result["state"]["timelineRouteSources"] = aliases
        if operation == "append-map":
            # Keep Original network complete as more catalog routes are loaded.
            body["map"] = payload["map"]
            original = result["state"]["original"]
            original["transitMapNetworks"] = result["state"].get("transitNetworks", {})
            timeline.merge(original, body["map"])
            points = {f["properties"]["id"] for f in original["features"] if f["geometry"]["type"] == "Point"}
            edges = {tuple(sorted((f["properties"]["from"], f["properties"]["to"]))): f for f in original["features"] if f["geometry"]["type"] == "LineString"}
            for feature in body["map"]["features"]:
                props = feature["properties"]
                if feature["geometry"]["type"] == "Point":
                    if props["id"] not in points:
                        original["features"].append(feature)
                        points.add(props["id"])
                else:
                    key = tuple(sorted((props["from"], props["to"])))
                    if key in edges:
                        ids = {line["id"] for line in edges[key]["properties"]["lines"]}
                        edges[key]["properties"]["lines"].extend(line for line in props["lines"] if line["id"] not in ids)
                    else:
                        props["id"] = "input:" + uuid.uuid4().hex
                        edges[key] = feature
                        original["features"].append(feature)
            if "transitMapDirections" in body["map"]:
                original["transitMapDirections"] = result["state"]["directionalData"]

        new_revision = revision + 1
        now = time.time()
        checkpoint_id = uuid.uuid4().hex

        state_json = json.dumps(
            result["state"],
            allow_nan=False,
        )

        with self.connect() as conn:
            updated = conn.execute(
                """
                UPDATE edit_sessions
                SET revision=revision+1,
                    touched=?,
                    state=?
                WHERE id=? AND revision=?
                """,
                (
                    now,
                    state_json,
                    sid,
                    revision,
                ),
            ).rowcount

            if updated == 1:
                conn.execute(
                    """
                    INSERT INTO edit_checkpoints
                        (id, session_id, created, state)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        checkpoint_id,
                        sid,
                        now,
                        state_json,
                    ),
                )

        if updated != 1:
            raise HTTPException(
                409,
                "Session changed while computing; "
                "the stale result was discarded.",
            )

        response = self.public(
            result,
            sid,
            new_revision,
        )

        response["checkpointId"] = checkpoint_id

        return response
