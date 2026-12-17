#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pypdf>=4.0.0"]
# ///
"""Ekstraktor danych z kart przedmiotow ECTS Politechniki Gdanskiej (PDF).

Obsluguje dowolna liczbe kierunkow i specjalnosci oraz metadane z manifest.json:
- data/<Kierunek>/<Specjalnosc>/*.pdf (+ manifest.json)
- data/<Kierunek>/*.pdf (kierunek bez specjalnosci)
- <root>/*.pdf (plaskie pliki PDF w katalogu glownym)

Uzycie:
    uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py
    uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py data -o .cache/cards_summary.json --compact
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from pypdf import PdfReader

IGNORED_DIRS = {
    ".git",
    ".agents",
    ".agent",
    ".claude",
    ".cursor",
    ".venv",
    "__pycache__",
    "node_modules",
    ".cache",
}
PAGE_HEADER_RE = re.compile(
    r"Data wygenerowania:.*?Strona\s+\d+\s+z\s*\n?\s*\d+\s*", re.DOTALL
)
FOOTER_RE = re.compile(r"Dokument wygenerowany elektronicznie\.[^\n]*", re.IGNORECASE)


def has_pdf_files(target_dir: Path) -> bool:
    if not target_dir.is_dir():
        return False
    return any(p.is_file() for p in target_dir.rglob("*.pdf"))


def extract_pdf_text(pdf_path: Path) -> str:
    reader = PdfReader(str(pdf_path))
    pages = []
    for page in reader.pages:
        txt = page.extract_text() or ""
        txt = PAGE_HEADER_RE.sub("", txt)
        txt = FOOTER_RE.sub("", txt)
        pages.append(txt.strip())
    return "\n".join(pages)


def _extract_between(
    text: str, start_pattern: str, end_patterns: list[str]
) -> str | None:
    start_m = re.search(start_pattern, text, re.IGNORECASE)
    if not start_m:
        return None
    rest = text[start_m.end() :]
    end_pos = len(rest)
    for ep in end_patterns:
        end_m = re.search(ep, rest, re.IGNORECASE)
        if end_m and end_m.start() < end_pos:
            end_pos = end_m.start()
    cleaned = "\n".join(line.rstrip() for line in rest[:end_pos].strip().splitlines())
    return cleaned or None


def normalize_subject_name(name: str | None) -> str:
    """Normalizuje nazwe i kod przedmiotu (np. '..., PG_00048427') do klucza deduplikacji."""
    if not name:
        return ""
    return " ".join(name.lower().split())


def parse_ects_card(raw_text: str, filename: str) -> dict:
    """Wyciaga kluczowe pola z karty przedmiotu PG ECTS bez szumu formalnego (efektow PRK itp.)."""
    name = _extract_between(
        raw_text,
        r"(?:Nazwa i kod przedmiotu|Course name and code)\s+",
        [r"\nKierunek studiów\b", r"\nField of study\b"],
    )
    course_pdf = _extract_between(
        raw_text,
        r"(?:Kierunek studiów|Field of study)\s+",
        [
            r"\nPoziom studiów\b",
            r"\nLevel of study\b",
            r"\nForma studiów\b",
            r"\nSpecjalność\b",
        ],
    )
    spec_pdf = _extract_between(
        raw_text,
        r"(?:Specjalność|Specialization)\s+",
        [r"\nSemestr studiów\b", r"\nSemester of studies\b", r"\nForma studiów\b"],
    )

    semester_m = re.search(
        r"(?:Semestr studiów|Semester of studies)\s+(\d+)", raw_text, re.IGNORECASE
    )
    ects_m = re.search(
        r"(?:Liczba punktów ECTS|ECTS credits)\s+([\d.,]+)", raw_text, re.IGNORECASE
    )
    assessment_m = re.search(
        r"(?:Forma zaliczenia|Assessment method)\s+([^\n]+)", raw_text, re.IGNORECASE
    )
    language_m = re.search(
        r"(?:Język wykładowy|Language of instruction)\s+([^\n]+)",
        raw_text,
        re.IGNORECASE,
    )

    hours = {}
    hours_m = re.search(
        r"(?:Liczba godzin zajęć|Number of class hours)"
        r"(?:\s+(?:W|C|Ć|L|P|S|Razem|Total|Lectures|Tutorials|Laboratory|Project|Seminar))*"
        r"\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)",
        raw_text,
        re.IGNORECASE,
    )
    if hours_m:
        vals = [float(v.replace(",", ".")) for v in hours_m.groups()]
        hours = {
            "W": int(vals[0]) if vals[0].is_integer() else vals[0],
            "C": int(vals[1]) if vals[1].is_integer() else vals[1],
            "L": int(vals[2]) if vals[2].is_integer() else vals[2],
            "P": int(vals[3]) if vals[3].is_integer() else vals[3],
            "S": int(vals[4]) if vals[4].is_integer() else vals[4],
            "total": int(vals[5]) if vals[5].is_integer() else vals[5],
        }

    lecturers = _extract_between(
        raw_text,
        r"(?:Odpowiedzialny za przedmiot|Person responsible for the course)\s+",
        [
            r"\nFormy zajęć\b",
            r"\nAktywność studenta\b",
            r"\nForms of classes\b",
            r"\nStudent activity\b",
        ],
    )
    goal = _extract_between(
        raw_text,
        r"(?:Cel przedmiotu|Course objectives)\s+",
        [
            r"\nEfekty uczenia się\b",
            r"\nTreści przedmiotu\b",
            r"\nLearning outcomes\b",
            r"\nCourse content\b",
        ],
    )
    syllabus = _extract_between(
        raw_text,
        r"(?:Treści przedmiotu|Course content)\s+",
        [
            r"\nWymagania wstępne\b",
            r"\nSposoby i kryteria\b",
            r"\nZalecana lista lektur\b",
            r"\nPrerequisites\b",
            r"\nAssessment methods\b",
        ],
    )
    grading = _extract_between(
        raw_text,
        r"(?:Sposób oceniania \(składowe\)\s+Próg zaliczeniowy\s+Składowa oceny końcowej|"
        r"Grading system \(components\)\s+Pass threshold\s+Component of final grade)\s*",
        [
            r"\nZalecana lista lektur\b",
            r"\nPrzykładowe zagadnienia\b",
            r"\nZajęcia praktyczne\b",
            r"\nRecommended reading\b",
        ],
    )

    return {
        "name": name or filename,
        "semester": int(semester_m.group(1)) if semester_m else None,
        "ects": float(ects_m.group(1).replace(",", ".")) if ects_m else None,
        "assessment": assessment_m.group(1).strip() if assessment_m else None,
        "language": language_m.group(1).strip() if language_m else None,
        "hours": hours,
        "lecturers": lecturers,
        "goal": goal,
        "syllabus": syllabus,
        "grading": grading,
        "raw_excerpt": raw_text[:2500],
        "_course_pdf": course_pdf,
        "_spec_pdf": spec_pdf,
    }


def subject_key(pdf_path: Path) -> str:
    match = re.search(r"-(\d+)\.pdf$", pdf_path.name, re.IGNORECASE)
    return match.group(1) if match else pdf_path.stem


def is_ignored(rel_path: Path) -> bool:
    return any(part in IGNORED_DIRS or part.startswith(".") for part in rel_path.parts)


def load_manifest(folder: Path) -> dict | None:
    manifest_path = folder / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def discover_pdf_groups(
    root_dir: Path,
    parsed_cache: dict[str, tuple[dict, str]],
) -> tuple[
    dict[str, dict[str, list[Path]]],
    dict[tuple[str, str], dict],
]:
    """Grupuje PDF-y w strukture: course_name -> {spec_name: [pdf_paths]} bez zgadywania z glebokosci folderow.

    Priorytet zrodel nazw kierunku i specjalnosci:
    1. manifest.json w folderze z plikami PDF,
    2. Pola 'Kierunek studiow' i 'Specjalnosc' w karcie PDF,
    3. Struktura katalogow (ostateczny fallback).
    """
    pdfs_by_folder: dict[Path, list[tuple[Path, Path]]] = defaultdict(list)
    for pdf in sorted(root_dir.rglob("*.pdf"), key=lambda p: str(p).lower()):
        if not pdf.is_file():
            continue
        rel = pdf.relative_to(root_dir)
        if is_ignored(rel):
            continue
        pdfs_by_folder[pdf.parent].append((pdf, rel))

    grouped: dict[str, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))
    manifest_by_folder_and_sid: dict[tuple[str, str], dict] = {}

    for folder, items in sorted(
        pdfs_by_folder.items(), key=lambda kv: str(kv[0]).lower()
    ):
        folder_key = str(folder.resolve())
        manifest = load_manifest(folder)
        course_name: str | None = None
        spec_name: str | None = None

        if manifest:
            course_name = manifest.get("course_name") or None
            spec_name = manifest.get("specialization_name") or ""
            for subj in manifest.get("subjects", []):
                sid = str(subj.get("subject_id") or "")
                if sid:
                    manifest_by_folder_and_sid[(folder_key, sid)] = subj

        # Jesli nie bylo manifest.json, odczytaj kierunek/specjalnosc z pierwszej karty PDF w folderze
        if not course_name and items:
            first_pdf, _ = items[0]
            cache_key = str(first_pdf.resolve())
            if cache_key not in parsed_cache:
                raw = extract_pdf_text(first_pdf)
                parsed_cache[cache_key] = (parse_ects_card(raw, first_pdf.name), raw)
            first_fields, _ = parsed_cache[cache_key]
            course_name = first_fields.get("_course_pdf")
            if spec_name is None:
                spec_name = first_fields.get("_spec_pdf") or ""

        # Ostateczny fallback na nazwy folderow
        if not course_name:
            _, sample_rel = items[0]
            parent_parts = sample_rel.parts[:-1]
            if len(parent_parts) == 0:
                course_name = root_dir.resolve().name
                spec_name = spec_name or ""
            elif len(parent_parts) == 1:
                course_name = parent_parts[0]
                spec_name = spec_name or ""
            else:
                course_name = parent_parts[0]
                if spec_name is None:
                    spec_name = " / ".join(parent_parts[1:])

        final_spec = spec_name or ""
        for pdf, _ in items:
            grouped[course_name][final_spec].append(pdf)

    sorted_grouped = {
        course: {
            spec: sorted(paths, key=lambda p: p.name.lower())
            for spec, paths in sorted(specs.items())
        }
        for course, specs in sorted(grouped.items(), key=lambda kv: kv[0].lower())
    }
    return sorted_grouped, manifest_by_folder_and_sid


def scan_root(
    root_dir: Path, include_full_text: bool = False, compact: bool = False
) -> dict:
    parsed_cache: dict[str, tuple[dict, str]] = {}
    grouped, manifest_by_folder_and_sid = discover_pdf_groups(root_dir, parsed_cache)

    courses_out = []
    global_cards: dict[str, dict] = {}
    canonical_to_card_id: dict[str, str] = {}

    for course_name, specs_map in grouped.items():
        spec_names = [s for s in specs_map if s]
        spec_to_ids: dict[str, list[str]] = {}
        course_card_specs: dict[str, list[str]] = defaultdict(list)

        for spec_name, pdfs in specs_map.items():
            label = spec_name or "(bez specjalności)"
            ids_in_spec: list[str] = []

            for pdf in pdfs:
                sid = subject_key(pdf)
                folder_key = str(pdf.parent.resolve())
                cache_key = str(pdf.resolve())
                if cache_key not in parsed_cache:
                    raw = extract_pdf_text(pdf)
                    parsed_cache[cache_key] = (parse_ects_card(raw, pdf.name), raw)
                card_fields, raw = parsed_cache[cache_key]

                m_meta = manifest_by_folder_and_sid.get((folder_key, sid), {})
                semester_val = card_fields.get("semester")
                if semester_val is None and m_meta.get("semester") is not None:
                    semester_val = m_meta["semester"]

                ects_val = card_fields.get("ects")
                if ects_val is None and m_meta.get("ects") is not None:
                    try:
                        ects_val = float(str(m_meta["ects"]).replace(",", "."))
                    except ValueError:
                        ects_val = None

                is_elective = (
                    m_meta.get("is_elective") if "is_elective" in m_meta else None
                )
                elective_group = (
                    m_meta.get("elective_group") if "elective_group" in m_meta else None
                )

                # Klucz kanoniczny przedmiotu (deduplikacja przedmiotow wspolnych o roznych subject_id)
                norm_name = normalize_subject_name(card_fields.get("name"))
                if norm_name:
                    canonical_key = f"{norm_name}|sem:{semester_val}|ects:{ects_val}"
                else:
                    canonical_key = f"id:{sid}"

                card_id = canonical_to_card_id.get(canonical_key, sid)
                canonical_to_card_id[canonical_key] = card_id

                if card_id not in ids_in_spec:
                    ids_in_spec.append(card_id)
                if label not in course_card_specs[card_id]:
                    course_card_specs[card_id].append(label)

                rel_str = str(pdf.relative_to(root_dir))
                if card_id not in global_cards:
                    clean_fields = {
                        k: v
                        for k, v in card_fields.items()
                        if not k.startswith("_")
                        and (
                            not compact
                            or k not in {"lecturers", "grading", "raw_excerpt"}
                        )
                    }
                    clean_fields["semester"] = semester_val
                    clean_fields["ects"] = ects_val
                    clean_fields["is_elective"] = is_elective
                    clean_fields["elective_group"] = elective_group

                    entry = {
                        "subject_id": card_id,
                        "subject_ids": [sid],
                        "filename": pdf.name,
                        "paths": [rel_str],
                        **clean_fields,
                    }
                    if include_full_text:
                        entry["full_text"] = raw
                    global_cards[card_id] = entry
                else:
                    if sid not in global_cards[card_id]["subject_ids"]:
                        global_cards[card_id]["subject_ids"].append(sid)
                    if rel_str not in global_cards[card_id]["paths"]:
                        global_cards[card_id]["paths"].append(rel_str)
                    if (
                        global_cards[card_id].get("is_elective") is None
                        and is_elective is not None
                    ):
                        global_cards[card_id]["is_elective"] = is_elective
                    if (
                        not global_cards[card_id].get("elective_group")
                        and elective_group
                    ):
                        global_cards[card_id]["elective_group"] = elective_group

            spec_to_ids[label] = ids_in_spec

        if len(spec_names) >= 2:
            common_ids = [
                cid
                for cid, labels in course_card_specs.items()
                if len(labels) == len(spec_names)
            ]
            spec_only_ids = {
                spec_label: [
                    cid for cid in ids if len(course_card_specs[cid]) < len(spec_names)
                ]
                for spec_label, ids in spec_to_ids.items()
            }
        else:
            common_ids = list(course_card_specs.keys())
            spec_only_ids = {}

        courses_out.append(
            {
                "course": course_name,
                "specializations": spec_names,
                "total_unique_cards_in_course": len(course_card_specs),
                "common_card_ids": common_ids,
                "specialization_only_card_ids": spec_only_ids,
                "all_card_ids_by_group": spec_to_ids,
            }
        )

    for cid, card in global_cards.items():
        missing = []
        if not card.get("hours"):
            missing.append("hours")
        if card.get("ects") is None:
            missing.append("ects")
        if card.get("semester") is None:
            missing.append("semester")
        if missing:
            print(
                f"[Ostrzezenie] Karta {cid} ({card.get('filename', 'unknown')}): "
                f"brakujace pola: {', '.join(missing)}",
                file=sys.stderr,
            )

    return {
        "root": str(root_dir.resolve()),
        "total_courses": len(courses_out),
        "total_unique_cards": len(global_cards),
        "courses": courses_out,
        "cards": global_cards,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            try:
                stream.reconfigure(encoding="utf-8")
            except (OSError, ValueError) as err:
                print(
                    f"[OSTRZEZENIE] Nie udalo sie ustawic UTF-8: {err}",
                    file=sys.stderr,
                )

    parser = argparse.ArgumentParser(
        description="Rekurencyjnie wyciaga dane ze wszystkich kart przedmiotow ECTS (PDF) w workspace lub wskazanym folderze."
    )
    parser.add_argument(
        "target_dir",
        nargs="?",
        type=Path,
        default=None,
        help="Folder do przeskanowania (domyslnie: data/ lub '.' jesli data/ nie zawiera PDF-ow).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(".cache/cards_summary.json"),
        help="Sciezka wyjsciowego pliku JSON (domyslnie: .cache/cards_summary.json; uzyj '-' dla stdout).",
    )
    parser.add_argument(
        "--full-text",
        action="store_true",
        help="Dolacz rowniez pelny surowy tekst kazdej karty PDF.",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Pomin pola lecturers, grading i raw_excerpt, aby zmniejszyc rozmiar JSON.",
    )
    args = parser.parse_args(argv)

    target_dir = args.target_dir
    if target_dir is None:
        target_dir = Path("data") if has_pdf_files(Path("data")) else Path(".")

    if not target_dir.is_dir():
        print(f"Blad: nie znaleziono folderu: {target_dir}", file=sys.stderr)
        return 1

    result = scan_root(
        target_dir, include_full_text=args.full_text, compact=args.compact
    )
    if result["total_unique_cards"] == 0:
        print(
            f"Nie znaleziono zadnych plikow PDF w: {target_dir.resolve()}",
            file=sys.stderr,
        )
        return 1

    payload = json.dumps(result, ensure_ascii=False, indent=2)

    if str(args.output) == "-":
        print(payload)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
        print(
            f"Zapisano podsumowanie {result['total_unique_cards']} unikalnych kart "
            f"({result['total_courses']} kierunkow) do: {args.output}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
