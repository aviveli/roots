#!/usr/bin/env python3
"""Render archival scans with highlighted passages and supplied Hebrew translations."""

import argparse
from contextlib import contextmanager
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unicodedata
from urllib.parse import urlsplit


JOB_EXAMPLE = """\
Install dependencies:
  python -m pip install "PyMuPDF>=1.26" Pillow

Run:
  python scripts/render_pdf.py --input job.json --output result.pdf

Example job.json (UTF-8):
{
  "source": "scans/register.pdf",
  "pages": [
    {
      "page": 7,
      "title": "פנקס רישום | 1948–1949",
      "source_label": "ארכיון לדוגמה, אוסף 12, עמ׳ מודפס 25",
      "entries": [
        {
          "bounds": [0.08, 0.40, 0.92, 0.46],
          "heading": "רשומה לדוגמה",
          "locator": "שורה 12, מספר טופס 00872",
          "translation": "שם הנבחן: אברהם לוי.\\nשנת לידה רשומה: 1938.",
          "note": "קריאת שם המשפחה משוערת."
        }
      ]
    }
  ]
}

The source path is relative to the job file unless absolute. A source may be
a PDF, PNG, JPEG, WebP or TIFF. Page numbers start at 1 in the source file.
Output follows the order of the pages array. Use separate entries for multiple
passages on a page, or omit entries for a supporting page. A supporting page
can include a short "context" explanation. The optional "source_url" makes
the source line a link. Only "page" is required per page, and an entry needs
"bounds" and "translation". Text fields accept plain text and line breaks.

Bounds are [left, top, right, bottom], normalized to 0–1 with the origin at
the top left of the visible scan. Measure them after page rotation, PDF crop
or image EXIF orientation. Use page 1 for a single image.
"""

MARGIN = 34
GAP = 15
MAX_PAGE_HEIGHT = 14400
AMBER = (0.71, 0.41, 0.09)
FILL = (1.0, 0.78, 0.25)
NUMBER_RANGE = re.compile(r"(?<!\w)\d+(?:[–—−-]\d+)+(?!\w)")
PARENTHETICAL = re.compile(r"\([^()\n]+\)")

CSS = """
body { margin: 0; color: #23201c; font-family: sans-serif; }
h1, h2, p { text-align: start; margin: 0; }
h1 { font-size: 22pt; line-height: 1.28; margin-bottom: 4pt; }
h2 { font-size: 16pt; line-height: 1.28; margin-bottom: 3pt; }
p { font-size: 14pt; line-height: 1.46; }
a { color: #66543d; }
.source { color: #5e574e; font-size: 10pt; line-height: 1.4; }
.entry { background: #faf7f0; border-right: 2pt solid #b57429;
         padding: 8pt 10pt; margin: 0 0 8pt; }
.locator, .note { color: #5e574e; font-size: 11pt; }
.locator { margin-bottom: 4pt; }
.note { margin-top: 4pt; }
"""


def text_field(record, key, default=""):
    value = record.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f'"{key}" must be text.')
    return value.strip()


def rtl_text(value):
    # Keep numeric ranges and parenthesized left-to-right text in order.
    marked = NUMBER_RANGE.sub(lambda match: f"\u200e{match[0]}\u200e", value)
    marked = PARENTHETICAL.sub(mark_parenthetical, marked)
    return "<br />".join(escape(line) for line in marked.splitlines())


def mark_parenthetical(match):
    text = match[0]
    if any(unicodedata.bidirectional(char) in {"R", "AL", "AN"} for char in text):
        return text
    return f"\u200e{text}\u200e"


def paragraph(value, style=""):
    if not value:
        return ""
    return f'<p dir="rtl" class="{style}">{rtl_text(value)}</p>'


