(() => {
  const state = {
    left: false,
    right: false,
    gas: false,
    brake: false,
    speed: 0,
  };

  const MAX_SPEED = 200;
  const ACCEL_RATE = 200;
  const BRAKE_RATE = 300;
  const COAST_DECEL = 42;

  const speedEl = document.getElementById("hud-speed");
  const controlButtons = document.querySelectorAll("[data-control]");
  const activePointers = new Map(); // pointerId -> controlName

  function emitInput() {
    window.controllerState = { ...state };
    window.dispatchEvent(
      new CustomEvent("controller:input", {
        detail: { ...state },
      })
    );
  }

  function syncButtons() {
    controlButtons.forEach((btn) => {
      const ctrl = btn.dataset.control;
      btn.classList.toggle("active", Boolean(state[ctrl]));
    });
  }

  function recomputePointerControls() {
    const next = { left: false, right: false, gas: false, brake: false };
    for (const ctrl of activePointers.values()) {
      if (ctrl in next) next[ctrl] = true;
    }

    let changed = false;
    for (const key of Object.keys(next)) {
      if (state[key] !== next[key]) {
        state[key] = next[key];
        changed = true;
      }
    }

    if (changed) {
      syncButtons();
      emitInput();
    }
  }

  // Multi-touch & mouse pointer support
  controlButtons.forEach((btn) => {
    const ctrl = btn.dataset.control;

    btn.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      if (btn.setPointerCapture) {
        try {
          btn.setPointerCapture(e.pointerId);
        } catch (_) {
          // Ignore if pointer capture is unavailable
        }
      }
      activePointers.set(e.pointerId, ctrl);
      recomputePointerControls();
    });

    const releasePointer = (e) => {
      if (activePointers.delete(e.pointerId)) {
        recomputePointerControls();
      }
    };

    btn.addEventListener("pointerup", releasePointer);
    btn.addEventListener("pointercancel", releasePointer);
    btn.addEventListener("lostpointercapture", releasePointer);
  });

  // Keyboard fallback (WASD / Arrow keys) for desktop testing
  const keyMap = {
    KeyA: "left",
    ArrowLeft: "left",
    KeyD: "right",
    ArrowRight: "right",
    KeyW: "gas",
    ArrowUp: "gas",
    KeyS: "brake",
    ArrowDown: "brake",
  };

  window.addEventListener("keydown", (e) => {
    const ctrl = keyMap[e.code];
    if (!ctrl || e.repeat) return;
    state[ctrl] = true;
    syncButtons();
    emitInput();
  });

  window.addEventListener("keyup", (e) => {
    const ctrl = keyMap[e.code];
    if (!ctrl) return;
    state[ctrl] = false;
    syncButtons();
    emitInput();
  });

  // Clear stuck inputs if window loses focus
  window.addEventListener("blur", () => {
    activePointers.clear();
    state.left = false;
    state.right = false;
    state.gas = false;
    state.brake = false;
    syncButtons();
    emitInput();
  });

  // Smooth local speed telemetry loop
  let lastTime = performance.now();
  function tick(now) {
    const dt = Math.min((now - lastTime) / 1000, 0.1);
    lastTime = now;

    if (state.gas && !state.brake) {
      state.speed = Math.min(MAX_SPEED, state.speed + ACCEL_RATE * dt);
    } else if (state.brake) {
      state.speed = Math.max(0, state.speed - BRAKE_RATE * dt);
    } else {
      state.speed = Math.max(0, state.speed - COAST_DECEL * dt);
    }

    if (speedEl) {
      speedEl.textContent = String(Math.round(state.speed));
    }

    requestAnimationFrame(tick);
  }

  // Public helper for external WebSocket / telemetry updates
  const lastTelemetry = { room: null, carLabel: null, carName: null, player: null, lap: null, pos: null, speed: null, connected: null, asset: null };
  window.ControllerHUD = {
    setTelemetry({ room, carLabel, carName, player, lap, pos, speed, connected, asset } = {}) {
      if (room !== undefined && room !== lastTelemetry.room) {
        lastTelemetry.room = room;
        document.getElementById("hud-room").textContent = room;
      }
      if (carLabel !== undefined && carLabel !== lastTelemetry.carLabel) {
        lastTelemetry.carLabel = carLabel;
        document.getElementById("hud-car-label").textContent = carLabel;
      }
      if (carName !== undefined && carName !== lastTelemetry.carName) {
        lastTelemetry.carName = carName;
        document.getElementById("hud-car-name").textContent = carName;
      }
      if (player !== undefined && player !== lastTelemetry.player) {
        lastTelemetry.player = player;
        document.getElementById("hud-player").textContent = player;
      }
      if (lap !== undefined && lap !== lastTelemetry.lap) {
        lastTelemetry.lap = lap;
        document.getElementById("hud-lap").textContent = lap;
      }
      if (pos !== undefined && pos !== lastTelemetry.pos) {
        lastTelemetry.pos = pos;
        document.getElementById("hud-pos").textContent = pos;
      }
      if (asset !== undefined && asset !== lastTelemetry.asset) {
        lastTelemetry.asset = asset;
        const icon = document.getElementById("hud-car-icon");
        if (icon) icon.src = asset;
      }
      if (speed !== undefined) {
        const roundedSpeed = Math.round(Number(speed) || 0);
        state.speed = roundedSpeed;
        if (roundedSpeed !== lastTelemetry.speed) {
          lastTelemetry.speed = roundedSpeed;
          speedEl.textContent = String(roundedSpeed);
        }
      }
      if (connected !== undefined && connected !== lastTelemetry.connected) {
        lastTelemetry.connected = connected;
        const pill = document.getElementById("hud-connection");
        pill.classList.toggle("disconnected", !connected);
        pill.querySelector(".connection-text").textContent = connected ? "CONNECTED" : "DISCONNECTED";
      }
    },
    getState() {
      return { ...state };
    },
  };

  // Connect to FastAPI WebSocket when room & player_id are present
  const params = new URLSearchParams(window.location.search);
  const roomId = params.get("room");
  const playerId = params.get("player_id");
  const playerName = params.get("name");
  const slot = params.get("slot");
  const color = params.get("color");
  const asset = params.get("asset");

  let socket = null;
  let serverTelemetryActive = false;
  let isReady = false;
  let raceStarted = false;

  const readyBtn = document.getElementById("btn-ready");
  const readyText = document.getElementById("hud-ready-text");
  const startBtn = document.getElementById("btn-start");

  function syncLobbyButtons() {
    if (readyBtn) {
      readyBtn.classList.toggle("is-ready", isReady);
      readyBtn.setAttribute("aria-pressed", String(isReady));
    }
    if (readyText) {
      readyText.textContent = isReady ? "READY ✓" : "READY";
    }
    if (startBtn) {
      startBtn.disabled = raceStarted;
      startBtn.textContent = raceStarted ? "RACING" : "START RACE";
    }
  }

  if (readyBtn) {
    readyBtn.addEventListener("click", () => {
      if (raceStarted) return;
      isReady = !isReady;
      syncLobbyButtons();
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "ready", ready: isReady }));
      }
    });
  }

  if (startBtn) {
    startBtn.addEventListener("click", () => {
      if (raceStarted) return;
      if (!isReady) {
        isReady = true;
      }
      raceStarted = true;
      syncLobbyButtons();
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "ready", ready: true }));
        socket.send(JSON.stringify({ type: "start_race" }));
      }
    });
  }

  syncLobbyButtons();

  if (roomId && playerId) {
    window.ControllerHUD.setTelemetry({
      room: roomId,
      player: playerName || "PLAYER",
      carLabel: slot && color ? `CAR #${slot} (${color})` : undefined,
      carName: slot ? `CAR ${slot}` : undefined,
      asset: asset || undefined,
      connected: false,
    });

    const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${wsProto}//${window.location.host}/ws/player/${encodeURIComponent(roomId)}/${encodeURIComponent(playerId)}`;
    socket = new WebSocket(wsUrl);

    socket.addEventListener("open", () => {
      window.ControllerHUD.setTelemetry({ connected: true });
      socket.send(
        JSON.stringify({
          type: "input",
          left: state.left,
          right: state.right,
          gas: state.gas,
          brake: state.brake,
        })
      );
    });

    socket.addEventListener("message", (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === "welcome") {
          isReady = Boolean(msg.ready);
          syncLobbyButtons();
          window.ControllerHUD.setTelemetry({
            room: msg.room_id,
            player: msg.player_name,
            carLabel: `CAR #${msg.slot} (${msg.color})`,
            carName: `CAR ${msg.slot}`,
            asset: msg.asset,
            connected: true,
          });
        } else if (msg.type === "room_state") {
          raceStarted = Boolean(msg.race_started);
          const me = (msg.players || []).find((p) => p.player_id === playerId);
          if (me) isReady = Boolean(me.ready);
          syncLobbyButtons();
        } else if (msg.type === "race_started") {
          raceStarted = true;
          syncLobbyButtons();
        } else if (msg.type === "telemetry") {
          serverTelemetryActive = true;
          window.ControllerHUD.setTelemetry({
            speed: msg.speed,
            lap: msg.lap,
            pos: msg.pos,
          });
        }
      } catch (_) {
        // Ignore malformed server payloads
      }
    });

    socket.addEventListener("close", () => {
      window.ControllerHUD.setTelemetry({ connected: false });
    });

    window.addEventListener("controller:input", (e) => {
      if (socket && socket.readyState === WebSocket.OPEN) {
        const d = e.detail || {};
        socket.send(
          JSON.stringify({
            type: "input",
            left: Boolean(d.left),
            right: Boolean(d.right),
            gas: Boolean(d.gas),
            brake: Boolean(d.brake),
          })
        );
      }
    });
  }

  emitInput();
  if (!roomId || !playerId) {
    requestAnimationFrame(tick);
  }
})();
