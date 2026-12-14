"""
Import highlights from Readwise (including Readwise Reader) into Karakeep.

The documents themselves have to be in Karakeep already, for example through
Karakeep's own "Readwise Reader" import. This script adds the highlights, and
optionally fills pages Karakeep couldn't crawl with Reader's own copy.
See README.md for usage.
"""

import csv
import json
import os
import pickle
import re
import time
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import fire
import markdown
import requests
from bs4 import BeautifulSoup
from karakeep_python_api import KarakeepAPI
from rapidfuzz import fuzz, process
from tqdm import tqdm

VERSION: str = "1.0.0"

READWISE_EXPORT_URL = "https://readwise.io/api/v2/export/"
# Retries per page for server and connection errors, not for rate limits
MAX_RETRIES = 5

# Same as HIGHLIGHT_CONTEXT_LENGTH in Karakeep's
# packages/shared/utils/highlight-anchoring.ts
CONTEXT_LENGTH = 32

# Readwise has six colors, Karakeep four
COLOR_MAP = {
    "yellow": "yellow",
    "blue": "blue",
    "green": "green",
    "pink": "red",
    "orange": "red",
    "purple": "blue",
}

# Shorter quotes score too high against unrelated text to match them fuzzily
MIN_FUZZY_LENGTH = 20

# Readwise categories that never have a web page to anchor highlights in
NON_WEB_CATEGORIES = {"books", "podcasts"}

TRACKING_PARAMS = re.compile(
    r"^(utm_.*|fbclid|gclid|mc_cid|mc_eid|ref_src|ref_url)$", re.IGNORECASE
)
DIGITS = re.compile(r"\d+")
WHITESPACE = re.compile(r"[\s\ufeff]")
WHITESPACE_RUN = re.compile(r"[\s\ufeff]+")

# BookmarkIndex.find's reasons when nothing in Karakeep looks like the document
NO_MATCH = "no matching bookmark"
NO_URL_OR_TITLE = "no URL or title"

# Reader's address for an email forwarded to it
FORWARDED_EMAIL = re.compile(r"^mailto:reader-forwarded-email/(\w+)$", re.IGNORECASE)

# Reader names its exported documents "<title> (<document id>).html"
READER_FILE_ID = re.compile(r"\(([0-9a-z]{26})\)\.html$")
READER_PDF_ID = re.compile(r"\(([0-9a-z]{26})\)\.pdf$")
POLL_INTERVAL = 5
# report detail of a Reader copy that Karakeep couldn't crawl
COPY_CRAWL_FAILED = "crawling Reader's copy ended with"
# MAX_BOOKMARK_TITLE_LENGTH in Karakeep's packages/shared/types/bookmarks.ts
MAX_TITLE_LENGTH = 1000


def retry_after_seconds(value: Optional[str]) -> float:
    """Retry-After can also be a date, wait a minute then."""
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        return 60.0


def fetch_readwise_export(token: str, updated_after: Optional[str] = None) -> list:
    """Fetch every document with its highlights from Readwise's export API."""
    session = requests.Session()
    session.headers["Authorization"] = f"Token {token}"
    books: list = []
    cursor = None
    failures = 0
    with tqdm(desc="Fetching Readwise export", unit="page") as pbar:
        while True:
            params = {}
            if cursor:
                params["pageCursor"] = cursor
            if updated_after:
                params["updatedAfter"] = updated_after
            try:
                resp = session.get(READWISE_EXPORT_URL, params=params, timeout=60)
            except (requests.ConnectionError, requests.Timeout) as e:
                failures += 1
                if failures > MAX_RETRIES:
                    raise
                tqdm.write(f"Readwise request failed ({e}), retrying")
                time.sleep(2**failures)
                continue
            if resp.status_code == 429:
                wait = retry_after_seconds(resp.headers.get("Retry-After"))
                tqdm.write(f"Rate limited by Readwise, waiting {wait}s")
                time.sleep(wait)
                continue
            if resp.status_code >= 500 and failures < MAX_RETRIES:
                failures += 1
                tqdm.write(f"Readwise returned {resp.status_code}, retrying")
                time.sleep(2**failures)
                continue
            resp.raise_for_status()
            failures = 0
            data = resp.json()
            books.extend(data["results"])
            pbar.update(1)
            cursor = data.get("nextPageCursor")
            if not cursor:
                break
    return books


def load_readwise_books(
    export_path: str, updated_after: Optional[str], refresh: bool
) -> list:
    """
    Load the Readwise export from export_path, or fetch it when the file
    doesn't exist yet (or refresh is set) and store it there.
    """
    path = Path(export_path)
    if path.exists() and not refresh:
        print(f"Using the Readwise export in {path}")
        return json.loads(path.read_text(encoding="utf-8"))

    token = os.environ.get("READWISE_TOKEN")
    if not token:
        raise SystemExit(
            "Set READWISE_TOKEN (get one at https://readwise.io/access_token) "
            f"or put an existing export at {path}"
        )
    books = fetch_readwise_export(token, updated_after)
    # a partial export must not replace the full one that later runs reuse
    if not updated_after:
        path.write_text(
            json.dumps(books, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    return books


def load_bookmarks_from_karakeep(karakeep: KarakeepAPI, cache_path: str) -> list:
    """
    Fetch all bookmarks without their content, cached in cache_path. Only the
    matched ones need the page, get_html_content loads it.
    """
    path = Path(cache_path)
    if path.exists():
        with path.open("rb") as f:
            return pickle.load(f)

    n = karakeep.get_current_user_stats()["numBookmarks"]
    all_bm: list = []
    cursor = None
    with tqdm(total=n, desc="Fetching Karakeep bookmarks") as pbar:
        while True:
            # 100 is the maximum the API allows per page
            page = karakeep.get_all_bookmarks(
                include_content=False, limit=100, cursor=cursor
            )
            all_bm.extend(page.bookmarks)
            pbar.update(len(page.bookmarks))
            cursor = page.nextCursor
            if not cursor:
                break
    if len(all_bm) != n:
        print(f"Warning: expected {n} bookmarks but got {len(all_bm)}")

    with path.open("wb") as f:
        pickle.dump(all_bm, f)
    return all_bm


def normalize_url(url: Optional[str]) -> Optional[str]:
    """
    Reduce a URL to a form that survives the usual differences between two
    services: http vs https, www., trailing slash, fragment, tracking params.
    """
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    host = parts.netloc.lower().removeprefix("www.")
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not TRACKING_PARAMS.match(k)
        )
    )
    # single-page apps route with the fragment (#/post/1, #!/post/1)
    fragment = parts.fragment if parts.fragment.startswith(("/", "!")) else ""
    return urlunsplit(("", host, parts.path.rstrip("/"), query, fragment))


