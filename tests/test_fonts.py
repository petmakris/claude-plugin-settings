import re
import urllib.error
import urllib.request
from importlib import resources

from . import test_core

FONTS = resources.files("claude_plugin_settings").joinpath("static", "fonts")


class FontTest(test_core.ServerTest):
    # A-16: the page loads its two fonts from the package, never from Google or another site
    def test_page_calls_no_other_site_and_fonts_are_served(self):
        with urllib.request.urlopen(self.base + "/") as r:
            html = r.read().decode()
        outside = [u for u in re.findall(r"""(?:href|src)=["']?(https?://[^"' >]+)""", html)]
        self.assertEqual(outside, [], "the page loads a file from another site")
        self.assertNotIn("fonts.googleapis.com", html)
        self.assertIn('href="/fonts/fonts.css"', html)
        with urllib.request.urlopen(self.base + "/fonts/fonts.css") as r:
            self.assertIn("text/css", r.headers["Content-Type"])
            css = r.read().decode()
        families = set(re.findall(r"font-family:'([^']+)'", css))
        self.assertEqual(families, {"Inter", "JetBrains Mono"})
        urls = re.findall(r"url\(([^)]+)\)", css)
        self.assertTrue(urls)
        for url in urls:
            self.assertTrue(url.startswith("/fonts/"), url)
            with urllib.request.urlopen(self.base + url) as r:
                self.assertEqual(r.headers["Content-Type"], "font/woff2")
                self.assertEqual(r.read(4), b"wOF2", url)
        for bad in ("/fonts/../server.py", "/fonts/OFL-Inter.txt", "/fonts/missing.woff2"):
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(self.base + bad)

    def test_font_license_is_in_the_package(self):
        for name in ("OFL-Inter.txt", "OFL-JetBrainsMono.txt"):
            self.assertIn("SIL Open Font License, Version 1.1", FONTS.joinpath(name).read_text())
