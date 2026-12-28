"""JWT-authenticated WebSocket endpoint for live market updates."""
from __future__ import annotations

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from auth.jwt_handler import decode_token
from web import state

router = APIRouter()


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    token = websocket.query_params.get("token")
    if not token or not decode_token(token):
        await websocket.close(code=1008)
        return
    if not state.ws_manager:
        await websocket.close()
        return
    await state.ws_manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        state.ws_manager.disconnect(websocket)