def web_url(url: Optional[str]) -> Optional[str]:
    """
    A forwarded email has no web address, but Karakeep only takes http and
    https. The reserved .invalid domain never resolves, and Karakeep never
    fetches the URL of a bookmark created from an uploaded copy.
    """
    m = FORWARDED_EMAIL.match((url or "").strip())
    return f"https://reader-forwarded-email.invalid/{m.group(1)}" if m else url


def is_reader_upload(url: Optional[str]) -> bool:
    """A file uploaded to Reader, which only Readwise can serve."""
    return "readwise.io/reader/document_raw_content/" in (url or "")


def url_host(normalized_url: str) -> str:
    return urlsplit("http:" + normalized_url).hostname or ""


def readwise_book_urls(book: dict) -> list:
    """Normalized URLs of a Readwise document, without links back to Readwise."""
    urls = []
    for key in ("source_url", "unique_url"):
        url = web_url(book.get(key))
        if not url:
            continue
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            continue
        if host == "readwise.io" or host.endswith(".readwise.io"):
            continue
        normalized = normalize_url(url)
        if normalized and normalized not in urls:
            urls.append(normalized)
    return urls


def has_content(bookmark) -> bool:
    content = bookmark.content
    return bool(
        getattr(content, "htmlContent", None)
        or getattr(content, "contentAssetId", None)
        or getattr(content, "crawlStatus", None) == "success"
    )


class BookmarkIndex:
    """Looks up the Karakeep bookmark of a Readwise document."""

    def __init__(self, bookmarks: list):
        self.by_url: dict = {}
        self.titles: list = []
        self.hosts: dict = {}
        for bm in bookmarks:
            content = bm.content
            for url in (
                getattr(content, "url", None),
                getattr(content, "sourceUrl", None),
            ):
                normalized = normalize_url(url)
                if normalized:
                    self.hosts.setdefault(bm.id, set()).add(url_host(normalized))
                # of several copies of a page, take one Karakeep could crawl
                if normalized and (
                    normalized not in self.by_url
                    or (has_content(bm) and not has_content(self.by_url[normalized]))
                ):
                    self.by_url[normalized] = bm
            for title in {bm.title, getattr(content, "title", None)}:
                if title and title.strip():
                    self.titles.append((title.strip().lower(), bm))
        self.title_strings = [title for title, _ in self.titles]

    def find(self, book: dict, title_threshold: float):
        """Return (bookmark, how it matched) or (None, why it didn't)."""
        urls = readwise_book_urls(book)
        for url in urls:
            if url in self.by_url:
                return self.by_url[url], "url"

        # a title alone is too weak to cross sites ("Introduction", "Release notes")
        book_hosts = {url_host(url) for url in urls}

        def same_site(bm) -> bool:
            bm_hosts = self.hosts.get(bm.id)
            return not book_hosts or not bm_hosts or bool(book_hosts & bm_hosts)

        wanted = {
            t.strip().lower()
            for t in (book.get("readable_title"), book.get("title"))
            if t and t.strip()
        }
        if not wanted:
            return None, NO_URL_OR_TITLE

        exact = {bm.id: bm for title, bm in self.titles if title in wanted}
        if exact and not any(same_site(bm) for bm in exact.values()):
            return None, "title matches a bookmark on another site"
        exact = {id_: bm for id_, bm in exact.items() if same_site(bm)}
        if len(exact) == 1:
            return next(iter(exact.values())), "title"
        if len(exact) > 1:
            return None, "title matches several bookmarks"

        matches: dict = {}
        for w in wanted:
            for title, score, i in process.extract(
                w,
                self.title_strings,
                scorer=fuzz.ratio,
                score_cutoff=title_threshold * 100,
                limit=None,
            ):
                # "Issue 523" and "Issue 524" are close, but different documents
                if DIGITS.findall(title) != DIGITS.findall(w):
                    continue
                bm = self.titles[i][1]
                if not same_site(bm):
                    continue
                matches[bm.id] = max(score, matches.get(bm.id, (0, None))[0]), bm
        if len(matches) > 1:
            return None, "title is close to several bookmarks"
        if matches:
            score, bm = next(iter(matches.values()))
            return bm, f"fuzzy title ({score / 100:.2f})"
        return None, NO_MATCH


@dataclass
class NormalizedText:
    """Text with whitespace runs collapsed, mapped back to the raw text."""

    text: str
    # map[i] is the raw index of normalized character i
    map: list


def normalize_with_map(raw: str) -> NormalizedText:
    """Python port of normalizeWithMap in Karakeep's highlight-anchoring.ts."""
    chars: list = []
    mapping: list = []
    in_whitespace = False
    for i, ch in enumerate(raw):
        if WHITESPACE.match(ch):
            if not in_whitespace:
                chars.append(" ")
                mapping.append(i)
                in_whitespace = True
            continue
        in_whitespace = False
        chars.append(ch)
        mapping.append(i)
    mapping.append(len(raw))
    return NormalizedText("".join(chars), mapping)


def normalize(text: str) -> str:
    return WHITESPACE_RUN.sub(" ", text)


def html_to_reader_text(html: str) -> str:
    """
    The text Karakeep's reader computes offsets against: all text nodes of
    the rendered htmlContent, concatenated.
    """
    return BeautifulSoup(html, "html.parser").get_text()


def readwise_text_to_plain(text: str) -> str:
    """Readwise keeps links and images in highlights as Markdown."""
    return BeautifulSoup(markdown.markdown(text), "html.parser").get_text()


@dataclass
class Location:
    # [start, end) in the normalized text
    start: int
    end: int
    method: str
    score: float


def earliest_fuzzy_match(
    quote: str, text: str, offset: int, min_score: float
) -> Optional[tuple]:
    """(start, end, score) of the first best fuzzy match in text[offset:]."""
    if len(text) - offset < len(quote):
        return None
    alignment = fuzz.partial_ratio_alignment(
        quote, text[offset:], score_cutoff=min_score
    )
    if alignment is None or alignment.score < min_score:
        return None
    best = (alignment.dest_start + offset, alignment.dest_end + offset, alignment.score)
    # rapidfuzz doesn't return the first of several equally good matches, so
    # keep looking in the text before the current one
    while best[0] > offset:
        before = text[offset : best[0] + len(quote) - 1]
        earlier = fuzz.partial_ratio_alignment(quote, before, score_cutoff=best[2])
        # only a strictly earlier start guarantees the loop ends
        if (
            earlier is None
            or earlier.score < best[2]
            or earlier.dest_start + offset >= best[0]
        ):
            break
        best = (earlier.dest_start + offset, earlier.dest_end + offset, earlier.score)
    return best


