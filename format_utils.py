from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from typing import List, Optional

from PySide6.QtGui import QTextDocument

_MD_STRUCTURE_RE = re.compile(
    r"(^|\n)\s*(#{1,6}\s+|[-*+]\s+|\d+\.\s+|\|.+\|\s*\n\s*\|[\s:\-|]+\||```)|\*\*[^*\n]+\*\*",
    re.MULTILINE,
)

_SKIP_TAGS = {"style", "script", "head", "title", "meta", "link", "xml", "noscript", "svg"}
_BLOCK_TAGS = {"p", "div", "section", "article", "header", "footer", "blockquote", "pre"}
_HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}


def extract_html_fragment(raw_cf_html: bytes | str) -> str:
    """Extract the HTML fragment from a Windows CF_HTML clipboard payload."""
    if not raw_cf_html:
        return ""
    if isinstance(raw_cf_html, (bytes, bytearray)):
        text = bytes(raw_cf_html).decode("utf-8", errors="ignore")
    else:
        text = str(raw_cf_html)

    start_marker = "<!--StartFragment-->"
    end_marker = "<!--EndFragment-->"
    s_idx = text.find(start_marker)
    e_idx = text.find(end_marker)
    if s_idx != -1 and e_idx != -1 and e_idx > s_idx:
        return text[s_idx + len(start_marker) : e_idx]

    # Fallback: strip CF_HTML header lines before first '<'
    lt = text.find("<")
    return text[lt:] if lt != -1 else ""


def _is_bold_style(style: str) -> bool:
    if not style:
        return False
    m = re.search(r"font-weight\s*:\s*([^;]+)", style, re.IGNORECASE)
    if not m:
        return False
    val = m.group(1).strip().lower()
    if val in ("bold", "bolder"):
        return True
    try:
        return int(val) >= 600
    except ValueError:
        return False


