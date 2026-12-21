from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
import ipaddress
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import time
from typing import Any, Callable

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.audio import AudioStreamer
from app.capture import (
    ScreenCapturer,
    enable_dpi_awareness,
    ensure_macos_screen_capture_permission,
    has_macos_screen_capture_permission,
    list_monitors,
)
from app.qr_svg import generate_qr_matrix, generate_qr_svg
from app.updater import check_for_updates, get_cached_update_info

enable_dpi_awareness()


def _resolve_base_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent.parent


def _resolve_static_dir() -> Path:
    candidates = [
        _resolve_base_dir() / "static",
        _resolve_base_dir() / "_internal" / "static",
        Path(__file__).resolve().parent.parent / "static",
        Path(sys.executable).resolve().parent / "static",
        Path(sys.executable).resolve().parent / "_internal" / "static",
    ]
    for cand in candidates:
        if cand.is_dir() and (cand / "admin.html").is_file():
            return cand
    return candidates[0]


def _resolve_version() -> str:
    candidates = [
        # 1. Main app directory when engine is in engine/ subdirectory (e.g. C:\Program Files\OpenDeskCast\VERSION)
        Path(sys.executable).resolve().parent.parent / "VERSION",
        # 2. Main app directory when engine is in root directory
        Path(sys.executable).resolve().parent / "VERSION",
        # 3. Source repository root when running with python (run.py)
        Path(__file__).resolve().parent.parent / "VERSION",
        # 4. _resolve_base_dir parent
        _resolve_base_dir().parent / "VERSION",
        # 5. _resolve_base_dir itself (e.g. _internal/VERSION)
        _resolve_base_dir() / "VERSION",
        _resolve_base_dir() / "_internal" / "VERSION",
        Path(sys.executable).resolve().parent / "_internal" / "VERSION",
    ]
    for cand in candidates:
        try:
            if cand.is_file():
                txt = cand.read_text(encoding="utf-8").strip()
                if txt:
                    return txt
        except Exception:
            continue
    return "1.0.0"


STATIC_DIR = _resolve_static_dir()
APP_VERSION = _resolve_version()
DEFAULT_PORT = 8765


def _new_token() -> str:
    return secrets.token_urlsafe(8)


def _new_pin() -> str:
    return f"{secrets.randbelow(9000) + 1000:04d}"


@dataclass
class HostState:
    monitor_id: int = 0
    audio_device_id: str = "speakers"
    fps: int = 30
    quality: int = 80
    scale: float = 1.0
    draw_cursor: bool = True
    screen_sharing_enabled: bool = True
    audio_enabled: bool = True
    lock_new_viewers: bool = False
    session_token: str = field(default_factory=_new_token)
    session_pin: str = field(default_factory=_new_pin)
    version: int = 1


class HostSettingsUpdate(BaseModel):
    monitor_id: int | None = None
    audio_device_id: str | None = None
    fps: int | None = None
    quality: int | None = None
    scale: float | None = None
    draw_cursor: bool | None = None
    screen_sharing_enabled: bool | None = None
    audio_enabled: bool | None = None
    lock_new_viewers: bool | None = None


class PinVerifyRequest(BaseModel):
    pin: str


app = FastAPI(title="OpenDeskCast PC Host Server", version=APP_VERSION)
host_state = HostState()
audio_streamer = AudioStreamer()
active_viewers: set[WebSocket] = set()
active_audio_ws: set[WebSocket] = set()
shutdown_callback: Callable[[], None] | None = None
_close_timer_task: asyncio.Task[None] | None = None


@app.on_event("startup")
async def startup_event() -> None:
    async def _warm_caches() -> None:
        await asyncio.to_thread(get_local_ipv4_addresses, True)
        await asyncio.to_thread(check_for_updates, APP_VERSION)

    asyncio.create_task(_warm_caches())


