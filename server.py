import random
import string
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "Assets"

MAX_PLAYERS = 4
CAR_SLOTS = [
    {"slot": 1, "color": "RED", "asset": "Assets/red_car.png"},
    {"slot": 2, "color": "BLUE", "asset": "Assets/blue_car.png"},
    {"slot": 3, "color": "GREEN", "asset": "Assets/green_car.png"},
    {"slot": 4, "color": "YELLOW", "asset": "Assets/yellow_car.png"},
]


class CreateRoomRequest(BaseModel):
    room_id: Optional[str] = Field(default=None, max_length=16)


class JoinRoomRequest(BaseModel):
    player_name: str = Field(min_length=1, max_length=24)


@dataclass
class Player:
    player_id: str
    player_name: str
    slot: int
    color: str
    asset: str
    ready: bool = False
    websocket: Optional[WebSocket] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "player_id": self.player_id,
            "player_name": self.player_name,
            "slot": self.slot,
            "color": self.color,
            "asset": self.asset,
            "ready": self.ready,
            "connected": self.websocket is not None,
        }


@dataclass
class Room:
    room_id: str
    players: dict[str, Player] = field(default_factory=dict)
    host_ws: Optional[WebSocket] = None
    race_started: bool = False

    def next_available_slot(self) -> Optional[dict[str, Any]]:
        used_slots = {p.slot for p in self.players.values()}
        for car in CAR_SLOTS:
            if car["slot"] not in used_slots:
                return car
        return None

    def to_dict(self) -> dict[str, Any]:
        ordered = sorted(self.players.values(), key=lambda p: p.slot)
        return {
            "room_id": self.room_id,
            "max_players": MAX_PLAYERS,
            "player_count": len(self.players),
            "is_full": len(self.players) >= MAX_PLAYERS,
            "host_connected": self.host_ws is not None,
            "race_started": self.race_started,
            "players": [p.to_dict() for p in ordered],
        }


class RoomManager:
    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}

    @staticmethod
    def normalize_room_id(room_id: str) -> str:
        cleaned = "".join(ch for ch in room_id.strip().upper() if ch.isalnum() or ch in "-_")
        return cleaned

    def generate_unique_id(self, length: int = 6) -> str:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        for _ in range(100):
            candidate = "".join(random.choices(alphabet, k=length))
            if candidate not in self.rooms:
                return candidate
        return uuid.uuid4().hex[:8].upper()

    def create_room(self, room_id: Optional[str] = None) -> Room:
        if room_id and room_id.strip():
            normalized = self.normalize_room_id(room_id)
            if not normalized:
                raise HTTPException(status_code=400, detail="Room ID must contain letters or numbers.")
            if normalized in self.rooms:
                raise HTTPException(status_code=409, detail=f"Room '{normalized}' already exists.")
        else:
            normalized = self.generate_unique_id()

        room = Room(room_id=normalized)
        self.rooms[normalized] = room
        return room

    def get_room(self, room_id: str) -> Room:
        normalized = self.normalize_room_id(room_id)
        room = self.rooms.get(normalized)
        if room is None:
            raise HTTPException(status_code=404, detail=f"Room '{normalized}' not found.")
        return room

    def join_room(self, room_id: str, player_name: str) -> Player:
        room = self.get_room(room_id)
        slot_info = room.next_available_slot()
        if slot_info is None:
            raise HTTPException(status_code=409, detail=f"Room '{room.room_id}' is full (4/4 players).")

        clean_name = player_name.strip().upper()[:24] or f"PLAYER {slot_info['slot']}"
        player = Player(
            player_id=uuid.uuid4().hex[:12],
            player_name=clean_name,
            slot=slot_info["slot"],
            color=slot_info["color"],
            asset=slot_info["asset"],
        )
        room.players[player.player_id] = player
        return player

    def remove_player(self, room_id: str, player_id: str) -> Optional[Player]:
        room = self.rooms.get(self.normalize_room_id(room_id))
        if room is None:
            return None
        return room.players.pop(player_id, None)


class CachedStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response


manager = RoomManager()
app = FastAPI(title="Play and Fun Racing Backend", version="1.0.0")
app.add_middleware(GZipMiddleware, minimum_size=500)

if ASSETS_DIR.exists():
    app.mount("/Assets", CachedStaticFiles(directory=str(ASSETS_DIR)), name="Assets")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "join.html")


@app.get("/controller")
@app.get("/controller.html")
async def controller_page() -> FileResponse:
    return FileResponse(BASE_DIR / "controller.html")