def header_html(spec, source_page):
    title = text_field(spec, "title", "סריקה ארכיונית") or "סריקה ארכיונית"
    source_label = text_field(spec, "source_label") or f"עמוד {source_page} בקובץ המקור"
    source_url = text_field(spec, "source_url")
    label = rtl_text(source_label)
    if source_url:
        url = urlsplit(source_url)
        if url.scheme not in {"https", "http"} or not url.hostname:
            raise ValueError('"source_url" must be an HTTP or HTTPS URL.')
        label = f'<a href="{escape(source_url, quote=True)}">{label}</a>'
    return f'<h1 dir="rtl">{rtl_text(title)}</h1><p dir="rtl" class="source">{label}</p>'


def parse_bounds(entry):
    bounds = entry.get("bounds")
    if not isinstance(bounds, list) or len(bounds) != 4:
        raise ValueError('Each entry needs "bounds" [left, top, right, bottom].')
    if any(type(value) not in (int, float) or not 0 <= value <= 1 for value in bounds):
        raise ValueError('All "bounds" coordinates must be numbers between 0 and 1.')
    left, top, right, bottom = bounds
    if left >= right or top >= bottom:
        raise ValueError('"bounds" must have positive width and height.')
    return bounds


def prepare_entries(spec):
    entries = spec.get("entries", [])
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError('"entries" must be an array of objects.')
    blocks = [paragraph(text_field(spec, "context"))]
    highlights = []
    for entry in entries:
        highlights.append(parse_bounds(entry))
        translation = text_field(entry, "translation")
        if not translation:
            raise ValueError('Each entry needs a nonempty "translation".')
        heading = rtl_text(text_field(entry, "heading"))
        blocks.append('<div class="entry">')
        if heading:
            blocks.append(f'<h2 dir="rtl">{heading}</h2>')
        blocks.append(paragraph(text_field(entry, "locator"), "locator"))
        blocks.append(paragraph(translation))
        blocks.append(paragraph(text_field(entry, "note"), "note"))
        blocks.append("</div>")
    return highlights, "".join(blocks)


@contextmanager
def open_scan(path):
    if path.suffix.lower() == ".pdf":
        with pymupdf.open(path) as scan:
            if scan.needs_pass:
                raise ValueError("Unlock the source PDF before rendering it.")
            yield scan
    else:
        with Image.open(path) as scan:
            yield scan


def get_scan_page(scan, page_index):
    if isinstance(scan, pymupdf.Document):
        if page_index >= len(scan):
            raise ValueError(f"Source PDF has only {len(scan)} page(s).")
        return scan[page_index]
    frame_count = getattr(scan, "n_frames", 1)
    if page_index >= frame_count:
        raise ValueError(f"Source image has only {frame_count} page(s).")
    scan.seek(page_index)
    return ImageOps.exif_transpose(scan)


def html_height(html, width, limit):
    if not html:
        return 0
    if limit < 3:
        raise ValueError("The scan leaves too little space for a readable PDF page.")
    fit = pymupdf.Story(html=html, user_css=CSS).fit_height(
        width, height_max=limit - 2, delta=0.25
    )
    if not fit.big_enough:
        raise ValueError("The scan and text are too tall to fit on one PDF page.")
    return fit.rect.height + 2


def place_html(page, top, height, html):
    if html:
        rect = pymupdf.Rect(MARGIN, top, page.rect.width - MARGIN, top + height)
        spare, _ = page.insert_htmlbox(rect, html, css=CSS, scale_low=1)
        if spare < 0:
            raise ValueError("The text could not be rendered at a readable size.")


def place_scan(page, rect, scan_page):
    if isinstance(scan_page, pymupdf.Page):
        if scan_page.get_contents():
            # Read the visible crop in unrotated coordinates, then reapply its
            # display rotation (show_pdf_page uses counterclockwise angles).
            rotation = scan_page.rotation
            if rotation:
                scan_page.set_rotation(0)
            try:
                page.show_pdf_page(rect, scan_page.parent, scan_page.number, rotate=-rotation)
            finally:
                if rotation:
                    scan_page.set_rotation(rotation)
        return
    with BytesIO() as stream:
        # Keep the full pixel resolution, including transparency if present.
        transparent = "A" in scan_page.getbands() or "transparency" in scan_page.info
        mode = "RGBA" if transparent else "RGB"
        scan_page.convert(mode).save(stream, format="PNG")
        page.insert_image(rect, stream=stream.getvalue())