def locate_highlight(
    quotes: list, doc: NormalizedText, min_score: float, search_from: int
) -> Optional[Location]:
    """
    Find a highlight in the document. Exact matches (ignoring whitespace) win;
    of several, the first one after the previous highlight is taken, since
    the highlights are processed in reading order. Otherwise the best fuzzy
    match that scores at least min_score (0-100), again preferring one after
    the previous highlight. Quotes shorter than MIN_FUZZY_LENGTH only match
    exactly.

    The quotes are tried in order for an exact match, the last one is used
    for the fuzzy match.
    """
    candidates = [normalize(q).strip() for q in quotes]
    candidates = [c for c in dict.fromkeys(candidates) if c]
    if not candidates:
        return None

    for quote in candidates:
        # Readwise has a line break between paragraphs, the page's text nodes
        # often nothing at all (<p>a</p><p>b</p>)
        pattern = " ?".join(re.escape(word) for word in quote.split(" "))
        matches = list(re.finditer(pattern, doc.text))
        if matches:
            m = next((m for m in matches if m.start() >= search_from), matches[0])
            return Location(m.start(), m.end(), "exact", 100.0)

    quote = candidates[-1]
    if len(quote) < MIN_FUZZY_LENGTH:
        return None
    for offset in dict.fromkeys([search_from, 0]):
        match = earliest_fuzzy_match(quote, doc.text, offset, min_score)
        if match:
            start, end, score = match
            break
    else:
        return None
    while start < end and doc.text[start] == " ":
        start += 1
    while end > start and doc.text[end - 1] == " ":
        end -= 1
    if start >= end:
        return None
    return Location(start, end, "fuzzy", score)


def utf16_converter(text: str):
    """
    Karakeep counts offsets in UTF-16 code units like any JavaScript string,
    Python in code points. Characters outside the BMP (e.g. emoji) count twice.
    """
    astral = [i for i, ch in enumerate(text) if ord(ch) > 0xFFFF]
    return lambda i: i + bisect_left(astral, i)


@dataclass
class Span:
    start: int
    end: int
    text: str


def is_duplicate(
    existing: list, start: int, end: int, text: str, text_is_unique: bool
) -> bool:
    """
    The same text on an overlapping range. Text that occurs only once in the
    document counts anywhere, since the stored offsets of an older highlight
    can be stale after a re-crawl. Highlights without stored text only need
    to overlap.
    """
    wanted = normalize(text).strip()
    for span in existing:
        same_text = not span.text or normalize(span.text).strip() == wanted
        overlaps = span.start < end and span.end > start
        if same_text and (overlaps or (text_is_unique and span.text)):
            return True
    return False


def build_note(highlight: dict, mark_imported: bool) -> Optional[str]:
    parts = []
    if highlight.get("note"):
        parts.append(highlight["note"].strip())
    if mark_imported:
        source = highlight.get("readwise_url") or f"highlight {highlight.get('id')}"
        parts.append(f"Imported from Readwise: {source}")
    return "\n\n".join(parts) or None


def get_html_content(karakeep: KarakeepAPI, bookmark) -> Optional[str]:
    if getattr(bookmark.content, "type", None) != "link":
        return None
    content = karakeep.get_a_single_bookmark(bookmark.id, include_content=True).content
    html = getattr(content, "htmlContent", None)
    asset_id = getattr(content, "contentAssetId", None)
    if not html and asset_id:
        # large pages are stored as an asset instead of inline
        html = karakeep.get_a_single_asset(asset_id).decode("utf-8", errors="replace")
    return html


@dataclass
class ReaderCopy:
    """A document of Reader's export, with the HTML Reader showed for it."""

    doc_id: str
    url: str
    title: str
    saved_at: Optional[str]
    location: str
    path: Path
    # Reader's own address, when url had to be made up
    source_url: str = ""


def load_reader_copies(csv_path: str, files_dir: str) -> dict:
    """
    Map normalized URLs to Reader's copy of the page. Reader's CSV export
    holds the URLs, the file export the HTML, the document ID links both.
    """
    if not Path(files_dir).is_dir():
        raise SystemExit(f"{files_dir} isn't a folder, unzip Reader's export first")
    files = {}
    for path in Path(files_dir).rglob("*.html"):
        m = READER_FILE_ID.search(path.name)
        if m:
            files[m.group(1)] = path
    if not files:
        raise SystemExit(f"{files_dir} has no documents exported from Reader")

    copies: dict = {}
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not {"ID", "URL"} <= set(reader.fieldnames or []):
            raise SystemExit(f"{csv_path} isn't Reader's library export")
        for row in reader:
            path = files.get(row.get("ID") or "")
            url = normalize_url(web_url(row.get("URL")))
            if not path or not url:
                continue
            # the library entry of a page wins over its feed copy
            if url in copies and copies[url].location != "feed":
                continue
            copies[url] = ReaderCopy(
                doc_id=row["ID"],
                url=web_url(row["URL"].strip()),
                title=(row.get("Title") or "").strip(),
                saved_at=row.get("Saved date") or None,
                location=row.get("Location") or "",
                path=path,
                source_url=row["URL"].strip(),
            )
    return copies


def load_reader_pdfs(csv_path: str, files_dir: str) -> list:
    """The PDFs uploaded to Reader's library, which Reader exports as they are."""
    files = {}
    for path in Path(files_dir).rglob("*.pdf"):
        m = READER_PDF_ID.search(path.name)
        if m:
            files[m.group(1)] = path
    pdfs = []
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            path = files.get(row.get("ID") or "")
            location = row.get("Location") or ""
            if path and location != "feed" and is_reader_upload(row.get("URL")):
                pdfs.append(
                    ReaderCopy(
                        doc_id=row["ID"],
                        url=row["URL"].strip(),
                        title=(row.get("Title") or "").strip(),
                        saved_at=row.get("Saved date") or None,
                        location=location,
                        path=path,
                    )
                )
    return pdfs


@dataclass
class PdfGap:
    """A PDF from Reader, and the bookmarks Karakeep's import made of it."""

    copy: ReaderCopy
    # Karakeep's import saved it as a link to Readwise, which only shows
    # "Not logged in"
    broken: Optional[object] = None
    existing: Optional[object] = None


