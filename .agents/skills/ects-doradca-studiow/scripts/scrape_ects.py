#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Scraper kart przedmiotow (PDF) i katalogu kierunkow ECTS Politechniki Gdanskiej.

Uzycie:
    uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py https://ects.pg.edu.pl/pl/courses/18676
    uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py --search "Informatyka" --cycle II
    uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py --search "Informatyka" --cycle I --structure-only
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import ClassVar

USER_AGENT = "Mozilla/5.0 (compatible; PG-ECTS-Scraper/1.0)"
DEFAULT_CATALOG_BASE_PL = "https://ects.pg.edu.pl/pl/courses"
DEFAULT_CATALOG_BASE_EN = "https://ects.pg.edu.pl/en/courses"

MAX_FOLDER_LEN = 80
MAX_SAFE_PATH_LEN = 245

CARD_PDF_RE = re.compile(r"/subjects/(\d+)/card\.pdf$", re.IGNORECASE)
COURSE_URL_RE = re.compile(
    r"^/(pl|en)/courses/(\d+)(?:/subjects)?/?$", re.IGNORECASE
)
SUBCOURSE_RE = re.compile(
    r"/courses/(\d+)/subcourses/(\d+)(?:/subjects)?/?$", re.IGNORECASE
)
SPEC_PREFIX_RE = re.compile(r"^\s*(?:Specjalność|Specialization)\s*:\s*", re.IGNORECASE)
SEMESTER_RE = re.compile(r"(?:Semestr|Semester)\s*:?\s*(\d+)", re.IGNORECASE)

NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, OSError)
FETCH_ERRORS = (RuntimeError, *NETWORK_ERRORS)
DOWNLOAD_ERRORS = (RuntimeError, ValueError, *NETWORK_ERRORS)

MONTH_MAP: dict[str, int] = {
    # Polish (nominative, genitive, ASCII)
    "styczen": 1,
    "styczeń": 1,
    "stycznia": 1,
    "luty": 2,
    "lutego": 2,
    "marzec": 3,
    "marca": 3,
    "kwiecien": 4,
    "kwiecień": 4,
    "kwietnia": 4,
    "maj": 5,
    "maja": 5,
    "czerwiec": 6,
    "czerwca": 6,
    "lipiec": 7,
    "lipca": 7,
    "sierpien": 8,
    "sierpień": 8,
    "sierpnia": 8,
    "wrzesien": 9,
    "wrzesień": 9,
    "wrzesnia": 9,
    "września": 9,
    "pazdziernik": 10,
    "październik": 10,
    "pazdziernika": 10,
    "października": 10,
    "listopad": 11,
    "listopada": 11,
    "grudzien": 12,
    "grudzień": 12,
    "grudnia": 12,
    # English
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}


@dataclass(frozen=True)
class Specialization:
    name: str
    url: str
    subcourse_id: str | None = None


@dataclass
class SubjectCard:
    subject_id: str
    url: str
    subject_name: str | None = None
    semester: int | None = None
    is_elective: bool = False
    elective_group: str | None = None
    ects: str | None = None
    pdf_filename: str | None = None
    downloaded: bool = False


@dataclass(frozen=True)
class CatalogEntry:
    course_id: str
    url: str
    name: str
    cycle: str | None = None
    mode: str | None = None
    language: str | None = None
    intake_label: str | None = None
    intake_date: date | None = None
    faculty: str | None = None


def _configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            try:
                stream.reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass


def _fs_path(path: Path) -> Path:
    """Apply Windows extended-length prefix when resolved path >= MAX_SAFE_PATH_LEN."""
    if os.name != "nt":
        return path
    resolved_str = str(path.resolve())
    if resolved_str.startswith("\\\\?\\"):
        return Path(resolved_str)
    if len(resolved_str) >= MAX_SAFE_PATH_LEN:
        if resolved_str.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + resolved_str[2:])
        return Path("\\\\?\\" + resolved_str)
    return path


def sanitize_filename(name: str, fallback: str = "item") -> str:
    cleaned = " ".join(name.split()).strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned)
    cleaned = cleaned.rstrip(". ")
    return cleaned or fallback


def clamp_folder_name(
    name: str, max_len: int = MAX_FOLDER_LEN, suffix: str = ""
) -> str:
    if suffix:
        avail = max(1, max_len - len(suffix))
        base = name[:avail].rstrip(". ")
        if not base:
            base = "folder"[:avail]
        return f"{base}{suffix}"
    if len(name) <= max_len:
        return name
    clamped = name[:max_len].rstrip(". ")
    return clamped or name[:max_len]


def budget_pdf_filename(
    base_name: str,
    subject_id: str,
    target_dir: Path | None = None,
    max_path_len: int = MAX_SAFE_PATH_LEN,
) -> str:
    """Build `<base>-<subject_id>.pdf` keeping resolved path <= max_path_len where possible."""
    suffix = f"-{subject_id}.pdf"
    clean_base = sanitize_filename(base_name, fallback="subject")
    if clean_base.endswith(f"-{subject_id}") and len(clean_base) > len(subject_id) + 1:
        clean_base = (
            clean_base[: -(len(subject_id) + 1)].rstrip(". -") or "subject"
        )

    max_fname_len = 180
    if target_dir is not None:
        dir_len = len(str(target_dir.resolve()))
        budget = max_path_len - dir_len - 1
        max_fname_len = min(max_fname_len, budget)

    avail_base = max_fname_len - len(suffix)
    if avail_base < 8:
        if target_dir is not None:
            dir_len = len(str(target_dir.resolve()))
            if dir_len + 1 + 8 + len(suffix) <= max_path_len:
                avail_base = 8
            else:
                avail_base = max(1, avail_base)
        else:
            avail_base = 8

    if len(clean_base) > avail_base:
        clean_base = clean_base[:avail_base].rstrip(". ")
        if not clean_base:
            clean_base = "subj"[:avail_base] or "s"

    return f"{clean_base}{suffix}"


def _find_existing_subject_pdf(target_dir: Path, subject_id: str) -> Path | None:
    fs_dir = _fs_path(target_dir)
    if not fs_dir.is_dir():
        return None
    suffix = f"-{subject_id}.pdf".lower()
    matches: list[Path] = []
    try:
        with os.scandir(fs_dir) as entries:
            for entry in entries:
                if entry.name.lower().endswith(suffix):
                    cand = target_dir / entry.name
                    fs_cand = _fs_path(cand)
                    try:
                        if fs_cand.is_file() and fs_cand.stat().st_size > 0:
                            matches.append(cand)
                    except OSError:
                        continue
    except OSError:
        return None
    if matches:
        matches.sort(key=lambda p: p.name)
        return matches[0]
    return None


def _dir_has_pdfs(folder: Path) -> bool:
    fs_dir = _fs_path(folder)
    if not fs_dir.is_dir():
        return False
    try:
        with os.scandir(fs_dir) as entries:
            for entry in entries:
                if entry.name.lower().endswith(".pdf") and entry.is_file():
                    return True
    except OSError:
        return False
    return False