class _CleanHTMLToMarkdown(HTMLParser):
    """Lightweight HTML -> Markdown converter designed for WPS / Word / Browser clipboard fragments."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: List[str] = []

        # Track whether meaningful rich structure exists
        self.has_table = False
        self.has_heading = False
        self.has_list = False
        self.bold_chars = 0
        self.normal_chars = 0

        # List state
        self._list_stack: List[tuple[str, int]] = []  # [("ul"|"ol", counter)]
        # Inline bold stack
        self._bold_stack: List[bool] = []
        self._in_code = False
        self._in_pre = False
        self._heading_level = 0

        # Table state
        self._in_table = False
        self._table_rows: List[List[str]] = []
        self._current_row: List[str] = []
        self._in_cell = False
        self._cell_parts: List[str] = []

    def _emit(self, s: str) -> None:
        if self._in_cell:
            self._cell_parts.append(s)
        else:
            self._parts.append(s)

    def _ensure_blank_line(self) -> None:
        if self._in_cell:
            return
        joined = "".join(self._parts[-3:])
        if not joined:
            return
        if joined.endswith("\n\n"):
            return
        if joined.endswith("\n"):
            self._parts.append("\n")
        else:
            self._parts.append("\n\n")

    def _ensure_newline(self) -> None:
        if self._in_cell:
            if self._cell_parts and not self._cell_parts[-1].endswith(" "):
                self._cell_parts.append(" ")
            return
        if self._parts and not self._parts[-1].endswith("\n"):
            self._parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        style = attr_map.get("style", "")

        if t == "table":
            self.has_table = True
            self._in_table = True
            self._table_rows = []
            self._ensure_blank_line()
            return
        if self._in_table:
            if t == "tr":
                self._current_row = []
                return
            if t in ("td", "th"):
                self._in_cell = True
                self._cell_parts = []
                return

        if t in _HEADING_TAGS:
            self.has_heading = True
            self._heading_level = _HEADING_TAGS[t]
            self._ensure_blank_line()
            self._emit("#" * self._heading_level + " ")
            return

        if t == "ul":
            self.has_list = True
            if not self._list_stack:
                self._ensure_blank_line()
            else:
                self._ensure_newline()
            self._list_stack.append(("ul", 0))
            return
        if t == "ol":
            self.has_list = True
            if not self._list_stack:
                self._ensure_blank_line()
            else:
                self._ensure_newline()
            self._list_stack.append(("ol", 0))
            return
        if t == "li":
            self.has_list = True
            self._ensure_newline()
            indent = "  " * max(0, len(self._list_stack) - 1)
            if self._list_stack and self._list_stack[-1][0] == "ol":
                kind, count = self._list_stack[-1]
                count += 1
                self._list_stack[-1] = (kind, count)
                self._emit(f"{indent}{count}. ")
            else:
                self._emit(f"{indent}- ")
            return

        if t == "br":
            self._emit(" " if self._in_cell else "\n")
            return

        if t == "pre":
            self._in_pre = True
            self._ensure_blank_line()
            self._emit("```\n")
            return
        if t == "code" and not self._in_pre:
            self._in_code = True
            self._emit("`")
            return

        if t in _BLOCK_TAGS:
            if not self._in_cell and not self._list_stack:
                self._ensure_blank_line()
            elif not self._in_cell:
                self._ensure_newline()
            if t == "blockquote":
                self._emit("> ")

        # Bold tracking (only when not inside heading/code/table header)
        is_bold = t in ("b", "strong") or _is_bold_style(style)
        if is_bold and not self._heading_level and not self._in_pre and not self._in_code:
            was_bold = any(self._bold_stack)
            self._bold_stack.append(True)
            if not was_bold:
                self._emit("**")
        else:
            self._bold_stack.append(False)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return

        if t == "table" and self._in_table:
            self._flush_table()
            self._in_table = False
            return
        if self._in_table:
            if t in ("td", "th") and self._in_cell:
                cell_text = re.sub(r"\s+", " ", "".join(self._cell_parts)).strip()
                cell_text = cell_text.replace("|", "\\|")
                self._current_row.append(cell_text)
                self._in_cell = False
                self._cell_parts = []
                return
            if t == "tr":
                if any(c for c in self._current_row):
                    self._table_rows.append(self._current_row)
                self._current_row = []
                return

        if t in _HEADING_TAGS:
            self._heading_level = 0
            self._ensure_blank_line()
            return

        if t in ("ul", "ol"):
            if self._list_stack:
                self._list_stack.pop()
            if not self._list_stack:
                self._ensure_blank_line()
            return
        if t == "li":
            self._ensure_newline()
            return

        if t == "pre":
            self._in_pre = False
            self._ensure_newline()
            self._emit("```\n\n")
            return
        if t == "code" and not self._in_pre:
            self._in_code = False
            self._emit("`")
            return

        if self._bold_stack:
            popped = self._bold_stack.pop()
            if popped and not any(self._bold_stack):
                self._emit("**")

        if t in _BLOCK_TAGS:
            if not self._in_cell:
                self._ensure_newline()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        if self._in_pre:
            self._emit(data)
            return
        # Collapse HTML source indentation/newlines into single spaces
        cleaned = re.sub(r"[\r\n\t]+", " ", data)
        cleaned = re.sub(r" {2,}", " ", cleaned)
        if not cleaned or (cleaned == " " and not self._parts):
            return
        visible_len = len(cleaned.strip())
        if visible_len:
            if any(self._bold_stack):
                self.bold_chars += visible_len
            else:
                self.normal_chars += visible_len
        self._emit(cleaned)

    def _flush_table(self) -> None:
        if not self._table_rows:
            return
        col_count = max(len(r) for r in self._table_rows)
        if col_count == 0:
            return
        lines: List[str] = []
        for idx, row in enumerate(self._table_rows):
            padded = row + [""] * (col_count - len(row))
            lines.append("| " + " | ".join(padded) + " |")
            if idx == 0:
                lines.append("| " + " | ".join(["---"] * col_count) + " |")
        self._parts.append("\n".join(lines) + "\n\n")

    def get_markdown(self) -> str:
        raw = "".join(self._parts)
        # Clean empty bold markers like ** ** or ****
        raw = re.sub(r"\*\*\s*\*\*", "", raw)
        # Normalize spaces around bold markers inside lines
        raw = re.sub(r"[ \t]+\n", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip("\r\n")


def html_to_structured_markdown(raw_cf_html: bytes | str) -> Optional[str]:
    """Convert rich clipboard HTML (WPS/Word/Web) to compact Markdown only when real structure exists."""
    fragment = extract_html_fragment(raw_cf_html)
    if not fragment:
        return None

    parser = _CleanHTMLToMarkdown()
    try:
        parser.feed(fragment)
        parser.close()
    except Exception:
        return None

    # Only switch to rich Markdown mode if there is genuine formatting structure:
    # tables, headings, lists, or selective bold (mixed bold + normal text, not 100% bold).
    has_selective_bold = parser.bold_chars > 0 and parser.normal_chars > 0
    if not (parser.has_table or parser.has_heading or parser.has_list or has_selective_bold):
        return None

    md = parser.get_markdown()
    return md if md.strip() else None


def clean_llm_markdown(text: str) -> str:
    """Unwrap outer ```markdown / ``` fences emitted by LLMs and fix mismatched Markdown table columns."""
    if not text:
        return ""
    s = text.strip("\r\n")

    # 1. Strip outer fenced code block like ```markdown ... ``` or ``` ... ```
    fence_match = re.match(
        r"^\s*```([a-zA-Z0-9_-]*)\s*\r?\n(.*?)\r?\n\s*```\s*$",
        s,
        re.DOTALL,
    )
    if fence_match:
        lang = (fence_match.group(1) or "").strip().lower()
        inner = fence_match.group(2).strip("\r\n")
        # Unwrap if fence is markdown/text/empty OR contains a Markdown table
        if lang in ("", "markdown", "md", "text", "plaintext", "txt") or re.search(
            r"^\s*\|.+\|\s*$", inner, re.MULTILINE
        ):
            s = inner

    # 2. Normalize Markdown tables so header/separator/body column counts match strictly
    lines = s.splitlines()
    out_lines: List[str] = []
    i = 0
    while i < len(lines):
        if (
            i + 1 < len(lines)
            and "|" in lines[i]
            and re.match(r"^\s*\|?[\s:\-|]+\|[\s:\-|]*$", lines[i + 1])
            and "-" in lines[i + 1]
        ):
            table_block: List[str] = []
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                table_block.append(lines[i])
                i += 1
            out_lines.extend(_normalize_md_table_block(table_block))
        else:
            out_lines.append(lines[i])
            i += 1

    return "\n".join(out_lines).strip("\r\n")


def _split_md_row(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _normalize_md_table_block(block: List[str]) -> List[str]:
    if len(block) < 2:
        return block
    parsed = [_split_md_row(ln) for ln in block]
    header = parsed[0]
    body = parsed[2:]

    # Trim trailing completely empty columns (a common vision-model artifact)
    max_cols = max(len(r) for r in [header] + body)
    while max_cols > 1:
        col_empty = True
        for row in [header] + body:
            if max_cols - 1 < len(row) and row[max_cols - 1] != "":
                col_empty = False
                break
        if col_empty:
            max_cols -= 1
        else:
            break

    cleaned_body: List[List[str]] = []
    for row in body:
        padded = (row + [""] * max_cols)[:max_cols]
        # Drop completely empty rows (e.g. blank spreadsheet rows or model artifacts)
        if not any(cell.strip() for cell in padded):
            continue
        # Merge orphan vertically-centered ID row (e.g. `| 8.4 | | | | | |`) into previous row's empty col 0
        if (
            cleaned_body
            and max_cols >= 2
            and padded[0].strip()
            and not any(cell.strip() for cell in padded[1:])
            and not cleaned_body[-1][0].strip()
        ):
            cleaned_body[-1][0] = padded[0]
            continue
        cleaned_body.append(padded)

    norm_lines: List[str] = []
    hdr = (header + [""] * max_cols)[:max_cols]
    norm_lines.append("| " + " | ".join(hdr) + " |")
    norm_lines.append("| " + " | ".join(["---"] * max_cols) + " |")
    for row in cleaned_body:
        norm_lines.append("| " + " | ".join(row) + " |")
    return norm_lines


def looks_like_rich_markdown(text: str) -> bool:
    """Return True if text contains Markdown headings, tables, lists, code fences, or bold."""
    if not text:
        return False
    cleaned = clean_llm_markdown(text)
    return bool(_MD_STRUCTURE_RE.search(cleaned))


_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_BR_PLACEHOLDER = "ZZXBRXZZ"


def _md_to_body_html(md_text: str) -> str:
    cleaned = clean_llm_markdown(md_text)
    # Preserve <br> line breaks inside Markdown table cells (Qt6 setMarkdown strips raw HTML <br>)
    protected = _BR_TAG_RE.sub(_BR_PLACEHOLDER, cleaned)
    doc = QTextDocument()
    doc.setMarkdown(protected)
    full = doc.toHtml()
    m = re.search(r"<body[^>]*>(.*)</body>", full, re.IGNORECASE | re.DOTALL)
    body = m.group(1).strip() if m else html_lib.escape(cleaned).replace("\n", "<br/>")
    return body.replace(_BR_PLACEHOLDER, "<br/>")


def markdown_to_display_html(md_text: str) -> str:
    """Render Markdown as dark-theme HTML for TranslationPopup's QTextEdit."""
    body = _md_to_body_html(md_text)
    return (
        "<html><head><style>"
        "body { color: #F4F4F5; font-family: 'Microsoft YaHei UI', 'Segoe UI', sans-serif; font-size: 14px; line-height: 1.5; }"
        "p { margin: 4px 0 8px 0; }"
        "h1 { font-size: 18px; font-weight: 700; color: #FFFFFF; margin: 8px 0 6px 0; }"
        "h2 { font-size: 16px; font-weight: 700; color: #FFFFFF; margin: 8px 0 5px 0; }"
        "h3, h4, h5, h6 { font-size: 14px; font-weight: 700; color: #E4E4E7; margin: 6px 0 4px 0; }"
        "ul, ol { margin: 4px 0 8px 0; padding-left: 20px; }"
        "li { margin: 2px 0; }"
        "table { border-collapse: collapse; margin: 6px 0 10px 0; width: 100%; }"
        "th, td { border: 1px solid #3F3F46; padding: 5px 8px; text-align: left; }"
        "th { background-color: #27272A; font-weight: 700; color: #FFFFFF; }"
        "pre { background-color: #18181B; border: 1px solid #27272A; padding: 6px 8px; font-family: Consolas, monospace; font-size: 13px; }"
        "code { background-color: #27272A; font-family: Consolas, monospace; font-size: 13px; }"
        "blockquote { border-left: 3px solid #6366F1; margin: 4px 0; padding-left: 8px; color: #D4D4D8; }"
        "</style></head><body>"
        f"{body}"
        "</body></html>"
    )


