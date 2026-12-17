#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Scraper kart przedmiotow (PDF) ze wszystkich specjalnosci kierunku z katalogu ECTS PG.

Uzycie:
    uv run scrape_ects.py https://ects.pg.edu.pl/pl/courses/18676
    uv run scrape_ects.py https://ects.pg.edu.pl/pl/courses/18676 -o data
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import io
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import ClassVar

USER_AGENT = "Mozilla/5.0 (compatible; PG-ECTS-Scraper/1.0)"
CARD_PDF_RE = re.compile(r"/subjects/(\d+)/card\.pdf$", re.IGNORECASE)
SUBCOURSE_RE = re.compile(
    r"/courses/(\d+)/subcourses/(\d+)(?:/subjects)?/?$", re.IGNORECASE
)
SPEC_PREFIX_RE = re.compile(r"^\s*(?:Specjalność|Specialization)\s*:\s*", re.IGNORECASE)
SEMESTER_RE = re.compile(r"(?:Semestr|Semester)\s*:?\s*(\d+)", re.IGNORECASE)
NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, OSError)
FETCH_ERRORS = (RuntimeError, *NETWORK_ERRORS)
DOWNLOAD_ERRORS = (RuntimeError, ValueError, *NETWORK_ERRORS)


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
    """Strukturalny parser strony /subjects wyciągający przedmioty, semestry, ECTS i moduły obieralne."""

    SKIP_CELL_TEXTS: ClassVar[frozenset[str]] = frozenset(
        {
            "pobierz",
            "e",
            "z",
            "z/e",
            "e/z",
            "-",
            "w",
            "c",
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

        # Śledzenie wierszy tabeli i bloków collapse_module_*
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

            if self._expect_ects_value and "name" not in cls_tokens:
                pass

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

        if tag == "div" and self._expect_ects_value:
            # Zamyka <div class="name"><strong>ECTS</strong></div> — teraz nastąpi tekst wartości ECTS
            pass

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

                    # Ustal nazwę przedmiotu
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

                    # Ustal ECTS
                    ects_val = (
                        self._current_collapse_ects
                        or (self._last_module_item_ects if in_module else None)
                        or self._row_ects
                    )

                    # Ustal semestr (priorytet: collapse_id subject_{sem}_{mod}_{var}, fallback: nagłówek Semestr)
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


def fetch_bytes(
    url: str, retries: int = 3, timeout: float = 30.0
) -> tuple[bytes, dict[str, str]]:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return data, headers
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
            if attempt < retries:
                time.sleep(0.8 * attempt)
    raise RuntimeError(f"Nie udalo sie pobrac {url}: {last_err}") from last_err


def fetch_html(url: str) -> str:
    data, _ = fetch_bytes(url)
    return html.unescape(data.decode("utf-8", errors="replace"))


def sanitize_filename(name: str, fallback: str = "item") -> str:
    cleaned = " ".join(name.split()).strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned)
    cleaned = cleaned.rstrip(". ")
    return cleaned or fallback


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


def extract_course_and_specializations(
    course_url: str, page_html: str
) -> tuple[str, list[Specialization], bool]:
    parser = LinkParser()
    parser.feed(page_html)

    course_id_m = re.search(r"/courses/(\d+)", course_url)
    course_id = course_id_m.group(1) if course_id_m else None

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
) -> Path:
    """Generuje plik manifest.json w folderze specjalności/kierunku."""
    manifest = {
        "course_name": course_name,
        "course_url": course_url,
        "specialization_name": spec_name,
        "subcourse_id": subcourse_id,
        "subjects": [
            {
                "subject_id": subj.subject_id,
                "pdf_filename": subj.pdf_filename or f"subject-{subj.subject_id}.pdf",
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
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest_path


def scrape_course(
    course_url: str,
    output_dir: Path,
    workers: int = 5,
    overwrite: bool = False,
) -> int:
    normalized_url = normalize_course_url(course_url)
    print(f"Pobieranie strony kierunku: {normalized_url}")
    try:
        course_html = fetch_html(normalized_url)
    except FETCH_ERRORS as err:
        print(
            f"[BLAD] Nie udalo sie pobrac strony kierunku {normalized_url}: {err}",
            file=sys.stderr,
        )
        return 1

    course_name, specializations, has_specializations = (
        extract_course_and_specializations(normalized_url, course_html)
    )
    course_dir = output_dir / sanitize_filename(course_name, fallback="Kierunek_ECTS")

    print(f"Kierunek: {course_name}")
    if has_specializations:
        print(f"Znalezione specjalnosci ({len(specializations)}):")
        for s in specializations:
            print(f"  - {s.name} ({s.url})")
    else:
        print("Brak specjalnosci - pobieranie ogolnej listy przedmiotow kierunku.")

    pdf_cache: dict[str, bytes] = {}
    cache_lock = threading.Lock()

    def get_card_pdf(card: SubjectCard) -> tuple[str, bytes]:
        with cache_lock:
            cached = pdf_cache.get(card.url)
        if cached is not None:
            target_name = card.pdf_filename or f"subject-{card.subject_id}.pdf"
            return target_name, cached

        data, headers = fetch_bytes(card.url)
        if not data.startswith(b"%PDF"):
            raise ValueError(
                f"Odpowiedz z {card.url} nie jest plikiem PDF (poczatek: {data[:32]!r})"
            )

        if card.pdf_filename:
            target_filename = card.pdf_filename
        else:
            disp_name = parse_content_disposition_filename(
                headers.get("content-disposition")
            )
            stem = Path(disp_name).stem if disp_name else f"subject-{card.subject_id}"
            base = sanitize_filename(stem, fallback=f"subject-{card.subject_id}")
            target_filename = f"{base}-{card.subject_id}.pdf"

        with cache_lock:
            pdf_cache[card.url] = data
        return target_filename, data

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
            folder_name = sanitize_filename(
                folder_label, fallback=f"Specjalnosc_{spec.subcourse_id or '1'}"
            )
            if folder_name in used_folder_names and spec.subcourse_id:
                folder_name = f"{folder_name} ({spec.subcourse_id})"
            used_folder_names.add(folder_name)
            spec_dir = course_dir / folder_name
        else:
            folder_label = None
            spec_dir = course_dir

        spec_dir.mkdir(parents=True, exist_ok=True)
        print(f"  Folder: {spec_dir}")
        print(f"  Znaleziono kart przedmiotow: {len(cards)}")

        try:
            manifest_path = generate_manifest_json(
                course_name=course_name,
                course_url=normalized_url,
                spec_name=folder_label if has_specializations else None,
                subcourse_id=spec.subcourse_id,
                subjects=cards,
                output_dir=spec_dir,
            )
            print(f"  Zapisano metadane: {manifest_path.name}")
        except (OSError, TypeError, ValueError) as err:
            print(
                f"  [OSTRZEZENIE] Nie udalo sie zapisac manifest.json: {err}",
                file=sys.stderr,
            )

        def download_one(
            card: SubjectCard,
            target_dir: Path = spec_dir,
        ) -> tuple[SubjectCard, Path | None, str]:
            try:
                if not overwrite:
                    existing = next(
                        (
                            p
                            for p in target_dir.glob(f"*-{card.subject_id}.pdf")
                            if p.is_file() and p.stat().st_size > 0
                        ),
                        None,
                    )
                    if existing is not None:
                        return card, existing, "skipped"

                filename, data = get_card_pdf(card)
                target_path = target_dir / filename
                if (
                    target_path.exists()
                    and target_path.stat().st_size > 0
                    and not overwrite
                ):
                    return card, target_path, "skipped"
                target_path.write_bytes(data)
                return card, target_path, "saved"
            except DOWNLOAD_ERRORS as err:
                return card, None, f"error: {err}"

        saved_in_spec = 0
        skipped_in_spec = 0
        errors_in_spec = 0

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, workers)
        ) as executor:
            futures = [executor.submit(download_one, card) for card in cards]
            for fut in concurrent.futures.as_completed(futures):
                card, _path, status = fut.result()
                if status == "saved":
                    saved_in_spec += 1
                elif status == "skipped":
                    skipped_in_spec += 1
                else:
                    errors_in_spec += 1
                    print(f"  [BLAD] {card.url} -> {status}", file=sys.stderr)

        total_saved += saved_in_spec
        total_errors += errors_in_spec
        print(
            f"  Wynik: pobrano {saved_in_spec}, pominieto (juz istniejace) {skipped_in_spec}, "
            f"bledy {errors_in_spec}"
        )

    print(
        f"\nPodsumowanie: zapisano {total_saved} plikow PDF w {len(specializations)} folderach "
        f"(bledy: {total_errors})."
    )
    return 1 if total_errors else 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Pobiera karty przedmiotow (PDF) ze wszystkich specjalnosci kierunku "
            "z katalogu ECTS Politechniki Gdanskiej i zapisuje je do folderow o nazwach specjalnosci."
        )
    )
    parser.add_argument(
        "url",
        help="Link do kierunku w katalogu ECTS PG, np. https://ects.pg.edu.pl/pl/courses/18676",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("data"),
        help="Folder docelowy, w ktorym zostanie utworzony folder kierunku i podfoldery specjalnosci (domyslnie: data/).",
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
        help="Nadpisz istniejace juz pliki PDF.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (OSError, ValueError) as err:
            print(
                f"[OSTRZEZENIE] Nie udalo sie ustawic UTF-8: {err}",
                file=sys.stderr,
            )
    args = build_arg_parser().parse_args(argv)
    return scrape_course(
        course_url=args.url,
        output_dir=args.output,
        workers=args.workers,
        overwrite=args.overwrite,
    )


if __name__ == "__main__":
    raise SystemExit(main())