def _read_manifest_safe(manifest_path: Path) -> dict | None:
    fs_path = _fs_path(manifest_path)
    if not fs_path.is_file():
        return None
    try:
        data = json.loads(fs_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._in_a = False
        self._href = ""
        self._a_text: list[str] = []

        self._in_h1 = False
        self._h1_text: list[str] = []
        self.h1_list: list[str] = []

        self._modal_depth = 0
        self._in_modal_strong = False
        self._modal_strong_text: list[str] = []
        self.modal_course_name: str | None = None

        self._spec_div_depth = 0
        self._in_speciality_strong = False
        self._speciality_strong_text: list[str] = []
        self.speciality_strong: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""

        if tag == "div":
            if self._modal_depth > 0:
                self._modal_depth += 1
            elif "modal-body" in cls.split():
                self._modal_depth = 1

            if self._spec_div_depth > 0:
                self._spec_div_depth += 1
            elif "course-speciality" in cls.split():
                self._spec_div_depth = 1

        if tag == "a":
            self._in_a = True
            self._href = attr_map.get("href") or ""
            self._a_text = []

        if tag == "h1":
            self._in_h1 = True
            self._h1_text = []

        if tag == "strong" and self._modal_depth > 0 and self.modal_course_name is None:
            self._in_modal_strong = True
            self._modal_strong_text = []

        if (
            tag == "strong"
            and self._spec_div_depth > 0
            and self.speciality_strong is None
        ):
            self._in_speciality_strong = True
            self._speciality_strong_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_a:
            text = " ".join("".join(self._a_text).split())
            self.links.append((self._href, text))
            self._in_a = False

        if tag == "h1" and self._in_h1:
            text = " ".join("".join(self._h1_text).split())
            if text:
                self.h1_list.append(text)
            self._in_h1 = False

        if tag == "strong" and self._in_modal_strong:
            self.modal_course_name = " ".join("".join(self._modal_strong_text).split())
            self._in_modal_strong = False

        if tag == "strong" and self._in_speciality_strong:
            self.speciality_strong = " ".join(
                "".join(self._speciality_strong_text).split()
            )
            self._in_speciality_strong = False

        if tag == "div":
            if self._modal_depth > 0:
                self._modal_depth -= 1
            if self._spec_div_depth > 0:
                self._spec_div_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._a_text.append(data)
        if self._in_h1:
            self._h1_text.append(data)
        if self._in_modal_strong:
            self._modal_strong_text.append(data)
        if self._in_speciality_strong:
            self._speciality_strong_text.append(data)


class SubjectsPageParser(HTMLParser):
    """Strukturalny parser strony /subjects wyciagajacy przedmioty, semestry, ECTS i moduly obieralne."""

    SKIP_CELL_TEXTS: ClassVar[frozenset[str]] = frozenset(
        {
            "pobierz",
            "download",
            "e",
            "z",
            "z/e",
            "e/z",
            "-",
            "w",
            "c",
            "ć",
            "l",
            "p",
            "s",
            "razem",
            "total",
        }
    )

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.cards: list[SubjectCard] = []
        self._seen_ids: set[str] = set()

        self.speciality_strong: str | None = None
        self.h1_list: list[str] = []

        self._spec_div_depth = 0
        self._in_speciality_strong = False
        self._speciality_strong_text: list[str] = []

        self._in_h1 = False
        self._h1_text: list[str] = []

        self._in_strong = False
        self._strong_text: list[str] = []
        self._current_semester: int | None = None

        self._row_depth = 0
        self._module_depth = 0
        self._subject_collapse_depth = 0

        self._row_title: str | None = None
        self._row_ects: str | None = None

        self._last_module_item_name: str | None = None
        self._last_module_item_ects: str | None = None
        self._current_collapse_ects: str | None = None

        self._aria_to_name: dict[str, str] = {}
        self._current_collapse_id: str | None = None

        self._in_a = False
        self._a_href = ""
        self._a_aria_controls = ""
        self._a_text: list[str] = []

        self._in_cell_inner = False
        self._cell_inner_text: list[str] = []

        self._expect_ects_value = False
        self._ects_val_text: list[str] = []

    def _reset_row_state(self) -> None:
        self._row_title = None
        self._row_ects = None
        self._last_module_item_name = None
        self._last_module_item_ects = None
        self._current_collapse_ects = None
        self._current_collapse_id = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        cls_tokens = set(cls.split())
        elem_id = attr_map.get("id") or ""

        if tag == "div":
            if self._spec_div_depth > 0:
                self._spec_div_depth += 1
            elif "course-speciality" in cls_tokens:
                self._spec_div_depth = 1

            if self._row_depth > 0:
                self._row_depth += 1
            elif "data-table__row" in cls_tokens:
                self._row_depth = 1
                self._reset_row_state()

            if self._module_depth > 0:
                self._module_depth += 1
            elif elem_id.startswith("collapse_module_"):
                self._module_depth = 1
                self._last_module_item_name = None
                self._last_module_item_ects = None

            if self._subject_collapse_depth > 0:
                self._subject_collapse_depth += 1
            elif elem_id.startswith("subject_"):
                self._subject_collapse_depth = 1
                self._current_collapse_id = elem_id
                self._current_collapse_ects = None

        if tag == "span" and "cell__inner" in cls_tokens:
            self._in_cell_inner = True
            self._cell_inner_text = []

        if tag == "a":
            self._in_a = True
            self._a_href = attr_map.get("href") or ""
            self._a_aria_controls = attr_map.get("aria-controls") or ""
            self._a_text = []

        if tag == "h1":
            self._in_h1 = True
            self._h1_text = []

        if tag == "strong":
            self._in_strong = True
            self._strong_text = []
            if self._spec_div_depth > 0 and self.speciality_strong is None:
                self._in_speciality_strong = True
                self._speciality_strong_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "strong" and self._in_strong:
            stext = " ".join("".join(self._strong_text).split())
            sem_m = SEMESTER_RE.search(stext)
            if sem_m:
                self._current_semester = int(sem_m.group(1))
            elif stext.upper() == "ECTS" and self._subject_collapse_depth > 0:
                self._expect_ects_value = True
                self._ects_val_text = []

            if self._in_speciality_strong:
                self.speciality_strong = " ".join(
                    "".join(self._speciality_strong_text).split()
                )
                self._in_speciality_strong = False

            self._in_strong = False

        if tag == "span" and self._in_cell_inner:
            ctext = " ".join("".join(self._cell_inner_text).split())
            self._in_cell_inner = False
            if ctext:
                is_num = bool(re.fullmatch(r"\d+(?:[.,]\d+)?", ctext))
                if self._module_depth > 0:
                    if is_num and self._last_module_item_ects is None:
                        self._last_module_item_ects = ctext.replace(",", ".")
                    elif not is_num and ctext.lower() not in self.SKIP_CELL_TEXTS:
                        self._last_module_item_name = ctext
                elif self._row_depth > 0:
                    if is_num and self._row_ects is None:
                        self._row_ects = ctext.replace(",", ".")
                    elif (
                        not is_num
                        and self._row_title is None
                        and ctext.lower() not in self.SKIP_CELL_TEXTS
                    ):
                        self._row_title = ctext

        if tag == "a" and self._in_a:
            atext = " ".join("".join(self._a_text).split())
            href = self._a_href
            aria_ctrl = self._a_aria_controls
            self._in_a = False

            if aria_ctrl.startswith("subject_") and atext:
                self._aria_to_name[aria_ctrl] = atext
                if self._module_depth > 0:
                    self._last_module_item_name = atext
                elif self._row_depth > 0 and self._row_title is None:
                    self._row_title = atext

            abs_url = urllib.parse.urljoin(self.base_url + "/", href)
            card_m = CARD_PDF_RE.search(urllib.parse.urlparse(abs_url).path)
            if card_m:
                subject_id = card_m.group(1)
                if subject_id not in self._seen_ids:
                    self._seen_ids.add(subject_id)
                    in_module = self._module_depth > 0

                    subj_name: str | None = None
                    if (
                        self._current_collapse_id
                        and self._current_collapse_id in self._aria_to_name
                    ):
                        subj_name = self._aria_to_name[self._current_collapse_id]
                    elif in_module:
                        subj_name = self._last_module_item_name
                    else:
                        subj_name = self._row_title

                    ects_val = (
                        self._current_collapse_ects
                        or (self._last_module_item_ects if in_module else None)
                        or self._row_ects
                    )

                    sem_val = self._current_semester
                    if self._current_collapse_id:
                        parts = self._current_collapse_id.split("_")
                        if len(parts) >= 2 and parts[1].isdigit():
                            sem_val = int(parts[1])

                    elective_group = (
                        (self._row_title or "Przedmioty obieralne")
                        if in_module
                        else None
                    )
                    base_name = (
                        sanitize_filename(subj_name, fallback=f"subject-{subject_id}")
                        if subj_name
                        else f"subject-{subject_id}"
                    )
                    pdf_filename = f"{base_name}-{subject_id}.pdf"

                    self.cards.append(
                        SubjectCard(
                            subject_id=subject_id,
                            url=abs_url,
                            subject_name=subj_name,
                            semester=sem_val,
                            is_elective=in_module,
                            elective_group=elective_group,
                            ects=ects_val,
                            pdf_filename=pdf_filename,
                            downloaded=False,
                        )
                    )

                    if in_module:
                        self._last_module_item_name = None
                        self._last_module_item_ects = None

        if tag == "h1" and self._in_h1:
            text = " ".join("".join(self._h1_text).split())
            if text:
                self.h1_list.append(text)
            self._in_h1 = False

        if tag == "div":
            if self._expect_ects_value and not self._in_strong:
                raw_ects = " ".join("".join(self._ects_val_text).split())
                ects_m = re.search(r"\d+(?:[.,]\d+)?", raw_ects)
                if ects_m:
                    self._current_collapse_ects = ects_m.group(0).replace(",", ".")
                    self._expect_ects_value = False

            if self._subject_collapse_depth > 0:
                self._subject_collapse_depth -= 1
                if self._subject_collapse_depth == 0:
                    self._current_collapse_id = None
                    self._expect_ects_value = False

            if self._module_depth > 0:
                self._module_depth -= 1

            if self._row_depth > 0:
                self._row_depth -= 1

            if self._spec_div_depth > 0:
                self._spec_div_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._a_text.append(data)
        if self._in_h1:
            self._h1_text.append(data)
        if self._in_strong:
            self._strong_text.append(data)
        if self._in_speciality_strong:
            self._speciality_strong_text.append(data)
        if self._in_cell_inner:
            self._cell_inner_text.append(data)
        if self._expect_ects_value and not self._in_strong:
            self._ects_val_text.append(data)


def normalize_cycle(raw: str | None) -> str | None:
    if not raw:
        return None
    val = " ".join(raw.lower().split())
    if re.search(
        r"(?:\bii\b|\b2\b|ii\s*stop|2\s*stop|second[- ]cycle|2nd[- ]cycle|magister|\bmaster\b)",
        val,
    ):
        return "II"
    if re.search(
        r"(?:\bi\b|\b1\b|i\s*stop|1\s*stop|first[- ]cycle|1st[- ]cycle|inżynier|inzynier|licencj|\bbachelor\b)",
        val,
    ):
        return "I"
    return None


def normalize_mode(raw: str | None) -> str | None:
    if not raw:
        return None
    val = " ".join(raw.lower().split())
    if re.search(r"(?:niestacjonarn|zaoczn|part[- ]?time)", val):
        return "niestacjonarne"
    if re.search(r"(?:stacjonarn|dzienn|full[- ]?time)", val):
        return "stacjonarne"
    return None


def normalize_language(raw: str | None) -> str | None:
    if not raw:
        return None
    val = " ".join(raw.lower().split())
    if re.search(r"(?:\ben\b|angielsk|english)", val):
        return "en"
    if re.search(r"(?:\bpl\b|polsk|polish)", val):
        return "pl"
    return None


def parse_intake_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = " ".join(raw.lower().split())

    # ISO YYYY-MM-DD
    m_iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass

    # DD.MM.YYYY
    m_dmy = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", text)
    if m_dmy:
        try:
            return date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))
        except ValueError:
            pass

    # MM.YYYY or MM/YYYY
    m_my = re.search(r"\b(\d{1,2})[./](\d{4})\b", text)
    if m_my:
        month, year = int(m_my.group(1)), int(m_my.group(2))
        if 1 <= month <= 12:
            return date(year, month, 1)

    # Month name + year (e.g., "luty 2027 r.", "październik 2026", "February 2027")
    tokens = re.findall(r"[a-zA-ZąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+|\d{4}", text)
    for idx, tok in enumerate(tokens):
        month = MONTH_MAP.get(tok.lower())
        if month is not None:
            for neighbor in (
                tokens[idx + 1] if idx + 1 < len(tokens) else "",
                tokens[idx - 1] if idx - 1 >= 0 else "",
            ):
                if re.fullmatch(r"\d{4}", neighbor):
                    return date(int(neighbor), month, 1)

    return None