@app.middleware("http")
async def disable_browser_cache(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


def _is_localhost(client_host: str | None) -> bool:
    if not client_host:
        return False
    return client_host in {"127.0.0.1", "::1", "localhost", "testclient"}


def _require_localhost(request: Request) -> None:
    client_host = request.client.host if request.client else None
    if not _is_localhost(client_host):
        raise HTTPException(
            status_code=403,
            detail="Accesso riservato esclusivamente al PC che trasmette (localhost).",
        )


def _is_valid_token(token: str | None) -> bool:
    if not token or not isinstance(token, str):
        return False
    return secrets.compare_digest(token, host_state.session_token)


def _cancel_pending_close_timer() -> None:
    global _close_timer_task
    if _close_timer_task is not None and not _close_timer_task.done():
        _close_timer_task.cancel()
        _close_timer_task = None


_ip_cache: list[str] = []
_ip_cache_ts: float = 0.0
_IP_CACHE_TTL_SEC = 10.0


def _score_ipv4(ip: str, default_route_ip: str | None) -> tuple[int, int]:
    """Rank LAN IPv4 addresses so real Wi-Fi/Ethernet subnets win over virtual/VPN adapters."""
    try:
        addr = ipaddress.IPv4Address(ip)
    except Exception:
        return (99, 99)

    is_default = 0 if ip == default_route_ip else 1
    if ip.startswith("192.168.56.") or ip.startswith("192.168.137."):
        # VirtualBox Host-Only / Windows ICS virtual adapter
        return (4, is_default)
    if ip.startswith("192.168."):
        return (0, is_default)
    if ip.startswith("10."):
        return (1, is_default)
    if addr in ipaddress.IPv4Network("172.16.0.0/12"):
        # Often WSL2 / Docker / Hyper-V, unless it is the active default route
        return (1 if is_default == 0 else 3, is_default)
    if addr in ipaddress.IPv4Network("100.64.0.0/10"):
        # CGNAT / Tailscale / WireGuard overlays
        return (5, is_default)
    return (2, is_default)


def get_local_ipv4_addresses(force_refresh: bool = False) -> list[str]:
    """Discover active LAN / Wi-Fi / USB-tethering IPv4 addresses quickly without blocking on DNS."""
    global _ip_cache, _ip_cache_ts
    now = time.monotonic()
    if not force_refresh and _ip_cache and (now - _ip_cache_ts) < _IP_CACHE_TTL_SEC:
        return list(_ip_cache)

    ips: list[str] = []
    default_route_ip: str | None = None

    # Instant kernel routing table probes via UDP connect (zero packets sent, zero DNS)
    for idx, probe_target in enumerate(("8.8.8.8", "192.168.1.1", "10.0.0.1", "172.16.0.1")):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe_target, 80))
                cand = s.getsockname()[0]
                if cand and not cand.startswith("127.") and not cand.startswith("169.254."):
                    if idx == 0 and default_route_ip is None:
                        default_route_ip = cand
                    if cand not in ips:
                        ips.append(cand)
        except Exception:
            pass

    # Only fall back to hostname resolution if UDP routing probes found no LAN address
    if not ips:
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
                ip = str(info[4][0])
                if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                    if ip not in ips:
                        ips.append(ip)
        except Exception:
            pass

    if not ips:
        ips.append("127.0.0.1")
    else:
        ips.sort(key=lambda ip: _score_ipv4(ip, default_route_ip))

    _ip_cache = list(ips)
    _ip_cache_ts = now
    return ips


def _enable_tcp_nodelay(ws: WebSocket) -> None:
    """Disable Nagle's algorithm (TCP_NODELAY) on the underlying WebSocket transport if accessible."""
    try:
        transport = getattr(ws, "_transport", None)
        if transport is None:
            send_fn = getattr(ws, "_send", None)
            owner = getattr(send_fn, "__self__", None)
            transport = getattr(owner, "transport", None)
        if transport is not None:
            sock = transport.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


async def disconnect_all_viewers(reason: str = "SESSION_TERMINATED") -> None:
    """Permanently disconnect all connected viewers and rotate both session token and 4-digit PIN."""
    host_state.session_token = _new_token()
    host_state.session_pin = _new_pin()
    for ws in list(active_viewers):
        try:
            await ws.close(code=4000, reason=reason)
        except Exception:
            pass
    active_viewers.clear()

    for ws in list(active_audio_ws):
        try:
            await ws.close(code=4000, reason=reason)
        except Exception:
            pass
    active_audio_ws.clear()


async def cleanup_all() -> None:
    """Disconnect all viewers, restore audio, and invalidate token on application exit."""
    audio_streamer.shutdown()
    await disconnect_all_viewers("SESSION_TERMINATED")


