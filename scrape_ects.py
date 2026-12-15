#!/usr/bin/env python3
"""Scraper kart przedmiotow (PDF) ze wszystkich specjalnosci kierunku z katalogu ECTS PG.

Uzycie:
    uv run scrape_ects.py https://ects.pg.edu.pl/pl/courses/18676
    python scrape_ects.py https://ects.pg.edu.pl/pl/courses/18676 -o ./karty
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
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

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)

SUBCOURSE_SUBJECTS_RE = re.compile(r"/courses/\d+/subcourses/(\d+)/subjects/?$")
COURSE_ID_RE = re.compile(r"/courses/(\d+)(?:/|$)")
CARD_PDF_RE = re.compile(r"/subjects/(\d+)/card\.pdf(?:\?.*)?$")
INVALID_FS_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SPEC_PREFIX_RE = re.compile(
    r"^(?:Specjalność|Specjalnosc|Specialisation|Specialization)\s*:\s*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Specialization:
    name: str
    url: str
    subcourse_id: str | None = None


@dataclass(frozen=True)
class SubjectCard:
    subject_id: str
    url: str


class LinkParser(HTMLParser):
    """Prosty parser HTML do wyciagania linkow <a> wraz z tekstem oraz naglowkow."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.h1_title: str = ""
        self.course_name_h2: str = ""
        self.modal_course_name: str = ""
        self.speciality_strong: str = ""

        self._in_a = False
        self._current_href = ""
        self._current_a_text: list[str] = []

        self._in_h1 = False
        self._h1_text: list[str] = []

        self._in_course_name_div = False
        self._course_name_div_depth = 0
        self._in_course_name_h2 = False
        self._course_name_h2_text: list[str] = []

        self._in_modal_body = False
        self._modal_body_depth = 0
        self._in_modal_name_div = False
        self._modal_name_div_depth = 0
        self._in_modal_strong = False
        self._modal_strong_text: list[str] = []

        self._in_speciality_div = False
        self._speciality_div_depth = 0
        self._in_speciality_strong = False
        self._speciality_strong_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls_tokens = set((attr_map.get("class") or "").split())

        if tag == "a" and attr_map.get("href"):
            self._in_a = True
            self._current_href = attr_map["href"] or ""
            self._current_a_text = []

        if tag == "h1" and not self.h1_title:
            self._in_h1 = True
            self._h1_text = []

        if tag == "div":
            if self._in_course_name_div:
                self._course_name_div_depth += 1
            elif "course-name" in cls_tokens:
                self._in_course_name_div = True
                self._course_name_div_depth = 1

            if self._in_modal_body:
                self._modal_body_depth += 1
            elif "modal-body" in cls_tokens:
                self._in_modal_body = True
                self._modal_body_depth = 1

            if self._in_modal_name_div:
                self._modal_name_div_depth += 1
            elif self._in_modal_body and "name" in cls_tokens and not self.modal_course_name:
                self._in_modal_name_div = True
                self._modal_name_div_depth = 1

            if self._in_speciality_div:
                self._speciality_div_depth += 1
            elif "course-speciality" in cls_tokens:
                self._in_speciality_div = True
                self._speciality_div_depth = 1

        if tag == "h2" and self._in_course_name_div and not self.course_name_h2:
            self._in_course_name_h2 = True
            self._course_name_h2_text = []

        if tag == "strong" and self._in_modal_name_div and not self.modal_course_name:
            self._in_modal_strong = True
            self._modal_strong_text = []

        if tag == "strong" and self._in_speciality_div and not self.speciality_strong:
            self._in_speciality_strong = True
            self._speciality_strong_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_a:
            text = " ".join("".join(self._current_a_text).split())
            self.links.append((self._current_href, text))
            self._in_a = False
            self._current_href = ""
            self._current_a_text = []

        if tag == "h1" and self._in_h1:
            self.h1_title = " ".join("".join(self._h1_text).split())
            self._in_h1 = False

        if tag == "h2" and self._in_course_name_h2:
            self.course_name_h2 = " ".join("".join(self._course_name_h2_text).split())
            self._in_course_name_h2 = False

        if tag == "strong" and self._in_modal_strong:
            self.modal_course_name = " ".join("".join(self._modal_strong_text).split())
            self._in_modal_strong = False

        if tag == "strong" and self._in_speciality_strong:
            self.speciality_strong = " ".join("".join(self._speciality_strong_text).split())
            self._in_speciality_strong = False

        if tag == "div":
            if self._in_course_name_div:
                self._course_name_div_depth -= 1
                if self._course_name_div_depth <= 0:
                    self._in_course_name_div = False
            if self._in_modal_name_div:
                self._modal_name_div_depth -= 1
                if self._modal_name_div_depth <= 0:
                    self._in_modal_name_div = False
            if self._in_modal_body:
                self._modal_body_depth -= 1
                if self._modal_body_depth <= 0:
                    self._in_modal_body = False
            if self._in_speciality_div:
                self._speciality_div_depth -= 1
                if self._speciality_div_depth <= 0:
                    self._in_speciality_div = False

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._current_a_text.append(data)
        if self._in_h1:
            self._h1_text.append(data)
        if self._in_course_name_h2:
            self._course_name_h2_text.append(data)
        if self._in_modal_strong:
            self._modal_strong_text.append(data)
        if self._in_speciality_strong:
            self._speciality_strong_text.append(data)

    def resolved_course_name(self, course_url: str) -> str:
        if self.course_name_h2:
            return self.course_name_h2
        if self.modal_course_name:
            return self.modal_course_name
        if self.h1_title and self.h1_title.lower() not in {"lista przedmiotów", "list of subjects"}:
            return self.h1_title
        match = COURSE_ID_RE.search(urllib.parse.urlparse(course_url).path)
        return f"Kierunek_{match.group(1)}" if match else "Kierunek"