def _html_to_text_lines(page_html: str) -> list[str]:
    stripped = re.sub(
        r"(?is)<(script|style|noscript)\b[^>]*>.*?</\1>", " ", page_html
    )
    stripped = re.sub(
        r"(?i)</?(?:div|p|tr|td|th|dt|dd|li|br|h[1-6]|section|header|article)\b[^>]*>",
        "\n",
        stripped,
    )
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    stripped = html.unescape(stripped)
    lines: list[str] = []
    for raw_line in stripped.splitlines():
        cleaned = " ".join(raw_line.split())
        if cleaned:
            lines.append(cleaned)
    return lines


def extract_course_metadata(page_html: str) -> tuple[str | None, str | None]:
    """Extract (cycle, intake) from a PG ECTS course page HTML."""
    lines = _html_to_text_lines(page_html)
    joined = "\n".join(lines)

    cycle: str | None = None
    intake: str | None = None

    cycle_label_re = re.compile(
        r"^(?:Poziom kształcenia|Poziom studiów|Stopień studiów|Education level|Level of study|Cycle)\s*:?\s*(.*)$",
        re.IGNORECASE,
    )
    intake_label_re = re.compile(
        r"^(?:Data rozpoczęcia studiów|Data rozpoczęcia|Nabór|Start date|Date of starting studies|Intake)\s*:?\s*(.*)$",
        re.IGNORECASE,
    )
    stop_labels_re = re.compile(
        r"\b(?:Rok akademicki|Academic year|Poziom kształcenia|Poziom studiów|Forma studiów|"
        r"Form of study|Język wykładowy|Language of instruction|Wydział|Faculty|Specjalno|Kierunek studiów)\b",
        re.IGNORECASE,
    )

    for idx, line in enumerate(lines):
        if cycle is None:
            cm = cycle_label_re.match(line)
            if cm:
                val = cm.group(1).strip()
                if not val and idx + 1 < len(lines):
                    val = lines[idx + 1]
                val = stop_labels_re.split(val, maxsplit=1)[0].strip()
                cycle = normalize_cycle(val)

        if intake is None:
            im = intake_label_re.match(line)
            if im:
                val = im.group(1).strip()
                if not val and idx + 1 < len(lines):
                    val = lines[idx + 1]
                val = stop_labels_re.split(val, maxsplit=1)[0].strip(" :")
                if val:
                    intake = val

    if cycle is None:
        m_cyc = re.search(
            r"\b(II\s+stopnia|I\s+stopnia|second[- ]cycle|first[- ]cycle|2nd[- ]cycle|1st[- ]cycle)\b",
            joined,
            re.IGNORECASE,
        )
        if m_cyc:
            cycle = normalize_cycle(m_cyc.group(1))

    return cycle, intake


