"""freesbee-builder dashboard: a web interface over the CLI, in the manner of the ESPHome Device Builder.

The device files are the *.yaml of one directory. A build is the CLI run as a subprocess (one at a time), its
output streamed to the page over a WebSocket. Nothing here knows how a device is built: `validate` calls the
same `load()` and `resolve()` as the CLI, `build` runs `freesbee-builder build`.

The page uses relative URLs only, so it works behind Home Assistant's ingress (any path prefix)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import signal
import sys
import time
from pathlib import Path

import yaml
from aiohttp import WSMsgType, web

from .chip import ConfigError
from .cli import load
from .generator import resolve

WEB = Path(__file__).parent / "data" / "web"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
ARTIFACTS = ("*.zigbee", "*-full.bin", "*-signed.bin", "*-loader.bin", "*.uf2")
NEW_DEVICE = """\
zigbee:
  name: {name}
  chip: {chip}
"""


class Job:
    def __init__(self, device: str, cmd: str):
        self.id = secrets.token_hex(6)
        self.device, self.cmd = device, cmd
        self.lines: list[str] = []
        self.status = "queued"        # queued, running, ok, failed, cancelled
        self.started = time.time()
        self.proc: asyncio.subprocess.Process | None = None
        self.cond = asyncio.Condition()

    async def emit(self, line: str):
        async with self.cond:
            self.lines.append(line)
            self.cond.notify_all()

    async def finish(self, status: str):
        async with self.cond:
            self.status = status
            self.cond.notify_all()

    @property
    def done(self) -> bool:
        return self.status in ("ok", "failed", "cancelled")


class Dashboard:
    def __init__(self, config_dir: Path, data_dir: Path, examples: Path | None, env_file: Path | None):
        self.config_dir = config_dir.resolve()
        self.out_dir = (data_dir / "build").resolve()
        self.examples = examples
        self.env_file = env_file
        self.jobs: dict[str, Job] = {}
        self.last: dict[str, str] = {}          # device -> id of its last job
        self.lock = asyncio.Lock()               # one build at a time: Zephyr takes all the CPU and disk
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)

    # --- the files -------------------------------------------------------------------------------
    def path(self, name: str) -> Path:
        if not NAME.match(name):
            raise web.HTTPBadRequest(text="bad device name")
        return self.config_dir / f"{name}.yaml"

    def existing(self, name: str) -> Path:
        p = self.path(name)
        if not p.is_file():
            raise web.HTTPNotFound(text="no such device")
        return p

    def artifacts(self, name: str) -> list[Path]:
        d = self.out_dir / name
        found = {p for pat in ARTIFACTS for p in d.rglob(pat)} if d.is_dir() else set()
        return sorted(found)

    def describe(self, p: Path) -> dict:
        name = p.stem
        info = {"name": name, "file": p.name, "mtime": p.stat().st_mtime, "chip": None, "title": None}
        try:
            z = (yaml.safe_load(p.read_text()) or {}).get("zigbee") or {}
            info["chip"], info["title"] = z.get("chip"), z.get("name")
        except Exception:
            pass
        job = self.jobs.get(self.last.get(name, ""))
        info["job"] = {"id": job.id, "cmd": job.cmd, "status": job.status} if job else None
        info["artifacts"] = [str(a.relative_to(self.out_dir / name)) for a in self.artifacts(name)]
        return info

    # --- handlers --------------------------------------------------------------------------------
    async def devices(self, request):
        files = sorted(p for p in self.config_dir.glob("*.yaml") if NAME.match(p.stem))
        return web.json_response([self.describe(p) for p in files])

    async def read(self, request):
        return web.json_response({"yaml": self.existing(request.match_info["name"]).read_text()})

    async def write(self, request):
        p = self.path(request.match_info["name"])
        body = await request.json()
        p.write_text(body["yaml"])
        return web.json_response({"ok": True})

    async def create(self, request):
        body = await request.json()
        name = body.get("name", "")
        p = self.path(name)
        if p.exists():
            raise web.HTTPConflict(text="a device of this name exists")
        template = body.get("template")
        if template:
            src = self.example(template)
            text = src.read_text()
        else:
            text = NEW_DEVICE.format(name=name, chip=body.get("chip") or "")
        p.write_text(text)
        return web.json_response({"name": name})

    async def delete(self, request):
        self.existing(request.match_info["name"]).unlink()
        return web.json_response({"ok": True})

    async def validate(self, request):
        """Check the text in the editor (or the saved file) the way the CLI does."""
        name = request.match_info["name"]
        body = await request.json() if request.can_read_body else {}
        text = body.get("yaml")
        if text is None:
            text = self.existing(name).read_text()
        # a temporary file next to the others: the includes of a device file are relative to its directory
        tmp = self.config_dir / f".validate-{secrets.token_hex(4)}.yaml"
        tmp.write_text(text)
        try:
            resolve(load(str(tmp)))
            result = {"ok": True, "message": "ok"}
        except ConfigError as e:
            result = {"ok": False, "message": str(e)}
        except Exception as e:      # YAML syntax, a missing section: the text is for the user
            result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
        finally:
            tmp.unlink(missing_ok=True)
        return web.json_response(result)

    def example(self, name: str) -> Path:
        if not self.examples or not NAME.match(name):
            raise web.HTTPNotFound(text="no such template")
        p = self.examples / f"{name}.yaml"
        if not p.is_file():
            raise web.HTTPNotFound(text="no such template")
        return p

    async def templates(self, request):
        if not self.examples or not self.examples.is_dir():
            return web.json_response([])
        out = []
        for p in sorted(self.examples.glob("*.yaml")):
            try:
                z = (yaml.safe_load(p.read_text()) or {}).get("zigbee") or {}
            except Exception:
                continue
            out.append({"name": p.stem, "chip": z.get("chip")})
        return web.json_response(out)

    # --- the jobs --------------------------------------------------------------------------------
    async def build(self, request):
        name = request.match_info["name"]
        cmd = (await request.json()).get("cmd", "build") if request.can_read_body else "build"
        if cmd not in ("validate", "generate", "build"):
            raise web.HTTPBadRequest(text="bad command")
        p = self.existing(name)
        job = Job(name, cmd)
        self.jobs[job.id] = job
        self.last[name] = job.id
        asyncio.create_task(self.run(job, p))
        return web.json_response({"id": job.id})

    async def run(self, job: Job, config: Path):
        async with self.lock:
            if job.status == "cancelled":
                return
            job.status = "running"
            args = [sys.executable, "-m", "freesbee_builder", job.cmd, str(config), "-o", str(self.out_dir / job.device)]
            if job.cmd == "build" and self.env_file:
                args += ["--env-file", str(self.env_file)]
            await job.emit(f"$ freesbee-builder {' '.join(args[3:])}")
            try:
                job.proc = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    cwd=self.config_dir, env={**os.environ, "PYTHONUNBUFFERED": "1"},
                    start_new_session=True)    # a group of its own: west and the compilers go with a cancel
                async for raw in job.proc.stdout:
                    await job.emit(raw.decode(errors="replace").rstrip("\n"))
                rc = await job.proc.wait()
            except Exception as e:
                await job.emit(f"error: {e}")
                rc = -1
            if job.status == "cancelled":
                await job.emit("cancelled")
            else:
                await job.finish("ok" if rc == 0 else "failed")
                await job.emit(f"exit code {rc}")
            await job.finish(job.status)

    async def cancel(self, request):
        job = self.jobs.get(request.match_info["id"])
        if not job:
            raise web.HTTPNotFound()
        if not job.done:
            job.status = "cancelled"
            if job.proc and job.proc.returncode is None:
                os.killpg(job.proc.pid, signal.SIGTERM)
            await job.finish("cancelled")
        return web.json_response({"ok": True})

    async def log(self, request):
        """Replay the log of a job and follow it until it ends. Messages: {line} and {status}."""
        job = self.jobs.get(request.match_info["id"])
        if not job:
            raise web.HTTPNotFound()
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        i = 0
        try:
            while not ws.closed:
                async with job.cond:
                    await job.cond.wait_for(lambda: i < len(job.lines) or job.done)
                    chunk, i = job.lines[i:], len(job.lines)
                    done = job.done
                for line in chunk:
                    await ws.send_json({"line": line})
                if done and i >= len(job.lines):
                    await ws.send_json({"status": job.status})
                    break
        except ConnectionResetError:
            pass
        await ws.close()
        return ws

    async def download(self, request):
        name, rel = request.match_info["name"], request.match_info["file"]
        base = (self.out_dir / name).resolve()
        target = (base / rel).resolve()
        if not NAME.match(name) or base not in target.parents or target not in self.artifacts(name):
            raise web.HTTPNotFound()
        return web.FileResponse(target, headers={"Content-Disposition": f'attachment; filename="{target.name}"'})

    async def index(self, request):
        return web.FileResponse(WEB / "index.html")


def make_app(d: Dashboard) -> web.Application:
    app = web.Application(client_max_size=1024 * 1024)
    r = app.router
    r.add_get("/", d.index)
    r.add_get("/api/devices", d.devices)
    r.add_post("/api/devices", d.create)
    r.add_get("/api/templates", d.templates)
    r.add_get("/api/devices/{name}/yaml", d.read)
    r.add_put("/api/devices/{name}/yaml", d.write)
    r.add_delete("/api/devices/{name}", d.delete)
    r.add_post("/api/devices/{name}/validate", d.validate)
    r.add_post("/api/devices/{name}/jobs", d.build)
    r.add_get("/api/devices/{name}/artifacts/{file:.+}", d.download)
    r.add_get("/api/jobs/{id}/log", d.log)
    r.add_post("/api/jobs/{id}/cancel", d.cancel)
    r.add_static("/static/", WEB)
    return app


def serve(config_dir: str, host: str, port: int, data_dir: str | None, examples: str | None,
          env_file: str | None):
    cfg = Path(config_dir)
    ex = Path(examples) if examples else None
    if ex is None:
        env = os.environ.get("ZBR_EXAMPLES")
        for cand in ([Path(env)] if env else []) + [Path(__file__).parent.parent / "examples"]:
            if cand.is_dir():
                ex = cand
                break
    d = Dashboard(cfg, Path(data_dir) if data_dir else cfg, ex, Path(env_file) if env_file else None)
    print(f"dashboard: devices in {d.config_dir}, builds in {d.out_dir}, http://{host}:{port}")
    web.run_app(make_app(d), host=host, port=port, print=None)
