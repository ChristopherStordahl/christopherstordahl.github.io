import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "sync-substack.py"
SPEC = importlib.util.spec_from_file_location("sync_substack", SCRIPT)
sync = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)

HOST = "https://christopherstordahl.substack.com"
SITE = "<main>\n  <!-- SUBSTACK_POSTS_START -->\n  Previous writing\n  <!-- SUBSTACK_POSTS_END -->\n</main>\n"


def item(title, slug, date, description="An essay.", url=None):
    return (
        f"<item><title><![CDATA[{title}]]></title>"
        f"<link>{url or HOST + '/p/' + slug}</link><pubDate>{date}</pubDate>"
        f"<description><![CDATA[{description}]]></description></item>"
    )


def feed(*items):
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


class FeedTests(unittest.TestCase):
    def test_real_post_metadata_renders_without_copying_article_body(self):
        data = (ROOT / "tests" / "fixtures" / "substack-feed.xml").read_bytes()
        cards = sync.render_posts(sync.parse_posts(data))
        self.assertIn("The Pain Between Us", cards)
        self.assertIn('datetime="2026-11-23">23 November 2026</time>', cards)
        self.assertIn("On chronic illness, shared understanding, and the intimacy of disability", cards)
        self.assertIn(HOST + "/p/the-pain-between-us", cards)
        self.assertNotIn("Article body should not appear", cards)

    def test_only_latest_three_unique_posts_are_selected(self):
        dates = [f"{day:02d} Nov 2026 12:00:00 +0000" for day in range(20, 26)]
        data = feed(
            *[item(f"Post {i}", f"post-{i}", date) for i, date in enumerate(dates)],
            item("An older duplicate", "post-5", "01 Nov 2026 12:00:00 +0000"),
            item("Missing a date", "undated", "not a date"),
        )
        posts = sync.parse_posts(data)
        self.assertEqual([post.title for post in posts], ["Post 5", "Post 4", "Post 3"])

    def test_hostile_markup_and_links_cannot_enter_cards(self):
        bad_urls = [
            "javascript:alert(1)",
            "http://christopherstordahl.substack.com/p/not-https",
            "https://christopherstordahl.substack.com.evil.example/p/spoof",
            "https://evil.example/p/external",
            "https://password@christopherstordahl.substack.com/p/credentials",
            HOST + "/subscribe",
            HOST + '/p/quote%22onclick%3Dalert',
        ]
        data = feed(
            item("<b>Care &amp; context</b>", "care", "23 Nov 2026 12:00:00 +0000",
                 '<script>never execute</script><p>Things <em>matter</em> &amp; more.</p><img src=x onerror=alert(1)>',
                 HOST + "/p/care?utm_source=rss#comments"),
            *[item("Bad link", "bad", "24 Nov 2026 12:00:00 +0000", url=url) for url in bad_urls],
        )
        posts = sync.parse_posts(data)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].url, HOST + "/p/care")
        cards = sync.render_posts(posts)
        self.assertIn("Care &amp; context", cards)
        self.assertIn("Things matter &amp; more.", cards)
        for forbidden in ("<script", "<img", "onerror", "never execute", "utm_source"):
            self.assertNotIn(forbidden, cards)

    def test_long_excerpt_is_limited_and_not_html(self):
        posts = sync.parse_posts(feed(item(
            "Long essay", "long-essay", "23 Nov 2026 12:00:00 +0000", "<p>" + "A long sentence. " * 40 + "</p>"
        )))
        self.assertLessEqual(len(posts[0].description), 220)
        self.assertTrue(posts[0].description.endswith("…"))
        self.assertNotIn("<p>", posts[0].description)

    def test_bad_feeds_do_not_replace_existing_site(self):
        invalid_feeds = [
            b"<html>Service unavailable</html>",
            b"<rss><channel><item>",
            b"<rss><channel/></rss>",
            b'<!DOCTYPE rss [<!ENTITY test "expanded">]><rss><channel/></rss>',
            feed(item("External", "x", "23 Nov 2026 12:00:00 +0000", url="https://other.example/p/x")),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index.html"
            path.write_text(SITE)
            for data in invalid_feeds:
                with self.subTest(data=data):
                    with self.assertRaises(sync.FeedError):
                        sync.update_site(path, data)
                    self.assertEqual(path.read_text(), SITE)

    def test_invalid_markers_do_not_damage_surrounding_html(self):
        data = feed(item("Valid", "valid", "23 Nov 2026 12:00:00 +0000"))
        bad_sites = [SITE.replace(sync.END, ""), SITE + sync.START, SITE.replace(sync.START, sync.END).replace("Previous writing", sync.START)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index.html"
            for text in bad_sites:
                path.write_text(text)
                with self.assertRaises(sync.FeedError):
                    sync.update_site(path, data)
                self.assertEqual(path.read_text(), text)

    def test_update_is_idempotent_and_preserves_surrounding_content(self):
        data = feed(item("Valid", "valid", "23 Nov 2026 12:00:00 +0000"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index.html"
            path.write_text(SITE)
            self.assertEqual(sync.update_site(path, data), (True, 1))
            after = path.read_text()
            stamp = path.stat().st_mtime_ns
            self.assertTrue(after.startswith("<main>\n  " + sync.START))
            self.assertTrue(after.endswith(sync.END + "\n</main>\n"))
            self.assertEqual(sync.update_site(path, data), (False, 1))
            self.assertEqual(path.stat().st_mtime_ns, stamp)
            self.assertEqual(path.read_text(), after)

    def test_network_failure_returns_failure_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index.html"
            path.write_text(SITE)
            with patch.object(sync, "fetch_feed", side_effect=URLError("RSS unavailable")):
                self.assertEqual(sync.main(["--site", str(path)]), 1)
            self.assertEqual(path.read_text(), SITE)

    def test_cli_invalid_feed_reports_failure_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index.html"
            source = Path(directory) / "bad.xml"
            path.write_text(SITE)
            source.write_text("Not RSS")
            result = subprocess.run([sys.executable, str(SCRIPT), "--site", str(path), "--feed-file", str(source)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Substack update failed", result.stderr)
            self.assertEqual(path.read_text(), SITE)



if __name__ == "__main__":
    unittest.main()
