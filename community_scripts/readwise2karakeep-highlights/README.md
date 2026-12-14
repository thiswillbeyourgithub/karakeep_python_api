# Readwise2Karakeep-Highlights

**tl;dr:** Import your Karakeep bookmarks from Readwise Reader first, then run `python readwise2karakeep-highlights.py`, check the report and run it again with `--dry=False`.

Karakeep's Readwise Reader import brings over your documents, but none of the highlights. This script fetches all your highlights from the Readwise export API, finds the matching Karakeep bookmark for each document and creates the highlights at the right spot in Karakeep's reader view, including their color and your notes.

It's based on [Omnivore2Karakeep-Highlights](../omnivore2karakeep-highlights), but locates the highlights the same way Karakeep's own reader does. Each highlight is stored with its text and 32 characters of context on each side, so Karakeep can find it again even if the offsets drift after a re-crawl.

## Installation

```bash
pip install "karakeep-python-api>=1.10.0" fire tqdm requests beautifulsoup4 markdown rapidfuzz
```

## Usage

1. Import your documents into Karakeep (Settings, Import, "Readwise Reader") and wait until Karakeep has crawled them, the highlights need the crawled content.
2. Set the credentials:
   ```bash
   export KARAKEEP_PYTHON_API_ENDPOINT="https://your-instance.com/api/v1/"
   export KARAKEEP_PYTHON_API_KEY="your-api-key"
   export READWISE_TOKEN="your-readwise-token"  # from https://readwise.io/access_token
   ```
3. Do a dry run, which is the default:
   ```bash
   python readwise2karakeep-highlights.py
   ```
4. Look at the summary and `readwise2karakeep_report.json`, then import for real:
   ```bash
   python readwise2karakeep-highlights.py --dry=False
   ```

Running it again is safe. A highlight that overlaps an existing one on the same bookmark, or has the same text, is skipped. As such, you can also keep importing what you highlight in Readwise in the mean time:

```bash
python readwise2karakeep-highlights.py --dry=False --updated_after=2026-12-01
```

## Pages Karakeep Couldn't Crawl

Reader keeps its own copy of every document, and its export has both parts: the library as `export.csv` and the documents as `Reader_Uploaded_Files.zip`, one HTML file per document. Unzip the latter and pass both:

```bash
python readwise2karakeep-highlights.py --reader_csv=export.csv --reader_files=Reader_Uploaded_Files
```

The script then uses Reader's copy where Karakeep has none, before it imports the highlights:

- A bookmark Karakeep couldn't crawl, or crawled without getting a reader view (Reddit blocks crawlers, for example), gets Reader's copy as its page and is crawled again from it. Its date and archive state stay as they were.
- A bookmark whose page holds fewer of a document's highlights than Reader's copy does, e.g. because the page changed or sits behind a paywall now, gets Reader's copy too. Only as long as it has no highlights in Karakeep, they would lose their spot otherwise.
- A document with highlights but no bookmark gets a new bookmark from Reader's copy, with Reader's title, saved date and archive state. If its title matches a bookmark that couldn't be used, e.g. several of them or one on another site, that's likely the document under another URL already, so it's reported as `skipped` instead.

Emails you forwarded to Reader have no web address, which is why Karakeep's import skips them. The script creates a bookmark for each one in your library, with or without highlights, under a made-up address like `https://reader-forwarded-email.invalid/<id>`. The `.invalid` domain never exists, and Karakeep never fetches the address of a bookmark created from a copy, so it only serves as a name.

PDFs you uploaded to Reader are exported as they are. Karakeep's import can't fetch them, it saves a link to Readwise instead, which only shows "Not logged in". The script uploads the PDF itself as a PDF bookmark, with Reader's title, saved date and archive state. The broken link bookmark stays, unless you pass `--delete_broken`. Then it's deleted once the PDF is in Karakeep. Highlights in these PDFs can't be imported, Karakeep has no highlights on PDFs.

Every page that has a reader view keeps Karakeep's own copy, with its screenshot and stored images. Reader's copy only has the article itself, its images still point to the original site.

After uploading, the script waits up to `crawl_timeout` seconds for Karakeep to crawl the copies, then imports the highlights as usual. A dry run only lists the pages it would upload, in `readwise2karakeep_report_reader_copies_dry_run.json`. A real run adds what it did to `readwise2karakeep_report_reader_copies.json`, which keeps the bookmarks that earlier real runs created or changed, so you can always find them again. Skips and errors of earlier runs are dropped, the next run finds those pages again anyway.

Note that a Karakeep with `RATE_LIMITING_ENABLED` only allows 30 new bookmarks per minute and 200 re-crawls per 30 minutes, and each upload counts as both. Once Karakeep refuses one, the script stops uploading and reports the rest as `error`, just run it again later. Pages that got their copy aren't uploaded again, even if Karakeep couldn't crawl it. Keep in mind, that new bookmarks are only created for documents in the Readwise export the run uses, so retry without `updated_after`. If setting a bookmark's date, archive state or title fails, the entry keeps it as `pending_update` with the error in `update_error`, and the next real run with `reader_files` tries again.