class CatalogPageParser(HTMLParser):
    """Parser stron katalogu kierunkow /pl/courses i /en/courses wraz z paginacja."""

    GENERIC_LINK_TEXTS: ClassVar[frozenset[str]] = frozenset(
        {
            "",
            "szczegóły",
            "szczegoly",
            "details",
            "zobacz",
            "view",
            "więcej",
            "wiecej",
            "more",
            "wybierz",
            "select",
            "karta",
        }
    )

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.entries: list[CatalogEntry] = []
        self.next_urls: list[str] = []
        self._seen_course_ids: set[str] = set()
        self._seen_next_urls: set[str] = set()

        self._table_headers: list[str] = []
        self._in_thead = False
        self._in_th = False
        self._th_text: list[str] = []

        self._in_tr = False
        self._in_td = False
        self._td_text: list[str] = []

        self._data_row_depth = 0
        self._in_cell_inner = False
        self._cell_inner_text: list[str] = []
        self._in_row_span = False
        self._row_span_text: list[str] = []

        self._li_depth = 0
        self._li_text: list[str] = []

        self._row_cells: list[str] = []
        self._row_links: list[tuple[str, str]] = []
        self._row_attrs: dict[str, str] = {}

        self._in_a = False
        self._a_href = ""
        self._a_attrs: dict[str, str] = {}
        self._a_text: list[str] = []

    def _reset_row(self, attrs: dict[str, str] | None = None) -> None:
        self._row_cells = []
        self._row_links = []
        self._row_attrs = attrs or {}

    def _maybe_record_next_link(
        self, href: str, text: str, attr_map: dict[str, str]
    ) -> None:
        if not href or href.startswith("#") or href.startswith("javascript:"):
            return
        abs_url = urllib.parse.urljoin(self.base_url + "/", href)
        parsed = urllib.parse.urlparse(abs_url)
        base_parsed = urllib.parse.urlparse(self.base_url)

        rel = (attr_map.get("rel") or "").lower().split()
        cls = (attr_map.get("class") or "").lower().split()
        aria_label = (attr_map.get("aria-label") or "").lower()
        t_low = text.lower()

        is_next = (
            "next" in rel
            or "next" in cls
            or "następna" in t_low
            or "nastepna" in t_low
            or "next" in t_low
            or "next" in aria_label
            or t_low in {">", "›", "»"}
        )
        has_page_query = bool(
            re.search(r"(?:^|&)page=\d+", parsed.query)
            and parsed.path.rstrip("/").endswith("/courses")
        )
        if (is_next or has_page_query) and abs_url.rstrip("/") != self.base_url.rstrip(
            "/"
        ):
            if parsed.netloc == base_parsed.netloc and abs_url not in self._seen_next_urls:
                self._seen_next_urls.add(abs_url)
                self.next_urls.append(abs_url)

    def _finalize_row(self, extra_text: str = "") -> None:
        course_links: list[tuple[str, str, str, str]] = []
        for href, atext in self._row_links:
            abs_url = urllib.parse.urljoin(self.base_url + "/", href)
            parsed = urllib.parse.urlparse(abs_url)
            m = COURSE_URL_RE.match(parsed.path)
            if m:
                course_links.append(
                    (
                        m.group(2),
                        normalize_course_url(abs_url),
                        atext,
                        m.group(1).lower(),
                    )
                )

        if not course_links:
            self._reset_row()
            return

        cells = [c for c in self._row_cells if c]
        if extra_text:
            for part in re.split(r"\s*[|•]\s*|\n+", extra_text):
                p = " ".join(part.split())
                if p and p not in cells:
                    cells.append(p)

        for course_id, course_url, atext, _url_lang in course_links:
            if course_id in self._seen_course_ids:
                continue

            name = atext
            if name.lower() in self.GENERIC_LINK_TEXTS:
                for c in cells:
                    if (
                        c.lower() not in self.GENERIC_LINK_TEXTS
                        and normalize_cycle(c) is None
                        and normalize_mode(c) is None
                        and normalize_language(c) is None
                        and parse_intake_date(c) is None
                    ):
                        name = c
                        break
            if not name:
                name = f"Kierunek_{course_id}"

            cycle = normalize_cycle(self._row_attrs.get("data-cycle"))
            mode = normalize_mode(self._row_attrs.get("data-mode"))
            language = normalize_language(self._row_attrs.get("data-language"))
            intake_label: str | None = self._row_attrs.get("data-intake") or None
            intake_date = parse_intake_date(intake_label)
            faculty: str | None = self._row_attrs.get("data-faculty") or None

            # Positional header mapping when table headers match cell count
            if self._table_headers and len(self._table_headers) == len(cells):
                for hdr, val in zip(self._table_headers, cells):
                    h = hdr.lower()
                    if cycle is None and any(
                        k in h for k in ("poziom", "stopie", "cycle", "level")
                    ):
                        cycle = normalize_cycle(val)
                    elif mode is None and any(k in h for k in ("forma", "tryb", "mode", "form")):
                        mode = normalize_mode(val)
                    elif language is None and any(k in h for k in ("język", "jezyk", "lang")):
                        language = normalize_language(val)
                    elif intake_label is None and any(
                        k in h for k in ("nabór", "nabor", "rozpocz", "intake", "start")
                    ):
                        intake_label = val
                        intake_date = parse_intake_date(val)
                    elif faculty is None and any(
                        k in h for k in ("wydział", "wydzial", "faculty")
                    ):
                        faculty = val

            # Content-based extraction across cells
            for val in cells:
                if val == name:
                    continue
                if cycle is None:
                    c_det = normalize_cycle(val)
                    if c_det is not None:
                        cycle = c_det
                        continue
                if mode is None:
                    m_det = normalize_mode(val)
                    if m_det is not None:
                        mode = m_det
                        continue
                if language is None:
                    l_det = normalize_language(val)
                    if l_det is not None:
                        language = l_det
                        continue
                if intake_date is None:
                    d_det = parse_intake_date(val)
                    if d_det is not None:
                        intake_date = d_det
                        if intake_label is None:
                            intake_label = val
                        continue
                if faculty is None and re.search(
                    r"(?:^wydział\b|^faculty\b|\bWETI\b|\bWEiA\b|\bWFTiMS\b|\bWZiE\b|\bWIMiO\b|\bWILiŚ\b|\bWCh\b|\bWA\b)",
                    val,
                    re.IGNORECASE,
                ):
                    faculty = val

            if language is None and re.search(
                r"(?:w jęz\.?\s*angielskim|in\s+english)", name, re.IGNORECASE
            ):
                language = "en"

            self._seen_course_ids.add(course_id)
            self.entries.append(
                CatalogEntry(
                    course_id=course_id,
                    url=course_url,
                    name=name,
                    cycle=cycle,
                    mode=mode,
                    language=language,
                    intake_label=intake_label,
                    intake_date=intake_date,
                    faculty=faculty,
                )
            )

        self._reset_row()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        cls_tokens = set((attr_map.get("class") or "").split())

        if tag == "thead":
            self._in_thead = True
            self._table_headers = []
        elif tag == "th" and self._in_thead:
            self._in_th = True
            self._th_text = []
        elif tag == "tr" and not self._in_thead:
            self._in_tr = True
            self._reset_row(attr_map)
        elif tag == "td" and self._in_tr:
            self._in_td = True
            self._td_text = []
        elif tag == "div":
            if self._data_row_depth > 0:
                self._data_row_depth += 1
            elif "data-table__row" in cls_tokens or "course-card" in cls_tokens:
                self._data_row_depth = 1
                self._reset_row(attr_map)
        elif tag == "span" and "cell__inner" in cls_tokens:
            self._in_cell_inner = True
            self._cell_inner_text = []
        elif tag in {"span", "small"} and self._data_row_depth > 0:
            self._in_row_span = True
            self._row_span_text = []
        elif tag == "li" and not self._in_tr and self._data_row_depth == 0:
            if self._li_depth == 0:
                self._reset_row(attr_map)
                self._li_text = []
            self._li_depth += 1
        elif tag == "a":
            self._in_a = True
            self._a_href = attr_map.get("href") or ""
            self._a_attrs = attr_map
            self._a_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "thead":
            self._in_thead = False
        elif tag == "th" and self._in_th:
            self._table_headers.append(" ".join("".join(self._th_text).split()))
            self._in_th = False
        elif tag == "td" and self._in_td:
            cell = " ".join("".join(self._td_text).split())
            if cell:
                self._row_cells.append(cell)
            self._in_td = False
        elif tag == "tr" and self._in_tr:
            self._in_tr = False
            self._finalize_row()
        elif tag == "span" and self._in_cell_inner:
            cell = " ".join("".join(self._cell_inner_text).split())
            if cell:
                self._row_cells.append(cell)
            self._in_cell_inner = False
        elif tag in {"span", "small"} and self._in_row_span:
            cell = " ".join("".join(self._row_span_text).split())
            if cell and cell not in self._row_cells:
                self._row_cells.append(cell)
            self._in_row_span = False
        elif tag == "div" and self._data_row_depth > 0:
            self._data_row_depth -= 1
            if self._data_row_depth == 0:
                self._finalize_row()
        elif tag == "li" and self._li_depth > 0:
            self._li_depth -= 1
            if self._li_depth == 0:
                self._finalize_row(" ".join("".join(self._li_text).split()))
        elif tag == "a" and self._in_a:
            atext = " ".join("".join(self._a_text).split())
            href = self._a_href
            a_attrs = self._a_attrs
            self._in_a = False

            self._maybe_record_next_link(href, atext, a_attrs)
            if self._in_tr or self._data_row_depth > 0 or self._li_depth > 0:
                self._row_links.append((href, atext))
            else:
                abs_url = urllib.parse.urljoin(self.base_url + "/", href)
                m = COURSE_URL_RE.match(urllib.parse.urlparse(abs_url).path)
                if m:
                    self._reset_row()
                    self._row_links.append((href, atext))
                    self._finalize_row()

    def handle_data(self, data: str) -> None:
        if self._in_th:
            self._th_text.append(data)
        if self._in_td:
            self._td_text.append(data)
        if self._in_cell_inner:
            self._cell_inner_text.append(data)
        if self._in_row_span:
            self._row_span_text.append(data)
        if self._li_depth > 0:
            self._li_text.append(data)
        if self._in_a:
            self._a_text.append(data)


def parse_catalog_page(
    page_html: str, base_url: str
) -> tuple[list[CatalogEntry], list[str]]:
    parser = CatalogPageParser(base_url)
    parser.feed(page_html)
    return parser.entries, parser.next_urls


def filter_catalog_entries(
    entries: list[CatalogEntry],
    query: str | None = None,
    cycle: str | None = None,
    mode: str | None = None,
    language: str | None = None,
) -> list[CatalogEntry]:
    q = " ".join(query.lower().split()) if query else None
    target_cycle = normalize_cycle(cycle) if cycle else None
    target_mode = normalize_mode(mode) if mode else None
    target_lang = normalize_language(language) if language else None

    result: list[CatalogEntry] = []
    for entry in entries:
        if q and q not in " ".join(entry.name.lower().split()):
            continue
        if target_cycle and normalize_cycle(entry.cycle) != target_cycle:
            continue
        if target_mode and normalize_mode(entry.mode) != target_mode:
            continue
        if target_lang and normalize_language(entry.language) != target_lang:
            continue
        result.append(entry)
    return result


def _course_id_int(course_id: str) -> int:
    try:
        return int(course_id)
    except ValueError:
        return -1


