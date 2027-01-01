"""Import #inline and #page posts into the Jekyll news collection."""

import html
import json
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


# @sabertoaster.bsky.social, independent of future handle changes.
AUTHOR = "did:plc:7i3e3noy3iq2hj3vt2veuotg"
FEED = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
VIETNAM = timezone(timedelta(hours=7))
CUTOFF = datetime(2027, 1, 1, tzinfo=VIETNAM)
LEDGER = Path("bin/bluesky-archive.txt")
IMAGE_ROOT = Path("assets/img/news/bluesky")
HASHTAG = re.compile(r"(?<![\w#])#(\w+)\b")
URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
POST_URI = re.compile(r"at://(did:[a-z0-9]+:[a-zA-Z0-9.:%_-]+)/app\.bsky\.feed\.post/([a-zA-Z0-9_-]+)")


def fetch(url, limit):
    request = Request(url, headers={"User-Agent": "sabertoaster.github.io/news-archive"})
    with urlopen(request, timeout=30) as response:
        data = response.read(limit + 1)
        if not data or len(data) > limit:
            raise ValueError("Empty or oversized Bluesky response")
        return data, response.headers.get_content_type()


def author_feed():
    params = {"actor": AUTHOR, "limit": 100, "filter": "posts_no_replies"}
    cursors = set()
    while True:
        data, _ = fetch(f"{FEED}?{urlencode(params)}", 16 * 1024 * 1024)
        page = json.loads(data)
        yield from page["feed"]
        cursor = page.get("cursor")
        if not cursor:
            return
        if cursor in cursors:
            raise ValueError("Repeated Bluesky feed cursor")
        cursors.add(cursor)
        params["cursor"] = cursor


def safe_text(value):
    # Liquid runs before Markdown, even inside HTML tags.
    return html.escape(value).replace("{", "&#123;").replace("}", "&#125;")


def link(label, url):
    parts = urlsplit(url)
    if parts.scheme in ("http", "https") and parts.hostname:
        return f'<a href="{safe_text(url)}">{safe_text(label)}</a>'
    return safe_text(label)


def post_url(uri):
    match = POST_URI.fullmatch(uri)
    if match:
        return f"https://bsky.app/profile/{match[1]}/post/{match[2]}"


def parse_text(record):
    text = record["text"]
    encoded = text.encode("utf-8")
    spans = {}
    for facet in record.get("facets", []):
        index = facet["index"]
        start, end = index["byteStart"], index["byteEnd"]
        if not 0 <= start < end <= len(encoded):
            raise ValueError("Invalid Bluesky facet")
        label = encoded[start:end].decode("utf-8")
        for feature in facet["features"]:
            kind = feature["$type"]
            if kind == "app.bsky.richtext.facet#link":
                spans[start] = (end, link(label, feature["uri"]), None)
            elif kind == "app.bsky.richtext.facet#tag" and label.startswith("#"):
                spans[start] = (end, "", label[1:])

    # Older clients may omit facets. Never interpret a URL fragment as a tag.
    for pattern in (URL, HASHTAG):
        for match in pattern.finditer(text):
            start = len(text[:match.start()].encode("utf-8"))
            end = start + len(match[0].encode("utf-8"))
            if any(start < stop and pos < end for pos, (stop, _, _) in spans.items()):
                continue
            if pattern is URL:
                url = match[0].rstrip(".,!?;:")
                spans[start] = (start + len(url.encode("utf-8")), link(url, url), None)
            else:
                spans[start] = (end, "", match[1])

    tags = {tag.casefold() for _, _, tag in spans.values() if tag}
    if not tags.intersection({"inline", "page"}):
        return None

    parts = []
    offset = 0
    first_line = text.partition("\n")[0]
    heading = re.fullmatch(r"#\s+(.+)", first_line.strip())
    title = None
    if "page" in tags and heading:
        title = heading[1].strip()
        offset = len(first_line.encode("utf-8"))
    for start, (end, replacement, tag) in sorted(spans.items()):
        if end <= offset and title is not None:
            if tag:
                title = title.replace(encoded[start:end].decode("utf-8"), "").strip()
            continue
        if start < offset:
            raise ValueError("Overlapping Bluesky facets")
        parts.extend((safe_text(encoded[offset:start].decode("utf-8")), replacement))
        offset = end
    parts.append(safe_text(encoded[offset:].decode("utf-8")))
    lines = [line.strip() for line in "".join(parts).splitlines()]
    body = "\n".join(lines).strip()
    if "page" in tags and not title:
        # A page without a heading still needs a readable link on /news/.
        first_line = body.partition("\n")[0]
        title = html.unescape(re.sub(r"<[^>]+>", "", first_line)) or "Bluesky post"
    paragraphs = []
    for part in re.split(r"\n{2,}", body):
        if part:
            paragraph = part.replace("\n", "<br>")
            paragraphs.append(f"<p>{paragraph}</p>")
    return title, sorted(tags - {"inline", "page"}), paragraphs


