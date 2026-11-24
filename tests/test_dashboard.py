import asyncio
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
from aiohttp.test_utils import TestClient, TestServer

from freesbee_builder.dashboard import Dashboard, make_app

EX = Path(__file__).parent.parent / "examples"


def run(coro):
    return asyncio.run(coro)


async def client(tmp_path):
    d = Dashboard(tmp_path / "cfg", tmp_path / "data", EX, None)
    c = TestClient(TestServer(make_app(d)))
    await c.start_server()
    return c, d


def test_create_edit_validate_delete(tmp_path):
    async def go():
        c, d = await client(tmp_path)
        try:
            assert (await (await c.get("/api/devices")).json()) == []
            tpl = await (await c.get("/api/templates")).json()
            assert any(t["name"] == "plug-relay" for t in tpl)
            r = await c.post("/api/devices", json={"name": "plug", "template": "plug-relay"})
            assert r.status == 200
            assert (await c.post("/api/devices", json={"name": "plug"})).status == 409
            assert (await c.post("/api/devices", json={"name": "../x"})).status == 400
            devs = await (await c.get("/api/devices")).json()
            assert devs[0]["name"] == "plug" and devs[0]["chip"]
            text = (await (await c.get("/api/devices/plug/yaml")).json())["yaml"]
            assert (await (await c.post("/api/devices/plug/validate", json={"yaml": text})).json())["ok"]
            bad = await (await c.post("/api/devices/plug/validate", json={"yaml": "zigbee: {chip: nope}"})).json()
            assert not bad["ok"] and bad["message"]
            assert not list((tmp_path / "cfg").glob(".validate-*"))       # no temp file is left
            assert (await c.put("/api/devices/plug/yaml", json={"yaml": text + "\n"})).status == 200
            assert (await c.delete("/api/devices/plug")).status == 200
            assert (await c.get("/api/devices/plug/yaml")).status == 404
        finally:
            await c.close()
    run(go())


def test_job_streams_log(tmp_path):
    async def go():
        c, d = await client(tmp_path)
        try:
            await c.post("/api/devices", json={"name": "plug", "template": "plug-relay"})
            jid = (await (await c.post("/api/devices/plug/jobs", json={"cmd": "validate"})).json())["id"]
            ws = await c.ws_connect(f"/api/jobs/{jid}/log")
            lines, status = [], None
            async for msg in ws:
                m = msg.json()
                lines += [m["line"]] if "line" in m else []
                status = m.get("status", status)
            assert status == "ok" and "ok" in lines
            devs = await (await c.get("/api/devices")).json()
            assert devs[0]["job"]["status"] == "ok"
            assert (await c.post("/api/devices/plug/jobs", json={"cmd": "rm"})).status == 400
        finally:
            await c.close()
    run(go())


def test_download_is_confined(tmp_path):
    async def go():
        c, d = await client(tmp_path)
        try:
            await c.post("/api/devices", json={"name": "plug", "template": "plug-relay"})
            out = d.out_dir / "plug" / "x"
            out.mkdir(parents=True)
            (out / "plug.zigbee").write_bytes(b"ota")
            (d.out_dir / "secret.zigbee").write_bytes(b"no")
            r = await c.get("/api/devices/plug/artifacts/x/plug.zigbee")
            assert r.status == 200 and await r.read() == b"ota"
            assert (await c.get("/api/devices/plug/artifacts/..%2Fsecret.zigbee")).status == 404
            assert (await c.get("/api/devices/plug/artifacts/x/zephyr.elf")).status == 404
        finally:
            await c.close()
    run(go())
