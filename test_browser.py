"""Optional UI regression tests. Install playwright and use Edge or Playwright Chromium."""
import asyncio
import unittest
import wave
from pathlib import Path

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
        with wave.open(str(media), "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", ""))
            f.writeframes(bytes(30 * 8000 * 2))

        async def stream(request):
            if not s.store.get_track(request.match_info["id"]):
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

    async def start_track(self, index):
        await self.page.locator(".track-row").nth(index).click()
        await self.page.wait_for_function("!audio.paused && audio.readyState >= 2 && !audio.seeking")

    async def delete(self, title):
        p = self.page
        await p.locator(".tr-title", has_text=title).click(button="right")
        await p.locator('#ctxMenu [data-cmd="delete"]').click()
        await p.wait_for_function("id => !state.tracks.some(t => t.id === id)", arg=title)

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
