import asyncio
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from test_support import isolated_server


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = isolated_server(self)
        self.ranges = []
        self.data = bytes(range(256)) * 512
        self.mode = "disconnect"
        cdn = web.Application()
        cdn.router.add_get("/", self.media)
        self.cdn = TestServer(cdn)
        await self.cdn.start_server()
        self.addAsyncCleanup(self.cdn.close)
        proxy = web.Application()
        proxy.router.add_get("/", self.proxy)
        proxy.on_cleanup.append(self.server.on_cleanup)
        self.client = TestClient(TestServer(proxy))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def proxy(self, request):
        return await self.server.proxy_media(request, self.cdn.make_url("/"), {}, "audio/mp4")

    async def media(self, request):
        self.ranges.append(request.headers.get("Range"))
        if self.mode == "slow":
            resp = web.StreamResponse(headers={"Content-Length": "33"})
            await resp.prepare(request)
            for i in range(33):
                if i:
                    await asyncio.sleep(1)
                await resp.write(b"x")
            return resp
        start, stop, _ = request.http_range.indices(len(self.data))
        if len(self.ranges) > 1 and self.mode == "ignore":
            return web.Response(body=self.data)
        partial = "Range" in request.headers
        headers = {"Content-Length": str(stop-start)}
        if partial:
            headers["Content-Range"] = f"bytes {start}-{stop-1}/{len(self.data)}"
        if self.mode == "changed":
            headers["ETag"] = f'"version-{len(self.ranges)}"'
        resp = web.StreamResponse(status=206 if partial else 200, headers=headers)
        await resp.prepare(request)
        if len(self.ranges) == 1:
            await resp.write(self.data[start:start+8192])
            await asyncio.sleep(0.6 if self.mode == "idle" else 0.05)
            request.transport.close()
        else:
            await resp.write(self.data[start:stop])
        return resp

    async def test_resume_full_response(self):
        async with self.client.get("/") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), self.data)
        self.assertEqual(self.ranges, [None, f"bytes=8192-{len(self.data)-1}"])

    async def test_reject_changed_etag(self):
        self.mode = "changed"
        async with self.client.get("/") as r:
            with self.assertRaises(aiohttp.ClientPayloadError):
                await asyncio.wait_for(r.read(), 4)
        self.assertEqual(len(self.ranges), 2)

    async def test_resume_seek(self):
        async with self.client.get("/", headers={"Range": "bytes=123-99999"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(await r.read(), self.data[123:100000])
        self.assertEqual(self.ranges, ["bytes=123-99999", "bytes=8315-99999"])

    async def test_reject_ignored_range(self):
        self.mode = "ignore"
        self.server.stream_url_cache["test"] = {"url": self.cdn.make_url("/")}
        async with self.client.get("/", headers={"Range": "bytes=123-99999"}) as r:
            with self.assertRaises(aiohttp.ClientPayloadError):
                await asyncio.wait_for(r.read(), 4)
        self.assertEqual(len(self.ranges), 2)
        self.assertNotIn("test", self.server.stream_url_cache)

    async def test_idle_timeout_resumes(self):
        self.mode = "idle"
        with patch.object(self.server, "MEDIA_TIMEOUT", aiohttp.ClientTimeout(sock_read=0.2)):
            await self.test_resume_seek()

    async def test_continuous_stream_over_30_seconds(self):
        self.mode = "slow"
        async with self.client.get("/") as r:
            self.assertEqual(await r.read(), b"x"*33)
        self.assertEqual(self.ranges, [None])