def find_pdf_gaps(bookmarks: list, pdfs: list) -> list:
    by_url = {
        bm.content.url: bm
        for bm in bookmarks
        if getattr(bm.content, "type", None) == "link"
    }
    by_title = {
        (bm.title or "").strip().lower(): bm
        for bm in bookmarks
        if getattr(bm.content, "type", None) == "asset" and bm.title
    }
    gaps = []
    for pdf in pdfs:
        gap = PdfGap(pdf, by_url.get(pdf.url), by_title.get(pdf.title.lower()))
        if gap.existing is None or gap.broken is not None:
            gaps.append(gap)
    return gaps


def upload_pdf(karakeep: KarakeepAPI, gap: PdfGap, entry: dict) -> None:
    asset = karakeep.upload_a_new_asset(str(gap.copy.path))
    bookmark = karakeep.create_a_new_bookmark(
        type="asset",
        asset_type="pdf",
        assetId=asset.assetId,
        fileName=gap.copy.path.name,
        title=cut_utf16(gap.copy.title, MAX_TITLE_LENGTH) or None,
        archived=gap.copy.location == "archive",
        createdAt=iso_utc(gap.copy.saved_at),
    )
    entry["karakeep_bookmark_id"] = bookmark.id


def fill_pdfs(
    karakeep: KarakeepAPI,
    gaps: list,
    dry: bool,
    delete_broken: bool,
    entries: list,
    save=lambda: None,
) -> None:
    """Upload Reader's PDFs and deal with the broken links Karakeep made of them."""
    for gap in tqdm(gaps, desc="Uploading Reader's PDFs", unit="file"):
        broken = gap.broken.id if gap.broken is not None else None
        entry = {
            "status": "would_upload" if dry else "uploading",
            "detail": "",
            "action": "create_pdf",
            "url": gap.copy.url,
            "title": gap.copy.title,
            "reader_file": str(gap.copy.path),
            "karakeep_bookmark_id": gap.existing.id if gap.existing else None,
            "broken_bookmark_id": broken,
        }
        entries.append(entry)
        if gap.existing is not None:
            entry["status"] = "skipped"
            entry["detail"] = "PDF already in Karakeep"
        if dry:
            if broken:
                entry["detail"] = (
                    f"would delete the broken bookmark {broken}"
                    if delete_broken
                    else f"the broken bookmark {broken} stays, see delete_broken"
                )
            continue
        if gap.existing is None:
            save()
            try:
                upload_pdf(karakeep, gap, entry)
                entry["status"] = "uploaded"
            except Exception as e:
                entry["status"] = "error"
                entry["detail"] = str(e)
                if is_rate_limited(e):
                    break
                continue
        if not broken:
            continue
        if not delete_broken:
            entry["detail"] = f"the broken bookmark {broken} stays, see delete_broken"
            continue
        try:
            karakeep.delete_a_bookmark(broken)
            entry["detail"] = f"deleted the broken bookmark {broken}"
        except Exception as e:
            entry["detail"] = f"deleting the broken bookmark {broken} failed: {e}"


@dataclass
class Gap:
    """A page that gets Reader's copy, either into a bookmark or as a new one."""

    copy: ReaderCopy
    url: str
    bookmark: Optional[object] = None
    # set when the document is left alone, with the reason
    skip: str = ""
    # why the copy goes in, when it's not obvious
    reason: str = ""


def may_lack_page(bookmark) -> bool:
    """
    A link Karakeep couldn't crawl, or crawled without getting a reader view
    (Reddit, for example). The list leaves out inline content, so only
    get_html_content can tell for sure.
    """
    content = bookmark.content
    return (
        getattr(content, "type", None) == "link"
        and getattr(content, "crawlStatus", None) in ("failure", "success")
        and not getattr(content, "contentAssetId", None)
    )


def replace_gap(
    karakeep: KarakeepAPI, bookmark, copy: ReaderCopy, tried: set, shared: set
) -> Optional[Gap]:
    """
    The gap of a bookmark without a reader view, None if it has one.
    tried holds the bookmarks where crawling Reader's copy failed before,
    shared the URLs several bookmarks have.
    """
    # a failed re-crawl also keeps the page of the crawl before, and the
    # highlights on it
    try:
        if get_html_content(karakeep, bookmark):
            return None
        skip = ""
    except Exception as e:
        skip = f"reading the bookmark failed, run again: {e}"
    # Karakeep only finds the bookmark again by its exact URL
    return Gap(
        copy,
        bookmark.content.url,
        bookmark,
        skip=replace_skip(bookmark, tried, shared, skip),
    )


def replace_skip(bookmark, tried: set, shared: set, skip: str = "") -> str:
    """Why a bookmark must not get Reader's copy, if it mustn't."""
    # Every upload re-saves the bookmark and uses up a recrawl, for a copy
    # that already didn't work. The uploaded file alone doesn't tell, Karakeep
    # keeps it when it refuses the recrawl.
    if bookmark.id in tried:
        skip = "Karakeep couldn't crawl the uploaded copy either"
    # Karakeep would put the copy on the first of them, maybe one with a page
    if bookmark.content.url in shared:
        skip = "several bookmarks have this exact URL"
    return skip


def count_found(quotes: list, html: str, min_score: float) -> int:
    doc = normalize_with_map(html_to_reader_text(html))
    return sum(1 for q in quotes if locate_highlight(q, doc, min_score, 0))


def better_copy_gap(
    karakeep: KarakeepAPI,
    bookmark,
    copy: ReaderCopy,
    highlights: list,
    min_score: float,
    tried: set,
    shared: set,
) -> Optional[Gap]:
    """
    Reader's copy for a bookmark whose page holds fewer of the highlights,
    e.g. because the page changed or sits behind a paywall now. Only while
    the bookmark has no highlights, they would lose their spot.
    """
    try:
        html = get_html_content(karakeep, bookmark)
        if not html:
            return None
        quotes = [[h["text"], readwise_text_to_plain(h["text"])] for h in highlights]
        in_karakeep = count_found(quotes, html, min_score)
        if in_karakeep == len(quotes):
            return None
        reader_html = copy.path.read_text(encoding="utf-8", errors="replace")
        in_reader = count_found(quotes, reader_html, min_score)
        if in_reader <= in_karakeep:
            return None
        if karakeep.get_highlights_of_a_bookmark(bookmark.id):
            return None
    except Exception:
        # nothing gets replaced on a guess
        return None
    return Gap(
        copy,
        bookmark.content.url,
        bookmark,
        skip=replace_skip(bookmark, tried, shared),
        reason=f"Reader's copy has {in_reader} of the {len(quotes)} highlights, "
        f"Karakeep's {in_karakeep}",
    )