def select_best_intake(
    entries: list[CatalogEntry],
    preference: str = "nearest",
    reference_date: date | None = None,
) -> tuple[list[CatalogEntry], str]:
    """Select one cohort/intake per normalized (name, cycle, mode, language) group."""
    if not entries:
        return [], "Brak kierunków spełniających podane kryteria."

    ref = reference_date or date.today()
    pref_norm = (preference or "nearest").strip()
    pref_lower = pref_norm.lower()

    groups: dict[tuple[str, str, str, str], list[CatalogEntry]] = {}
    for entry in entries:
        key = (
            " ".join(entry.name.lower().split()),
            normalize_cycle(entry.cycle) or "",
            normalize_mode(entry.mode) or "",
            normalize_language(entry.language) or "",
        )
        groups.setdefault(key, []).append(entry)

    selected: list[CatalogEntry] = []
    reasons: list[str] = []

    for group in groups.values():
        candidates = group
        if pref_lower not in {"nearest", "latest"}:
            matched = [
                e
                for e in group
                if e.intake_label and pref_lower in e.intake_label.lower()
            ]
            if not matched:
                continue
            candidates = matched

        if pref_lower == "latest":
            dated = [e for e in candidates if e.intake_date is not None]
            if dated:
                chosen = max(
                    dated,
                    key=lambda e: (e.intake_date or date.min, _course_id_int(e.course_id)),
                )
                reason = f"najnowszy nabór ({chosen.intake_label or chosen.intake_date})"
            else:
                chosen = max(candidates, key=lambda e: _course_id_int(e.course_id))
                reason = f"brak daty naboru — wybrano najwyższe course_id={chosen.course_id}"
        else:
            upcoming = [
                e
                for e in candidates
                if e.intake_date is not None and e.intake_date >= ref
            ]
            if upcoming:
                chosen = min(
                    upcoming,
                    key=lambda e: (
                        e.intake_date or date.max,
                        -_course_id_int(e.course_id),
                    ),
                )
                reason = (
                    f"najbliższy nadchodzący nabór >= {ref.isoformat()} "
                    f"({chosen.intake_label or chosen.intake_date})"
                )
            else:
                past = [e for e in candidates if e.intake_date is not None]
                if past:
                    chosen = max(
                        past,
                        key=lambda e: (
                            e.intake_date or date.min,
                            _course_id_int(e.course_id),
                        ),
                    )
                    reason = (
                        f"brak nadchodzącego naboru >= {ref.isoformat()} — "
                        f"fallback do najnowszego minionego ({chosen.intake_label or chosen.intake_date})"
                    )
                else:
                    chosen = max(candidates, key=lambda e: _course_id_int(e.course_id))
                    reason = (
                        f"brak daty naboru — wybrano najwyższe course_id={chosen.course_id}"
                    )

        selected.append(chosen)
        reasons.append(f"{chosen.name} [id={chosen.course_id}]: {reason}")

    summary = "Wybrane nabory:\n" + "\n".join(f"  - {r}" for r in reasons) if reasons else "Brak dopasowań dla wybranego naboru."
    return selected, summary


def fetch_bytes(
    url: str, retries: int = 3, timeout: float = 30.0
) -> tuple[bytes, dict[str, str]]:
    last_err: Exception | None = None
    attempts = max(1, retries)
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return data, headers
        except urllib.error.HTTPError as err:
            if 400 <= err.code < 500 and err.code not in (408, 429):
                raise RuntimeError(
                    f"Blad HTTP {err.code} podczas pobierania {url}: {err}"
                ) from err
            last_err = err
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
        if attempt < attempts:
            time.sleep(0.8 * attempt)
    raise RuntimeError(f"Nie udalo sie pobrac {url}: {last_err}") from last_err


def fetch_html(url: str) -> str:
    data, _ = fetch_bytes(url)
    return html.unescape(data.decode("utf-8", errors="replace"))


def clean_specialization_name(raw_name: str) -> str:
    cleaned = SPEC_PREFIX_RE.sub("", raw_name).strip()
    return cleaned or raw_name.strip()


def normalize_course_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urllib.parse.urlparse(url)
    m = re.match(r"^/(pl|en)/courses/(\d+)(?:/.*)?$", parsed.path.rstrip("/"))
    if m:
        lang, course_id = m.group(1), m.group(2)
        return f"{parsed.scheme}://{parsed.netloc}/{lang}/courses/{course_id}"
    return url.rstrip("/")


def extract_course_id(course_url: str) -> str | None:
    m = re.search(r"/courses/(\d+)", course_url)
    return m.group(1) if m else None


def extract_course_and_specializations(
    course_url: str, page_html: str
) -> tuple[str, list[Specialization], bool]:
    parser = LinkParser()
    parser.feed(page_html)

    course_id = extract_course_id(course_url)

    course_name = parser.modal_course_name
    if not course_name:
        for h1 in parser.h1_list:
            if h1.lower() not in {"lista przedmiotów", "list of subjects"}:
                course_name = h1
                break
    if not course_name:
        course_name = f"Kierunek_{course_id or 'ECTS'}"

    specs_by_subcourse: dict[str, Specialization] = {}
    for href, text in parser.links:
        abs_url = urllib.parse.urljoin(course_url + "/", href)
        parsed = urllib.parse.urlparse(abs_url)
        m = SUBCOURSE_RE.search(parsed.path)
        if not m:
            continue
        link_course_id, subcourse_id = m.group(1), m.group(2)
        if course_id and link_course_id != course_id:
            continue
        if not abs_url.rstrip("/").endswith("/subjects"):
            abs_url = abs_url.rstrip("/") + "/subjects"

        label = (
            clean_specialization_name(text) if text else f"Specjalnosc_{subcourse_id}"
        )
        existing = specs_by_subcourse.get(subcourse_id)
        if existing is None or (
            existing.name.startswith("Specjalnosc_")
            and not label.startswith("Specjalnosc_")
        ):
            specs_by_subcourse[subcourse_id] = Specialization(
                name=label, url=abs_url, subcourse_id=subcourse_id
            )

    specs = list(specs_by_subcourse.values())
    if specs:
        return course_name, specs, True

    parsed = urllib.parse.urlparse(course_url)
    if parsed.path.rstrip("/").endswith("/subjects"):
        subjects_url = course_url
    else:
        subjects_url = course_url.rstrip("/") + "/subjects"
    return (
        course_name,
        [Specialization(name=course_name, url=subjects_url, subcourse_id=None)],
        False,
    )


def extract_subject_metadata(
    subjects_url: str, page_html: str
) -> tuple[str | None, list[SubjectCard]]:
    """Parsuje HTML strony /subjects i zwraca (detected_spec_name, lista_SubjectCard)."""
    parser = SubjectsPageParser(subjects_url)
    parser.feed(page_html)

    detected_spec_name: str | None = None
    if parser.speciality_strong:
        detected_spec_name = clean_specialization_name(parser.speciality_strong)
    else:
        for h1 in parser.h1_list:
            if h1.lower() not in {"lista przedmiotów", "list of subjects"}:
                detected_spec_name = clean_specialization_name(h1)
                break

    return detected_spec_name, parser.cards


def parse_content_disposition_filename(header_value: str | None) -> str | None:
    if not header_value:
        return None
    m_ext = re.search(
        r"filename\*\s*=\s*[^']*'[^']*'(?P<val>[^;]+)", header_value, re.IGNORECASE
    )
    if m_ext:
        return urllib.parse.unquote(m_ext.group("val").strip().strip('"'))
    m = re.search(
        r'filename\s*=\s*"(?P<quoted>[^"]+)"|filename\s*=\s*(?P<unquoted>[^;\s]+)',
        header_value,
        re.IGNORECASE,
    )
    if m:
        raw = m.group("quoted") or m.group("unquoted") or ""
        return urllib.parse.unquote(raw.strip().strip('"'))
    return None


def generate_manifest_json(
    course_name: str,
    course_url: str,
    spec_name: str | None,
    subcourse_id: str | None,
    subjects: list[SubjectCard],
    output_dir: Path,
    *,
    course_id: str | None = None,
    cycle: str | None = None,
    intake: str | None = None,
    structure_only: bool = False,
) -> Path:
    """Generuje plik manifest.json w folderze specjalnosci/kierunku."""
    resolved_course_id = course_id or extract_course_id(course_url)
    manifest = {
        "course_name": course_name,
        "course_url": course_url,
        "course_id": resolved_course_id,
        "cycle": cycle,
        "intake": intake,
        "specialization_name": spec_name,
        "subcourse_id": subcourse_id,
        "structure_only": structure_only,
        "subjects": [
            {
                "subject_id": subj.subject_id,
                "subject_url": subj.url,
                "pdf_filename": (
                    subj.pdf_filename or f"subject-{subj.subject_id}.pdf"
                    if subj.downloaded
                    else None
                ),
                "downloaded": bool(subj.downloaded),
                "subject_name": subj.subject_name,
                "semester": subj.semester,
                "is_elective": subj.is_elective,
                "elective_group": subj.elective_group,
                "ects": subj.ects,
            }
            for subj in subjects
        ],
    }

    manifest_path = output_dir / "manifest.json"
    _fs_path(manifest_path).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest_path


