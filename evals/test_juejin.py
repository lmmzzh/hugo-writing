"""Offline integration checks. Only synthetic data, no account or network."""
import io
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/hugo-writing/scripts"))
import juejin as j

URL = "https://images.example.org/pic.gif?x=1&y=2"
DRAFT = "https://juejin.cn/editor/drafts/new?v=2"


class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.pic = self.folder / "图 (1).gif"
        self.pic.write_bytes(self.animation())
        self.body = '![动图](<图 (1).gif> "示例")'.encode()

    @staticmethod
    def animation():
        # A two-frame GIF for decoder tests.
        gif = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(gif, "GIF", save_all=True, duration=100,
                                             append_images=[Image.new("RGB", (2, 2), "red")])
        return gif.getvalue()

    def test_byte_exact_preservation(self):
        (self.folder / "alias.gif").write_bytes(self.pic.read_bytes())
        untouched = b'`![sample](alias.gif)`\r\n\r\n```swift\r\n![sample](alias.gif)\r\n```\r\n'
        source = (untouched + self.body + b'\r\n\r\n![r][id]\r\n\r\n[id]: alias.gif\r\n'
                  b'\r\n| x |\r\n|---|\r\n| ![a](alias.gif) |\r\n\r\n![remote](https://example.org/1.png)\r\n')
        upload = Mock(return_value=URL)
        fetch = Mock(return_value=("GIF", 2, (2, 2)))
        assets, remote = j.inspect(source, self.folder)
        result = j.export(source, self.folder, assets, remote, upload, fetch)
        self.assertEqual(result, untouched + source[len(untouched):].replace(
            '<图 (1).gif>'.encode(), URL.encode()).replace(b"alias.gif", URL.encode()))
        upload.assert_called_once_with(self.pic)
        self.assertEqual(fetch.call_count, 2)

    def test_portrait_export_layout_round_trip(self):
        gif = self.folder / "phone.gif"
        Image.new("RGB", (550, 1140), "blue").save(
            gif, "GIF", save_all=True, duration=100,
            append_images=[Image.new("RGB", (550, 1140), "red")])
        original = gif.read_bytes()
        src = '![播放 & "回拖"](phone.gif "标题")\r\n\r\n![阅读][phone]\r\n\r\n[phone]: phone.gif\r\n'.encode()
        assets, remote = j.inspect(src, self.folder)
        draft = URL.replace("images.example.org", "p0-xtjj-private.juejin.cn")
        upload = Mock(return_value=draft)
        with patch.object(j, "check_draft_image", return_value=("WEBP", 2)):
            result = j.export(src, self.folder, assets, remote, upload, editor_links=True)
        self.assertEqual(result.count(b'<p align="center"><img '), 2)
        self.assertEqual(result.count(b'width="300"></p>'), 2)
        self.assertNotIn(b'height=', result)
        self.assertIn('alt="播放 &amp; &quot;回拖&quot;" title="标题"'.encode(), result)
        self.assertEqual(result.count(b'\r\n'), src.count(b'\r\n'))
        self.assertEqual(j.inspect(result, self.folder), ({}, {draft}))
        self.assertEqual(gif.read_bytes(), original)
        upload.assert_called_once_with(gif)

    def test_existing_animated_webp_and_small_gif(self):
        small = "https://example.org/small.gif"
        src = f'![first]({URL})\n\n![second]({small})'.encode()
        images = {URL: ("WEBP", 84, (550, 1140)), small: ("GIF", 4, (200, 400))}
        result = j.export(src, self.folder, {}, set(images), None, images.__getitem__)
        self.assertIn(b'width="300"', result)
        self.assertIn(b'width="200"', result)
        self.assertEqual(j.export(result, self.folder, {}, set(images), None, images.__getitem__), result)

    def test_keep_inline_code_tables_static_and_landscape(self):
        md = f'![demo]({URL})'
        source = (f'inline {md}\n\n`{md}`\n\n```\n{md}\n```\n\n'
                  f'| column |\n| --- |\n| {md} |\n\n[{md}](https://example.org)').encode()
        self.assertEqual(j.format_portraits(source, {URL: ("GIF", 3, (500, 900))}), source)
        for info in [("PNG", 1, (500, 900)), ("GIF", 1, (500, 900)), ("GIF", 2, (900, 500))]:
            self.assertEqual(j.format_portraits(md.encode(), {URL: info}), md.encode())

    def test_preflight(self):
        (self.folder / "bad.gif").write_text("GIF89a")
        (self.folder / "escape").symlink_to(self.folder.parent)
        for ref in ["bad.gif", "absent.gif", "../file", "escape/file", "data:image/gif;base64,x",
                    "file:///etc/file", "http://example.org", "broken file.gif", ""]:
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                j.inspect(f'![img]({ref})'.encode(), self.folder)
        with self.assertRaises(ValueError):
            j.inspect(b'<img src="a.gif">', self.folder)

    def test_changed_animation_and_offline(self):
        assets, remote = j.inspect(self.body, self.folder)
        for fetch in [Mock(return_value=("GIF", 1)), Mock(return_value=("WEBP", 2)),
                      Mock(side_effect=ValueError("offline"))]:
            with self.assertRaises(ValueError):
                j.export(self.body, self.folder, assets, remote, lambda path: URL, fetch)

    def test_draft_animation(self):
        url = "https://p0-xtjj-private.juejin.cn/fixture.gif"
        result = dict(type="image/webp", frames=2, size=[2, 2], duration=200)
        with patch.object(j, "draft_image", return_value=result):
            self.assertEqual(j.check_draft_image(self.pic, url), ("WEBP", 2))
            for invalid in [dict(frames=1), dict(duration=20), dict(size=[3, 2])]:
                with patch.object(j, "draft_image", return_value={**result, **invalid}):
                    with self.assertRaises(ValueError):
                        j.check_draft_image(self.pic, url)
            with self.assertRaises(ValueError):
                j.check_draft_image(self.pic, url + "?x-orig-expires=1")

    def test_no_overwrite(self):
        path = self.folder / "article.md"
        j.write_new(path, self.body)
        with self.assertRaises(FileExistsError):
            j.write_new(path, b"oops")
        self.assertEqual(path.read_bytes(), self.body)

    def test_local_only(self):
        path = self.folder / "original.md"
        path.write_bytes(self.body)
        with patch.object(sys, "argv", ["juejin.py", str(path)]), patch.object(j, "Editor") as browser:
            j.run()
            browser.assert_not_called()
        self.assertEqual(list(self.folder.glob("*.md")), [path])

    def test_editor_refuses_other_pages_and_existing_drafts(self):
        for origin, ready, index in [(DRAFT, False, 1), (DRAFT, True, -1),
                                     ("https://example.org/editor/drafts/new", True, 1)]:
            editor = j.Editor("page")
            editor.command = Mock(return_value={"origin": origin, "result": {
                "ready": ready, "links": [], "index": index}})
            with self.assertRaises(RuntimeError):
                editor.upload(self.pic)
            self.assertEqual(editor.command.call_count, 1)

    def test_bytemd_uses_the_toolbar_and_pins_the_draft(self):
        editor = j.Editor("page")
        editor.command = Mock(side_effect=[
            {"origin": DRAFT, "result": {"ready": True, "links": [], "toolbar": "5", "index": -1}},
            {}, {"origin": DRAFT, "result": {"links": [URL]}}])
        with patch("juejin_editor.time.sleep"):
            self.assertEqual(editor.upload(self.pic), URL)
        flags = editor.command.call_args_list[1].args
        self.assertEqual(flags[flags.index("--expect-url") + 1], DRAFT)
        self.assertEqual(flags[flags.index("--selector") + 1],
                         '.bytemd-toolbar-left .bytemd-toolbar-icon[bytemd-tippy-path="5"]')

    def test_poll_one_link_and_stop_on_ambiguous_response(self):
        for links in [[URL], [URL, URL + "2"]]:
            editor = j.Editor("page")
            editor.command = Mock(side_effect=[
                {"origin": DRAFT, "result": {"ready": True, "links": [], "index": 1}},
                {"result": "true"}, {}, {"origin": DRAFT, "result": {"links": links}}])
            with patch("juejin_editor.time.sleep"):
                if len(links) == 1:
                    self.assertEqual(editor.upload(self.pic), URL)
                else:
                    with self.assertRaises(RuntimeError):
                        editor.upload(self.pic)
            self.assertEqual([a.args[0] for a in editor.command.call_args_list].count("upload"), 1)


if __name__ == "__main__":
    unittest.main()