@app.get("/controller.css")
async def controller_css() -> FileResponse:
    return FileResponse(
        BASE_DIR / "controller.css",
        media_type="text/css",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/controller.js")
async def controller_js() -> FileResponse:
    return FileResponse(
        BASE_DIR / "controller.js",
        media_type="application/javascript",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "rooms": len(manager.rooms)}


@app.get("/api/rooms")
async def list_rooms() -> dict[str, Any]:
    return {"rooms": [r.to_dict() for r in manager.rooms.values()]}


@app.post("/api/rooms", status_code=201)
async def create_room(payload: CreateRoomRequest = CreateRoomRequest()) -> dict[str, Any]:
    room = manager.create_room(payload.room_id)
    return room.to_dict()


@app.get("/api/rooms/{room_id}")
async def get_room(room_id: str) -> dict[str, Any]:
    room = manager.get_room(room_id)
    return room.to_dict()


@app.post("/api/rooms/{room_id}/join")
async def join_room(room_id: str, payload: JoinRoomRequest) -> dict[str, Any]:
    player = manager.join_room(room_id, payload.player_name)
    room = manager.get_room(room_id)
    if room.host_ws is not None:
        try:
            await room.host_ws.send_json({"type": "player_joined", "player": player.to_dict()})
        except Exception:
            room.host_ws = None
    return {
        "room_id": room.room_id,
        **player.to_dict(),
    }


@app.websocket("/ws/host/{room_id}")
async def host_websocket(websocket: WebSocket, room_id: str) -> None:
    normalized = manager.normalize_room_id(room_id)
    room = manager.rooms.get(normalized)
    if room is None:
        await websocket.close(code=4004, reason="Room not found")
        return

    await websocket.accept()
    room.host_ws = websocket
    await websocket.send_json({"type": "room_state", **room.to_dict()})

    try:
        while True:
            data = await websocket.receive_json()
            if data.get("type") == "telemetry":
                players_telemetry = data.get("players", {})
                for player in list(room.players.values()):
                    if player.websocket is None:
                        continue
                    slot_data = players_telemetry.get(str(player.slot))
                    if slot_data is not None:
                        try:
                            await player.websocket.send_json({"type": "telemetry", **slot_data})
                        except Exception:
                            player.websocket = None
    except WebSocketDisconnect:
        if room.host_ws is websocket:
            room.host_ws = None


@app.websocket("/ws/player/{room_id}/{player_id}")
async def player_websocket(websocket: WebSocket, room_id: str, player_id: str) -> None:
    normalized = manager.normalize_room_id(room_id)
    room = manager.rooms.get(normalized)
    if room is None or player_id not in room.players:
        await websocket.close(code=4004, reason="Room or player not found")
        return

    player = room.players[player_id]
    await websocket.accept()
    player.websocket = websocket

    await websocket.send_json({"type": "welcome", "room_id": room.room_id, **player.to_dict()})
    if room.host_ws is not None:
        try:
            await room.host_ws.send_json({"type": "player_connected", "player": player.to_dict()})
        except Exception:
            room.host_ws = None

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            if msg_type == "input" and room.host_ws is not None:
                controls = {
                    "left": bool(data.get("left", False)),
                    "right": bool(data.get("right", False)),
                    "gas": bool(data.get("gas", False)),
                    "brake": bool(data.get("brake", False)),
                }
                try:
                    await room.host_ws.send_json(
                        {
                            "type": "input",
                            "slot": player.slot,
                            "player_id": player.player_id,
                            "player_name": player.player_name,
                            "controls": controls,
                        }
                    )
                except Exception:
                    room.host_ws = None
            elif msg_type == "ready":
                player.ready = bool(data.get("ready", not player.ready))
                if room.host_ws is not None:
                    try:
                        await room.host_ws.send_json(
                            {
                                "type": "player_ready",
                                "slot": player.slot,
                                "player_id": player.player_id,
                                "ready": player.ready,
                            }
                        )
                    except Exception:
                        room.host_ws = None
                for p in list(room.players.values()):
                    if p.websocket is not None:
                        try:
                            await p.websocket.send_json({"type": "room_state", **room.to_dict()})
                        except Exception:
                            p.websocket = None
            elif msg_type == "start_race":
                room.race_started = True
                if room.host_ws is not None:
                    try:
                        await room.host_ws.send_json(
                            {
                                "type": "start_race",
                                "by_slot": player.slot,
                                "player_id": player.player_id,
                            }
                        )
                    except Exception:
                        room.host_ws = None
                for p in list(room.players.values()):
                    if p.websocket is not None:
                        try:
                            await p.websocket.send_json({"type": "race_started", "by_slot": player.slot})
                        except Exception:
                            p.websocket = None
    except WebSocketDisconnect:
        removed = manager.remove_player(normalized, player_id)
        if removed is not None and room.host_ws is not None:
            try:
                await room.host_ws.send_json(
                    {
                        "type": "player_left",
                        "slot": removed.slot,
                        "player_id": removed.player_id,
                    }
                )
            except Exception:
                room.host_ws = None


if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=False, ws_per_message_deflate=False)