def find_gaps(
    karakeep: KarakeepAPI,
    bookmarks: list,
    books: list,
    index: BookmarkIndex,
    copies: dict,
    title_threshold,
    tried: Optional[set] = None,
    min_score: float = 90.0,
    replaced: Optional[set] = None,
) -> list:
    """
    Bookmarks without a reader view, and documents with highlights that have
    no bookmark at all, as far as Reader has a copy of them. tried holds the
    bookmarks where crawling Reader's copy failed before.
    """
    tried = tried or set()
    replaced = replaced or set()
    urls = Counter(
        bm.content.url
        for bm in bookmarks
        if getattr(bm.content, "type", None) == "link"
    )
    shared = {url for url, count in urls.items() if count > 1}
    gaps: dict = {}
    with_highlights: set = set()
    for bm in bookmarks:
        copy = copies.get(normalize_url(bm.content.url)) if may_lack_page(bm) else None
        gap = replace_gap(karakeep, bm, copy, tried, shared) if copy else None
        if gap:
            gaps[bm.id] = gap

    for book in books:
        if book.get("is_deleted") or book.get("category") in NON_WEB_CATEGORIES:
            continue
        highlights = [
            h
            for h in book.get("highlights", [])
            if not h.get("is_deleted") and not h.get("is_discard") and h.get("text")
        ]
        if not highlights:
            continue
        bookmark, why = index.find(book, title_threshold)
        book_copies = [copies[u] for u in readwise_book_urls(book) if u in copies]
        if bookmark is not None:
            with_highlights.add(bookmark.id)
            if book_copies and bookmark.id not in gaps:
                # matched by its title, so Reader's URL isn't the bookmark's
                gap = (
                    replace_gap(karakeep, bookmark, book_copies[0], tried, shared)
                    if may_lack_page(bookmark)
                    else None
                ) or (
                    # Karakeep's reader view of the copy can still lack a
                    # highlight the raw file has, a second upload won't change it
                    None
                    if bookmark.id in replaced
                    else better_copy_gap(
                        karakeep,
                        bookmark,
                        book_copies[0],
                        highlights,
                        min_score,
                        tried,
                        shared,
                    )
                )
                if gap:
                    gaps[bookmark.id] = gap
            continue
        for copy in book_copies:
            if copy.doc_id not in gaps:
                # a title match, even an unclear one, is likely the
                # document under another URL already
                skip = "" if why in (NO_MATCH, NO_URL_OR_TITLE) else why
                gaps[copy.doc_id] = Gap(copy, copy.url, skip=skip)
                break

    # Karakeep's import rejects the made-up address of a forwarded email, so
    # none of those in the library made it in, highlights or not
    for copy in copies.values():
        if (
            copy.location != "feed"
            and FORWARDED_EMAIL.match(copy.source_url)
            and normalize_url(copy.url) not in index.by_url
            and copy.doc_id not in gaps
        ):
            gaps[copy.doc_id] = Gap(copy, copy.url)
    # pages with highlights get Karakeep's limited recrawls first, creating a
    # bookmark doesn't use any
    return sorted(
        gaps.values(),
        key=lambda gap: (
            gap.bookmark is not None and gap.bookmark.id not in with_highlights
        ),
    )


def reader_copy_document(copy: ReaderCopy) -> bytes:
    """
    Reader exports the article body only. Without a title Karakeep's crawler
    has nothing to name the bookmark by.
    """
    html = copy.path.read_text(encoding="utf-8", errors="replace")
    if "<html" not in html[:1000].lower():
        html = (
            '<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
            f"<title>{escape(copy.title)}</title></head>\n"
            f"<body><article>\n{html}\n</article></body></html>\n"
        )
    return html.encode("utf-8")


def post_reader_copy(karakeep: KarakeepAPI, gap: Gap) -> dict:
    # Karakeep's SingleFile endpoint is the only way to recrawl one bookmark,
    # and the client has no method for it
    return karakeep._call(
        "POST",
        "bookmarks/singlefile",
        params={"ifexists": "overwrite-recrawl"},
        files={
            "url": (None, gap.url),
            "file": (
                f"{gap.copy.doc_id}.html",
                reader_copy_document(gap.copy),
                "text/html",
            ),
        },
    )


