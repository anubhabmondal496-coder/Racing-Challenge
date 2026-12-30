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

MAX_SPEED = 150.0
MAX_REVERSE_SPEED = -400.0
ACCELERATION = 200.0
BRAKE_DECEL = 300.0
FRICTION = 250.0
TURN_SPEED = 100.0
BOUNCE_FACTOR = 0.30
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
        self._rot_cache: dict[int, tuple[pygame.Surface, pygame.mask.Mask]] = {
            0: (self.image, self.mask)
        }
        self._cached_deg: int = 0

    def reset(self) -> None:
        self.x, self.y = self.start_pos
        self.angle = self.start_angle
        self.speed = 0.0
        self.colliding = False
        self._update_sprite()

    def _update_sprite(self) -> None:
        deg = int(round(self.angle)) % 360
        if deg != self._cached_deg:
            cached = self._rot_cache.get(deg)
            if cached is None:
                img = pygame.transform.rotate(self.base_image, deg)
                cached = (img, pygame.mask.from_surface(img))
                self._rot_cache[deg] = cached
            self.image, self.mask = cached
            self._cached_deg = deg
        self.rect = self.image.get_rect(center=(round(self.x), round(self.y)))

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
        self.race_started = False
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
                async with websockets.connect(uri, compression=None) as ws:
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
                                    if msg.get("race_started"):
                                        self.race_started = True
                                elif mtype in ("player_joined", "player_connected"):
                                    p = msg["player"]
                                    self.players[p["slot"]] = p
                                elif mtype == "player_ready":
                                    slot = msg.get("slot")
                                    if slot in self.players:
                                        self.players[slot]["ready"] = bool(msg.get("ready", False))
                                elif mtype == "start_race":
                                    self.race_started = True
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


