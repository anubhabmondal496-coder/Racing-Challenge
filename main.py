import argparse
import asyncio
import json
import math
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

import pygame
import websockets

# Window & Asset Configuration
ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Assets")
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 768
FPS = 60

CAR_SIZE = (22, 44)
START_POS = (106.0, 270.0)
START_ANGLE = 0.0
GRID_POSITIONS = [
    (90.0, 260.0),
    (122.0, 275.0),
    (90.0, 315.0),
    (122.0, 330.0),
]
CAR_ASSETS = [
    "red_car.png",
    "blue_car.png",
    "green_car.png",
    "yellow_car.png",
]
BACKEND_HTTP = "https://racing-challenge.onrender.com"
BACKEND_WS = "wss://racing-challenge.onrender.com"

MAX_SPEED = 200.0
MAX_REVERSE_SPEED = -750.0
ACCELERATION = 200.0
BRAKE_DECEL = 300.0
FRICTION = 200.0
TURN_SPEED = 200.0
BOUNCE_FACTOR = 0.35
BORDER_OUTSET = 3
BORDER_THICKNESS = 8


def load_scaled_image(filename: str, size: tuple[int, int]) -> pygame.Surface:
    path = os.path.join(ASSETS_DIR, filename)
    image = pygame.image.load(path).convert_alpha()
    return pygame.transform.smoothscale(image, size)


def _circular_kernel(radius: int) -> pygame.mask.Mask:
    size = radius * 2 + 1
    kernel = pygame.mask.Mask((size, size))
    r_sq = radius * radius
    for y in range(size):
        dy = y - radius
        for x in range(size):
            dx = x - radius
            if dx * dx + dy * dy <= r_sq:
                kernel.set_at((x, y), 1)
    return kernel


def _dilate_mask(mask: pygame.mask.Mask, radius: int) -> pygame.mask.Mask:
    if radius <= 0:
        return mask.copy()
    out = pygame.mask.Mask(mask.get_size())
    mask.convolve(_circular_kernel(radius), out, (-radius, -radius))
    return out


def build_expanded_border(
    track_surface: pygame.Surface,
    outset: int = BORDER_OUTSET,
    thickness: int = BORDER_THICKNESS,
) -> tuple[pygame.Surface, pygame.mask.Mask]:
    """Build a border mask pushed outward from the track by `outset` pixels."""
    track_mask = pygame.mask.from_surface(track_surface)
    inner = _dilate_mask(track_mask, outset)
    outer = _dilate_mask(track_mask, outset + thickness)
    outer.erase(inner, (0, 0))
    border_surface = outer.to_surface(setcolor=(255, 0, 0, 255), unsetcolor=(0, 0, 0, 0))
    return border_surface, outer