def find_cached_course_manifests(
    output_dir: Path,
    course_id: str | None,
    course_url: str | None,
    course_name: str | None = None,
) -> dict[str, list[Path]]:
    """Find cached manifest.json files and legacy no-manifest PDF directories in output_dir."""
    manifests: list[Path] = []
    legacy_dirs: list[Path] = []

    if not _fs_path(output_dir).is_dir():
        return {"manifests": manifests, "legacy_dirs": legacy_dirs}

    norm_target_url = normalize_course_url(course_url) if course_url else None
    target_cname_norm = (
        sanitize_filename(course_name).lower() if course_name else None
    )
    target_cname_clamped = (
        clamp_folder_name(sanitize_filename(course_name)).lower()
        if course_name
        else None
    )

    # Walk output_dir safely via os.walk + _fs_path
    stack: list[Path] = [output_dir]
    while stack:
        cur_dir = stack.pop(0)
        fs_cur = _fs_path(cur_dir)
        try:
            with os.scandir(fs_cur) as entries:
                subdirs: list[Path] = []
                has_manifest = False
                has_pdfs = False
                for entry in entries:
                    if entry.is_dir():
                        subdirs.append(cur_dir / entry.name)
                    elif entry.name == "manifest.json":
                        has_manifest = True
                    elif entry.name.lower().endswith(".pdf"):
                        has_pdfs = True
                stack.extend(sorted(subdirs, key=lambda p: p.name.lower()))
        except OSError:
            continue

        if has_manifest:
            m_path = cur_dir / "manifest.json"
            m_data = _read_manifest_safe(m_path)
            if m_data is not None:
                m_cid = str(m_data.get("course_id") or "") or extract_course_id(
                    m_data.get("course_url") or ""
                )
                m_url = m_data.get("course_url") or ""
                m_url_norm = normalize_course_url(m_url) if m_url else None
                m_cname = m_data.get("course_name") or ""
                matched = False
                if course_id and m_cid and str(course_id) == str(m_cid):
                    matched = True
                elif norm_target_url and m_url_norm and norm_target_url == m_url_norm:
                    matched = True
                elif (
                    not course_id
                    and not norm_target_url
                    and target_cname_norm
                    and sanitize_filename(m_cname).lower() == target_cname_norm
                ):
                    matched = True
                if matched:
                    manifests.append(m_path)
        elif has_pdfs and target_cname_norm:
            try:
                rel_parts = cur_dir.relative_to(output_dir).parts
            except ValueError:
                rel_parts = ()
            if rel_parts and rel_parts[0] != "_1st_cycle":
                top_folder = rel_parts[0].lower()
                if top_folder in {target_cname_norm, target_cname_clamped}:
                    legacy_dirs.append(cur_dir)

    return {"manifests": manifests, "legacy_dirs": legacy_dirs}


def _resolve_cycle_output_dir(
    output_dir: Path, effective_cycle: str | None, no_cycle_subdir: bool
) -> Path:
    if no_cycle_subdir or effective_cycle != "I":
        return output_dir
    resolved_parts = [p.lower() for p in output_dir.resolve().parts]
    if "_1st_cycle" in resolved_parts:
        return output_dir
    return output_dir / "_1st_cycle"


def _is_manifest_cache_reusable(
    manifest_path: Path,
    *,
    structure_only: bool,
    spec_filters: list[str] | None,
) -> bool:
    data = _read_manifest_safe(manifest_path)
    if not data or not isinstance(data.get("subjects"), list):
        return False

    if spec_filters:
        spec_name = str(data.get("specialization_name") or "")
        sub_id = str(data.get("subcourse_id") or "")
        if not any(
            s.lower() in spec_name.lower() or (sub_id and s.lower() == sub_id.lower())
            for s in spec_filters
        ):
            return True  # Not requested, doesn't block reuse

    if structure_only:
        return True

    if data.get("structure_only"):
        return False

    folder = manifest_path.parent
    for subj in data["subjects"]:
        if not subj.get("downloaded"):
            return False
        fname = subj.get("pdf_filename")
        if not fname:
            return False
        fpath = _fs_path(folder / fname)
        try:
            if not (fpath.is_file() and fpath.stat().st_size > 0):
                return False
        except OSError:
            return False
    return True


def _download_pdf_for_card(
    card: SubjectCard,
    target_dir: Path,
    pdf_cache: dict[str, bytes],
    cache_lock: threading.Lock,
) -> tuple[str, bytes]:
    with cache_lock:
        cached = pdf_cache.get(card.url)
    if cached is not None:
        base_stem = (
            Path(card.pdf_filename).stem
            if card.pdf_filename
            else f"subject-{card.subject_id}"
        )
        target_name = budget_pdf_filename(
            base_stem, card.subject_id, target_dir=target_dir
        )
        return target_name, cached

    data, headers = fetch_bytes(card.url)
    if not data.startswith(b"%PDF"):
        raise ValueError(
            f"Odpowiedz z {card.url} nie jest plikiem PDF (poczatek: {data[:32]!r})"
        )

    if card.pdf_filename:
        stem = Path(card.pdf_filename).stem
    else:
        disp_name = parse_content_disposition_filename(
            headers.get("content-disposition")
        )
        stem = Path(disp_name).stem if disp_name else f"subject-{card.subject_id}"

    target_filename = budget_pdf_filename(stem, card.subject_id, target_dir=target_dir)

    with cache_lock:
        pdf_cache[card.url] = data
    return target_filename, data


def download_subject_ids_from_cache(
    output_dir: Path,
    subject_ids: list[str],
    *,
    workers: int = 5,
    overwrite: bool = False,
) -> int:
    """Ad-hoc download of specific subject_id(s) using cached manifest.json files."""
    target_ids = set(subject_ids)
    matched_manifests: list[Path] = []

    if _fs_path(output_dir).is_dir():
        stack: list[Path] = [output_dir]
        while stack:
            cur = stack.pop(0)
            try:
                with os.scandir(_fs_path(cur)) as entries:
                    for entry in entries:
                        if entry.is_dir():
                            stack.append(cur / entry.name)
                        elif entry.name == "manifest.json":
                            matched_manifests.append(cur / "manifest.json")
            except OSError:
                continue

    found_any = False
    total_saved = 0
    total_errors = 0
    pdf_cache: dict[str, bytes] = {}
    cache_lock = threading.Lock()

    for m_path in sorted(matched_manifests, key=lambda p: str(p).lower()):
        data = _read_manifest_safe(m_path)
        if not data or not isinstance(data.get("subjects"), list):
            continue

        subjects_data = data["subjects"]
        relevant = [s for s in subjects_data if str(s.get("subject_id")) in target_ids]
        if not relevant:
            continue

        found_any = True
        target_dir = m_path.parent
        print(f"Aktualizacja manifestu: {m_path}")

        cards = [
            SubjectCard(
                subject_id=str(s["subject_id"]),
                url=str(
                    s.get("subject_url")
                    or f"https://ects.pg.edu.pl/pl/subjects/{s['subject_id']}/card.pdf"
                ),
                subject_name=s.get("subject_name"),
                semester=s.get("semester"),
                is_elective=bool(s.get("is_elective", False)),
                elective_group=s.get("elective_group"),
                ects=s.get("ects"),
                pdf_filename=s.get("pdf_filename"),
                downloaded=bool(s.get("downloaded", False)),
            )
            for s in subjects_data
        ]

        to_fetch = [c for c in cards if c.subject_id in target_ids]
        for card in to_fetch:
            try:
                if not overwrite:
                    existing = _find_existing_subject_pdf(target_dir, card.subject_id)
                    if existing is not None:
                        card.downloaded = True
                        card.pdf_filename = existing.name
                        print(f"  [CACHE] {existing.name}")
                        continue
                filename, pdf_bytes = _download_pdf_for_card(
                    card, target_dir, pdf_cache, cache_lock
                )
                target_path = target_dir / filename
                _fs_path(target_path).write_bytes(pdf_bytes)
                card.downloaded = True
                card.pdf_filename = target_path.name
                total_saved += 1
                print(f"  [POBRANO] {target_path.name}")
            except DOWNLOAD_ERRORS as err:
                total_errors += 1
                print(f"  [BLAD] {card.url} -> {err}", file=sys.stderr)

        generate_manifest_json(
            course_name=data.get("course_name") or target_dir.name,
            course_url=data.get("course_url") or "",
            spec_name=data.get("specialization_name"),
            subcourse_id=data.get("subcourse_id"),
            subjects=cards,
            output_dir=target_dir,
            course_id=data.get("course_id"),
            cycle=data.get("cycle"),
            intake=data.get("intake"),
            structure_only=bool(data.get("structure_only", False)),
        )

    if not found_any:
        print(
            f"[BLAD] Nie znaleziono zadnego z subject_id ({', '.join(subject_ids)}) w cache {output_dir}.",
            file=sys.stderr,
        )
        return 1

    print(f"Zakonczono pobieranie ad-hoc: pobrano {total_saved}, bledy {total_errors}.")
    return 1 if total_errors else 0