def sanitize_filename(name: str, fallback: str = "unnamed") -> str:
    """Czysci nazwe pliku lub folderu tak, aby byla bezpieczna w Windows/Linux/macOS."""
    cleaned = html.unescape(name).strip()
    cleaned = INVALID_FS_CHARS_RE.sub("_", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or fallback


def clean_specialization_name(raw_name: str) -> str:
    cleaned = " ".join(html.unescape(raw_name).split())
    cleaned = SPEC_PREFIX_RE.sub("", cleaned).strip()
    return cleaned


def fetch_bytes(url: str, timeout: int = 30, retries: int = 3) -> tuple[bytes, dict[str, str]]:
    """Pobiera zasob HTTP z prostym mechanizmem ponawiania."""
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "pl,en;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return data, headers
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
            last_err = err
            if isinstance(err, urllib.error.HTTPError) and 400 <= err.code < 500 and err.code != 429:
                raise
            if attempt < retries:
                time.sleep(1.0 * attempt)
    assert last_err is not None
    raise last_err


def fetch_html(url: str, timeout: int = 30) -> str:
    data, _ = fetch_bytes(url, timeout=timeout)
    return data.decode("utf-8", errors="replace")


def normalize_course_url(raw_url: str) -> str:
    url = raw_url.strip()
    parsed = urllib.parse.urlparse(url)
    if not parsed.scheme:
        url = "https://" + url
        parsed = urllib.parse.urlparse(url)
    if not parsed.netloc:
        raise ValueError(f"Nieprawidlowy adres URL: {raw_url}")
    return url.rstrip("/")


def extract_course_and_specializations(
    course_url: str, page_html: str
) -> tuple[str, list[Specialization], bool]:
    parser = LinkParser()
    parser.feed(page_html)

    course_name = parser.resolved_course_name(course_url)
    seen_urls: set[str] = set()
    specs: list[Specialization] = []

    for href, text in parser.links:
        abs_url = urllib.parse.urljoin(course_url + "/", href).rstrip("/")
        match = SUBCOURSE_SUBJECTS_RE.search(urllib.parse.urlparse(abs_url).path)
        if not match:
            continue
        if abs_url in seen_urls:
            continue
        seen_urls.add(abs_url)
        subcourse_id = match.group(1)
        name = clean_specialization_name(text) or f"Specjalnosc_{subcourse_id}"
        specs.append(Specialization(name=name, url=abs_url, subcourse_id=subcourse_id))

    if specs:
        return course_name, specs, True

    # Fallback: kierunek bez specjalnosci - pobierz ogolna liste przedmiotow bezposrednio do folderu kierunku
    parsed = urllib.parse.urlparse(course_url)
    if parsed.path.rstrip("/").endswith("/subjects"):
        subjects_url = course_url
    else:
        subjects_url = course_url + "/subjects"
    return course_name, [Specialization(name=course_name, url=subjects_url, subcourse_id=None)], False


def extract_subject_cards(subjects_url: str, page_html: str) -> tuple[str | None, list[SubjectCard]]:
    parser = LinkParser()
    parser.feed(page_html)

    seen_ids: set[str] = set()
    cards: list[SubjectCard] = []

    for href, _ in parser.links:
        abs_url = urllib.parse.urljoin(subjects_url + "/", href)
        match = CARD_PDF_RE.search(urllib.parse.urlparse(abs_url).path)
        if not match:
            continue
        subject_id = match.group(1)
        if subject_id in seen_ids:
            continue
        seen_ids.add(subject_id)
        cards.append(SubjectCard(subject_id=subject_id, url=abs_url))

    detected_spec_name = clean_specialization_name(parser.speciality_strong) if parser.speciality_strong else None
    return detected_spec_name, cards


def parse_content_disposition_filename(header_value: str | None) -> str | None:
    if not header_value:
        return None
    # RFC 5987: filename*=UTF-8''...
    m_ext = re.search(r"filename\*\s*=\s*[^']*'[^']*'(?P<val>[^;]+)", header_value, re.IGNORECASE)
    if m_ext:
        return urllib.parse.unquote(m_ext.group("val").strip().strip('"'))
    # Standard: filename="..." lub filename=...
    m = re.search(r'filename\s*=\s*"(?P<quoted>[^"]+)"|filename\s*=\s*(?P<unquoted>[^;\s]+)', header_value, re.IGNORECASE)
    if m:
        raw = m.group("quoted") or m.group("unquoted") or ""
        return urllib.parse.unquote(raw.strip())
    return None


def scrape_course(
    course_url: str,
    output_dir: Path,
    workers: int = 5,
    overwrite: bool = False,
) -> int:
    normalized_url = normalize_course_url(course_url)
    print(f"Pobieranie strony kierunku: {normalized_url}")
    course_html = fetch_html(normalized_url)

    course_name, specializations, has_specializations = extract_course_and_specializations(
        normalized_url, course_html
    )
    course_dir_name = sanitize_filename(course_name, fallback="Kierunek")
    course_dir = output_dir / course_dir_name
    course_dir.mkdir(parents=True, exist_ok=True)
    print(f"Kierunek: {course_name}")
    print(f"Folder kierunku: {course_dir}")

    if has_specializations:
        print(f"Znaleziono specjalnosci: {len(specializations)}")
        for idx, spec in enumerate(specializations, 1):
            print(f"  {idx}. {spec.name} ({spec.url})")
    else:
        print("Brak specjalnosci - pobieranie ogolnej listy przedmiotow kierunku.")

    # Cache w pamieci dla wspolnych przedmiotow miedzy specjalnosciami (zeby nie pobierac 2x z serwera)
    pdf_cache: dict[str, tuple[str, bytes]] = {}
    cache_lock = threading.Lock()

    def get_card_pdf(card: SubjectCard) -> tuple[str, bytes]:
        with cache_lock:
            cached = pdf_cache.get(card.url)
        if cached is not None:
            return cached

        data, headers = fetch_bytes(card.url)
        if not data.startswith(b"%PDF"):
            raise ValueError(f"Odpowiedz z {card.url} nie jest plikiem PDF (poczatek: {data[:32]!r})")

        filename = parse_content_disposition_filename(headers.get("content-disposition"))
        if not filename:
            filename = f"subject-{card.subject_id}.pdf"
        filename = sanitize_filename(filename, fallback=f"subject-{card.subject_id}.pdf")
        if not filename.lower().endswith(".pdf"):
            filename += ".pdf"

        with cache_lock:
            pdf_cache[card.url] = (filename, data)
        return filename, data

    # Zapobieganie kolizji nazw folderow, gdyby dwie specjalnosci mialy identyczna nazwe
    used_folder_names: set[str] = set()
    total_saved = 0
    total_errors = 0

    for spec in specializations:
        print(f"\nPrzetwarzanie: {spec.name}")
        spec_html = fetch_html(spec.url)
        detected_name, cards = extract_subject_cards(spec.url, spec_html)
        if has_specializations:
            folder_label = detected_name or spec.name
            folder_name = sanitize_filename(
                folder_label, fallback=f"specjalnosc_{spec.subcourse_id or 'kierunek'}"
            )
            if folder_name.lower() in used_folder_names and spec.subcourse_id:
                folder_name = f"{folder_name} ({spec.subcourse_id})"
            used_folder_names.add(folder_name.lower())
            spec_dir = course_dir / folder_name
        else:
            spec_dir = course_dir

        spec_dir.mkdir(parents=True, exist_ok=True)
        print(f"  Folder: {spec_dir}")
        print(f"  Znaleziono kart przedmiotow: {len(cards)}")

        def download_and_save(card: SubjectCard) -> tuple[SubjectCard, Path | None, str]:
            try:
                if not overwrite:
                    existing = next(
                        (
                            p
                            for p in spec_dir.glob(f"*-{card.subject_id}.pdf")
                            if p.is_file() and p.stat().st_size > 0
                        ),
                        None,
                    )
                    if existing is not None:
                        return card, existing, "skipped"

                filename, data = get_card_pdf(card)
                target_path = spec_dir / filename
                if target_path.exists() and target_path.stat().st_size > 0 and not overwrite:
                    return card, target_path, "skipped"
                target_path.write_bytes(data)
                return card, target_path, "saved"
            except Exception as err:
                return card, None, f"error: {err}"

        saved_in_spec = 0
        skipped_in_spec = 0
        errors_in_spec = 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = [executor.submit(download_and_save, card) for card in cards]
            for fut in concurrent.futures.as_completed(futures):
                card, path, status = fut.result()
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
            f"  Gotowe: zapisano {saved_in_spec}, pominieto (istniejace) {skipped_in_spec}, "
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
        default=Path("."),
        help="Folder docelowy, w ktorym zostanie utworzony folder kierunku i podfoldery specjalnosci (domyslnie: biezacy katalog).",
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
    # Zapewnia poprawne wyswietlanie polskich znakow w konsoli Windows
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return scrape_course(
        course_url=args.url,
        output_dir=args.output,
        workers=args.workers,
        overwrite=args.overwrite,
    )


if __name__ == "__main__":
    raise SystemExit(main())