## Parameters

- `readwise_export`: JSON file with the Readwise export, default `./readwise_export.json`. It's fetched with `READWISE_TOKEN` when it doesn't exist and reused when it does, so dry runs don't hit the Readwise API every time. A run with `updated_after` doesn't touch it.
- `karakeep_path`: cache for the Karakeep bookmarks between dry runs, default `./karakeep_bookmarks.temp`. A real import always fetches the bookmarks again, so documents added or crawled since the dry run are found, and deletes the cache afterwards.
- `dry`: only report what would be imported, default `True`.
- `updated_after`: only import highlights Readwise changed after this ISO 8601 date. Implies `refresh`.
- `refresh`: fetch the Readwise export and the Karakeep bookmarks again.
- `min_score`: minimum fuzzy match score (0 to 100) for highlights whose text isn't found exactly, default `90`.
- `title_threshold`: minimum similarity (0 to 1) to match a document by its title when no URL matches, default `0.95`.
- `mark_imported`: add `Imported from Readwise: <link to the highlight>` to each highlight's note, default `True`. With it, imported highlights are easy to find and remove again.
- `report_path`: where the per-highlight report goes, default `./readwise2karakeep_report.json`.
- `reader_csv`: Reader's library export (`export.csv`), see "Pages Karakeep Couldn't Crawl". Only works together with `reader_files`.
- `reader_files`: folder with Reader's exported documents, searched recursively.
- `crawl_timeout`: how long to wait for Karakeep to crawl the uploaded copies, default `900` seconds.
- `delete_broken`: delete the link bookmarks Karakeep's import made of PDFs uploaded to Reader, once the PDF is in Karakeep, default `False`.

## How It Works

A Readwise document is matched to a Karakeep bookmark by:

- its URL, ignoring http/https, `www.`, trailing slashes, fragments (except routes like `#/post/1`) and `utm_*` and similar tracking parameters
- its exact title, if only one bookmark has that title
- a fuzzy title match above `title_threshold`, if it fits only one bookmark and has the same numbers in it, so issue 524 of a newsletter doesn't end up on issue 523

Titles are only compared with bookmarks from the same site, when both sides have a URL, so a generic title like "Introduction" doesn't pull highlights onto another site's article.

The highlight is then searched in the text of the bookmark's reader view. An exact match, ignoring differences in whitespace, is used first. If the text appears several times, the first occurrence after the previous highlight is taken, since the highlights are processed in reading order. If there's no exact match, the best fuzzy match above `min_score` is used, again preferring one after the previous highlight. That catches typographic quotes, small edits to the page and Markdown in the Readwise text. Highlights shorter than 20 characters only match exactly, since a short text matches too many unrelated spots.

The highlight stored in Karakeep always uses the text as it is in Karakeep's copy, not the Readwise text, so it lines up with what you see in the reader.

Readwise's six colors are mapped onto Karakeep's four:

- yellow, blue and green stay as they are
- pink and orange become red
- purple becomes blue

## The Report

Every highlight ends up in the report with one of these statuses. For the ones with a bookmark, `bookmark_match` says how the document was matched to it (`url`, `title` or `fuzzy title`), so you can check the title matches before importing.

- `imported` / `would_import`: created, or would be created in a dry run. `match` says whether it was an `exact` or `fuzzy` match, check the fuzzy ones in Karakeep after the import. The same goes for highlights whose text occurs several times in the document, `detail` says so, as the first occurrence after the previous highlight isn't always the one you highlighted.
- `already_exists`: the bookmark already has this highlight, i.e. the same text on an overlapping spot. If the text occurs only once in the document, the same text anywhere on the bookmark counts.
- `not_found`: the bookmark was found, but the text isn't in Karakeep's copy, e.g. because the page changed or the crawler only got a cookie banner.
- `no_bookmark`: no Karakeep bookmark matches the document.
- `no_content`: the bookmark has no reader content (yet). With `reader_files`, `detail` says if Reader's copy would be uploaded for it, or if Karakeep is still crawling it.
- `skipped`: Kindle books, podcasts and files uploaded to Reader, which have no web page to put the highlights on.
- `error`: Karakeep rejected the highlight, the message is in `detail`.

## Limitations

- Keep in mind, that only highlights on web pages can be imported. Highlights in PDFs and other files you uploaded to Reader have no place in Karakeep's reader view and end up as `skipped`.
- Note that a document only matches if Karakeep has it. The script only creates bookmarks from Reader's copy, see `reader_files`.
- A crawl that "succeeded" on a cookie banner or a paywall still counts as crawled. With `reader_files`, it only gets Reader's copy if that holds more of the document's highlights, otherwise they end up as `not_found`.
- Highlights that span images or only contain an image can't be located.
- The prefix/suffix context needs karakeep-python-api 1.10.0 or newer, and a Karakeep version that supports it. Older Karakeep versions only get the offsets and the text.