def markdown_to_clipboard_html(md_text: str) -> str:
    """Render Markdown as clean light-background HTML suitable for pasting into WPS / Word / Email."""
    body = _md_to_body_html(md_text)
    return (
        "<html><head><meta charset='utf-8'><style>"
        "body { color: #1F2937; font-family: 'Microsoft YaHei', 'Segoe UI', sans-serif; font-size: 10.5pt; line-height: 1.5; }"
        "p { margin: 4px 0 6px 0; }"
        "h1 { font-size: 16pt; font-weight: 700; margin: 8px 0 4px 0; }"
        "h2 { font-size: 14pt; font-weight: 700; margin: 8px 0 4px 0; }"
        "h3, h4 { font-size: 12pt; font-weight: 700; margin: 6px 0 4px 0; }"
        "ul, ol { margin: 4px 0 6px 0; padding-left: 22px; }"
        "li { margin: 2px 0; }"
        "table { border-collapse: collapse; margin: 6px 0; }"
        "th, td { border: 1px solid #BFBFBF; padding: 4px 8px; text-align: left; }"
        "th { background-color: #F3F4F6; font-weight: 700; }"
        "pre, code { font-family: Consolas, monospace; background-color: #F3F4F6; }"
        "</style></head><body>"
        f"{body}"
        "</body></html>"
    )
