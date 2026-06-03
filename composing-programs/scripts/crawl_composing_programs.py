"""
Crawl Composing Programs chapter links and convert all chapters to Markdown.

Usage:
    uv run python composing-programs/scripts/crawl_composing_programs.py

The script intentionally uses only requests and the Python standard library.
It writes:
    composing-programs/chapters/chapter_urls.json
    composing-programs/chapters/chapter_urls.md
    composing-programs/chapters/*.md
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin

import requests


BASE_URL = "https://www.composingprograms.com/"
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "chapters"


@dataclass(frozen=True)
class ChapterLink:
    number: str
    title: str
    url: str


def fetch_html(url: str) -> str:
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    return response.content.decode("utf-8")


def clean_text(text: str) -> str:
    text = unescape(text)
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def slug_from_url(url: str) -> str:
    return Path(url.split("#", 1)[0]).stem


class ChapterIndexParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._active_href: str | None = None
        self._active_text: list[str] = []
        self.links: list[ChapterLink] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return

        attrs_dict = dict(attrs)
        href = attrs_dict.get("href")
        if href and re.fullmatch(r"\./pages/\d{2}-.+\.html", href):
            self._active_href = href
            self._active_text = []

    def handle_data(self, data: str) -> None:
        if self._active_href:
            self._active_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or not self._active_href:
            return

        text = clean_text("".join(self._active_text))
        match = re.match(r"^(\d+\.\d+)\s+(.+)$", text)
        if match:
            self.links.append(
                ChapterLink(
                    number=match.group(1),
                    title=match.group(2),
                    url=urljoin(self.base_url, self._active_href),
                )
            )

        self._active_href = None
        self._active_text = []


def collect_chapter_links(index_html: str, base_url: str = BASE_URL) -> list[ChapterLink]:
    parser = ChapterIndexParser(base_url)
    parser.feed(index_html)
    return parser.links


class BodyExtractor(HTMLParser):
    """Extract the main text area from the first h1 through the continue link."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.started = False
        self.finished = False
        self.depth = 0
        self.parts: list[str] = []
        self._start_tag: str | None = None
        self._start_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.finished:
            return

        if not self.started:
            if tag == "h1":
                self._start_tag = tag
                self._start_text = []
            return

        if tag == "p" and any(name == "class" and value == "copyright" for name, value in attrs):
            self.finished = True
            return

        self.depth += 1
        self.parts.append(self.get_starttag_text() or f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.started and not self.finished:
            self.parts.append(self.get_starttag_text() or f"<{tag} />")

    def handle_endtag(self, tag: str) -> None:
        if self.finished:
            return

        if not self.started:
            if self._start_tag == tag:
                text = clean_text("".join(self._start_text))
                if text.startswith("Chapter "):
                    self.started = True
                    self.parts.append(f"<h1>{escape(text)}</h1>")
                self._start_tag = None
                self._start_text = []
            return

        if tag == "p":
            recent = clean_text("".join(self.parts[-8:]))
            if recent.startswith("Continue:"):
                self.finished = True
                return

        self.parts.append(f"</{tag}>")
        self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if self.finished:
            return
        if self._start_tag and not self.started:
            self._start_text.append(data)
        elif self.started:
            self.parts.append(escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")


def extract_main_body(html: str) -> str:
    inner_content_index = html.find('<div class="inner-content">')
    if inner_content_index != -1:
        body = html[inner_content_index:]
    else:
        parser = BodyExtractor()
        parser.feed(html)
        body = "".join(parser.parts)

    for sentinel in ("<p><i>Continue</i>:", "<footer"):
        index = body.find(sentinel)
        if index != -1:
            body = body[:index]
            break
    return body


class MarkdownConverter(HTMLParser):
    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.blocks: list[str] = []
        self.inline: list[str] = []
        self.block_stack: list[str] = []
        self.list_stack: list[str] = []
        self.link_stack: list[tuple[str, list[str]]] = []
        self.heading_level: int | None = None
        self.pre_lines: list[str] | None = None
        self.code_depth = 0
        self.blockquote_depth = 0
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.skip_depth:
            self.skip_depth += 1
            return

        attrs_dict = dict(attrs)
        classes = set((attrs_dict.get("class") or "").split())

        if tag in {"script", "style"} or classes.intersection({"pylab", "youtube"}):
            self.skip_depth = 1
            return

        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.flush_inline()
            self.heading_level = int(tag[1])
            self.inline = []
        elif tag == "p":
            self.flush_inline()
            self.inline = []
            self.block_stack.append("p")
        elif tag == "blockquote":
            self.flush_inline()
            self.blockquote_depth += 1
        elif tag in {"ul", "ol"}:
            self.flush_inline()
            self.list_stack.append(tag)
        elif tag == "li":
            self.flush_inline()
            self.inline = []
            self.block_stack.append("li")
        elif tag == "pre":
            self.flush_inline()
            self.pre_lines = []
        elif tag == "code":
            if self.pre_lines is None:
                self.inline.append("`")
            self.code_depth += 1
        elif tag == "strong":
            self.inline.append("**")
        elif tag == "em":
            self.inline.append("*")
        elif tag == "a":
            href = attrs_dict.get("href")
            if href:
                self.link_stack.append((urljoin(self.page_url, href), self.inline))
                self.inline = []
        elif tag == "br":
            self.inline.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.skip_depth:
            self.skip_depth -= 1
            return

        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and self.heading_level:
            text = clean_text("".join(self.inline))
            if text:
                self.add_block(f"{'#' * self.heading_level} {text}")
            self.inline = []
            self.heading_level = None
        elif tag == "p":
            text = clean_text("".join(self.inline))
            if text:
                self.add_block(text)
            self.inline = []
            if self.block_stack and self.block_stack[-1] == "p":
                self.block_stack.pop()
        elif tag == "blockquote":
            self.flush_inline()
            self.blockquote_depth = max(0, self.blockquote_depth - 1)
        elif tag in {"ul", "ol"}:
            self.flush_inline()
            if self.list_stack:
                self.list_stack.pop()
        elif tag == "li":
            text = clean_text("".join(self.inline))
            if text:
                marker = "1." if self.list_stack and self.list_stack[-1] == "ol" else "-"
                indent = "  " * max(0, len(self.list_stack) - 1)
                self.add_block(f"{indent}{marker} {text}")
            self.inline = []
            if self.block_stack and self.block_stack[-1] == "li":
                self.block_stack.pop()
        elif tag == "pre":
            code = "".join(self.pre_lines or []).strip("\n")
            if code:
                self.add_block(f"```python\n{code}\n```")
            self.pre_lines = None
        elif tag == "code":
            self.code_depth = max(0, self.code_depth - 1)
            if self.pre_lines is None:
                self.inline.append("`")
        elif tag == "strong":
            self.inline.append("**")
        elif tag == "em":
            self.inline.append("*")
        elif tag == "a" and self.link_stack:
            href, previous_inline = self.link_stack.pop()
            text = clean_text("".join(self.inline))
            self.inline = previous_inline
            self.inline.append(f"[{text}]({href})" if text else href)

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.pre_lines is not None:
            self.pre_lines.append(unescape(data))
        else:
            self.inline.append(data)

    def add_block(self, block: str) -> None:
        block = clean_text(block)
        if not block:
            return
        if self.blockquote_depth:
            block = "\n".join(f"> {line}" if line else ">" for line in block.splitlines())
        self.blocks.append(block)

    def flush_inline(self) -> None:
        text = clean_text("".join(self.inline))
        if text:
            self.add_block(text)
        self.inline = []

    def markdown(self) -> str:
        self.flush_inline()
        return "\n\n".join(self.blocks).strip() + "\n"


def html_to_markdown(html: str, page_url: str) -> str:
    converter = MarkdownConverter(page_url)
    converter.feed(html)
    return converter.markdown()


def write_chapter_index(chapters: Iterable[ChapterLink], output_dir: Path) -> None:
    chapter_list = list(chapters)
    json_path = output_dir / "chapter_urls.json"
    md_path = output_dir / "chapter_urls.md"

    json_path.write_text(
        json.dumps([chapter.__dict__ for chapter in chapter_list], indent=2, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    lines = ["# Composing Programs Chapter URLs", ""]
    for chapter in chapter_list:
        lines.append(f"- [{chapter.number} {chapter.title}]({chapter.url})")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_chapter(chapter: ChapterLink, output_dir: Path) -> Path:
    html = fetch_html(chapter.url)
    body_html = extract_main_body(html)
    markdown = html_to_markdown(body_html, chapter.url)

    output_path = output_dir / f"{slug_from_url(chapter.url)}.md"
    output_path.write_text(markdown, encoding="utf-8")
    return output_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect Composing Programs chapter URLs and convert all chapters to Markdown."
    )
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    index_html = fetch_html(args.base_url)
    chapters = collect_chapter_links(index_html, args.base_url)
    if not chapters:
        raise RuntimeError("No chapter links were found on the Composing Programs index page.")

    write_chapter_index(chapters, output_dir)

    chapter_paths = []
    for chapter in chapters:
        chapter_path = write_chapter(chapter, output_dir)
        chapter_paths.append(chapter_path)
        print(f"Wrote {chapter.number} {chapter.title}: {chapter_path}")

    print(f"Collected {len(chapters)} chapter URLs.")
    print(f"Wrote {output_dir / 'chapter_urls.json'}")
    print(f"Wrote {output_dir / 'chapter_urls.md'}")
    print(f"Wrote {len(chapter_paths)} chapter Markdown files.")


if __name__ == "__main__":
    main()
