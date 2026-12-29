import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from test_support import isolated_server


class LibraryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        s = self.s = isolated_server(self)
        s.store.data["tracks"] = [
            dict(id=tid, source="bilibili", bvid="BVexample", cid=1, cacheKey="root",
                 isChapter=tid != "root", title=tid, trimStart=start, trimEnd=end,
                 duration=3600)
            for tid, start, end in (("root", 0, 0), ("A", 120, 300), ("B", 300, 500))
        ]
        s.store.data["playlists"] = [dict(id="pl_test", name="test", trackIds=["A", "B"])]
        s.store.save()
        self.client = TestClient(TestServer(s.create_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def request(self, method, path, **opts):
        async with self.client.request(method, "/api/" + path, **opts) as response:
            self.assertEqual(response.status, 200, await response.text())
            return await response.json()

    async def test_portable_backup_round_trip(self):
        server = self.s
        server.store.data["settings"].update(sessdata="secret", user={"name": "secret"})
        server.store.get_track("root").update(cover="//i0.hdslb.com/p.jpg?key=secret", directUrl="secret")
        local = server.LOCAL_AUDIO_DIR / "tr_local.mp3"
        local.touch()
        server.store.data["tracks"].extend([
            dict(id="tr_local", title="Local", source="local", local_path=str(local)),
            dict(id="tr_video", title="Video", source="ytdlp", sourceUrl="https://youtu.be/abcdefghijk?si=secret"),
        ])
        backup = await self.request("GET", "library/export")
        self.assertNotIn("secret", json.dumps(backup))
        self.assertNotIn("local_path", json.dumps(backup))
        self.assertNotIn("settings", backup)
        self.assertNotIn("cacheKey", backup["tracks"][0])
        backup["tracks"][-2]["local_path"] = "../ignored"
        backup["settings"] = {"sessdata": "new"}
        payload = dict(backup=backup, mode="replace")
        preview = await self.request("POST", "library/preview", json=payload)
        payload.update(revision=preview["revision"])
        async with self.client.post("/api/library/restore", json=payload) as response:
            self.assertEqual(response.status, 409)
        self.assertFalse(list(server.DATA_DIR.glob("before-import-*")))
        payload.update(confirmReplace=True)
        result = await self.request("POST", "library/restore", json=payload)
        recovery = json.loads((server.DATA_DIR / result["recovery"]).read_text("utf-8"))
        self.assertNotIn("secret", json.dumps(recovery))
        self.assertEqual(server.store.data["settings"]["sessdata"], "secret")
        self.assertEqual(server.store.get_track("tr_local")["local_path"], str(local))
        self.assertEqual(server.store.get_track("tr_video")["sourceUrl"], "https://www.youtube.com/watch?v=abcdefghijk")
        self.assertEqual(server.store.get_track("A")["cacheKey"], "root")
        self.assertEqual(server.store.get_track("A")["duration"], 180)
        self.assertEqual(server.plan_import(recovery, "replace")[1]["tracks"], 5)

    async def test_merge_remaps_ids_and_protects_changes_after_preview(self):
        server = self.s
        before = server.LIBRARY_FILE.read_bytes()
        backup = await self.request("GET", "library/export")
        backup["tracks"] = [dict(backup["tracks"][1], id="other", title="renamed"),
                            dict(backup["tracks"][0], id="B", cid=22)]
        backup["playlists"][0]["trackIds"] = ["other", "B"]
        payload = dict(backup=backup)
        preview = await self.request("POST", "library/preview", json=payload)
        self.assertEqual((preview["tracks"], preview["reused"]), (4, 1))
        self.assertEqual(server.store.data["playlists"][0]["trackIds"], ["A", "B"])
        self.assertEqual(server.LIBRARY_FILE.read_bytes(), before)
        server.store.get_track("A")["favorite"] = True
        payload["revision"] = preview["revision"]
        async with self.client.post("/api/library/restore", json=payload) as response:
            self.assertEqual(response.status, 409)
        preview = await self.request("POST", "library/preview", json=payload)
        payload["revision"] = preview["revision"]
        result = await self.request("POST", "library/restore", json=payload)
        self.assertTrue(server.store.get_track("A")["favorite"])
        self.assertEqual(server.store.get_track("A")["title"], "A")
        self.assertEqual(server.store.get_track("B")["cid"], 1)
        ids = server.store.data["playlists"][0]["trackIds"]
        self.assertEqual(ids[:2], ["A", "B"])
        self.assertEqual(server.store.get_track(ids[-1])["cid"], 22)
        old = json.loads((server.DATA_DIR / result["recovery"]).read_text("utf-8"))
        self.assertEqual(len(old["tracks"]), 3)
        self.assertEqual(server.plan_import(backup, "merge")[1]["reused"], 2)

    async def test_invalid_backup_and_write_failure_leave_library_intact(self):
        server = self.s
        before = server.LIBRARY_FILE.read_bytes()
        backup = await self.request("GET", "library/export")
        first = backup["tracks"][0]
        for changes in (dict(id="../bad"), dict(id="A"), dict(duration=float("nan")),
                        dict(source="local", bvid="", cid=0, local_path=str(server.LIBRARY_FILE)),
                        dict(source="ytdlp", bvid="", cid=0, sourceUrl="https://youtube.com@localhost/abcdefghijk"),
                        dict(source="local", bvid="<bad>"), dict(id="preview_abc")):
            backup["tracks"][0] = dict(first, **changes)
            async with self.client.post("/api/library/preview", json={"backup": backup}) as response:
                self.assertEqual(response.status, 400)
        backup["tracks"] = [first]
        payload = dict(backup=backup, mode="replace", confirmReplace=True)
        async with self.client.post("/api/library/preview", json=payload) as response:
            self.assertEqual(response.status, 400)
        backup["playlists"] = []
        preview = await self.request("POST", "library/preview", json=payload)
        payload["revision"] = preview["revision"]
        previous_backup = server.store.backup.read_bytes()
        write = server.store._write

        def fail_main_write(data, path=None):
            if path is None:
                raise OSError("disk full")
            write(data, path)

        with patch.object(server.store, "_write", side_effect=OSError("no recovery point")):
            async with self.client.post("/api/library/restore", json=payload) as response:
                self.assertEqual(response.status, 500)
        self.assertFalse(list(server.DATA_DIR.glob("before-import-*")))
        with patch.object(server.store, "_write", side_effect=fail_main_write):
            async with self.client.post("/api/library/restore", json=payload) as response:
                self.assertEqual(response.status, 500)
        self.assertEqual(len(server.store.data["tracks"]), 3)
        self.assertEqual(server.LIBRARY_FILE.read_bytes(), before)
        self.assertEqual(server.store.backup.read_bytes(), previous_backup)

    async def test_open_only_known_folders(self):
        with patch.object(self.s.os, "startfile", create=True) as open_folder:
            await self.request("POST", "folder/data")
            open_folder.assert_called_once_with(str(self.s.DATA_DIR))
            await self.request("POST", "folder/cache")
            open_folder.assert_called_with(str(self.s.DATA_DIR / "cache"))
            async with self.client.post("/api/folder/other") as response:
                self.assertIn(response.status, (404, 405))
            self.assertEqual(open_folder.call_count, 2)

    async def test_wbi_spaces_and_media_compatibility(self):
        server = self.s
        signed = server.sign_wbi_params({"keyword": "Hi-Res 无损 + live"}, "test")
        self.assertIn("keyword=Hi-Res%20%E6%97%A0%E6%8D%9F%20%2B%20live", signed)
        self.assertEqual(server.image_url("//i0.hdslb.com/p.jpg"), "https://i0.hdslb.com/p.jpg")
        server.get_wbi_mixin_key = AsyncMock(return_value="test")
        http = MagicMock()
        data = {"dash": {"audio": [{"id": 30280, "baseUrl": "aac", "codecs": "mp4a.40.2"}],
                         "dolby": {"audio": [{"id": 30250, "baseUrl": "dolby"}]}}}
        http.get.return_value.__aenter__.return_value.json = AsyncMock(return_value={"code": 0, "data": data})
        server.get_http = AsyncMock(return_value=http)
        self.assertEqual((await server.resolve_bilibili_audio_url("BVexample", 1))["url"], "dolby")
        self.assertEqual((await server.resolve_bilibili_audio_url("BVexample", 1, aac_only=True))["url"], "aac")
        self.assertEqual((await server.resolve_bilibili_audio_url("BVexample", 1))["url"], "dolby")

    async def test_limited_playback_and_partial_download_not_cached(self):
        server = self.s
        for data in ({"is_preview": 1}, {"is_upower_preview": True}, {"vhead": {"is_preview": "1"}},
                     {"timelength": 200000, "dash": {"duration": 30}}):
            self.assertTrue(server.limited_playback(data))
        self.assertFalse(server.limited_playback({"is_preview": "0", "vhead": {"is_preview": False}}))
        self.assertTrue(server.is_limited_track({"duration": 200}, {"seconds": 30}))

        async def media(request):
            return web.Response(status=206, body=b"x" * 8192, headers={"Content-Range": "bytes 0-8191/16384"})

        app = web.Application()
        app.router.add_get("/", media)
        async with TestServer(app) as cdn:
            url = str(cdn.make_url("/"))
            server.resolve_bilibili_audio_url = AsyncMock(return_value=dict(
                url=url, limited=True, quality="Dolby", ext=".m4a"))
            with patch.object(server, "background_cache_audio", new_callable=AsyncMock) as download:
                async with self.client.get("/api/stream/root") as response:
                    self.assertEqual(response.status, 206)
                    await response.read()
                download.assert_not_called()
            self.assertNotIn("quality", server.store.get_track("root"))
            result = await self.request("PATCH", "tracks/root", json={"duration": 30})
            self.assertEqual(result["track"]["duration"], 3600)
            await server.background_cache_audio(server.store.get_track("root"), url)
            self.assertFalse(list(server.CACHE_AUDIO_DIR.iterdir()))

    async def test_search_pagination_combines_sources_and_reports_failures(self):
        server = self.s
        server.store.data["settings"]["priorityUps"] = [{"mid": 1}]
        server.get_wbi_mixin_key = AsyncMock(return_value="test")
        song = {"bvid": "BV1", "title": "夜航"}
        global_result = {"data": {"result": [song], "numPages": 2}}
        up_result = {"data": {"list": {"vlist": [song]}, "page": {"count": 25, "ps": 12}}}

        def response(url, **kwargs):
            result = up_result if "/space/" in url else global_result
            ctx = MagicMock()
            ctx.__aenter__.return_value.json = AsyncMock(return_value=result)
            return ctx

        http = MagicMock()
        http.get.side_effect = response
        server.get_http = AsyncMock(return_value=http)
        page = await self.request("GET", "search?q=夜航&page=2")
        self.assertTrue(page["hasMore"])
        self.assertEqual([it["bvid"] for it in page["items"]], ["BV1"])
        self.assertTrue(any("pn=2" in call.args[0] for call in http.get.call_args_list))
        self.assertTrue(any("page=2" in call.args[0] for call in http.get.call_args_list))
        up_result["data"]["page"]["count"] = 24
        self.assertFalse((await self.request("GET", "search?q=夜航&page=2"))["hasMore"])
        self.assertTrue((await self.request("GET", "search?q=夜航&page=1"))["hasMore"])
        global_result = {"code": -1, "message": "offline"}
        self.assertTrue((await self.request("GET", "search?q=夜航"))["warning"])
        async with self.client.get("/api/search?q=other") as response:
            self.assertEqual(response.status, 502)
        async with self.client.get("/api/search?q=other&page=bad") as response:
            self.assertEqual(response.status, 400)

    async def test_search_challenge_is_not_the_last_page(self):
        server = self.s
        server.get_wbi_mixin_key = AsyncMock(return_value="test")
        http = MagicMock()
        http.get.return_value.__aenter__.return_value.json = AsyncMock(
            return_value={"code": 0, "data": {"v_voucher": "challenge"}})
        server.get_http = AsyncMock(return_value=http)
        async with self.client.get("/api/search?q=piano&page=2") as response:
            self.assertEqual(response.status, 502)
            self.assertIn("验证", (await response.json())["error"])

    async def test_local_request_boundary(self):
        for headers in ({"Host": "example.invalid"}, {"Origin": "null"}, {"Referer": "https://example.invalid/"},
                        {"Origin": "https://example.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            async with self.client.post("/api/auth/logout", headers=headers) as response:
                self.assertEqual(response.status, 403)
        with patch.object(self.s.os, "startfile", create=True) as start, patch("webbrowser.open") as browser:
            async with self.client.post("/api/open_external", json={"url": "https://example.invalid"}) as response:
                self.assertEqual(response.status, 400)
            start.assert_not_called()
            browser.assert_not_called()
            await self.request("POST", "open_external", json={"url": "https://www.bilibili.com/video/test"})
            self.assertEqual(start.call_count + browser.call_count, 1)

    async def test_cache_paths_require_known_tracks(self):
        server = self.s
        lyric = server.CACHE_LYRIC_DIR / "unknown.json"
        lyric.write_text("{}")
        (server.CACHE_COVER_DIR / "unknown.jpg").write_bytes(bytes(300))
        async with self.client.delete("/api/tracks/unknown/lyrics") as response:
            self.assertEqual(response.status, 404)
        async with self.client.get("/api/cover/unknown") as response:
            self.assertEqual(response.status, 404)
        self.assertTrue(lyric.exists())
        with self.assertRaises(web.HTTPBadRequest):
            server.cache_path(server.CACHE_LYRIC_DIR, "not/a/key", ".json")

    async def test_invalid_settings_leave_library_and_cache_unchanged(self):
        server = self.s
        previous = server.store.data["settings"].copy()
        original = server.LIBRARY_FILE.read_bytes()
        for invalid in ([], {"maxCacheMB": "bad"}, {"maxCacheMB": False}, {"user": {}},
                        {"volume": 2}, {"autoSkip": 1}, {"maxCacheMB": 0, "unexpected": True}):
            async with self.client.patch("/api/settings", json=invalid) as response:
                self.assertEqual(response.status, 400)
        self.assertEqual(server.store.data["settings"], previous)
        self.assertEqual(server.LIBRARY_FILE.read_bytes(), original)

    async def test_cookie_validation_before_settings_change(self):
        server = self.s
        settings = server.store.data["settings"]
        settings["sessdata"] = "old"
        server.stream_url_cache["old"] = {}
        server.validated_cookie = AsyncMock(return_value=web.json_response({}, status=401))
        async with self.client.patch("/api/settings", json={"sessdata": "bad", "maxCacheMB": 0}) as response:
            self.assertEqual(response.status, 401)
        self.assertEqual(settings["sessdata"], "old")
        self.assertEqual(settings["maxCacheMB"], 500)
        self.assertIn("old", server.stream_url_cache)
        server.validated_cookie.return_value = {"sessdata": "new", "user": None}
        result = await self.request("PATCH", "settings", json={"sessdata": "new", "maxCacheMB": -1})
        self.assertNotIn("sessdata", result["settings"])
        self.assertEqual(settings["sessdata"], "new")
        self.assertFalse(server.stream_url_cache)

    async def test_login_and_logout_use_validated_profile(self):
        server = self.s
        upstream = web.Application()

        async def profile(request):
            return web.json_response({"code": 0, "data": {"isLogin": True, "mid": 123}})

        upstream.router.add_get("/", profile)
        client = TestClient(TestServer(upstream))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        server.get_http = AsyncMock(return_value=client)
        with patch.object(client, "get", side_effect=lambda url, **opts: client.request("GET", "/", **opts)):
            result = await self.request("POST", "auth/cookie", json={"cookie": "SESSDATA=dummy;bili_jct=test"})
            self.assertEqual(result["user"]["mid"], 123)
            await self.request("PATCH", "settings", json={"sessdata": "dummy"})
            self.assertEqual(server.store.data["settings"]["biliJct"], "test")
            await self.request("PATCH", "settings", json={"sessdata": "different"})
            self.assertFalse(server.store.data["settings"]["biliJct"])
        server.stream_url_cache["old"] = {}
        await self.request("POST", "auth/logout")
        self.assertFalse(server.public_settings()["hasCookie"])
        self.assertFalse(server.stream_url_cache)

    async def test_disk_error_restores_memory(self):
        server = self.s
        with patch.object(server.store, "save", side_effect=OSError()):
            async with self.client.patch("/api/tracks/A", json={"title": "changed"}) as response:
                self.assertEqual(response.status, 500)
            with self.assertRaises(OSError):
                server.save_settings({"volume": 0.1})
        self.assertEqual(server.store.get_track("A")["title"], "A")
        self.assertEqual(server.store.data["settings"]["volume"], 0.85)

    async def test_stream_cache_expiry_and_capacity(self):
        server = self.s
        now = time.time()
        server.stream_url_cache["expired"] = {"ts": now - server.STREAM_URL_TTL - 1}
        server.cache_stream_url("first", {"ts": now})
        self.assertNotIn("expired", server.stream_url_cache)
        for index in range(server.STREAM_URL_LIMIT):
            server.cache_stream_url(str(index), {"ts": now})
        self.assertNotIn("first", server.stream_url_cache)
        self.assertEqual(len(server.stream_url_cache), server.STREAM_URL_LIMIT)

    async def test_import_concurrency_order_reuse_and_failure(self):
        active = peak = 0
        calls = []

        async def resolve(bvid):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            calls.append(bvid)
            await asyncio.sleep(0.03 if bvid == "first" else 0.005)
            active -= 1
            if bvid == "bad":
                raise ValueError("unavailable")
            return {"items": [dict(bvid=bvid, cid=1, title=bvid)]}

        self.s.resolve_bilibili_view = resolve
        items = [dict(bvid=name) for name in ("first", "bad", "second", "first", "third")]
        result = await self.request("POST", "tracks/import", json={"items": items, "newPlaylistName": "Batch"})
        self.assertEqual(peak, 3)
        self.assertEqual(calls.count("first"), 1)
        self.assertEqual((result["reused"], result["failed"]), (1, 1))
        self.assertEqual([self.s.store.get_track(tid)["title"] for tid in result["playlist"]["trackIds"]],
                         ["first", "second", "third"])
        count = len(self.s.store.data["playlists"])
        async with self.client.post("/api/tracks/import", json={"items": [{"bvid": "bad"}],
                                                               "newPlaylistName": "Empty"}) as response:
            self.assertEqual(response.status, 502)
        self.assertEqual(len(self.s.store.data["playlists"]), count)

    async def test_existing_library_gets_backup_before_first_edit(self):
        s = self.s
        s.store.backup.unlink()
        original = s.LIBRARY_FILE.read_bytes()
        db = s.LibraryStore(s.LIBRARY_FILE)
        self.assertTrue(db.backup.exists())
        self.assertEqual(s.LIBRARY_FILE.read_bytes(), original)

    async def test_backup_then_refresh_preserves_range(self):
        server = self.s
        server.store.data["settings"]["autoCache"] = False
        attempts = []

        async def media(request):
            attempts.append((request.path, request.headers.get("Range")))
            if request.path == "/expired":
                raise web.HTTPForbidden()
            if request.path == "/down":
                raise web.HTTPServiceUnavailable()
            return web.Response(status=206, body=b"abcd", headers={"Content-Range": "bytes 3-6/10"})

        app = web.Application()
        app.router.add_get("/{name}", media)
        async with TestServer(app) as cdn:
            expired, down, good = [str(cdn.make_url(path)) for path in ("/expired", "/down", "/good")]
            urls = server.media_candidates(dict(base_url=expired, backup_url=[expired, down, down]))
            self.assertEqual(urls, [expired, down])
            original = dict(url=expired, urls=urls, ext=".m4a")
            server.stream_url_cache["old"] = original
            server.resolve_bilibili_audio_url = AsyncMock(side_effect=[original, dict(url=good, ext=".m4a")])
            async with self.client.get("/api/stream/A", headers={"Range": "bytes=3-6"}) as response:
                self.assertEqual(response.status, 206)
                self.assertEqual(await response.read(), b"abcd")
            self.assertEqual(attempts, [(path, "bytes=3-6") for path in ("/expired", "/down", "/good")])
            self.assertNotIn("old", server.stream_url_cache)
            self.assertEqual(server.resolve_bilibili_audio_url.await_count, 2)

    async def test_preview_uses_backup_without_import_or_cache(self):
        server = self.s
        server.store.data["settings"]["buvid3"] = "test"
        original = server.LIBRARY_FILE.read_bytes()

        async def media(request):
            if request.path == "/bad":
                raise web.HTTPGone()
            return web.Response(body=b"audio")

        app = web.Application()
        app.router.add_get("/{name}", media)
        async with TestServer(app) as cdn:
            urls = [str(cdn.make_url(path)) for path in ("/bad", "/good")]
            info = dict(url=urls[0], urls=urls, ext=".m4a", quality="AAC")
            server.resolve_bilibili_view = AsyncMock(return_value={"items": [{"cid": 123}]})
            server.resolve_bilibili_audio_url = AsyncMock(return_value=info)
            async with self.client.get("/api/stream/preview_BV1234567890_0") as response:
                self.assertEqual(await response.read(), b"audio")
            self.assertEqual(info["url"], urls[1])
            server.resolve_bilibili_audio_url.assert_awaited_once()
            self.assertFalse(server.caching_tasks)
            self.assertEqual(server.LIBRARY_FILE.read_bytes(), original)
            self.assertEqual(len(server.store.data["tracks"]), 3)

    async def test_preview_video_resolves_first_part_without_import(self):
        server = self.s
        server.store.data["settings"]["buvid3"] = "test"
        original = server.LIBRARY_FILE.read_bytes()

        async def media(request):
            return web.Response(body=b"video", content_type="video/mp4")

        app = web.Application()
        app.router.add_get("/video", media)
        async with TestServer(app) as cdn:
            server.resolve_bilibili_view = AsyncMock(return_value={"items": [{"cid": 123}, {"cid": 456}]})
            server.resolve_bilibili_video_url = AsyncMock(return_value={"url": str(cdn.make_url("/video"))})
            for cid, expected in [(0, 123), (456, 456)]:
                async with self.client.get(f"/api/video_stream/preview_BV1234567890_{cid}?qn=16") as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await response.read(), b"video")
                server.resolve_bilibili_video_url.assert_awaited_with("BV1234567890", expected, target_qn=16)
            async with self.client.get("/api/video_stream/preview_invalid_0") as response:
                self.assertEqual(response.status, 404)
            server.resolve_bilibili_view.assert_awaited_once()
            self.assertFalse(server.caching_tasks)
            self.assertEqual(server.LIBRARY_FILE.read_bytes(), original)
            self.assertEqual(len(server.store.data["tracks"]), 3)

    async def test_corrupt_library_restores_tracks_and_playlist(self):
        s = self.s
        s.LIBRARY_FILE.write_bytes(b'{"tracks":[')
        s.store = s.LibraryStore(s.LIBRARY_FILE)
        data = await self.request("GET", "library")
        self.assertTrue(data["notice"])
        self.assertEqual(data["playlists"][0]["trackIds"], ["A", "B"])
        self.assertEqual(next(s.DATA_DIR.glob("library.corrupt-*.json")).read_bytes(), b'{"tracks":[')
        await self.request("PATCH", "settings", json={"volume": 0.3})
        self.assertEqual(len(s.LibraryStore(s.LIBRARY_FILE).data["tracks"]), 3)

    async def test_unrecoverable_library_blocks_writes(self):
        s = self.s
        s.LIBRARY_FILE.write_bytes(b'{}')
        s.store.backup.write_bytes(b'invalid')
        s.store = s.LibraryStore(s.LIBRARY_FILE)
        async with self.client.patch("/api/settings", json={"volume": 0.3}) as response:
            self.assertEqual(response.status, 503)
        with self.assertRaises(RuntimeError):
            s.store.save()
        self.assertEqual(s.LIBRARY_FILE.read_bytes(), b'{}')
        self.assertEqual(s.store.backup.read_bytes(), b'invalid')

    async def test_settings_and_backup_omit_cookies(self):
        s = self.s
        s.store.data["settings"].update(sessdata="dummy-cookie", biliJct="dummy-token")
        for result in (await self.request("GET", "library"),
                       await self.request("PATCH", "settings", json={"volume": 0.1})):
            self.assertTrue(result["settings"]["hasCookie"])
            self.assertFalse(s.PRIVATE_SETTINGS.intersection(result["settings"]))
        self.assertNotIn(b"dummy-", s.store.backup.read_bytes())
        self.assertEqual(s.LibraryStore(s.LIBRARY_FILE).data["settings"]["sessdata"], "dummy-cookie")

    async def test_legacy_chapter_duration_and_metadata_update(self):
        s = self.s
        s.store = s.LibraryStore(s.LIBRARY_FILE)
        self.assertEqual(s.store.get_track("A")["duration"], 180)
        data = await self.request("PATCH", "tracks/A", json={"duration": 3600})
        self.assertEqual(data["track"]["duration"], 180)
        data = await self.request("PATCH", "tracks/A", json={"trimStart": 125})
        self.assertEqual(data["track"]["duration"], 175)
        self.assertEqual(s.store.get_track("root")["duration"], 3600)

    def test_lyric_formats(self):
        server = self.s
        lines = server.parse_lrc_lines(
            "[offset:+500]\n[00:02.00]<00:02.00>甲<00:02.50>乙\n[00:02.00]译文\n[00:04][00:06]重复")
        self.assertEqual([row["time"] for row in lines], [1.5, 3.5, 5.5])
        self.assertEqual(lines[0]["text"], "甲乙")
        self.assertEqual(lines[0]["trans"], "译文")
        self.assertEqual(lines[0]["words"][1], {"time": 2, "text": "乙"})
        lines, _ = server.parse_custom_lyrics_input("示例\n" * 100, 180)
        self.assertEqual(len(lines), 100)
        self.assertLess(lines[-1]["time"], 180)
        self.assertGreater(lines[-1]["time"], 170)

    async def test_lyric_ranking_and_chapter_cache(self):
        server = self.s
        track = server.store.get_track("A")
        track.update(duration=180, title="Demo", artist="Test")
        server.get_http = AsyncMock(return_value=None)
        rows = [dict(time=stamp, text=str(stamp)) for stamp in [119, *range(120, 130), 300]]
        subtitle = dict(provider="bili_cc", isAi=False, id="bili:zh", lines=rows, source="B站字幕")
        song = dict(title="Demo", artist="Test", duration=180, score=1, hasTrans=False,
                    provider="lrclib", source="good", lines=rows[:4])
        server._fetch_bili_subtitle_candidates = AsyncMock(return_value=[subtitle])
        server._search_netease_candidates = AsyncMock(return_value=[
            dict(song, provider="netease", title="Demo (Live)", duration=240, source="bad")])
        server._search_lrclib_candidates = AsyncMock(return_value=[song])
        result = await self.request("GET", "tracks/A/lyrics/search")
        self.assertEqual([item["source"] for item in result["candidates"]], ["good", "B站字幕", "bad"])
        self.assertEqual([row["time"] for row in result["candidates"][1]["lines"]], list(range(10)))
        server._search_lrclib_candidates = AsyncMock(side_effect=TimeoutError())
        server._fetch_bili_subtitle_candidates = AsyncMock(return_value=[dict(subtitle, lines=rows)])
        for attempt in range(2):
            result = await self.request("GET", "tracks/A/lyrics")
            self.assertEqual(result["source"], "B站字幕")
            self.assertEqual(result["lines"][0]["time"], 0)
        server._fetch_bili_subtitle_candidates.assert_awaited_once()

    async def test_zero_offset_overrides_stale_lyrics_cache(self):
        await self.request("PATCH", "tracks/A", json={"lyricOffset": 1.5})
        await self.request("POST", "tracks/A/lyrics", json={"lines": [{"time": 1, "text": "Hi"}], "custom": True})
        await self.request("PATCH", "tracks/A", json={"lyricOffset": 0})
        self.assertEqual((await self.request("GET", "tracks/A/lyrics"))["offset"], 0)

    async def test_legacy_lyric_cache(self):
        server = self.s
        track = server.store.get_track("A")
        rows = [{"time": stamp, "text": str(stamp)} for stamp in (119, 121, 300)]
        result = server.cached_lyric_lines(track, {"lines": rows, "source": "本地 Whisper AI 听写"})
        self.assertEqual(result, [{"time": 1, "text": "121"}])
        track["duration"] = 10
        result = server.cached_lyric_lines(track, {"lines": rows, "source": "自定义文本歌词（均匀滚动）"})
        self.assertLess(result[-1]["time"], 10)

    async def test_manual_lyrics_win_over_slow_transcription(self):
        server = self.s
        server.store.get_track("A").update(source="local", local_path=str(server.LIBRARY_FILE))
        def simulate_transcription(path):
            (server.CACHE_LYRIC_DIR / "A.custom.json").write_text('{"lines":[{"time":1,"text":"manual"}]}')
            return [{"time": 125, "text": "late"}]
        server._run_whisper_sync = simulate_transcription
        async with self.client.post("/api/tracks/A/lyrics/transcribe") as response:
            self.assertEqual(response.status, 409)
        result = await self.request("GET", "tracks/A/lyrics")
        self.assertEqual(result["lines"][0]["text"], "manual")

    async def test_offline_all_tiers_and_ranges(self):
        s = self.s
        s.resolve_bilibili_audio_url = AsyncMock(side_effect=OSError("offline"))
        for ext in (".m4a", ".hires.m4a"):
            path = s.CACHE_AUDIO_DIR / ("root" + ext)
            path.write_bytes(bytes(range(256)) * 32)
            for query in ("qn=0&hires=0", "qn=80&hires=1", "qn=64&hires=0", "qn=0&hires=1"):
                async with self.client.get("/api/stream/A?" + query, headers={"Range": "bytes=3-7"}) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(await r.read(), bytes(range(3, 8)))
                    self.assertEqual(r.headers["X-BiliWave-Cache"], "HIT")
            path.unlink()

    async def test_offline_hint_and_quality_selection(self):
        s = self.s
        s.resolve_bilibili_audio_url = AsyncMock(side_effect=AssertionError("unexpected network"))
        for ext, marker in ((".hires.m4a", b"H"), (".m4a", b"S")):
            (s.CACHE_AUDIO_DIR / ("root" + ext)).write_bytes(marker * 8192)
        for query, expected in (("hires=0", b"S"), ("hires=1", b"H"), ("qn=32&offline=1", b"S")):
            async with self.client.get("/api/stream/A?" + query) as r:
                self.assertEqual(await r.read(), expected * 8192)
        s.resolve_bilibili_audio_url.assert_not_awaited()

    async def test_cdn_failure_falls_back_without_discarding_standard_audio(self):
        s = self.s
        s.store.data["settings"]["user"] = {"vipStatus": 1}
        path = s.CACHE_AUDIO_DIR / "root.m4a"
        path.write_bytes(b"a" * 8192)

        async def unavailable(request):
            raise web.HTTPServiceUnavailable()

        app = web.Application()
        app.router.add_get("/", unavailable)
        async with TestServer(app) as cdn:
            s.resolve_bilibili_audio_url = AsyncMock(return_value=dict(
                url=cdn.make_url("/"), mime="audio/mp4", ext=".hires.m4a"))
            async with self.client.get("/api/stream/A?hires=1") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(await r.read(), path.read_bytes())
            await asyncio.gather(*s.caching_tasks.values())
        self.assertEqual(list(s.CACHE_AUDIO_DIR.iterdir()), [path])

    async def test_shared_download_and_last_reference_delete(self):
        s = self.s
        hits = []

        async def media(request):
            hits.append(1)
            return web.Response(body=b"x" * 8192)

        app = web.Application()
        app.router.add_get("/", media)
        async with TestServer(app) as cdn:
            for tid in ("A", "B"):
                await s.background_cache_audio(s.store.get_track(tid), cdn.make_url("/"))
        self.assertEqual(len(hits), 1)
        self.assertEqual(s.compute_cache_stats()["cachedCount"], 1)
        for tid in ("root", "A"):
            await self.request("DELETE", "tracks/" + tid)
            async with self.client.get("/api/stream/B") as response:
                self.assertEqual(await response.read(), b"x" * 8192)
        await self.request("DELETE", "tracks/B")
        self.assertEqual(s.compute_cache_stats()["cachedCount"], 0)

    async def test_clear_cancels_shared_inflight_download(self):
        s = self.s
        started = asyncio.Event()

        async def blocked_download(*args):
            started.set()
            await asyncio.Event().wait()

        async def media(request):
            if request.path == "/bad":
                raise web.HTTPForbidden()
            response = web.StreamResponse()
            await response.prepare(request)
            await asyncio.wait_for(started.wait(), 2)
            await response.write(b"ok")
            return response

        s.background_cache_audio = AsyncMock(side_effect=blocked_download)
        app = web.Application()
        app.router.add_get("/{name}", media)
        async with TestServer(app) as cdn:
            urls = [str(cdn.make_url(path)) for path in ("/bad", "/good")]
            s.resolve_bilibili_audio_url = AsyncMock(return_value=dict(url=urls[0], urls=urls, ext=".m4a"))
            for tid in ("A", "B"):
                async with self.client.get("/api/stream/" + tid) as response:
                    self.assertEqual(await response.read(), b"ok")
            self.assertEqual(s.background_cache_audio.await_args.args[1], urls[1])
        await asyncio.wait_for(started.wait(), 2)
        s.background_cache_audio.assert_awaited_once()
        task = s.caching_tasks["root"]
        self.assertTrue(s.enrich_track(s.store.get_track("B"))["caching"])
        await self.request("POST", "cache/clear")
        self.assertTrue(task.cancelled())
        self.assertFalse(s.caching_tasks)

    async def test_clear_during_real_partial_file_write(self):
        s = self.s
        release = asyncio.Event()

        async def slow_media(request):
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"x" * 65536)
            await release.wait()
            return response

        app = web.Application()
        app.router.add_get("/", slow_media)
        async with TestServer(app) as cdn:
            task = asyncio.create_task(s.background_cache_audio(s.store.get_track("A"), cdn.make_url("/")))
            s.caching_tasks["root"] = task
            try:
                for _ in range(100):
                    if (s.CACHE_AUDIO_DIR / "root.m4a.part").exists():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue((s.CACHE_AUDIO_DIR / "root.m4a.part").exists())
                await self.request("POST", "cache/clear")
            finally:
                release.set()
            self.assertTrue(task.cancelled())
            self.assertEqual(list(s.CACHE_AUDIO_DIR.iterdir()), [])

    async def test_clear_during_url_resolution(self):
        s = self.s
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_resolve(*args, **kwargs):
            started.set()
            await release.wait()
            return dict(url="mock", mime="audio/mp4", ext=".m4a")

        s.resolve_bilibili_audio_url = slow_resolve
        s.background_cache_audio = AsyncMock()
        async def proxy(*args, **kwargs):
            kwargs["on_ready"]()
            return web.Response(body=b"ok")

        s.proxy_media = proxy
        pending = asyncio.ensure_future(self.client.get("/api/stream/A"))
        await asyncio.wait_for(started.wait(), 2)
        await self.request("POST", "cache/clear")
        release.set()
        async with await pending as response:
            self.assertEqual(await response.read(), b"ok")
        s.background_cache_audio.assert_not_called()