@app.get("/api/status")
def api_status(request: Request, port: int = Query(default=DEFAULT_PORT)) -> dict[str, Any]:
    _require_localhost(request)
    _cancel_pending_close_timer()
    ips = get_local_ipv4_addresses()
    tok = host_state.session_token
    urls = [f"http://{ip}:{port}/?t={tok}" for ip in ips]
    viewers_count = len(active_viewers)
    return {
        "app_version": APP_VERSION,
        "os_platform": sys.platform,
        "macos_screen_permission": has_macos_screen_capture_permission(),
        "ips": ips,
        "port": port,
        "urls": urls,
        "base_url": f"http://{ips[0]}:{port}",
        "session_pin": host_state.session_pin,
        "monitors": list_monitors(),
        "audio_devices": audio_streamer.list_audio_devices(viewers_count),
        "has_virtual_audio_driver": audio_streamer.device_manager.has_virtual_cable(),
        "settings": asdict(host_state),
        "connected_viewers": viewers_count,
        "update_info": get_cached_update_info(APP_VERSION),
    }


@app.post("/api/macos/open-screen-permission")
def api_macos_open_screen_permission(request: Request) -> dict[str, Any]:
    _require_localhost(request)
    granted = ensure_macos_screen_capture_permission()
    if sys.platform == "darwin":
        try:
            import subprocess

            subprocess.Popen(
                ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    return {"ok": True, "granted": granted}


@app.post("/api/macos/restart-app")
def api_macos_restart_app(request: Request) -> dict[str, Any]:
    _require_localhost(request)
    if sys.platform == "darwin":
        import subprocess
        import threading

        def _do_restart() -> None:
            time.sleep(0.4)
            bundle_candidate = Path(__file__).resolve().parents[3]
            target_bundle = (
                str(bundle_candidate)
                if str(bundle_candidate).endswith(".app")
                else "/Applications/OpenDeskCast.app"
            )
            try:
                subprocess.Popen(
                    ["/bin/sh", "-c", f"sleep 0.8 && open -n '{target_bundle}'"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass
            if shutdown_callback:
                shutdown_callback()
            else:
                os._exit(0)

        threading.Thread(target=_do_restart, daemon=True).start()
    return {"ok": True}


@app.get("/api/check-update")
def api_check_update(request: Request, force: bool = False) -> dict[str, Any]:
    _require_localhost(request)
    return check_for_updates(APP_VERSION, force=force)


@app.post("/api/install-audio-driver")
def api_install_audio_driver(request: Request) -> dict[str, Any]:
    _require_localhost(request)
    from app.audio import launch_driver_installer
    ok = launch_driver_installer()
    return {"ok": ok}


@app.post("/api/settings")
def api_update_settings(request: Request, req: HostSettingsUpdate) -> dict[str, Any]:
    _require_localhost(request)
    _cancel_pending_close_timer()
    if req.monitor_id is not None:
        host_state.monitor_id = max(0, int(req.monitor_id))
    if req.audio_device_id is not None:
        target_dev = str(req.audio_device_id)
        if target_dev == "cast" and len(active_viewers) == 0:
            target_dev = "speakers"
        host_state.audio_device_id = target_dev
        audio_streamer.set_device(host_state.audio_device_id)
    if req.screen_sharing_enabled is not None:
        host_state.screen_sharing_enabled = bool(req.screen_sharing_enabled)
    if req.fps is not None:
        host_state.fps = max(5, min(60, int(req.fps)))
    if req.quality is not None:
        host_state.quality = max(20, min(100, int(req.quality)))
    if req.scale is not None:
        host_state.scale = max(0.25, min(1.0, float(req.scale)))
    if req.draw_cursor is not None:
        host_state.draw_cursor = bool(req.draw_cursor)
    if req.audio_enabled is not None:
        host_state.audio_enabled = bool(req.audio_enabled)
        audio_streamer.on_audio_enabled_changed(host_state.audio_enabled)
    if req.lock_new_viewers is not None:
        host_state.lock_new_viewers = bool(req.lock_new_viewers)
    host_state.version += 1
    return {"ok": True, "settings": asdict(host_state)}


@app.post("/api/rotate-token")
async def api_rotate_token(request: Request) -> dict[str, Any]:
    """Generate a brand new session token and 4-digit PIN and disconnect all currently connected viewers."""
    _require_localhost(request)
    _cancel_pending_close_timer()
    await disconnect_all_viewers("TOKEN_ROTATED")
    return {
        "ok": True,
        "session_token": host_state.session_token,
        "session_pin": host_state.session_pin,
    }


@app.post("/api/verify-pin")
def api_verify_pin(req: PinVerifyRequest) -> dict[str, Any]:
    """Exchange a valid 4-digit PIN for the active session token (for camera-less viewers)."""
    if host_state.lock_new_viewers:
        raise HTTPException(status_code=403, detail="Nuovi collegamenti bloccati dal PC.")
    candidate = (req.pin or "").strip()
    if len(candidate) != 4 or not secrets.compare_digest(candidate, host_state.session_pin):
        raise HTTPException(status_code=403, detail="PIN non valido.")
    return {"ok": True, "token": host_state.session_token}


@app.post("/api/heartbeat")
def api_heartbeat(request: Request, port: int = Query(default=DEFAULT_PORT)) -> dict[str, Any]:
    _require_localhost(request)
    _cancel_pending_close_timer()
    ips = get_local_ipv4_addresses()
    tok = host_state.session_token
    base_url = f"http://{ips[0]}:{port}"
    return {
        "ok": True,
        "connected_viewers": len(active_viewers),
        "session_pin": host_state.session_pin,
        "base_url": base_url,
        "primary_url": f"{base_url}/?t={tok}",
        "os_platform": sys.platform,
        "macos_screen_permission": has_macos_screen_capture_permission(),
        "update_info": get_cached_update_info(APP_VERSION),
    }


@app.post("/api/window-closed")
async def api_window_closed(request: Request) -> dict[str, Any]:
    global _close_timer_task
    _require_localhost(request)

    async def _delayed_shutdown() -> None:
        await asyncio.sleep(1.5)
        await cleanup_all()
        if shutdown_callback is not None:
            shutdown_callback()
        else:
            os.kill(os.getpid(), signal.SIGTERM)

    if _close_timer_task is None or _close_timer_task.done():
        _close_timer_task = asyncio.create_task(_delayed_shutdown())
    return {"ok": True}


@app.post("/api/shutdown")
async def api_shutdown(request: Request) -> dict[str, Any]:
    _require_localhost(request)
    _cancel_pending_close_timer()
    await cleanup_all()
    if shutdown_callback is not None:
        shutdown_callback()
    else:
        asyncio.get_running_loop().call_later(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM))
    return {"ok": True, "status": "shutting_down"}


@app.get("/api/qr.svg")
def api_qr_svg(request: Request, url: str = Query(..., min_length=1, max_length=120)) -> Response:
    _require_localhost(request)
    svg = generate_qr_svg(url)
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/api/qr.png")
def api_qr_png(request: Request, url: str = Query(..., min_length=1, max_length=120)) -> Response:
    _require_localhost(request)
    mat = np.array(generate_qr_matrix(url, border=3), dtype=np.uint8)
    img = (1 - mat) * 255
    img_scaled = cv2.resize(img, (156, 156), interpolation=cv2.INTER_NEAREST)
    ok, png = cv2.imencode(".png", img_scaled)
    if not ok:
        raise HTTPException(status_code=500, detail="Impossibile generare PNG QR.")
    return Response(content=png.tobytes(), media_type="image/png")


@app.websocket("/ws/stream")
async def ws_stream(ws: WebSocket, t: str | None = Query(default=None)) -> None:
    """
    Authenticated Passive HDMI-like Viewer WebSocket with pipelined flow control and adaptive bitrate.
    Uses max_in_flight=2 with true backpressure (preventing TCP bufferbloat on congested Wi-Fi)
    and dynamically scales JPEG quality to keep end-to-end latency low across all network types.
    """
    await ws.accept()
    _enable_tcp_nodelay(ws)
    if not _is_valid_token(t) or host_state.lock_new_viewers:
        await ws.close(code=4003, reason="UNAUTHORIZED")
        return

    active_viewers.add(ws)
    if len(active_viewers) == 1:
        host_state.audio_device_id = "cast"
        audio_streamer.set_destination("cast")
        host_state.version += 1
    capturer = ScreenCapturer(keyframe_interval=8.0)
    seen_version = -1

    max_in_flight = 2
    in_flight = 0
    sent_timestamps: deque[float] = deque()
    ema_rtt = 0.0
    adaptive_quality = float(host_state.quality)
    last_target_quality = host_state.quality
    slot_event = asyncio.Event()
    slot_event.set()

    async def _ack_reader() -> None:
        nonlocal in_flight, ema_rtt
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                now_ack = time.monotonic()
                if sent_timestamps:
                    rtt = max(0.001, now_ack - sent_timestamps.popleft())
                    ema_rtt = rtt if ema_rtt <= 0.0 else (0.7 * ema_rtt + 0.3 * rtt)
                in_flight = max(0, in_flight - 1)
                if in_flight < max_in_flight:
                    slot_event.set()
        except Exception:
            pass

    ack_task = asyncio.create_task(_ack_reader())
    black_sent = False

    try:
        while True:
            if host_state.quality != last_target_quality:
                last_target_quality = host_state.quality
                adaptive_quality = float(host_state.quality)

            # True backpressure: wait until the viewer finishes decoding an in-flight frame
            if in_flight >= max_in_flight:
                slot_event.clear()
                try:
                    await asyncio.wait_for(slot_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    # Link is genuinely congested: drop quality sharply and allow 1 probe slot
                    adaptive_quality = max(35.0, min(adaptive_quality, float(host_state.quality)) - 15.0)
                    in_flight = max(0, max_in_flight - 1)
                    if sent_timestamps:
                        sent_timestamps.popleft()

            t_start = time.monotonic()
            force_next = seen_version != host_state.version
            seen_version = host_state.version

            if not host_state.screen_sharing_enabled:
                if not black_sent:
                    try:
                        black_packet = await asyncio.to_thread(
                            capturer.encode_black_frame,
                            monitor_id=host_state.monitor_id,
                            scale=host_state.scale,
                        )
                        if black_packet:
                            in_flight += 1
                            sent_timestamps.append(time.monotonic())
                            await ws.send_bytes(black_packet)
                    except Exception:
                        pass
                    black_sent = True
                await asyncio.sleep(0.08)
                continue
            else:
                if black_sent:
                    black_sent = False
                    force_next = True

            interval = 1.0 / float(max(5, host_state.fps))
            # Adapt JPEG quality smoothly based on real measured client RTT
            min_q = float(min(35, host_state.quality))
            if host_state.quality >= 100 or ema_rtt <= interval * 1.15:
                adaptive_quality = min(float(host_state.quality), adaptive_quality + 3.0)
            elif ema_rtt > interval * 1.5:
                adaptive_quality = max(min_q, adaptive_quality - 8.0)

            effective_quality = int(round(adaptive_quality))
            effective_scale = float(host_state.scale)
            # Extreme congestion guard: temporarily reduce resolution on 4K/HiDPI over weak 2.4GHz Wi-Fi
            if adaptive_quality <= 40.0 and ema_rtt > 0.18 and effective_scale > 0.75:
                effective_scale = 0.75

            try:
                packet = await asyncio.to_thread(
                    capturer.encode_frame,
                    monitor_id=host_state.monitor_id,
                    quality=effective_quality,
                    scale=effective_scale,
                    force=force_next,
                    draw_cursor=host_state.draw_cursor,
                )
            except Exception:
                packet = None

            if packet is not None:
                t_send = time.monotonic()
                in_flight += 1
                sent_timestamps.append(t_send)
                await ws.send_bytes(packet)
                send_dur = time.monotonic() - t_send
                if send_dur > interval * 0.75 and host_state.quality < 100:
                    adaptive_quality = max(min_q, adaptive_quality - 10.0)

            elapsed = time.monotonic() - t_start
            sleep_sec = max(0.002, interval - elapsed)
            await asyncio.sleep(sleep_sec)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ack_task.cancel()
        active_viewers.discard(ws)
        if len(active_viewers) == 0:
            host_state.audio_device_id = "speakers"
            audio_streamer.set_destination("speakers")
            host_state.version += 1


@app.websocket("/ws/audio")
async def ws_audio(ws: WebSocket, t: str | None = Query(default=None)) -> None:
    await ws.accept()
    _enable_tcp_nodelay(ws)
    if not _is_valid_token(t) or host_state.lock_new_viewers:
        await ws.close(code=4003, reason="UNAUTHORIZED")
        return

    active_audio_ws.add(ws)
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)
    audio_streamer.add_subscriber(queue, audio_enabled=host_state.audio_enabled)
    try:
        while True:
            chunk = await queue.get()
            # Drain stale audio chunks if network briefly stalled so audio stays synced with video
            while queue.qsize() > 1:
                try:
                    chunk = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            if host_state.audio_enabled and audio_streamer.destination == "cast":
                await ws.send_bytes(chunk)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        audio_streamer.remove_subscriber(queue)
        active_audio_ws.discard(ws)


@app.get("/", response_model=None)
def serve_viewer(t: str | None = Query(default=None)) -> Response:
    if host_state.lock_new_viewers or (t is not None and not _is_valid_token(t)):
        return HTMLResponse(
            content='<!DOCTYPE html><html><head><meta charset="utf-8"><title>OpenDeskCast</title></head>'
            '<body style="margin:0;background:#000;color:#000;overflow:hidden;"></body></html>',
            status_code=403,
        )
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/admin")
def serve_admin(request: Request) -> FileResponse:
    _require_localhost(request)
    _cancel_pending_close_timer()
    return FileResponse(STATIC_DIR / "admin.html")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
