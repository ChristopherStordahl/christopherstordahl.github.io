#!/usr/bin/env python3
"""Refresh the portfolio's writing cards from the public Chris-isms RSS feed."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
import os
import re
import sys
import tempfile
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET


PUBLICATION_HOST = "christopherstordahl.substack.com"
FEED_URL = f"https://{PUBLICATION_HOST}/feed"
START = "<!-- SUBSTACK_POSTS_START -->"
END = "<!-- SUBSTACK_POSTS_END -->"
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_EXCERPT = 220
MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


class FeedError(ValueError):
    pass


class PlainText(HTMLParser):
    """Keep readable text while discarding HTML and non-content elements."""

    hidden_tags = {"script", "style", "template", "noscript"}
    block_tags = {"p", "div", "br", "li", "section", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden_tags:
            self.hidden_depth += 1
        elif tag in self.block_tags and not self.hidden_depth:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self.hidden_tags and self.hidden_depth:
            self.hidden_depth -= 1
        elif tag in self.block_tags and not self.hidden_depth:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden_depth:
            self.parts.append(data)


def plain_text(value):
    parser = PlainText()
    parser.feed(value or "")
    parser.close()
    return re.sub(r"\s+", " ", "".join(parser.parts)).strip()


def excerpt(value):
    text = plain_text(value)
    if len(text) <= MAX_EXCERPT:
        return text
    short = text[:MAX_EXCERPT - 1]
    if " " in short:
        short = short.rsplit(" ", 1)[0]
    return short.rstrip(".,;:") + "…"


def post_url(value):
    value = (value or "").strip()
    if any(ord(character) < 32 for character in value):
        return None
    try:
        parts = urlsplit(value)
        valid = (
            parts.scheme == "https"
            and parts.hostname == PUBLICATION_HOST
            and parts.username is None
            and parts.password is None
            and parts.port in (None, 443)
            and re.fullmatch(r"/p/[A-Za-z0-9][A-Za-z0-9_-]*/?", parts.path)
        )
    except ValueError:
        return None
    if not valid:
        return None
    return urlunsplit(("https", PUBLICATION_HOST, parts.path.rstrip("/"), "", ""))


@dataclass(frozen=True)
class Post:
    title: str
    url: str
    published: datetime
    description: str


def parse_posts(data):
    if len(data) > MAX_FEED_BYTES:
        raise FeedError("The RSS feed is larger than expected.")
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.IGNORECASE):
        raise FeedError("The RSS feed contains an unsupported document declaration.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise FeedError("The RSS response is not valid XML.") from error
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise FeedError("The response is not an RSS publication feed.")

    posts = {}
    for item in channel.findall("item"):
        title = plain_text(item.findtext("title"))
        url = post_url(item.findtext("link"))
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            published = published.astimezone(timezone.utc)
        except (ValueError, TypeError, IndexError, OverflowError):
            continue
        if not title or not url:
            continue
        post = Post(title, url, published, excerpt(item.findtext("description")))
        if url not in posts or published > posts[url].published:
            posts[url] = post

    if not posts:
        raise FeedError("The RSS feed has no valid public post entries; existing cards were kept.")
    return sorted(posts.values(), key=lambda post: (post.published, post.url), reverse=True)[:3]


def render_posts(posts, indent=""):
    cards = []
    for post in posts:
        date = post.published.date()
        date_label = f"{date.day} {MONTHS[date.month - 1]} {date.year}"
        url = escape(post.url, quote=True)
        lines = [
            '<article class="newsletter-post">',
            f'  <p class="newsletter-date"><time datetime="{date.isoformat()}">{date_label}</time></p>',
            f'  <h3><a href="{url}" target="_blank" rel="noopener">{escape(post.title)}</a></h3>',
        ]
        if post.description:
            lines.append(f'  <p class="newsletter-excerpt">{escape(post.description)}</p>')
        lines.extend([
            f'  <a class="text-link newsletter-read" href="{url}" target="_blank" rel="noopener">Read essay</a>',
            "</article>",
        ])
        cards.append("\n".join(indent + line for line in lines))
    return "\n".join(cards)


def replace_cards(site, posts):
    if site.count(START) != 1 or site.count(END) != 1:
        raise FeedError("The writing section must contain exactly one pair of RSS markers.")
    start = site.index(START)
    end = site.index(END)
    if end < start:
        raise FeedError("The writing section's RSS markers are out of order.")
    line_start = site.rfind("\n", 0, start) + 1
    indent = site[line_start:start]
    if indent.strip():
        raise FeedError("The RSS start marker must be on its own line.")
    return (
        site[:start + len(START)] + "\n"
        + render_posts(posts, indent + "  ") + "\n" + indent
        + site[end:]
    )


def fetch_feed():
    request = Request(FEED_URL, headers={
        "Accept": "application/rss+xml, application/xml;q=0.9",
        "User-Agent": "ChristopherStordahlPortfolio/1.0 (+https://christopherstordahl.github.io/)",
    })
    with urlopen(request, timeout=30) as response:
        final_url = urlsplit(response.geturl())
        if final_url.scheme != "https" or final_url.hostname != PUBLICATION_HOST:
            raise FeedError("The RSS request redirected outside the publication.")
        return response.read(MAX_FEED_BYTES + 1)


def update_site(path, data):
    posts = parse_posts(data)
    before = path.read_text(encoding="utf-8")
    after = replace_cards(before, posts)
    if after == before:
        return False, len(posts)

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=f".{path.name}.", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(after)
        temporary.chmod(path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True, len(posts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, default=Path("index.html"))
    parser.add_argument("--feed-file", type=Path, help="Read an RSS file instead of downloading it.")
    args = parser.parse_args(argv)
    try:
        data = args.feed_file.read_bytes() if args.feed_file else fetch_feed()
        changed, count = update_site(args.site, data)
    except (FeedError, OSError, URLError) as error:
        print(f"Substack update failed: {error}", file=sys.stderr)
        return 1
    if changed:
        print(f"Updated the writing section with {count} {'post' if count == 1 else 'posts'}.")
    else:
        print(f"Writing is already up to date ({count} {'post' if count == 1 else 'posts'}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
