"""Optional UI regression tests. Install playwright and use Edge or Playwright Chromium."""
import asyncio
import json
import unittest
import wave
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer

from test_support import isolated_server

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None


@unittest.skipUnless(async_playwright, "install playwright to run UI tests")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        s = self.s = isolated_server(self)
        s.store.data["tracks"] = [
            dict(id=tid, title=tid, artist="Test", source="bilibili", bvid="BV" + tid,
                 cid=1, duration=30, trimStart=0, trimEnd=0) for tid in "ABC"
        ]
        s.store.get_track("B").update(isChapter=True, trimStart=10, trimEnd=22, duration=12)
        s.store.data["playlists"] = [dict(id="pl_test", name="Test", trackIds=["A"])]
        s.store.save()
        media = s.DATA_DIR / "silent.wav"
        self.media = media
        with wave.open(str(media), "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", ""))
            f.writeframes(bytes(30 * 8000 * 2))

        async def stream(request):
            tid = request.match_info["id"]
            if not s.store.get_track(tid) and not tid.startswith("preview_"):
                raise web.HTTPNotFound()
            return web.FileResponse(media)

        async def empty(request):
            return web.json_response({})

        async def resolve(request):
            return web.json_response({"items": [dict(title="Imported", source="bilibili", bvid="BVnew", cid=1)]})

        async def favorites(request):
            page = int(request.query["page"])
            return web.json_response({"items": [{"title": x} for x in ("AB" if page == 1 else "C")],
                                      "hasMore": page == 1})

        self.old_search = asyncio.Event()
        self.release_search = asyncio.Event()

        async def search(request):
            q = request.query["q"]
            if q == "old":
                self.old_search.set()
                await asyncio.wait_for(self.release_search.wait(), 5)
            return web.json_response({"items": [{"title": q}]})

        s.handle_stream = s.handle_video_stream = stream
        s.handle_track_lyrics = s.handle_track_qualities = empty
        s.handle_fav_items = favorites
        s.handle_resolve = resolve
        s.handle_search_music = search
        server = TestServer(s.create_app())
        await server.start_server()
        self.addAsyncCleanup(server.close)
        driver = await async_playwright().start()
        self.addAsyncCleanup(driver.stop)
        edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
        browser = await driver.chromium.launch(channel="msedge" if edge.exists() else None,
                                               args=["--autoplay-policy=no-user-gesture-required"])
        self.addAsyncCleanup(browser.close)
        p = self.page = await browser.new_page(viewport={"width": 1280, "height": 820})
        self.errors = []
        p.on("pageerror", lambda exc: self.errors.append(str(exc)))
        p.set_default_timeout(5000)
        await p.goto(str(server.make_url("/")))
        await p.wait_for_selector(".track-row")

    async def asyncTearDown(self):
        self.assertEqual(self.errors, [])

    async def test_session_shuffle_chapter_and_duplicate_entries(self):
        page = self.page
        await self.start_track(1)
        await page.evaluate("""async () => {
          audio.pause();
          await saveSettings({playMode:'shuffle'});
          appendQueue([currentTrack()]);
          moveQueueItem(0, 2);
          audio.currentTime = 15.25;
        }""")
        await page.wait_for_function("!audio.seeking && readPreference('queue').seconds >= 15")
        order = await page.evaluate("state.queue.map(item => item.id)")
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        await page.reload()
        await page.wait_for_function("state.currentTrackId === 'B'")
        self.assertEqual(await page.evaluate("state.queue.map(item => item.id)"), order)
        self.assertEqual(await page.evaluate("state.originalQueue.map(item => item.id)"), ["A", "B", "C", "B"])
        self.assertTrue(await page.evaluate("""audio.paused && !audio.src && !state.isPlaying &&
            playbackMode() === 'shuffle' && state.currentIndex === 2 && $('curTimeText').textContent === '0:05'"""))
        self.assertFalse(any("/api/stream/" in url for url in requests))
        await page.click("#playPauseBtn")
        await page.wait_for_function("!audio.paused && !audio.seeking && audio.currentTime >= 15.2")
        self.assertLess(await page.evaluate("audio.currentTime"), 17)
        await page.click("#playModeBtn")
        self.assertTrue(await page.evaluate("state.currentIndex === 1 && state.queue[1].id === 'B'"))

    async def test_session_ignores_preview_missing_and_invalid_entries(self):
        page = self.page
        await self.start_track(0)
        await page.evaluate("previewItem({bvid:'BV1234567890',cid:7,title:'Preview'})")
        await page.wait_for_function("currentTrack()?.preview && !audio.paused")
        self.s.store.data["tracks"].pop()
        await page.reload()
        await page.wait_for_function("state.currentTrackId === 'A'")
        self.assertEqual(await page.evaluate("state.queue.map(track => track.id)"), ["A", "B"])
        self.s.store.data["tracks"].pop(0)
        await page.reload()
        await page.wait_for_selector(".track-row")
        self.assertTrue(await page.evaluate("!state.currentTrackId && !state.queue.length"))
        await page.evaluate("writePreference('queue', {ids:['B'],order:[2],index:0,mode:'once',seconds:16})")
        await page.reload()
        await page.wait_for_selector(".track-row")
        self.assertTrue(await page.evaluate("!state.currentTrackId && !state.queue.length"))

    async def test_idle_stops_frames_and_watchdog(self):
        page = self.page
        self.assertTrue(await page.evaluate("rafId === null && watchdog === null"))
        await self.start_track(0)
        await page.click("#toggleNowPlayingBtn")
        await page.click("#toggleVisBtn")
        await page.wait_for_function("rafId !== null && watchdog !== null")
        await page.evaluate("audio.pause()")
        await page.wait_for_function("rafId === null && watchdog === null")
        self.assertEqual(await page.locator(".ambient-orb").first.evaluate(
            "element => getComputedStyle(element).animationPlayState"), "paused")
        await page.evaluate("togglePlayPause()")
        await page.wait_for_function("rafId !== null && watchdog !== null")
        await page.click("#closeSheetBtn")
        self.assertTrue(await page.evaluate("rafId === null && watchdog !== null && !audio.paused"))

    async def download_text(self, button):
        async with self.page.expect_download() as event:
            await self.page.click(button)
        download = await event.value
        return (await download.path()).read_text("utf-8")

    async def test_library_file_preview_merge_and_confirm_replace(self):
        page = self.page
        await self.start_track(0)
        await page.click("#openSettingsBtn")
        backup = json.loads(await self.download_text("#exportLibraryBtn"))
        self.assertNotIn("settings", backup)
        backup["tracks"] = [dict(backup["tracks"][0], id="D", bvid="BVD", title="New")]
        backup["playlists"] = []
        file = {"name": "test.json", "mimeType": "application/json", "buffer": json.dumps(backup).encode()}
        await page.set_input_files("#backupFile", file)
        await page.wait_for_selector("#restoreLibraryBtn:enabled")
        self.assertIn("4 首", await page.inner_text("#backupSummary"))
        self.assertEqual(len(self.s.store.data["tracks"]), 3)
        await page.click("#restoreLibraryBtn")
        await page.wait_for_function("state.tracks.length === 4")
        self.assertTrue(await page.evaluate("!audio.paused && state.currentTrackId === 'A'"))
        await page.click("#openSettingsBtn")
        await page.set_input_files("#backupFile", file)
        await page.check("#replaceLibrary")
        await page.wait_for_selector("#restoreLibraryBtn:enabled")
        page.once("dialog", lambda dialog: dialog.dismiss())
        await page.click("#restoreLibraryBtn")
        self.assertEqual(len(self.s.store.data["tracks"]), 4)
        page.once("dialog", lambda dialog: dialog.accept())
        await page.click("#restoreLibraryBtn")
        await page.wait_for_function("state.tracks.length === 1 && state.tracks[0].id === 'D'")
        self.assertTrue(await page.evaluate("audio.paused && !state.queue.length && !readPreference('queue')"))
        self.assertEqual(len(list(self.s.DATA_DIR.glob("before-import-*"))), 2)

    async def test_lyrics_file_round_trip_on_chapter(self):
        page = self.page
        await self.start_track(1)
        await page.evaluate("audio.pause()")
        await page.click("#toggleNowPlayingBtn")

        async def choose(name, text):
            if not await page.is_visible("#lyricImportBtn"):
                await page.click("#lyricPasteToggleBtn")
            async with page.expect_file_chooser() as event:
                await page.click("#lyricImportBtn")
            await (await event.value).set_files({"name": name, "mimeType": "text/plain", "buffer": text.encode()})

        lrc = "[00:01.250]<00:01.250>甲<00:02.000>乙\n[00:01.250]AB\n"
        await choose("chapter.lrc", lrc)
        await page.wait_for_function("state.lyricSource.includes('LRC')")
        await page.click("#lyricPasteToggleBtn")
        self.assertEqual(await self.download_text("#lyricLrcBtn"), lrc)
        self.assertIn("00:00:01,250 --> 00:00:12,000", await self.download_text("#lyricSrtBtn"))
        page.on("dialog", lambda dialog: dialog.accept())
        srt = "1\n00:00:02,345 --> 00:00:04,500\n字幕\ntext\n"
        await choose("chapter.srt", srt)
        await page.wait_for_function("state.lyricSource.includes('SRT')")
        await page.click("#lyricPasteToggleBtn")
        self.assertEqual(await self.download_text("#lyricSrtBtn"), srt)
        async with page.expect_response("**/B/lyrics") as event:
            await choose("broken.lrc", "invalid")
        self.assertEqual((await event.value).status, 400)
        self.assertEqual(await self.download_text("#lyricSrtBtn"), srt)

    async def test_failed_edits_and_rapid_favorites(self):
        page = self.page
        await self.start_track(0)
        await page.wait_for_function("currentTrack().id === 'A'")
        attempts = []

        async def save(route):
            body = route.request.post_data_json
            if "favorite" in body:
                attempts.append(body["favorite"])
                if len(attempts) == 1:
                    return await route.continue_()
            await route.fulfill(status=503, json={"error": "offline"})

        await page.route("**/api/tracks/A", save)
        await page.evaluate("Promise.all([toggleFavorite('A'), toggleFavorite('A')])")
        self.assertEqual(attempts, [True, False])
        self.assertTrue(self.s.store.get_track("A")["favorite"])
        self.assertTrue(await page.evaluate("currentTrack().favorite && state.queue[0].favorite"))
        await page.evaluate("shiftLyricOffset(0.5)")
        self.assertEqual(await page.evaluate("state.lyricOffset"), 0)
        await page.evaluate("openEditTrackModal(currentTrack())")
        await page.fill("#editTrackTitleInput", "Draft")
        await page.evaluate("$('confirmEditTrackBtn').onclick()")
        self.assertTrue(await page.is_visible("#editTrackModal"))
        self.assertEqual(await page.input_value("#editTrackTitleInput"), "Draft")
        self.assertEqual(await page.evaluate("currentTrack().title"), "A")

    async def start_track(self, index):
        await self.page.locator(".track-row").nth(index).click()
        await self.page.wait_for_function("!audio.paused && audio.readyState >= 2 && !audio.seeking")

    async def delete(self, title):
        p = self.page
        await p.locator(".tr-title", has_text=title).click(button="right")
        await p.locator('#ctxMenu [data-cmd="delete"]').click()
        await p.wait_for_function("id => !state.tracks.some(t => t.id === id)", arg=title)

    async def test_cached_page_without_lyric_button_loads_library(self):
        page = self.page
        async def cached_index(route):
            response = await route.fetch()
            markup = await response.text()
            markup = "\n".join(line for line in markup.splitlines() if 'id="lyricFollowBtn"' not in line)
            await route.fulfill(response=response, body=markup)

        await page.route(page.url, cached_index)
        await page.reload()
        await page.wait_for_selector(".track-row")
        self.assertEqual(await page.locator("#lyricFollowBtn").count(), 0)
        self.assertEqual(await page.evaluate("state.tracks.length"), 3)
        await self.start_track(0)
        await page.click("#toggleNowPlayingBtn")
        await page.dispatch_event("#lyricsScroll", "wheel")

    async def test_chapter_lyrics_seek_and_follow(self):
        page = self.page
        await self.start_track(1)
        await page.evaluate("""async () => {
          audio.pause();
          audio.currentTime = 13.25;
          await saveLyrics('B', {rawText: '[00:01]First\\n[00:03]<00:03>One<00:04>Two\\n[00:08]Last'});
        }""")
        await page.click("#toggleNowPlayingBtn")
        await page.wait_for_selector(".lyric-line.active")
        self.assertEqual(await page.locator(".lyric-line.active .lyric-main").inner_text(), "OneTwo")
        self.assertEqual(await page.locator(".lyric-word.sung").count(), 1)
        await page.dispatch_event("#lyricsScroll", "wheel")
        self.assertTrue(await page.is_visible("#lyricFollowBtn"))
        await page.click("#lyricFollowBtn")
        await page.click("#lyricPlusBtn")
        await page.locator(".lyric-line").last.click()
        await page.wait_for_function("audio.currentTime >= 17.49 && audio.currentTime < 18.5")
        self.assertFalse(await page.is_visible("#lyricFollowBtn"))

    async def test_save_lyrics_ignores_previous_track(self):
        page = self.page
        await self.start_track(0)
        await page.evaluate("""() => {
          const original = api;
          api = (url, options) => url.endsWith('/A/lyrics') && options?.method === 'POST'
            ? new Promise(resolve => window.releaseLyrics = resolve) : original(url, options);
          window.pendingLyrics = saveLyrics('A', {rawText: 'old'});
        }""")
        await page.click("#nextBtn")
        await page.wait_for_function("state.currentTrackId === 'B' && !audio.paused")
        await page.evaluate("""async () => {
          await saveLyrics('B', {rawText: 'new'});
          releaseLyrics({lines:[{time:0,text:'old'}]});
          await pendingLyrics;
        }""")
        self.assertEqual(await page.locator(".lyric-main").text_content(), "new")

    async def test_delete_queued_and_playing_tracks(self):
        p = self.page
        await self.start_track(0)
        await p.evaluate("state.queue.push(state.tracks[1])")
        await self.delete("B")
        self.assertEqual(await p.evaluate("state.queue.map(t => t.id)"), ["A", "C"])
        await p.click("#nextBtn")
        await p.wait_for_function("state.currentTrackId === 'C' && !audio.paused")
        await self.delete("C")
        await p.wait_for_function("state.currentTrackId === 'A' && !audio.paused")
        await self.delete("A")
        self.assertTrue(await p.evaluate("!state.queue.length && !state.currentTrackId && !audio.getAttribute('src')"))

    async def test_shuffle_drag_and_restore(self):
        page = self.page
        await self.start_track(0)
        await page.click("#toggleNowPlayingBtn")
        await page.click('[data-sheettab="queue"]')
        await page.locator(".sq-item").nth(2).drag_to(page.locator(".sq-item").first)
        self.assertEqual(await page.evaluate("state.queue.map(track => track.id)"), ["C", "A", "B"])
        self.assertTrue(await page.evaluate("state.currentIndex === 1 && !audio.paused"))
        await page.click("#closeSheetBtn")
        await page.click("#playModeBtn")
        await page.click("#playModeBtn")
        self.assertEqual(await page.evaluate("state.queue[0].id"), "A")
        self.assertTrue(await page.evaluate("""() => {
          for (let round = 0; round < 100; round++) {
            const queue = shuffleQueue(state.originalQueue, -1, 'A');
            if (queue[0].id === 'A' || new Set(queue.map(track => track.id)).size !== 3) return false;
          }
          return true;
        }"""))
        await page.click("#playModeBtn")
        self.assertEqual(await page.evaluate("playbackMode()"), "once")
        await page.click("#playModeBtn")
        self.assertEqual(await page.evaluate("state.queue.map(track => track.id)"), ["C", "A", "B"])
        self.assertTrue(await page.evaluate("state.currentIndex === 1 && state.currentTrackId === 'A' && !audio.paused"))

    async def test_card_parts_and_origin(self):
        page = self.page
        bvid = "BV1234567890"
        self.s.store.get_track("A").update(bvid=bvid, page=1, album="合集")
        parts = [dict(source="bilibili", bvid=bvid, page=num, cid=num, title=f"P{num}",
                      album="合集", duration=276) for num in (1, 2, 3)]

        async def resolve_parts(route):
            self.assertEqual(route.request.post_data_json["input"], bvid)
            await route.fulfill(json=dict(title="合集", artist="Test", isMultiPart=True, items=parts))

        await page.route("**/api/resolve", resolve_parts)
        await page.route("**/api/open_external", lambda route: route.fulfill(json={"ok": True}))
        await page.reload()
        await page.locator(".track-row").first.click(button="right")
        await page.click('[data-cmd="parts"]')
        await page.wait_for_selector(".rp-part-cb")
        await page.click("#closeImportModalBtn")
        await page.evaluate("""() => {
          state.view = 'bili_search';
          state.searchRemoteItems = [{bvid:'BV1234567890',cid:1,title:'合集',artist:'Test'}];
          renderStage();
        }""")
        async with page.expect_request("**/api/open_external") as opened:
            await page.click(".rec-origin-btn")
        self.assertEqual((await opened.value).post_data_json["url"], f"https://www.bilibili.com/video/{bvid}")
        await page.click(".rec-import-btn", modifiers=["Shift"])
        await page.wait_for_selector(".rp-part-cb")
        self.assertEqual(await page.locator(".rp-part-cb:checked").count(), 3)
        self.assertEqual(len(self.s.store.data["tracks"]), 3)
        await page.locator(".rp-part-cb").last.uncheck()
        await page.select_option("#rpTargetPlaylist", "pl_test")
        await page.click("#rpConfirmImportBtn")
        await page.wait_for_selector("#importModal", state="hidden")
        self.assertEqual(len(self.s.store.data["playlists"]), 1)
        self.assertEqual(len(self.s.store.data["tracks"]), 4)
        ids = self.s.store.data["playlists"][0]["trackIds"]
        self.assertEqual([self.s.store.get_track(tid)["page"] for tid in ids], [1, 2])
        for attempt in range(2):
            await page.evaluate("switchView('bili_search')")
            await page.click(".rec-import-btn")
            await page.wait_for_function("state.view.startsWith('pl_')")
            self.assertFalse(await page.is_visible("#importModal"))
            self.assertEqual(len(self.s.store.data["playlists"]), 2)
            self.assertEqual(len(self.s.store.data["tracks"]), 5)
            self.assertEqual(await page.evaluate("getVisibleTracks().map(track => track.page)"), [1, 2, 3])
            self.assertEqual(await page.locator(".track-row").count(), 3)
        self.assertTrue(await page.evaluate("audio.paused"))

    async def test_search_hover_and_direct_mv(self):
        page = self.page
        await self.start_track(0)
        await page.evaluate("""() => {
          state.view = 'bili_search';
          state.searchRemoteItems = [{bvid:'BV1234567890',cid:0,title:'MV',artist:'Test',source:'bilibili'}];
          renderStage();
        }""")
        await page.hover(".rec-card")
        await page.wait_for_selector(".rec-preview.visible")
        await page.evaluate("renderAll()")
        self.assertTrue(await page.evaluate("""() => {
          const video = document.querySelector('.rec-preview');
          return video.muted && !video.paused && video.src.endsWith('preview_BV1234567890_0?qn=16')
            && !audio.paused && currentTrack().id === 'A' && state.queue.length === 3;
        }"""))
        await page.hover("#heroTitle")
        self.assertEqual(await page.locator(".rec-preview").count(), 0)
        await page.hover(".rec-card")
        await page.wait_for_selector(".rec-preview.visible")
        await page.evaluate("document.querySelector('.rec-preview').currentTime = 10")
        await page.wait_for_selector(".rec-preview", state="detached")
        await page.click(".rec-mv-btn")
        await page.wait_for_function("mvVideo.readyState >= 2 && !mvVideo.paused && !audio.paused")
        self.assertTrue(await page.evaluate("""state.sheetOpen && state.mvMode && currentTrack().preview
             && mvVideo.muted && mvVideo.src.includes('preview_BV1234567890_0')"""))
        await page.evaluate("audio.currentTime = 9")
        await page.wait_for_function("mvVideo.currentTime >= 9 && Math.abs(mvVideo.currentTime - audio.currentTime) < 0.5")
        await page.click("#closeSheetBtn")
        await page.wait_for_function("!mvVideo.getAttribute('src') && !audio.paused")
        await page.click(".rec-mv-btn")
        await page.wait_for_function("!mvVideo.paused && mvVideo.currentTime >= 9")
        await page.click("#toggleMvBtn")
        self.assertTrue(await page.evaluate("!state.mvMode && !audio.paused && audio.currentTime >= 9"))
        self.assertEqual(len(self.s.store.data["tracks"]), 3)

    async def test_search_video_failure_keeps_audio(self):
        page = self.page
        await page.route("**/api/video_stream/**", lambda route: route.fulfill(status=502))
        await page.evaluate("""() => {
          state.view = 'bili_search';
          state.searchRemoteItems = [{bvid:'BV1234567890',cid:7,title:'MV',artist:'Test',source:'bilibili'}];
          renderStage();
        }""")
        async with page.expect_response("**/api/video_stream/**"):
            await page.hover(".rec-card")
        await page.wait_for_selector(".rec-preview", state="detached")
        await page.click(".rec-mv-btn")
        await page.wait_for_function("state.sheetOpen && !state.mvMode && !audio.paused")
        self.assertTrue(await page.is_visible("#toggleMvBtn"))
        self.assertEqual(len(self.s.store.data["tracks"]), 3)

    async def test_preview_favorite_preserves_position(self):
        page = self.page
        await page.evaluate("""() => {
          state.view = 'bili_search';
          state.searchRemoteItems = [{bvid:'BV1234567890',cid:7,title:'Preview',artist:'Test',source:'bilibili'}];
          renderStage();
        }""")
        await page.click(".rec-card")
        await page.wait_for_function("!audio.paused && audio.readyState >= 2")
        self.assertEqual(len(self.s.store.data["tracks"]), 3)
        await page.evaluate("audio.currentTime = 12")
        await page.wait_for_function("!audio.seeking")
        await page.click("#dockFavBtn")
        await page.wait_for_function("currentTrack()?.favorite && !currentTrack().preview")
        self.assertTrue(await page.evaluate("audio.currentTime >= 12 && !audio.paused"))
        self.assertEqual(len(self.s.store.data["tracks"]), 4)

    async def test_collection_order_resume_and_end(self):
        page = self.page
        self.s.store.get_track("A").update(bvid="BV1234567890", page=2, album="课程", cid=2)
        self.s.store.get_track("C").update(bvid="BV1234567890", page=1, album="课程")
        await page.reload()
        await page.click(".collection-toggle")
        self.assertEqual(await page.locator(".tr-title").all_text_contents(), ["C", "A", "B"])
        await page.click(".collection-row .link-btn")
        self.assertEqual(await page.locator(".tr-title").all_text_contents(), ["A", "C", "B"])
        await page.click(".collection-row .pill-action")
        await page.wait_for_function("state.currentTrackId === 'A' && !audio.paused && audio.readyState >= 2")
        await page.evaluate("audio.currentTime = 13")
        await page.wait_for_function("bookmarkFor(currentTrack()) >= 13")
        await page.reload()
        await page.click(".collection-row .pill-action")
        await page.wait_for_function("state.currentTrackId === 'A' && audio.currentTime >= 13 && !audio.paused")
        await page.evaluate("audio.currentTime = 29.8")
        await page.wait_for_function("state.currentTrackId === 'C' && audio.readyState >= 2 && !audio.paused")
        await page.evaluate("audio.currentTime = 29.8")
        await page.wait_for_function("audio.paused && finishedTrackId === 'C'")
        self.assertIsNone(await page.evaluate("readPreference('parts:BV1234567890')"))

    async def test_options_and_skip_cancellation(self):
        page = self.page
        await page.click("#openSettingsBtn")
        self.assertFalse(await page.is_checked("#autoSkip"))
        await page.check("#autoSkip")
        await page.uncheck("#groupParts")
        await page.click("#saveSettingsBtn")
        await page.wait_for_function("state.settings.autoSkip")
        await page.reload()
        await self.start_track(0)
        self.assertTrue(await page.evaluate("state.settings.autoSkip && !state.settings.groupParts"))
        await page.evaluate("audio.pause(); playbackFailed('test')")
        await page.click("#nextBtn")
        await page.wait_for_function("state.currentTrackId === 'B' && !audio.paused")
        self.assertTrue(await page.evaluate("recoveryTimer === null"))
        await page.evaluate("audio.pause(); playbackFailed('test')")
        await page.wait_for_function("state.currentTrackId === 'C' && !audio.paused")

    async def test_limited_duration_and_decode_fallback(self):
        page = self.page
        self.s.store.get_track("A").update(duration=180, quality="Dolby")
        await page.reload()
        await self.start_track(0)
        await page.evaluate("audio.currentTime = 8")
        await page.wait_for_function("!audio.seeking")
        await page.evaluate("""() => {
          Object.defineProperty(audio, 'error', { configurable:true, value:{code:MediaError.MEDIA_ERR_DECODE} });
          audio.dispatchEvent(new Event('error'));
          delete audio.error;
        }""")
        await page.wait_for_function("audio.src.includes('aac=1') && audio.currentTime >= 8 && !audio.paused")
        self.assertEqual(self.s.store.get_track("A")["duration"], 180)
        await page.click("#nextBtn")
        await page.wait_for_function("state.currentTrackId === 'B' && !audio.paused")
        self.assertNotIn("aac=1", await page.evaluate("audio.src"))

    async def test_cover_fallback_and_stale_retry(self):
        page = self.page
        requests = []

        async def reject(route):
            requests.append(route.request.url)
            await route.fulfill(status=502)

        await page.route("**/api/cover/**", reject)
        await page.evaluate("$('dockCoverImg').src = '/api/cover/A'")
        await page.wait_for_function("$('dockCoverImg').src.endsWith('/icon.png')")
        self.assertEqual(len(requests), 2)
        await page.evaluate("""() => {
          const img = $('dockCoverImg');
          img.addEventListener('error', () => { img.src = '/icon.png?new'; }, { once:true });
          img.src = '/api/cover/B';
        }""")
        await page.wait_for_function("$('dockCoverImg').src.endsWith('?new')")
        await page.wait_for_timeout(750)
        self.assertEqual(len(requests), 3)
        self.assertTrue(await page.evaluate("$('dockCoverImg').src.endsWith('?new')"))

    async def test_recovery_position_and_switch(self):
        page = self.page
        await self.start_track(0)
        await page.evaluate("audio.currentTime = 12")
        await page.wait_for_function("!audio.seeking")
        await page.evaluate("""() => {
          Object.defineProperty(audio, 'error', { configurable:true, value:{code:MediaError.MEDIA_ERR_NETWORK} });
          audio.dispatchEvent(new Event('error'));
          delete audio.error;
        }""")
        self.assertTrue(await page.evaluate("recoveryTimer !== null && resumePosition >= 12"))
        await page.wait_for_function("audio.src.includes('&t=') && audio.currentTime >= 12 && !audio.paused && !audio.seeking && !resumePosition")
        await page.evaluate("recoveryTimer = setTimeout(recoverPlayback, 2000)")
        await page.click("#nextBtn")
        await page.wait_for_function("state.currentTrackId === 'B' && audio.currentTime >= 10")
        self.assertTrue(await page.evaluate("recoveryTimer === null && !resumePosition && !recoveryAttempts"))

    async def test_long_audio_resume_and_disable(self):
        page = self.page
        with wave.open(str(self.media), "wb") as output:
            output.setparams((1, 2, 8000, 0, "NONE", ""))
            output.writeframes(bytes(605 * 8000 * 2))
        await self.start_track(0)
        await page.evaluate("audio.currentTime = 180")
        await page.wait_for_function("bookmarkFor(currentTrack()) >= 180")
        await page.reload()
        await self.start_track(0)
        await page.wait_for_function("audio.currentTime >= 180")
        await page.click("#openSettingsBtn")
        await page.uncheck("#rememberProgress")
        await page.click("#saveSettingsBtn")
        await page.wait_for_function("!state.settings.rememberProgress")
        await page.reload()
        await self.start_track(0)
        self.assertTrue(await page.evaluate("audio.currentTime < 5 && readPreference('long:A').seconds >= 180"))

    async def test_delete_before_current_and_paused(self):
        p = self.page
        await self.start_track(1)
        await self.delete("A")
        self.assertEqual(await p.evaluate("state.currentIndex"), 0)
        await p.evaluate("audio.pause()")
        await self.delete("B")
        self.assertTrue(await p.evaluate("audio.paused"))
        await p.click("#playPauseBtn")
        await p.wait_for_function("state.currentTrackId === 'C' && !audio.paused")

    async def test_import_outside_visible_playlist(self):
        p = self.page
        for view in ("pl_test", "bili_search", "favorites"):
            await p.evaluate("view => switchView(view)", view)
            await p.evaluate("quickResolveAndPlay('BVnew')")
            await p.wait_for_function("!audio.paused && audio.readyState >= 2")
            self.assertEqual(await p.inner_text("#dockTitle"), "Imported")
            self.assertTrue(await p.evaluate("state.queue.length > 0 && state.queue[state.currentIndex].title === 'Imported'"))

    async def test_chapter_progress_seek_and_previous(self):
        p = self.page
        await self.start_track(1)
        await p.wait_for_function("audio.currentTime >= 10")
        self.assertEqual(await p.inner_text("#durTimeText"), "0:12")
        self.assertEqual(self.s.store.get_track("B")["duration"], 12)
        await p.evaluate("audio.pause()")
        await p.click("#progressTrack")
        await p.wait_for_function("Math.abs(audio.currentTime - 16) < 0.2")
        await p.click("#prevBtn")
        await p.wait_for_function("audio.currentTime === 10")
        await p.click("#prevBtn")
        await p.wait_for_function("state.currentTrackId === 'A'")

    async def test_trim_menu_and_mv_close(self):
        p = self.page
        await p.locator(".track-row").first.click(button="right")
        await p.click('#ctxMenu [data-cmd="trim"]')
        await p.wait_for_selector("#sheetTrimPane")
        self.assertTrue(await p.locator('[data-sheettab="trim"].active').is_visible())
        await p.click("#toggleMvBtn")
        await p.wait_for_function("!mvVideo.paused && mvVideo.readyState >= 2")
        await p.click("#closeSheetBtn")
        self.assertTrue(await p.evaluate("mvVideo.paused && !mvVideo.getAttribute('src') && !audio.paused"))

    async def test_global_search_playlists_and_history(self):
        p = self.page
        await p.evaluate("""() => {
          state.playlists[0].name = '通勤';
          state.tracks[2].album = '夜航';
          switchView('pl_test');
        }""")
        await p.fill("#quickInput", "夜航")
        self.assertEqual(await p.locator(".tr-title").all_text_contents(), ["C"])
        await p.press("#quickInput", "Escape")
        self.assertEqual(await p.locator(".tr-title").all_text_contents(), ["A"])
        await p.fill("#quickInput", "bvb")
        await self.start_track(0)
        self.assertEqual(await p.evaluate("state.queue.map(t => t.id)"), ["B"])
        await p.fill("#quickInput", "通勤")
        await p.click("#searchPlaylists button")
        self.assertEqual(await p.evaluate("state.view"), "pl_test")
        self.assertEqual(await p.input_value("#quickInput"), "")
        await p.fill("#quickInput", "歌名")
        await p.press("#quickInput", "Enter")
        await p.wait_for_selector(".rec-title")
        await p.reload()
        await p.click("#quickInput")
        queries = p.locator(".history-query span")
        self.assertEqual(await queries.all_text_contents(), ["歌名", "通勤", "bvb"])
        await queries.first.click()
        await p.wait_for_selector(".rec-title")
        self.assertEqual(await p.inner_text(".rec-title"), "歌名")
        await p.click("#clearSearch")
        await p.locator(".history-row .link-btn").first.click()
        self.assertEqual(await queries.all_text_contents(), ["通勤", "bvb"])
        await queries.last.click()
        self.assertEqual(await p.locator(".tr-title").all_text_contents(), ["B"])
        await p.click("#clearSearch")
        await p.click("#clearHistory")
        self.assertIsNone(await p.evaluate("readPreference('searchHistory')"))
        self.assertFalse(await p.is_visible("#searchHistory"))

    async def test_remote_search_paging_retry_and_sort(self):
        p = self.page
        calls = []

        async def search(route):
            params = parse_qs(urlsplit(route.request.url).query)
            order, number = params["order"][0], int(params["page"][0])
            calls.append((order, number))
            if len(calls) == 2:
                return await route.fulfill(status=503, json={"error": "offline"})
            ids = "AB" if number == 1 else "BC"
            items = [{"bvid": tid, "title": order + tid} for tid in ids]
            await route.fulfill(json={"items": items, "hasMore": number == 1})

        await p.route("**/api/search?*", search)
        await p.fill("#quickInput", "测试")
        await p.click("#searchOnline")
        await p.click("#searchMore")
        await p.wait_for_selector("#searchMore:text('重试')")
        self.assertEqual(await p.locator(".rec-card").count(), 2)
        await p.click("#searchMore")
        await p.wait_for_selector("#searchMore", state="hidden")
        self.assertEqual(await p.locator(".rec-title").all_text_contents(),
                         ["totalrankA", "totalrankB", "totalrankC"])
        await p.click('[data-searchorder="click"]')
        await p.wait_for_selector("#searchMore")
        self.assertEqual(await p.locator(".rec-title").all_text_contents(), ["clickA", "clickB"])
        self.assertEqual(calls, [("totalrank", 1), ("totalrank", 2), ("totalrank", 2), ("click", 1)])
        await p.fill("#quickInput", "BVB")
        self.assertEqual(await p.locator(".tr-title").all_text_contents(), ["B"])
        await p.click('[data-view="all"]')
        self.assertEqual(await p.locator(".tr-title").count(), 3)

    async def test_leave_search_ignores_late_response_and_private_inputs(self):
        p = self.page
        await p.evaluate("""() => {
          for (let i = 0; i < 21; i++) rememberSearch('term' + i, 'local');
          rememberSearch('TERM2', 'bili');
          rememberSearch('BV1234567890', 'local');
          rememberSearch('https://example.com/test', 'local');
        }""")
        terms = await p.evaluate("recentSearches().map(entry => entry.q)")
        self.assertEqual(len(terms), 20)
        self.assertEqual(terms[0], "TERM2")
        self.assertNotIn("term2", terms)
        self.assertNotIn("term0", terms)
        await p.evaluate("() => { window.pending = searchBilibiliMusic('old'); }")
        await asyncio.wait_for(self.old_search.wait(), 3)
        await p.fill("#quickInput", "bvc")
        self.release_search.set()
        await p.evaluate("window.pending")
        self.assertEqual(await p.locator(".tr-title").all_text_contents(), ["C"])
        self.assertFalse(await p.is_visible("#searchFooter"))
        self.assertFalse(await p.evaluate("state.searchLoading"))

    async def test_old_search_cannot_replace_new_results(self):
        p = self.page
        await p.evaluate("() => { window.firstSearch = searchBilibiliMusic('old'); }")
        await asyncio.wait_for(self.old_search.wait(), 3)
        await p.evaluate("searchBilibiliMusic('new')")
        self.release_search.set()
        await p.evaluate("window.firstSearch")
        self.assertEqual(await p.inner_text(".rec-title"), "new")
        self.assertFalse(await p.evaluate("state.searchLoading"))

    async def test_favorite_paging_preserves_deselection(self):
        p = self.page
        await p.evaluate("""() => {
          document.getElementById('favImportModal').style.display = 'grid';
          return loadFavFolderItems(1, 'Test');
        }""")
        await p.locator(".fav-cb").first.uncheck()
        await p.click("#favLoadMoreBtn")
        await p.wait_for_function("document.querySelectorAll('.fav-cb').length === 3")
        self.assertEqual(await p.evaluate("[...document.querySelectorAll('.fav-cb:checked')].map(c => c.dataset.idx)"),
                         ["1", "2"])
        self.assertTrue(await p.evaluate("document.getElementById('favSelectAll').indeterminate"))