class Car:
    def __init__(self, image: pygame.Surface, start_pos: tuple[float, float], start_angle: float):
        self.base_image = image
        self.start_pos = start_pos
        self.start_angle = start_angle
        self.x, self.y = start_pos
        self.angle = start_angle
        self.speed = 0.0
        self.colliding = False

        self.image = self.base_image
        self.rect = self.image.get_rect(center=(round(self.x), round(self.y)))
        self.mask = pygame.mask.from_surface(self.image)

    def reset(self) -> None:
        self.x, self.y = self.start_pos
        self.angle = self.start_angle
        self.speed = 0.0
        self.colliding = False
        self._update_sprite()

    def _update_sprite(self) -> None:
        self.image = pygame.transform.rotate(self.base_image, self.angle)
        self.rect = self.image.get_rect(center=(round(self.x), round(self.y)))
        self.mask = pygame.mask.from_surface(self.image)

    def _overlaps(self, border_mask: pygame.mask.Mask) -> bool:
        offset = (self.rect.left, self.rect.top)
        return border_mask.overlap(self.mask, offset) is not None

    def update(self, dt: float, controls: dict[str, bool], border_mask: pygame.mask.Mask) -> None:
        # Acceleration / Braking (W / S or Gas / Brake)
        if controls.get("gas"):
            self.speed += ACCELERATION * dt
        elif controls.get("brake"):
            if self.speed > 0:
                self.speed -= BRAKE_DECEL * dt
            else:
                self.speed -= ACCELERATION * 0.75 * dt
        else:
            # Natural rolling friction
            if self.speed > 0:
                self.speed = max(0.0, self.speed - FRICTION * dt)
            elif self.speed < 0:
                self.speed = min(0.0, self.speed + FRICTION * dt)

        self.speed = max(MAX_REVERSE_SPEED, min(MAX_SPEED, self.speed))

        # Steering (A / D or Left / Right) — scales gently with movement, reverses when backing up
        turn_dir = 0.0
        if controls.get("left"):
            turn_dir += 1.0
        if controls.get("right"):
            turn_dir -= 1.0

        prev_angle = self.angle
        if turn_dir != 0.0 and abs(self.speed) > 5.0:
            steer_scale = min(1.0, abs(self.speed) / 100.0)
            direction_sign = 1.0 if self.speed >= 0 else -1.0
            self.angle = (self.angle + turn_dir * TURN_SPEED * steer_scale * direction_sign * dt) % 360

        self._update_sprite()
        if self._overlaps(border_mask):
            self.angle = prev_angle
            self._update_sprite()

        # Velocity vector (0 deg = UP => sin/cos adjusted for Pygame's +Y down)
        rad = math.radians(self.angle)
        vx = -math.sin(rad) * self.speed
        vy = -math.cos(rad) * self.speed

        hit_border = False

        # Resolve X movement
        prev_x = self.x
        self.x += vx * dt
        self._update_sprite()
        if self._overlaps(border_mask):
            self.x = prev_x
            self._update_sprite()
            hit_border = True

        # Resolve Y movement
        prev_y = self.y
        self.y += vy * dt
        self._update_sprite()
        if self._overlaps(border_mask):
            self.y = prev_y
            self._update_sprite()
            hit_border = True

        if hit_border:
            self.speed = -self.speed * BOUNCE_FACTOR

        self.colliding = hit_border

    def draw(self, surface: pygame.Surface) -> None:
        surface.blit(self.image, self.rect)


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def create_or_fetch_room(requested_id: str = "") -> str:
    payload = json.dumps({"room_id": requested_id.strip() or None}).encode("utf-8")
    req = urllib.request.Request(
        f"{BACKEND_HTTP}/api/rooms",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["room_id"]
    except urllib.error.HTTPError as exc:
        if exc.code == 409 and requested_id.strip():
            check_req = urllib.request.Request(f"{BACKEND_HTTP}/api/rooms/{requested_id.strip().upper()}")
            with urllib.request.urlopen(check_req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["room_id"]
        raise


class RoomHostClient:
    """Background WebSocket client that syncs 4-player inputs & telemetry with FastAPI."""

    def __init__(self, room_id: str) -> None:
        self.room_id = room_id
        self.lock = threading.Lock()
        self.connected = False
        self.error: Optional[str] = None
        self.players: dict[int, dict[str, Any]] = {}
        self.controls: dict[int, dict[str, bool]] = {
            slot: {"left": False, "right": False, "gas": False, "brake": False}
            for slot in range(1, 5)
        }
        self._telemetry_payload: Optional[dict[str, Any]] = None
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def get_controls(self, slot: int) -> dict[str, bool]:
        with self.lock:
            return dict(self.controls[slot])

    def get_players_snapshot(self) -> dict[int, dict[str, Any]]:
        with self.lock:
            return {k: dict(v) for k, v in self.players.items()}

    def queue_telemetry(self, players_telemetry: dict[str, Any]) -> None:
        with self.lock:
            self._telemetry_payload = {"type": "telemetry", "players": players_telemetry}

    def stop(self) -> None:
        self._stop_event.set()

    def _run_loop(self) -> None:
        asyncio.run(self._ws_main())

    async def _ws_main(self) -> None:
        uri = f"{BACKEND_WS}/ws/host/{self.room_id}"
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(uri) as ws:
                    with self.lock:
                        self.connected = True
                        self.error = None

                    async def sender() -> None:
                        while not self._stop_event.is_set():
                            payload = None
                            with self.lock:
                                if self._telemetry_payload is not None:
                                    payload = self._telemetry_payload
                                    self._telemetry_payload = None
                            if payload is not None:
                                await ws.send(json.dumps(payload))
                            await asyncio.sleep(0.06)

                    async def receiver() -> None:
                        async for raw in ws:
                            msg = json.loads(raw)
                            mtype = msg.get("type")
                            with self.lock:
                                if mtype == "room_state":
                                    self.players = {p["slot"]: p for p in msg.get("players", [])}
                                elif mtype in ("player_joined", "player_connected"):
                                    p = msg["player"]
                                    self.players[p["slot"]] = p
                                elif mtype == "player_left":
                                    slot = msg.get("slot")
                                    self.players.pop(slot, None)
                                    if slot in self.controls:
                                        self.controls[slot] = {
                                            "left": False,
                                            "right": False,
                                            "gas": False,
                                            "brake": False,
                                        }
                                elif mtype == "input":
                                    slot = msg.get("slot")
                                    if slot in self.controls:
                                        self.controls[slot] = msg.get("controls", self.controls[slot])

                    send_task = asyncio.create_task(sender())
                    recv_task = asyncio.create_task(receiver())
                    done, pending = await asyncio.wait(
                        {send_task, recv_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
            except Exception as exc:
                with self.lock:
                    self.connected = False
                    self.error = str(exc)
                await asyncio.sleep(1.5)


def prompt_room_id(screen: pygame.Surface, font: pygame.font.Font, title_font: pygame.font.Font) -> Optional[str]:
    """Interactive Room ID setup overlay. Returns room_id or None for offline solo play."""
    typed = ""
    error_msg = ""
    clock = pygame.time.Clock()

    while True:
        clock.tick(30)
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                pygame.quit()
                sys.exit()
            elif event.type == pygame.KEYDOWN:
                if event.key == pygame.K_ESCAPE:
                    pygame.quit()
                    sys.exit()
                elif event.key == pygame.K_TAB:
                    return None
                elif event.key == pygame.K_BACKSPACE:
                    typed = typed[:-1]
                    error_msg = ""
                elif event.key == pygame.K_RETURN:
                    try:
                        return create_or_fetch_room(typed)
                    except Exception as exc:
                        error_msg = f"Backend error (port 8000): {exc}"
                else:
                    ch = event.unicode.upper()
                    if (ch.isalnum() or ch in "-_") and len(typed) < 16:
                        typed += ch
                        error_msg = ""

        screen.fill((12, 18, 28))
        card = pygame.Rect(WINDOW_WIDTH // 2 - 300, WINDOW_HEIGHT // 2 - 150, 600, 300)
        pygame.draw.rect(screen, (22, 31, 46), card, border_radius=16)
        pygame.draw.rect(screen, (255, 70, 85), card, width=2, border_radius=16)

        t1 = title_font.render("CREATE / JOIN 4-PLAYER ROOM", True, (255, 255, 255))
        screen.blit(t1, (card.centerx - t1.get_width() // 2, card.top + 28))

        t2 = font.render("Type a custom Room ID or leave blank for a random ID:", True, (185, 198, 215))
        screen.blit(t2, (card.centerx - t2.get_width() // 2, card.top + 82))

        box = pygame.Rect(card.centerx - 180, card.top + 118, 360, 48)
        pygame.draw.rect(screen, (10, 14, 22), box, border_radius=10)
        pygame.draw.rect(screen, (120, 140, 170), box, width=2, border_radius=10)
        display_txt = typed if typed else "AUTO (PRESS ENTER)"
        txt_color = (255, 255, 255) if typed else (120, 135, 155)
        t3 = title_font.render(display_txt, True, txt_color)
        screen.blit(t3, (box.centerx - t3.get_width() // 2, box.centery - t3.get_height() // 2))

        t4 = font.render("ENTER: Start Room (port 8000)   |   TAB: Offline Solo", True, (165, 220, 175))
        screen.blit(t4, (card.centerx - t4.get_width() // 2, card.top + 195))

        if error_msg:
            t5 = font.render(error_msg[:68], True, (255, 110, 120))
            screen.blit(t5, (card.centerx - t5.get_width() // 2, card.top + 240))

        pygame.display.flip()


def main() -> None:
    parser = argparse.ArgumentParser(description="Racing Game (4-Player Room Host)")
    parser.add_argument("--room", type=str, default=None, help="Room ID to create/host on port 8000")
    parser.add_argument("--offline", action="store_true", help="Run in offline solo mode")
    args = parser.parse_args()

    pygame.init()
    screen = pygame.display.set_mode((WINDOW_WIDTH, WINDOW_HEIGHT))
    pygame.display.set_caption("Racing Game - 4 Player Rooms")
    clock = pygame.time.Clock()
    font = pygame.font.SysFont("consolas", 16)
    title_font = pygame.font.SysFont("consolas", 22, bold=True)

    room_client: Optional[RoomHostClient] = None
    room_id: Optional[str] = None
    if not args.offline:
        if args.room:
            room_id = create_or_fetch_room(args.room)
        else:
            room_id = prompt_room_id(screen, font, title_font)
        if room_id:
            room_client = RoomHostClient(room_id)

    background = load_scaled_image("background.png", (WINDOW_WIDTH, WINDOW_HEIGHT))
    track = load_scaled_image("track.png", (WINDOW_WIDTH, WINDOW_HEIGHT))
    border_img, border_mask = build_expanded_border(track)

    cars = [
        Car(load_scaled_image(CAR_ASSETS[i], CAR_SIZE), GRID_POSITIONS[i], START_ANGLE)
        for i in range(4)
    ]

    local_ip = get_local_ip()
    show_border = False
    running = True
    last_telemetry_sent = 0.0

    while running:
        dt = min(clock.tick(FPS) / 1000.0, 0.05)

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False
            elif event.type == pygame.KEYDOWN:
                if event.key == pygame.K_ESCAPE:
                    running = False
                elif event.key == pygame.K_r:
                    for c in cars:
                        c.reset()
                elif event.key == pygame.K_b:
                    show_border = not show_border

        keys = pygame.key.get_pressed()
        players = room_client.get_players_snapshot() if room_client else {}

        for idx, car in enumerate(cars):
            slot = idx + 1
            if slot == 1:
                remote = room_client.get_controls(1) if room_client else {}
                controls = {
                    "gas": bool(keys[pygame.K_w] or remote.get("gas")),
                    "brake": bool(keys[pygame.K_s] or remote.get("brake")),
                    "left": bool(keys[pygame.K_a] or remote.get("left")),
                    "right": bool(keys[pygame.K_d] or remote.get("right")),
                }
                car.update(dt, controls, border_mask)
            elif slot in players:
                controls = room_client.get_controls(slot) if room_client else {}
                car.update(dt, controls, border_mask)

        now = time.monotonic()
        if room_client and room_client.connected and now - last_telemetry_sent >= 0.066:
            last_telemetry_sent = now
            telemetry = {
                str(slot): {
                    "speed": abs(int(cars[slot - 1].speed)),
                    "lap": "LAP 1/3",
                    "pos": f"P{slot}/4",
                }
                for slot in players
            }
            room_client.queue_telemetry(telemetry)

        screen.blit(background, (0, 0))
        screen.blit(track, (0, 0))
        if show_border:
            screen.blit(border_img, (0, 0))

        for idx, car in enumerate(cars):
            slot = idx + 1
            if slot == 1 or slot in players:
                car.draw(screen)

        if room_id:
            conn_label = "LIVE" if (room_client and room_client.connected) else "CONNECTING"
            hud_text = (
                f"ROOM: {room_id} ({conn_label})  |  PLAYERS: {len(players)}/4  |  "
                f"JOIN: http://{local_ip}:8000  |  P1 Speed: {abs(int(cars[0].speed))}"
            )
        else:
            status = " | BORDER HIT" if cars[0].colliding else ""
            hud_text = f"OFFLINE SOLO  |  WASD: Drive  |  R: Reset  |  Speed: {abs(int(cars[0].speed))}{status}"

        hud_surf = font.render(hud_text, True, (245, 245, 245))
        hud_bg = pygame.Surface((hud_surf.get_width() + 16, hud_surf.get_height() + 8), pygame.SRCALPHA)
        hud_bg.fill((0, 0, 0, 150))
        screen.blit(hud_bg, (10, 10))
        screen.blit(hud_surf, (18, 14))

        pygame.display.flip()

    if room_client:
        room_client.stop()
    pygame.quit()
    sys.exit()


if __name__ == "__main__":
    main()