def iso_utc(value: Optional[str]) -> Optional[str]:
    """Reader's "2022-12-16 10:21:48.897000+00:00" as plain ISO 8601 in UTC."""
    try:
        moment = datetime.fromisoformat((value or "").strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def cut_utf16(text: str, length: int) -> str:
    """Karakeep checks lengths in UTF-16 code units, emoji count twice."""
    data = text.encode("utf-16-le")[: 2 * length]
    # a cut through a surrogate pair leaves half an emoji, drop it
    return data.decode("utf-16-le", errors="ignore")


def update_bookmark(karakeep: KarakeepAPI, entry: dict, update: dict) -> None:
    """A failed update stays in the report entry, the next run retries it."""
    entry["pending_update"] = update
    try:
        karakeep.update_a_bookmark(entry["karakeep_bookmark_id"], update)
    except Exception as e:
        # a deleted bookmark won't come back, retrying it is pointless
        if getattr(e, "status_code", None) == 404:
            del entry["pending_update"]
        entry["update_error"] = str(e)
        return
    del entry["pending_update"]


def upload_reader_copy(
    karakeep: KarakeepAPI,
    gap: Gap,
    entry: dict,
    restore: Optional[dict] = None,
    save=lambda: None,
) -> None:
    """
    Store Reader's copy as the page of the bookmark and crawl it again from
    that copy, or create the bookmark from it. The report entry gets the
    bookmark ID as soon as it exists. restore overrides the date and archive
    state the bookmark goes back to. save writes the report, it runs once the
    entry holds what the next run needs if this one dies during the upload.
    """
    if gap.bookmark is not None:
        # Saving the URL again unarchives the bookmark and moves it to the top,
        # before Karakeep accepts or refuses the recrawl
        restore = restore or {
            "createdAt": gap.bookmark.createdAt,
            "archived": gap.bookmark.archived,
        }
        # in the report before the upload, an interrupted run still has it
        entry["pending_update"] = restore
        save()
        unanswered = False
        try:
            saved_to = post_reader_copy(karakeep, gap).get("id")
            if saved_to != gap.bookmark.id:
                raise RuntimeError(f"Karakeep put the copy on bookmark {saved_to}")
        except BaseException as e:
            # Without a response Karakeep may still be working on the upload
            # and re-save the bookmark after the restore, so the next run
            # restores it again.
            unanswered = getattr(e, "status_code", None) is None
            raise
        finally:
            update_bookmark(karakeep, entry, restore)
            if unanswered:
                entry["pending_update"] = restore
        return

    update = {"archived": gap.copy.location == "archive"}
    if gap.copy.title:
        update["title"] = cut_utf16(gap.copy.title, MAX_TITLE_LENGTH)
    saved_at = iso_utc(gap.copy.saved_at)
    if saved_at:
        update["createdAt"] = saved_at
    # Karakeep may create the bookmark even if the response never arrives,
    # the next run then finds it by its URL
    entry["pending_update"] = update
    save()
    entry["karakeep_bookmark_id"] = post_reader_copy(karakeep, gap)["id"]
    update_bookmark(karakeep, entry, update)


def wait_for_crawls(karakeep: KarakeepAPI, bookmark_ids: list, timeout: float) -> dict:
    """
    Crawl status of each bookmark once none is pending or timeout is up, or
    the error if it couldn't be read several times in a row.
    """
    status = {id_: "pending" for id_ in bookmark_ids}
    failures: Counter = Counter()
    deadline = time.monotonic() + timeout
    with tqdm(total=len(status), desc="Waiting for Karakeep's crawler") as pbar:
        while time.monotonic() < deadline:
            pending = [id_ for id_, s in status.items() if s == "pending"]
            if not pending:
                break
            time.sleep(POLL_INTERVAL)
            for id_ in pending:
                try:
                    bm = karakeep.get_a_single_bookmark(id_, include_content=False)
                except Exception as e:
                    failures[id_] += 1
                    if failures[id_] >= MAX_RETRIES:
                        status[id_] = f"unknown, reading the bookmark failed: {e}"
                        pbar.update(1)
                    continue
                failures[id_] = 0
                status[id_] = getattr(bm.content, "crawlStatus", None) or "pending"
                if status[id_] != "pending":
                    pbar.update(1)
    return status


def has_reader_view(karakeep: KarakeepAPI, bookmark_id: str) -> bool:
    try:
        bookmark = karakeep.get_a_single_bookmark(bookmark_id, include_content=False)
        return bool(get_html_content(karakeep, bookmark))
    except Exception:
        # can't tell, the next run checks the bookmark again anyway
        return True


def is_rate_limited(error: Exception) -> bool:
    # the message holds the URL and the response, where any number can show up
    message = str(error).lower()
    return (
        getattr(error, "status_code", None) == 429
        or "too many requests" in message
        or "rate limit" in message
    )


def write_json(path: Path, data) -> None:
    """Replaces the file in one step, a crash leaves the old one behind."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_upload_history(report_file: Path) -> list:
    """The entries of the earlier real runs, which hold the created bookmarks."""
    if not report_file.exists():
        return []
    try:
        previous = json.loads(report_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if not isinstance(previous, list):
        # overwriting it would lose what earlier runs changed
        raise SystemExit(
            f"{report_file} can't be read, fix it or move it away. It lists the "
            "bookmarks earlier runs created or changed."
        )
    return [entry for entry in previous if isinstance(entry, dict)]


def worth_keeping(entry: dict) -> bool:
    """
    An entry of an earlier run that still says something: a bookmark the
    script changed, an update it still owes, or a copy Karakeep couldn't
    crawl. Skips and other errors are found again by the next run.
    """
    return bool(
        entry.get("pending_update")
        or entry.get("status") in ("uploaded", "still_crawling")
        or str(entry.get("detail", "")).startswith(COPY_CRAWL_FAILED)
    )


def retry_pending_updates(
    karakeep: KarakeepAPI, history: list, bookmarks: list
) -> None:
    """Try the bookmark updates that failed in earlier runs again."""
    # only a bookmark the upload created, not one saved some other way since
    uploaded = {
        bm.content.url: bm
        for bm in bookmarks
        if getattr(bm, "source", None) == "singlefile"
        and getattr(bm.content, "type", None) == "link"
    }
    for entry in history:
        update = entry.pop("pending_update", None)
        if not update:
            continue
        entry.pop("update_error", None)
        if not entry.get("karakeep_bookmark_id"):
            bookmark = uploaded.get(entry.get("url"))
            if bookmark is None:
                # the interrupted upload never created it
                entry["detail"] = "bookmark was never created"
                continue
            entry["karakeep_bookmark_id"] = bookmark.id
            entry["status"] = "uploaded"
        update_bookmark(karakeep, entry, update)
        if "pending_update" not in entry:
            entry["detail"] = "bookmark updated on a later run"


def fill_gaps(
    karakeep: KarakeepAPI,
    gaps: list,
    dry: bool,
    crawl_timeout: float,
    entries: list,
    restores: Optional[dict] = None,
    save=lambda: None,
) -> None:
    """
    Upload Reader's copies, with one report entry per page in entries.
    restores maps bookmark IDs to the date and archive state they go back to,
    save writes the report before each upload.
    """
    uploaded = {}
    rate_limited = False
    for gap in tqdm(gaps, desc="Uploading Reader copies", unit="page"):
        entry = {
            # stays like this if the run is interrupted during the upload
            "status": "would_upload" if dry else "uploading",
            "detail": gap.reason,
            "action": "replace" if gap.bookmark is not None else "create",
            "url": gap.url,
            "title": gap.copy.title,
            "reader_file": str(gap.copy.path),
            "karakeep_bookmark_id": gap.bookmark.id if gap.bookmark else None,
        }
        entries.append(entry)
        if gap.skip:
            entry["status"] = "skipped"
            entry["detail"] = gap.skip
            continue
        if dry:
            continue
        # Every refused upload still stores the file, and a refused recrawl
        # re-saves the bookmark, which then needs restoring. So stop asking
        # until the limit is over.
        if rate_limited:
            entry["status"] = "error"
            entry["detail"] = "Karakeep's rate limit was hit, run again later"
            continue
        try:
            upload_reader_copy(
                karakeep,
                gap,
                entry,
                (restores or {}).get(entry["karakeep_bookmark_id"]),
                save,
            )
            entry["status"] = "uploaded"
            uploaded[entry["karakeep_bookmark_id"]] = entry
        except Exception as e:
            entry["status"] = "error"
            entry["detail"] = str(e)
            rate_limited = rate_limited or is_rate_limited(e)

    if uploaded:
        status = wait_for_crawls(karakeep, list(uploaded), crawl_timeout)
        for id_, entry in uploaded.items():
            if status[id_] == "pending":
                entry["status"] = "still_crawling"
                entry["detail"] = "run again once Karakeep is done"
            elif status[id_] != "success":
                entry["status"] = "error"
                entry["detail"] = f"{COPY_CRAWL_FAILED} '{status[id_]}'"
            elif not has_reader_view(karakeep, id_):
                # counts as failed too, or every run would upload it again
                entry["status"] = "error"
                entry["detail"] = f"{COPY_CRAWL_FAILED} 'no reader view'"


def main(
    readwise_export: str = "./readwise_export.json",
    karakeep_path: str = "./karakeep_bookmarks.temp",
    dry: bool = True,
    updated_after: Optional[str] = None,
    refresh: bool = False,
    min_score: float = 90.0,
    title_threshold: float = 0.95,
    mark_imported: bool = True,
    report_path: str = "./readwise2karakeep_report.json",
    reader_csv: Optional[str] = None,
    reader_files: Optional[str] = None,
    crawl_timeout: float = 900,
    delete_broken: bool = False,
) -> None:
    """
    Import Readwise highlights into the matching Karakeep bookmarks.

    Parameters
    ----------
    readwise_export : str
        JSON file holding the Readwise export. Fetched with READWISE_TOKEN
        when it doesn't exist, reused when it does. Left alone when
        updated_after is set.
    karakeep_path : str
        Cache file for the Karakeep bookmarks, used between dry runs only.
        A real import always fetches them again and deletes the cache.
    dry : bool
        Only report what would be imported, default True.
    updated_after : str, optional
        Only import highlights Readwise changed after this ISO 8601 date.
        Implies refresh.
    refresh : bool
        Fetch the Readwise export and the Karakeep bookmarks again.
    min_score : float
        Minimum fuzzy match score (0-100) for highlights whose text isn't
        found exactly in the Karakeep copy.
    title_threshold : float
        Minimum similarity (0-1) to match a document by its title when its
        URL doesn't match any bookmark.
    mark_imported : bool
        Add a line linking to the Readwise highlight to each highlight's note.
    report_path : str
        Where to write the per-highlight report.
    reader_csv : str, optional
        Reader's library export (export.csv). Together with reader_files,
        pages Karakeep couldn't crawl get Reader's copy before the import.
    reader_files : str, optional
        Folder with Reader's exported documents, searched recursively.
    crawl_timeout : float
        Seconds to wait for Karakeep to crawl the uploaded copies.
    delete_broken : bool
        Delete the bookmarks Karakeep's import made of PDFs uploaded to Reader,
        once the PDF itself is in Karakeep. They only show "Not logged in".
    """
    if bool(reader_csv) != bool(reader_files):
        raise SystemExit("reader_csv and reader_files only work together")
    copies: dict = {}
    pdfs: list = []
    # before fetching everything, which takes a while
    if reader_files:
        if not Path(reader_csv).is_file():
            raise SystemExit(f"{reader_csv} doesn't exist")
        copies = load_reader_copies(reader_csv, reader_files)
        pdfs = load_reader_pdfs(reader_csv, reader_files)
        print(f"Found {len(copies)} documents and {len(pdfs)} PDFs in Reader's export")
    refresh = refresh or bool(updated_after)
    # a real import must see bookmarks added or crawled since the dry run
    if (refresh or not dry) and Path(karakeep_path).exists():
        Path(karakeep_path).unlink()
    books = load_readwise_books(readwise_export, updated_after, refresh)

    # the script works with the validated models, whatever the environment says
    karakeep = KarakeepAPI(verbose=False, disable_response_validation=False)
    bookmarks = load_bookmarks_from_karakeep(karakeep, karakeep_path)
    index = BookmarkIndex(bookmarks)

    # this run's entries, and the earlier real runs' ones
    uploads: list = []
    history: list = []
    stem = Path(report_path).stem
    upload_history = Path(report_path).with_name(stem + "_reader_copies.json")
    # a dry run must not replace the record of what real runs changed
    upload_report = (
        Path(report_path).with_name(stem + "_reader_copies_dry_run.json")
        if dry
        else upload_history
    )
    if reader_files:
        history = load_upload_history(upload_history)
        # a copy that was still crawling has had its chance too, a page that
        # still lacks a reader view now didn't get one from it
        tried = {
            e.get("karakeep_bookmark_id")
            for e in history
            if e.get("status") == "still_crawling"
            or (
                e.get("status") == "error"
                and str(e.get("detail", "")).startswith(COPY_CRAWL_FAILED)
            )
        }
        replaced = {
            e.get("karakeep_bookmark_id")
            for e in history
            if e.get("action") == "replace"
            and e.get("status") in ("uploaded", "still_crawling")
        }
        gaps = find_gaps(
            karakeep,
            bookmarks,
            books,
            index,
            copies,
            title_threshold,
            tried,
            min_score,
            replaced,
        )
        restores = {}
        if not dry:
            # the bookmark list was read while these updates were still
            # missing, so its dates and archive states are the wrong ones
            restores = {
                e["karakeep_bookmark_id"]: e["pending_update"]
                for e in history
                if e.get("karakeep_bookmark_id") and e.get("pending_update")
            }
            retry_pending_updates(karakeep, history, bookmarks)
        kept = [e for e in history if worth_keeping(e)]

        def save() -> None:
            write_json(upload_report, uploads if dry else kept + uploads)

        # written before each upload and at the end, even if interrupted
        try:
            fill_gaps(karakeep, gaps, dry, crawl_timeout, uploads, restores, save)
            pdf_gaps = find_pdf_gaps(bookmarks, pdfs)
            fill_pdfs(karakeep, pdf_gaps, dry, delete_broken, uploads, save)
        finally:
            save()
        if not dry and (gaps or pdf_gaps):
            # the uploads created bookmarks and changed crawl states
            Path(karakeep_path).unlink(missing_ok=True)
            bookmarks = load_bookmarks_from_karakeep(karakeep, karakeep_path)
            index = BookmarkIndex(bookmarks)
    planned_urls = {
        normalize_url(u["url"]) for u in uploads if u["status"] == "would_upload"
    }
    planned_ids = {
        u["karakeep_bookmark_id"] for u in uploads if u["status"] == "would_upload"
    }

    report: list = []

    def record(
        book, highlight, status, detail="", bookmark=None, how=None, location=None
    ):
        report.append(
            {
                "status": status,
                "detail": detail,
                "readwise_title": book.get("readable_title") or book.get("title"),
                "readwise_url": book.get("source_url"),
                "readwise_highlight_id": highlight.get("id"),
                "highlight": highlight.get("text"),
                "karakeep_bookmark_id": bookmark.id if bookmark else None,
                "bookmark_match": how if bookmark else None,
                "match": location.method if location else None,
                "score": round(location.score, 1) if location else None,
            }
        )

    # several Readwise documents can match the same bookmark, and a dry run
    # has to see the highlights it would have created for the earlier ones
    existing_by_bookmark: dict = {}

    # the report also lists what was imported before a crash or Ctrl+C
    try:
        for book in tqdm(books, desc="Importing highlights", unit="document"):
            if book.get("is_deleted"):
                continue
            highlights = [
                h
                for h in book.get("highlights", [])
                if not h.get("is_deleted") and not h.get("is_discard") and h.get("text")
            ]
            if not highlights:
                continue

            if is_reader_upload(book.get("source_url")):
                for h in highlights:
                    record(book, h, "skipped", "file uploaded to Reader")
                continue

            # their URL (store page, episode) isn't where the highlights are
            if book.get("category") in NON_WEB_CATEGORIES:
                for h in highlights:
                    record(book, h, "skipped", f"category '{book.get('category')}'")
                continue

            bookmark, how = index.find(book, title_threshold)
            if bookmark is None:
                if planned_urls & set(readwise_book_urls(book)):
                    how += ", Reader's copy would be uploaded"
                for h in highlights:
                    record(book, h, "no_bookmark", how)
                continue

            try:
                html = get_html_content(karakeep, bookmark)
                if html and bookmark.id not in existing_by_bookmark:
                    existing_by_bookmark[bookmark.id] = [
                        Span(int(h.startOffset), int(h.endOffset), h.text or "")
                        for h in karakeep.get_highlights_of_a_bookmark(bookmark.id)
                    ]
                existing = existing_by_bookmark.get(bookmark.id, [])
            except Exception as e:
                for h in highlights:
                    record(
                        book,
                        h,
                        "error",
                        f"loading the bookmark failed: {e}",
                        bookmark,
                        how,
                    )
                continue
            if not html:
                if bookmark.id in planned_ids:
                    detail = "no reader content, Reader's copy would be uploaded"
                elif getattr(bookmark.content, "crawlStatus", None) == "pending":
                    detail = "Karakeep is still crawling it, run again later"
                else:
                    detail = "bookmark has no reader content"
                for h in highlights:
                    record(book, h, "no_content", detail, bookmark, how)
                continue

            raw_text = html_to_reader_text(html)
            doc = normalize_with_map(raw_text)
            to_utf16 = utf16_converter(raw_text)

            search_from = 0
            highlights.sort(
                key=lambda h: (h.get("location") is None, h.get("location") or 0)
            )
            for h in highlights:
                location = locate_highlight(
                    # the raw text keeps a literal "2. " or "# " that Markdown
                    # would turn into a list or heading
                    [h["text"], readwise_text_to_plain(h["text"])],
                    doc,
                    min_score,
                    search_from,
                )
                if location is None:
                    detail = (
                        "Reader's copy would be uploaded"
                        if bookmark.id in planned_ids
                        else ""
                    )
                    record(book, h, "not_found", detail, bookmark, how)
                    continue

                start = doc.map[location.start]
                end = doc.map[location.end - 1] + 1
                text = raw_text[start:end]
                start16, end16 = to_utf16(start), to_utf16(end)
                occurrences = doc.text.count(normalize(text).strip())
                # Readwise's location can't tell which one was meant
                ambiguous = (
                    f"text occurs {occurrences} times, check the spot"
                    if occurrences > 1
                    else ""
                )
                if is_duplicate(existing, start16, end16, text, occurrences == 1):
                    search_from = location.end
                    record(
                        book, h, "already_exists", ambiguous, bookmark, how, location
                    )
                    continue

                if not dry:
                    try:
                        karakeep.create_a_new_highlight(
                            bookmark_id=bookmark.id,
                            start_offset=start16,
                            end_offset=end16,
                            color=COLOR_MAP.get(h.get("color") or "", "yellow"),
                            text=text,
                            note=build_note(h, mark_imported),
                            prefix=raw_text[max(0, start - CONTEXT_LENGTH) : start],
                            suffix=raw_text[end : end + CONTEXT_LENGTH],
                        )
                    except Exception as e:
                        record(book, h, "error", str(e), bookmark, how, location)
                        continue

                existing.append(Span(start16, end16, text))
                search_from = location.end
                record(
                    book,
                    h,
                    "would_import" if dry else "imported",
                    ambiguous,
                    bookmark,
                    how,
                    location,
                )
    finally:
        Path(report_path).write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
        )

    if uploads:
        print(f"\n{len(uploads)} Reader copies:")
        for status, count in Counter(u["status"] for u in uploads).most_common():
            print(f"  {status}: {count}")
        pending = sum(1 for u in history + uploads if u.get("pending_update"))
        if pending:
            print(
                f"  ({pending} bookmarks still need their date, archive state or "
                "title set, the next run retries them)"
            )
        print(f"Written to {upload_report}")

    counts = Counter(r["status"] for r in report)
    fuzzy = sum(
        1
        for r in report
        if r["match"] == "fuzzy" and r["status"] in ("imported", "would_import")
    )
    print(f"\n{len(report)} highlights:")
    for status, count in counts.most_common():
        print(f"  {status}: {count}")
    if fuzzy:
        print(
            f"  ({fuzzy} of the imported ones matched fuzzily, check them in the report)"
        )

    missing = Counter(
        f"{r['readwise_title']} ({r['readwise_url'] or 'no URL'})"
        for r in report
        if r["status"] == "no_bookmark"
    )
    if missing:
        print(f"\nDocuments without a Karakeep bookmark ({len(missing)}):")
        for doc_name, count in missing.most_common(20):
            print(f"  {count:>3} highlights  {doc_name}")
        if len(missing) > 20:
            print(f"  ... and {len(missing) - 20} more, see the report")
    print(f"\nReport written to {report_path}")
    if dry:
        print("Dry run, nothing was imported. Run again with --dry=False to import.")
    else:
        Path(karakeep_path).unlink(missing_ok=True)


if __name__ == "__main__":
    fire.Fire(main)