def scrape_course(
    course_url: str,
    output_dir: Path,
    workers: int = 5,
    overwrite: bool = False,
    *,
    cycle_override: str | None = None,
    intake_override: str | None = None,
    spec_filters: list[str] | None = None,
    structure_only: bool = False,
    with_pdfs: bool = False,
    no_cycle_subdir: bool = False,
    subject_ids: list[str] | None = None,
) -> int:
    normalized_url = normalize_course_url(course_url)
    course_id = extract_course_id(normalized_url)
    req_cycle = normalize_cycle(cycle_override) if cycle_override else None
    target_subject_ids = set(subject_ids) if subject_ids else None

    # Early cache check when course_id is known and not overwriting / ad-hoc
    if not overwrite and not target_subject_ids:
        cached = find_cached_course_manifests(output_dir, course_id, normalized_url)
        if cached["manifests"]:
            effective_preview_structure = structure_only or (
                req_cycle == "I" and not with_pdfs
            )
            manifests_to_check = cached["manifests"]
            can_reuse = False
            if spec_filters:
                matched_per_filter: list[Path] = []
                all_filters_covered = True
                for filt in spec_filters:
                    f_low = filt.lower()
                    f_matches = []
                    for mp in manifests_to_check:
                        mdata = _read_manifest_safe(mp) or {}
                        sname = str(mdata.get("specialization_name") or "").lower()
                        sid = str(mdata.get("subcourse_id") or "").lower()
                        if f_low in sname or (sid and f_low == sid):
                            f_matches.append(mp)
                    if not f_matches:
                        all_filters_covered = False
                        break
                    matched_per_filter.extend(f_matches)
                if all_filters_covered and matched_per_filter:
                    can_reuse = all(
                        _is_manifest_cache_reusable(
                            mp,
                            structure_only=effective_preview_structure,
                            spec_filters=spec_filters,
                        )
                        for mp in matched_per_filter
                    )
            else:
                can_reuse = all(
                    _is_manifest_cache_reusable(
                        mp,
                        structure_only=effective_preview_structure,
                        spec_filters=None,
                    )
                    for mp in manifests_to_check
                )
            if can_reuse:
                print(
                    f"[CACHE] Wykorzystano istniejacy cache dla kierunku {course_id or normalized_url} "
                    f"({len(cached['manifests'])} manifestow w {output_dir}). Pomijam ponowne pobieranie."
                )
                return 0

    print(f"Pobieranie strony kierunku: {normalized_url}")
    try:
        course_html = fetch_html(normalized_url)
    except FETCH_ERRORS as err:
        print(
            f"[BLAD] Nie udalo sie pobrac strony kierunku {normalized_url}: {err}",
            file=sys.stderr,
        )
        return 1

    detected_cycle, detected_intake = extract_course_metadata(course_html)
    effective_cycle = req_cycle or detected_cycle
    effective_intake = intake_override or detected_intake

    # 1st-cycle default lightweight mode & isolation
    effective_structure_only = structure_only
    if effective_cycle == "I" and not with_pdfs and not target_subject_ids:
        if not effective_structure_only:
            effective_structure_only = True
            print(
                "[TRYB LEKKI I STOPNIA] Domyslnie pobierana jest wylacznie struktura "
                "(manifest.json bez plikow PDF; uzyj --with-pdfs aby pobrac karty PDF)."
            )

    effective_base_dir = _resolve_cycle_output_dir(
        output_dir, effective_cycle, no_cycle_subdir
    )
    if effective_cycle == "I" and effective_base_dir != output_dir:
        print(f"[IZOLACJA I STOPNIA] Katalog docelowy: {effective_base_dir}")

    course_name, specializations, has_specializations = (
        extract_course_and_specializations(normalized_url, course_html)
    )

    if spec_filters and has_specializations:
        filtered_specs = [
            s
            for s in specializations
            if any(
                f.lower() in s.name.lower()
                or (s.subcourse_id and f.lower() == s.subcourse_id.lower())
                for f in spec_filters
            )
        ]
        if not filtered_specs:
            available = ", ".join(s.name for s in specializations)
            print(
                f"[BLAD] Brak specjalnosci pasujacych do --spec {spec_filters}. "
                f"Dostepne: {available}",
                file=sys.stderr,
            )
            return 1
        specializations = filtered_specs

    course_folder_name = clamp_folder_name(
        sanitize_filename(course_name, fallback="Kierunek_ECTS"), MAX_FOLDER_LEN
    )
    course_dir = effective_base_dir / course_folder_name

    # Check legacy cache directories in data/
    if not overwrite:
        legacy_check = find_cached_course_manifests(
            effective_base_dir, course_id, normalized_url, course_name=course_name
        )
        if legacy_check["legacy_dirs"]:
            print(
                f"[CACHE] Wykryto starsze foldery bez manifest.json ({len(legacy_check['legacy_dirs'])}); "
                "istniejace pliki PDF zostana zachowane i zindeksowane w manifest.json."
            )

    print(f"Kierunek: {course_name}")
    if effective_cycle or effective_intake:
        print(
            f"Metadane: poziom={effective_cycle or '?'}, nabor={effective_intake or '?'}"
        )
    if has_specializations:
        print(f"Specjalnosci ({len(specializations)}):")
        for s in specializations:
            print(f"  - {s.name} ({s.url})")
    else:
        print("Brak specjalnosci - pobieranie ogolnej listy przedmiotow kierunku.")

    pdf_cache: dict[str, bytes] = {}
    cache_lock = threading.Lock()

    used_folder_names: set[str] = set()
    total_saved = 0
    total_errors = 0

    for spec in specializations:
        print(f"\nPrzetwarzanie: {spec.name}")
        try:
            spec_html = fetch_html(spec.url)
        except FETCH_ERRORS as err:
            total_errors += 1
            print(f"  [BLAD] Nie udalo sie pobrac {spec.url}: {err}", file=sys.stderr)
            continue

        detected_name, cards = extract_subject_metadata(spec.url, spec_html)
        if has_specializations:
            folder_label = detected_name or spec.name
            raw_folder = sanitize_filename(
                folder_label, fallback=f"Specjalnosc_{spec.subcourse_id or '1'}"
            )
            folder_name = clamp_folder_name(raw_folder, MAX_FOLDER_LEN)
            if folder_name in used_folder_names and spec.subcourse_id:
                folder_name = clamp_folder_name(
                    raw_folder, MAX_FOLDER_LEN, suffix=f" ({spec.subcourse_id})"
                )
            used_folder_names.add(folder_name)
            spec_dir = course_dir / folder_name
        else:
            folder_label = None
            spec_dir = course_dir

        _fs_path(spec_dir).mkdir(parents=True, exist_ok=True)
        print(f"  Folder: {spec_dir}")
        print(f"  Znaleziono kart przedmiotow: {len(cards)}")

        existing_manifest = _read_manifest_safe(spec_dir / "manifest.json")
        existing_by_sid: dict[str, dict] = {}
        if existing_manifest and isinstance(existing_manifest.get("subjects"), list):
            for s in existing_manifest["subjects"]:
                sid = str(s.get("subject_id") or "")
                if sid:
                    existing_by_sid[sid] = s

        # Sync existing disk/manifest state for subjects we won't touch
        if effective_structure_only:
            for card in cards:
                existing_file = _find_existing_subject_pdf(spec_dir, card.subject_id)
                if existing_file is not None and not overwrite:
                    card.downloaded = True
                    card.pdf_filename = existing_file.name
                else:
                    card.downloaded = False
                    card.pdf_filename = None
            saved_in_spec = 0
            skipped_in_spec = 0
            errors_in_spec = 0
        else:
            cards_to_download: list[SubjectCard] = []
            for card in cards:
                if target_subject_ids is not None and card.subject_id not in target_subject_ids:
                    prev = existing_by_sid.get(card.subject_id)
                    if prev is not None:
                        card.downloaded = bool(prev.get("downloaded", False))
                        card.pdf_filename = prev.get("pdf_filename")
                    else:
                        card.downloaded = False
                        card.pdf_filename = None
                else:
                    cards_to_download.append(card)

            def download_one(
                card: SubjectCard,
                target_dir: Path = spec_dir,
            ) -> tuple[SubjectCard, Path | None, str]:
                try:
                    if not overwrite:
                        existing = _find_existing_subject_pdf(
                            target_dir, card.subject_id
                        )
                        if existing is not None:
                            return card, existing, "skipped"

                    filename, data = _download_pdf_for_card(
                        card, target_dir, pdf_cache, cache_lock
                    )
                    target_path = target_dir / filename
                    fs_target = _fs_path(target_path)
                    if (
                        fs_target.exists()
                        and fs_target.stat().st_size > 0
                        and not overwrite
                    ):
                        return card, target_path, "skipped"
                    fs_target.write_bytes(data)
                    return card, target_path, "saved"
                except DOWNLOAD_ERRORS as err:
                    return card, None, f"error: {err}"

            saved_in_spec = 0
            skipped_in_spec = 0
            errors_in_spec = 0

            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max(1, workers)
            ) as executor:
                futures = [
                    executor.submit(download_one, card) for card in cards_to_download
                ]
                for fut in concurrent.futures.as_completed(futures):
                    card, target_path, status = fut.result()
                    if status == "saved" and target_path is not None:
                        card.downloaded = True
                        card.pdf_filename = target_path.name
                        saved_in_spec += 1
                    elif status == "skipped" and target_path is not None:
                        card.downloaded = True
                        card.pdf_filename = target_path.name
                        skipped_in_spec += 1
                    else:
                        card.downloaded = False
                        card.pdf_filename = None
                        errors_in_spec += 1
                        print(f"  [BLAD] {card.url} -> {status}", file=sys.stderr)

        # Write manifest.json AFTER download/skip loop so disk state matches manifest
        manifest_structure_only = effective_structure_only
        if target_subject_ids is not None and existing_manifest is not None:
            all_downloaded = bool(cards) and all(c.downloaded for c in cards)
            manifest_structure_only = (
                bool(existing_manifest.get("structure_only", False))
                and not all_downloaded
            )
        try:
            manifest_path = generate_manifest_json(
                course_name=course_name,
                course_url=normalized_url,
                spec_name=folder_label if has_specializations else None,
                subcourse_id=spec.subcourse_id,
                subjects=cards,
                output_dir=spec_dir,
                course_id=course_id,
                cycle=effective_cycle,
                intake=effective_intake,
                structure_only=manifest_structure_only,
            )
            print(f"  Zapisano metadane: {manifest_path.name}")
        except (OSError, TypeError, ValueError) as err:
            print(
                f"  [OSTRZEZENIE] Nie udalo sie zapisac manifest.json: {err}",
                file=sys.stderr,
            )

        total_saved += saved_in_spec
        total_errors += errors_in_spec
        if effective_structure_only:
            print(f"  Wynik: zapisano strukture ({len(cards)} przedmiotow, bez PDF)")
        else:
            print(
                f"  Wynik: pobrano {saved_in_spec}, pominieto (juz istniejace) {skipped_in_spec}, "
                f"bledy {errors_in_spec}"
            )

    print(
        f"\nPodsumowanie: zapisano {total_saved} plikow PDF w {len(specializations)} folderach "
        f"(bledy: {total_errors})."
    )
    return 1 if total_errors else 0