def download_images(embed, destination, stage):
    images = []
    for number, image in enumerate(embed.get("images", []), 1):
        url = image["fullsize"]
        if urlsplit(url).scheme != "https" or urlsplit(url).netloc != "cdn.bsky.app":
            raise ValueError("Unexpected Bluesky image host")
        data, mime = fetch(url, 10 * 1024 * 1024)
        if mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff"):
            extension = "jpg"
        elif mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = "png"
        elif mime == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            extension = "webp"
        else:
            raise ValueError(f"Invalid or unsupported Bluesky image: {mime}")
        path = destination / f"{number}.{extension}"
        (stage / path).parent.mkdir(parents=True, exist_ok=True)
        (stage / path).write_bytes(data)
        images.append({"path": "/" + path.as_posix(), "alt": image.get("alt", "")})
    return images


def stage_post(post, stage, root):
    record = post["record"]
    if post["author"]["did"] != AUTHOR or "reply" in record or record.get("$type") != "app.bsky.feed.post":
        return None
    date = datetime.fromisoformat(record["createdAt"])
    if date.tzinfo is None:
        raise ValueError("Bluesky post date has no timezone")
    date = date.astimezone(VIETNAM)
    if date < CUTOFF:
        return None
    parsed = parse_text(record)
    if parsed is None:
        return None
    title, tags, paragraphs = parsed
    uri = post["uri"]
    match = POST_URI.fullmatch(uri)
    if not match or match[1] != AUTHOR:
        raise ValueError("Invalid Bluesky post URI")
    key = match[2]
    path = Path("_news") / date.strftime("%Y/%m") / f"bluesky-{key}.md"
    if (root / path).exists():
        return None

    embed = post.get("embed", {})
    quoted = embed.get("record", {})
    if embed.get("$type") == "app.bsky.embed.recordWithMedia#view":
        quoted = quoted.get("record", {})
        embed = embed["media"]
    quote_url = post_url(quoted.get("uri", ""))
    if quote_url:
        paragraphs.append(f"<p>{link('Quoted post', quote_url)}</p>")
    external = embed.get("external")
    if external and safe_text(external["uri"]) not in "".join(paragraphs):
        paragraphs.append(f"<p>{link(external.get('title') or external['uri'], external['uri'])}</p>")
    images = download_images(embed, IMAGE_ROOT / key, stage)
    metadata = {
        "kind": "microblog",
        "layout": "post" if title else None,
        "inline": not title,
        "related_posts": False,
        "news_day": date.date().isoformat(),
        "bluesky_uri": uri,
        "bluesky_url": post_url(uri),
        "tags": tags,
        "images": images,
        "title": title or "",
    }
    header = ["---", f"date: {date.isoformat(sep=' ')}"]
    for name, value in metadata.items():
        # JSON strings are valid YAML scalars. Escape Liquid delimiters in front matter.
        encoded = json.dumps(value, ensure_ascii=False).replace("{{", "\\u007b{").replace("{%", "\\u007b%")
        header.append(f"{name}: {encoded}")
    content = "\n".join([*header, "---", "", *paragraphs, ""])
    (stage / path).parent.mkdir(parents=True, exist_ok=True)
    (stage / path).write_text(content, encoding="utf-8")
    return path


def sync(root, feed):
    ledger = root / LEDGER
    previous = ledger.read_text(encoding="utf-8")
    seen = set(previous.splitlines())
    imported = []
    with tempfile.TemporaryDirectory(dir=root) as temp:
        stage = Path(temp)
        for entry in feed:
            post = entry["post"]
            uri = post["uri"]
            reason = entry.get("reason", {}).get("$type")
            if reason == "app.bsky.feed.defs#reasonRepost" or entry.get("reply") or uri in seen:
                continue
            if stage_post(post, stage, root):
                seen.add(uri)
                imported.append(uri)
        if not imported:
            return 0

        new_ledger = stage / LEDGER.name
        new_ledger.write_text(previous.rstrip() + "\n" + "\n".join(imported) + "\n", encoding="utf-8")
        created = []
        try:
            for source in sorted(stage.rglob("*")):
                if not source.is_file() or source == new_ledger:
                    continue
                target = root / source.relative_to(stage)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as output, source.open("rb") as input_file:
                    created.append(target)
                    shutil.copyfileobj(input_file, output)
            new_ledger.replace(ledger)
        except OSError:
            for target in created:
                target.unlink()
            raise
    return len(imported)


if __name__ == "__main__":
    count = sync(Path(__file__).resolve().parents[1], author_feed())
    print(f"Imported {count} Bluesky posts.")