def render_page(output, scan, spec):
    source_page = spec.get("page")
    if type(source_page) is not int or source_page < 1:
        raise ValueError('"page" must be a positive 1-based integer.')
    scan_page = get_scan_page(scan, source_page - 1)
    if isinstance(scan_page, pymupdf.Page):
        width, height = scan_page.rect.width, scan_page.rect.height
    else:
        width, height = scan_page.size

    page_width = 842 if width > height * 1.12 else 595
    scan_width = page_width - 2 * MARGIN
    scan_height = scan_width * height / width
    header = header_html(spec, source_page)
    highlights, body = prepare_entries(spec)
    body_gap = GAP if body else 0
    available = MAX_PAGE_HEIGHT - scan_height - 2 * MARGIN - GAP - body_gap
    header_height = html_height(header, scan_width, available)
    body_height = html_height(body, scan_width, available - header_height)

    scan_top = MARGIN + header_height + GAP
    scan_rect = pymupdf.Rect(MARGIN, scan_top, page_width - MARGIN, scan_top + scan_height)
    body_top = scan_rect.y1 + body_gap
    page = output.new_page(width=page_width, height=body_top + body_height + MARGIN)
    place_html(page, MARGIN, header_height, header)
    place_scan(page, scan_rect, scan_page)
    for x0, y0, x1, y1 in highlights:
        rect = pymupdf.Rect(
            scan_rect.x0 + x0 * scan_width, scan_top + y0 * scan_height,
            scan_rect.x0 + x1 * scan_width, scan_top + y1 * scan_height,
        )
        page.draw_rect(rect, color=AMBER, fill=FILL, width=0.9, fill_opacity=0.18)
    place_html(page, body_top, body_height, body)


def render(job_path, output_path):
    job = json.loads(job_path.read_text(encoding="utf-8-sig"))
    if not isinstance(job, dict):
        raise ValueError("The job must be a JSON object.")
    source = text_field(job, "source")
    if not source:
        raise ValueError('The job needs a "source" file path.')
    source_path = job_path.parent / source
    if output_path.resolve() in {source_path.resolve(), job_path.resolve()}:
        raise ValueError("The output path must differ from the source scan and job file.")
    pages = job.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError('The job needs a nonempty "pages" array.')

    with open_scan(source_path) as scan, pymupdf.open() as output:
        for index, spec in enumerate(pages, start=1):
            if not isinstance(spec, dict):
                raise ValueError(f"Output page {index}: expected a JSON object.")
            try:
                render_page(output, scan, spec)
            except (ValueError, RuntimeError) as error:
                raise ValueError(f"Output page {index}: {error}") from error
        with TemporaryDirectory(prefix=".render-pdf-", dir=output_path.parent) as temporary:
            staged_pdf = Path(temporary) / "render.pdf"
            output.save(staged_pdf, garbage=3, deflate=True)
            os.replace(staged_pdf, output_path)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, epilog=JOB_EXAMPLE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to the JSON job.")
    parser.add_argument("--output", required=True, type=Path, help="Path to the output PDF.")
    args = parser.parse_args()
    try:
        render(args.input, args.output)
    except (OSError, ValueError, RuntimeError, Image.DecompressionBombError) as error:
        parser.exit(1, f"render_pdf: {error}\n")
    print(args.output)


if __name__ == "__main__":
    try:
        import pymupdf
        from PIL import Image, ImageOps
    except ImportError as error:
        raise SystemExit('Install dependencies with: python -m pip install "PyMuPDF>=1.26" Pillow') from error
    main()
