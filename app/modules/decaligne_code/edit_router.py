import json
import gzip
import time
import logging
from starlette.responses import Response
from . import transfers, research_archive
logger = logging.getLogger(__name__)
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from app.modules.decaligne_code import comments as map_comments
from app.modules.decaligne_code.edit_sessions import EditSessions, MAX_BODY

router = APIRouter()
sessions = EditSessions()


def endpoint(operation):
    async def handle(request: Request):
        contents = bytearray()
        async for chunk in request.stream():
            contents.extend(chunk)
            if len(contents) > MAX_BODY:
                raise HTTPException(413, "Edit request must be at most 16 MB")
        try:
            def reject_constant(value):
                raise ValueError(f"Invalid numeric constant: {value}")
            body = json.loads(contents, parse_constant=reject_constant)
            if not isinstance(body, dict):
                raise ValueError("Expected an object")
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(400, "Expected a valid JSON object") from exc
        research_id = request.headers.get('x-transitmap-evaluation-session')
        details = {key:value for key,value in body.items() if key not in {
            'map','originalMap','state','styles','inputSvg','uploadSvg','svg','canvasState','uiEvents','events',
            'obstacles','canvas','participantId','incremental','responseBase','stylesPatch'}}
        started = time.monotonic()
        try:
            result = await run_in_threadpool(sessions.apply, operation, body)
        except Exception:
            if research_id:
                await run_in_threadpool(research_archive.record, research_id, operation, 'failed',
                                        round((time.monotonic() - started) * 1000, 3), body.get('sessionId'), details)
            raise
        if research_id:
            if operation in ('session','append-map','add-route'):
                details['routes'] = [{k:route[k] for k in ('id','name','networkId') if k in route}
                                     for route in result.get('shape',{}).get('routes',[]) if not route.get('isObstacle')]
            events = body.get('events') if operation == 'evaluation' else body.get('uiEvents')
            if events:
                await run_in_threadpool(research_archive.record_semantic, research_id,
                                        events, body.get('sessionId'))
            cursor = await run_in_threadpool(research_archive.record, research_id, operation, 'success',
                                    round((time.monotonic() - started) * 1000, 3), result.get('sessionId') or body.get('sessionId'), details)
            if operation == 'export':
                result['evaluationCursor'] = cursor
        result = await run_in_threadpool(transfers.response, body, result)
        contents = json.dumps(result, separators=(',', ':'), ensure_ascii=False).encode()
        if len(contents)>2048 and 'gzip' in request.headers.get('accept-encoding', ''):
            return Response(gzip.compress(contents, compresslevel=3), media_type='application/json', headers={'Content-Encoding':'gzip','Vary':'Accept-Encoding'})
        return Response(contents, media_type='application/json')
    handle.__name__ = "edit_" + operation.replace("-", "_")
    return handle


OPERATIONS = (
    "mega-layout", "mega-remove", "station-priorities", "timeline", "session", "evaluation", "upload", "save-version", "move-node", "delete-node", "add-station", "merge-stations",
    "split-station", "split-segment", "delete-segment", "delete-selection", "trim-route", "replace-path", "select-nearby-nodes", "add-route", "append-map", "delete-route", "update-routes",
    "draw-route", "draw-line-feature", "draw-region-feature",
    "apply-feature-edit-batch", "commit-region-preview", "move-region-feature", "scale-region-feature", "reshape-region-feature", "delete-region-feature", "apply-regions", "move-background-image",
    "render-geometry", "viewport-geometry", "snapshot", "checkout", "loom", "export", "restore", "close"
)

for operation in OPERATIONS:
    router.add_api_route(
        "/edit/" + operation,
        endpoint(operation),
        methods=["POST"],
        include_in_schema=False,
    )


@router.post("/edit", summary="Edit")
async def edit():
    return {
        "description": "Transit network editing API",
        "operations": list(OPERATIONS),
    }


@router.post("/edit/node-drag-preview", include_in_schema=False)
async def node_drag_preview(request: Request):
    body = await request.json()
    x, y = body["point"]
    ox, oy = body["origin"]
    if abs(x - ox) >= abs(y - oy):
        y = oy
        axis = "x"
    else:
        x = ox
        axis = "y"
    return {"point": [x, y], "axis": axis}


@router.post("/edit/comments", include_in_schema=False)
async def comments(request: Request):
    body = await request.json()
    return await run_in_threadpool(map_comments.operate, sessions, body)


@router.post("/edit/style-preview", include_in_schema=False)
async def style_preview(request: Request):
    from app.modules.decaligne_code.style_preview import preview
    return preview(await request.json())


@router.post('/edit/osm-tiles', include_in_schema=False)
async def osm_tiles(request: Request):
    from .osm_tiles import layout
    return layout(await request.json())


@router.post('/edit/style-previews', include_in_schema=False)
async def style_previews(request: Request):
    from .style_preview import preview
    body = await request.json()
    if len(body['items'])>128: raise HTTPException(422, 'Too many previews')
    return [preview(item) for item in body['items']]