def run_catalog_mode(args: argparse.Namespace) -> int:
    lang_norm = normalize_language(args.lang) if args.lang else None
    base_url = DEFAULT_CATALOG_BASE_EN if lang_norm == "en" else DEFAULT_CATALOG_BASE_PL

    all_entries: list[CatalogEntry] = []
    seen_ids: set[str] = set()
    to_visit: list[str] = [base_url]
    visited: set[str] = set()
    max_pages = 50

    while to_visit and len(visited) < max_pages:
        page_url = to_visit.pop(0)
        if page_url in visited:
            continue
        visited.add(page_url)
        try:
            page_html = fetch_html(page_url)
        except FETCH_ERRORS as err:
            print(
                f"[BLAD] Nie udalo sie pobrac katalogu {page_url}: {err}",
                file=sys.stderr,
            )
            return 1
        entries, next_urls = parse_catalog_page(page_html, page_url)
        for entry in entries:
            if entry.course_id not in seen_ids:
                seen_ids.add(entry.course_id)
                all_entries.append(entry)
        for n_url in next_urls:
            if n_url not in visited and n_url not in to_visit:
                to_visit.append(n_url)

    filtered = filter_catalog_entries(
        all_entries,
        query=args.search,
        cycle=args.cycle,
        mode=args.mode,
        language=args.lang,
    )
    selected, intake_report = select_best_intake(
        filtered, preference=args.intake or "nearest"
    )

    if args.limit is not None and args.limit > 0:
        limited = selected[: args.limit]
    else:
        limited = selected

    if args.json_output:
        payload = [
            {
                **{k: v for k, v in asdict(e).items() if k != "intake_date"},
                "intake_date": e.intake_date.isoformat() if e.intake_date else None,
            }
            for e in limited
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if not selected:
        print("Nie znaleziono kierunkow spelniajacych kryteria wyszukiwania.")
        return 0

    print(intake_report)

    if args.list_only:
        print(f"\nDopasowane kierunki ({len(limited)}):")
        for e in limited:
            print(
                f"  - [{e.course_id}] {e.name} | poziom={e.cycle or '?'} | "
                f"forma={e.mode or '?'} | jezyk={e.language or '?'} | "
                f"nabor={e.intake_label or '?'} | {e.url}"
            )
        return 0

    if len(selected) > 1 and args.limit is None and not args.download_all:
        print(f"\nZnaleziono {len(selected)} pasujacych kierunkow:")
        for e in selected:
            print(
                f"  - [{e.course_id}] {e.name} | poziom={e.cycle or '?'} | "
                f"forma={e.mode or '?'} | nabor={e.intake_label or '?'} | {e.url}"
            )
        print("Use --limit N or --all to download multiple courses")
        return 0

    overall_rc = 0
    for entry in limited:
        print(f"\n=== Pobieranie kierunku z katalogu: {entry.name} ({entry.course_id}) ===")
        rc = scrape_course(
            course_url=entry.url,
            output_dir=args.output,
            workers=args.workers,
            overwrite=args.overwrite,
            cycle_override=args.cycle or entry.cycle,
            intake_override=entry.intake_label,
            spec_filters=args.spec,
            structure_only=args.structure_only,
            with_pdfs=args.with_pdfs,
            no_cycle_subdir=args.no_cycle_subdir,
            subject_ids=args.subject_id,
        )
        if rc != 0:
            overall_rc = rc
    return overall_rc


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Pobiera karty przedmiotow (PDF) i metadane ze wszystkich specjalnosci kierunku "
            "z katalogu ECTS Politechniki Gdanskiej."
        )
    )
    parser.add_argument(
        "url",
        nargs="?",
        default=None,
        help="Link do kierunku w katalogu ECTS PG, np. https://ects.pg.edu.pl/pl/courses/18676",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("data"),
        help="Folder docelowy (domyslnie: data/).",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=5,
        help="Liczba rownoleglych pobran (domyslnie: 5).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Nadpisz istniejace juz pliki PDF i pomin cache.",
    )
    parser.add_argument(
        "--search",
        type=str,
        default=None,
        help="Szukaj kierunkow w katalogu ECTS po fragmencie nazwy.",
    )
    parser.add_argument(
        "--cycle",
        type=str,
        default=None,
        help="Filtr poziomu studiow: I, II, 1 lub 2.",
    )
    parser.add_argument(
        "--mode",
        type=str,
        default=None,
        help="Filtr formy studiow: stacjonarne, niestacjonarne, full-time lub part-time.",
    )
    parser.add_argument(
        "--lang",
        type=str,
        default=None,
        help="Jezyk katalogu/kierunku: pl lub en.",
    )
    parser.add_argument(
        "--intake",
        type=str,
        default="nearest",
        help="Wybor naboru: nearest (domyslnie), latest lub fragment nazwy naboru.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maksymalna liczba kierunkow do pobrania w trybie katalogu.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="download_all",
        help="Pobierz wszystkie dopasowane kierunki w trybie katalogu.",
    )
    parser.add_argument(
        "--list-only",
        action="store_true",
        help="Tylko wypisz dopasowane kierunki z katalogu bez pobierania PDF.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Wypisz wyniki wyszukiwania w katalogu w formacie JSON.",
    )
    parser.add_argument(
        "--spec",
        nargs="+",
        default=None,
        help="Filtruj specjalnosci po fragmencie nazwy lub subcourse_id.",
    )
    parser.add_argument(
        "--structure-only",
        action="store_true",
        help="Pobierz tylko strukture HTML i zapisz manifest.json bez pobierania plikow PDF.",
    )
    parser.add_argument(
        "--with-pdfs",
        action="store_true",
        help="Wymus pobranie kart PDF rowniez dla studiow I stopnia (--cycle I).",
    )
    parser.add_argument(
        "--no-cycle-subdir",
        action="store_true",
        help="Nie izoluj studiow I stopnia w podfolderze _1st_cycle.",
    )
    parser.add_argument(
        "--subject-id",
        nargs="+",
        default=None,
        help="Pobierz ad-hoc tylko wskazane subject_id i zaktualizuj manifest.json.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_streams()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.url:
        return scrape_course(
            course_url=args.url,
            output_dir=args.output,
            workers=args.workers,
            overwrite=args.overwrite,
            cycle_override=args.cycle,
            intake_override=None if args.intake in {"nearest", "latest"} else args.intake,
            spec_filters=args.spec,
            structure_only=args.structure_only,
            with_pdfs=args.with_pdfs,
            no_cycle_subdir=args.no_cycle_subdir,
            subject_ids=args.subject_id,
        )

    catalog_requested = any(
        [
            args.search is not None,
            args.cycle is not None,
            args.mode is not None,
            args.lang is not None,
            args.list_only,
            args.json_output,
        ]
    )
    if catalog_requested:
        return run_catalog_mode(args)

    if args.subject_id:
        return download_subject_ids_from_cache(
            output_dir=args.output,
            subject_ids=args.subject_id,
            workers=args.workers,
            overwrite=args.overwrite,
        )

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