TOTAL_LAPS = 3
FINISH_LINE_RECT = pygame.Rect(60, 215, 115, 25)
CHECKPOINTS = [
    pygame.Rect(730, 30, 40, 90),
    pygame.Rect(1080, 560, 120, 40),
    pygame.Rect(620, 620, 40, 100),
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Racing Game (4-Player)")
    parser.add_argument("--room", type=str, default=None, help="Optional custom Room ID")
    parser.add_argument("--offline", action="store_true", help="Run in offline solo mode")
    args = parser.parse_args()

    pygame.init()
    screen = pygame.display.set_mode((WINDOW_WIDTH, WINDOW_HEIGHT))
    pygame.display.set_caption("Racing Game - 4 Player Rooms")
    clock = pygame.time.Clock()
    font = pygame.font.SysFont("consolas", 16)
    title_font = pygame.font.SysFont("consolas", 24, bold=True)

    room_client: Optional[RoomHostClient] = None
    room_id: Optional[str] = None
    if not args.offline:
        try:
            room_id = create_or_fetch_room(args.room or "")
            room_client = RoomHostClient(room_id)
        except Exception:
            room_id = None

    background = load_scaled_image("background.png", (WINDOW_WIDTH, WINDOW_HEIGHT))
    track = load_scaled_image("track.png", (WINDOW_WIDTH, WINDOW_HEIGHT))
    border_img, border_mask = build_expanded_border(track)

    cars = [
        Car(load_scaled_image(CAR_ASSETS[i], CAR_SIZE), GRID_POSITIONS[i], START_ANGLE)
        for i in range(4)
    ]

    # 3-lap race state per slot (1..4)
    race_started = room_id is None
    lap_state: dict[int, dict[str, Any]] = {}
    finish_order: list[int] = []

    def reset_race(keep_lobby: bool = False) -> None:
        nonlocal race_started, finish_order
        for c in cars:
            c.reset()
        finish_order = []
        for s in range(1, 5):
            lap_state[s] = {"lap": 1, "checkpoint": 0, "finished": False, "rank": None}
        if keep_lobby and room_client:
            room_client.race_started = False
            race_started = False
        else:
            race_started = True if room_id is None else race_started

    reset_race(keep_lobby=room_id is not None)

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
                elif event.key == pygame.K_SPACE and not race_started:
                    race_started = True
                    if room_client:
                        room_client.race_started = True
                elif event.key == pygame.K_r:
                    reset_race(keep_lobby=False)
                elif event.key == pygame.K_b:
                    show_border = not show_border

        keys = pygame.key.get_pressed()
        players = room_client.get_players_snapshot() if room_client else {}
        if room_client and room_client.race_started and not race_started:
            race_started = True

        active_slots = [1] + [s for s in sorted(players.keys()) if s != 1]

        if race_started:
            for idx, car in enumerate(cars):
                slot = idx + 1
                if slot not in active_slots:
                    continue
                if lap_state[slot]["finished"]:
                    car.speed = 0.0
                    continue

                if slot == 1:
                    remote = room_client.get_controls(1) if room_client else {}
                    controls = {
                        "gas": bool(keys[pygame.K_w] or remote.get("gas")),
                        "brake": bool(keys[pygame.K_s] or remote.get("brake")),
                        "left": bool(keys[pygame.K_a] or remote.get("left")),
                        "right": bool(keys[pygame.K_d] or remote.get("right")),
                    }
                else:
                    controls = room_client.get_controls(slot) if room_client else {}

                car.update(dt, controls, border_mask)

                # Update 3-lap checkpoint progress
                st = lap_state[slot]
                cp = st["checkpoint"]
                if cp < len(CHECKPOINTS):
                    if car.rect.colliderect(CHECKPOINTS[cp]):
                        st["checkpoint"] = cp + 1
                elif car.rect.colliderect(FINISH_LINE_RECT):
                    if st["lap"] < TOTAL_LAPS:
                        st["lap"] += 1
                        st["checkpoint"] = 0
                    else:
                        st["finished"] = True
                        finish_order.append(slot)
                        st["rank"] = len(finish_order)

        # Compute live standings across active cars
        standings = sorted(
            active_slots,
            key=lambda s: (
                0 if lap_state[s]["finished"] else 1,
                lap_state[s]["rank"] or 99,
                -lap_state[s]["lap"],
                -lap_state[s]["checkpoint"],
                s,
            ),
        )
        pos_map = {s: idx + 1 for idx, s in enumerate(standings)}
        total_active = len(active_slots)

        now = time.monotonic()
        if room_client and room_client.connected and now - last_telemetry_sent >= 0.10:
            last_telemetry_sent = now
            telemetry = {}
            for slot in players:
                st = lap_state[slot]
                lap_label = f"FINISHED #{st['rank']}" if st["finished"] else f"LAP {st['lap']}/{TOTAL_LAPS}"
                telemetry[str(slot)] = {
                    "speed": abs(int(cars[slot - 1].speed)),
                    "lap": lap_label,
                    "pos": f"POS: {pos_map.get(slot, slot)}/{total_active}",
                }
            if telemetry != getattr(main, "_last_sent_telemetry", None):
                main._last_sent_telemetry = telemetry
                room_client.queue_telemetry(telemetry)

        screen.blit(background, (0, 0))
        screen.blit(track, (0, 0))
        if show_border:
            screen.blit(border_img, (0, 0))

        for slot in active_slots:
            cars[slot - 1].draw(screen)

        if room_id:
            conn_label = "LIVE" if (room_client and room_client.connected) else "CONNECTING"
            p1_st = lap_state[1]
            p1_lap = f"FINISHED #{p1_st['rank']}" if p1_st["finished"] else f"LAP {p1_st['lap']}/{TOTAL_LAPS}"
            hud_text = (
                f"ROOM: {room_id} ({conn_label})  |  PLAYERS: {len(players)}/4  |  "
                f"JOIN: http://{local_ip}:8000  |  {p1_lap}  |  Speed: {abs(int(cars[0].speed))}"
            )
        else:
            p1_st = lap_state[1]
            p1_lap = f"FINISHED!" if p1_st["finished"] else f"LAP {p1_st['lap']}/{TOTAL_LAPS}"
            hud_text = f"OFFLINE SOLO  |  {p1_lap}  |  WASD: Drive  |  R: Reset  |  Speed: {abs(int(cars[0].speed))}"

        hud_surf = font.render(hud_text, True, (245, 245, 245))
        hud_bg = pygame.Surface((hud_surf.get_width() + 16, hud_surf.get_height() + 8), pygame.SRCALPHA)
        hud_bg.fill((0, 0, 0, 165))
        screen.blit(hud_bg, (10, 10))
        screen.blit(hud_surf, (18, 14))

        # Lobby / Ready banner on the Pygame page until race starts
        if not race_started and room_id:
            banner = pygame.Rect(WINDOW_WIDTH // 2 - 280, 56, 560, 150)
            banner_surf = pygame.Surface((banner.width, banner.height), pygame.SRCALPHA)
            banner_surf.fill((12, 18, 28, 215))
            screen.blit(banner_surf, banner.topleft)
            pygame.draw.rect(screen, (255, 70, 85), banner, width=2, border_radius=12)

            b1 = title_font.render(f"ROOM ID: {room_id}", True, (255, 255, 255))
            screen.blit(b1, (banner.centerx - b1.get_width() // 2, banner.top + 14))

            b2 = font.render(f"Join at http://{local_ip}:8000  (3 Laps)", True, (185, 210, 235))
            screen.blit(b2, (banner.centerx - b2.get_width() // 2, banner.top + 48))

            ready_parts = []
            for s in sorted(players.keys()):
                p = players[s]
                tag = "READY" if p.get("ready") else "WAIT"
                ready_parts.append(f"P{s}({p['player_name'][:8]}): {tag}")
            status_line = "  |  ".join(ready_parts) if ready_parts else "Waiting for players to join..."
            b3 = font.render(status_line, True, (140, 235, 165) if ready_parts else (200, 200, 210))
            screen.blit(b3, (banner.centerx - b3.get_width() // 2, banner.top + 80))

            b4 = font.render("Tap READY & START RACE on controller (or press SPACE)", True, (255, 200, 120))
            screen.blit(b4, (banner.centerx - b4.get_width() // 2, banner.top + 114))

        # Winner banner when first car finishes 3 laps
        if finish_order:
            winner_slot = finish_order[0]
            winner_name = players[winner_slot]["player_name"] if winner_slot in players else f"PLAYER {winner_slot}"
            win_surf = title_font.render(f"WINNER: CAR #{winner_slot} ({winner_name}) - 3 LAPS! (R to Reset)", True, (255, 230, 100))
            win_bg = pygame.Surface((win_surf.get_width() + 24, win_surf.get_height() + 14), pygame.SRCALPHA)
            win_bg.fill((0, 0, 0, 190))
            screen.blit(win_bg, (WINDOW_WIDTH // 2 - win_bg.get_width() // 2, WINDOW_HEIGHT - 60))
            screen.blit(win_surf, (WINDOW_WIDTH // 2 - win_surf.get_width() // 2, WINDOW_HEIGHT - 53))

        pygame.display.flip()

    if room_client:
        room_client.stop()
    pygame.quit()
    sys.exit()


if __name__ == "__main__":
    main()
