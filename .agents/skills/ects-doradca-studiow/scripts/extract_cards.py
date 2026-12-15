#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pypdf>=5.0.0"]
# ///
"""Rekurencyjnie skanuje workspace (lub wskazany folder) i wyciaga ustrukturyzowane dane ze wszystkich kart przedmiotow ECTS (PDF).

Obsluguje dowolna liczbe kierunkow i specjalnosci:
- <root>/<Kierunek>/<Specjalnosc>/*.pdf
- <root>/<Kierunek>/*.pdf (kierunek bez specjalnosci)
- <root>/*.pdf (plaskie pliki PDF w katalogu glownym)

Uzycie:
    uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py . -o cards_summary.json
    uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py "Informatyka" -o cards_summary.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from pypdf import PdfReader

SUBJECT_ID_RE = re.compile(r"-(\d+)\.pdf$", re.IGNORECASE)
IGNORED_DIRS = {".agents", ".agent", ".git", ".venv", "__pycache__", "node_modules"}
PAGE_HEADER_RE = re.compile(r"Data wygenerowania:.*?Strona\s+\d+\s+z\s*\n?\s*\d+", re.S)
FOOTER_RE = re.compile(r"Dokument wygenerowany elektronicznie\.[^\n]*", re.I)


def extract_pdf_text(pdf_path: Path) -> str:
    reader = PdfReader(str(pdf_path))
    pages = []
    for page in reader.pages:
        text = page.extract_text() or ""
        text = PAGE_HEADER_RE.sub("", text)
        text = FOOTER_RE.sub("", text)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        pages.append("\n".join(lines))
    return "\n".join(pages)


def _extract_between(text: str, start_pattern: str, end_patterns: list[str]) -> str:
    start_m = re.search(start_pattern, text, re.S)
    if not start_m:
        return ""
    rest = text[start_m.end() :]
    end_idx = len(rest)
    for ep in end_patterns:
        em = re.search(ep, rest, re.S)
        if em and em.start() < end_idx:
            end_idx = em.start()
    return " ".join(rest[:end_idx].split())


def parse_ects_card(raw_text: str, filename: str) -> dict:
    """Wyciaga kluczowe pola z karty przedmiotu PG ECTS bez szumu formalnego (efektow PRK itp.)."""
    name = _extract_between(raw_text, r"Nazwa i kod przedmiotu\s+", [r"\nKierunek studiów\b"])
    semester_m = re.search(r"Semestr studiów\s+(\d+)", raw_text)
    ects_m = re.search(r"Liczba punktów ECTS\s+([\d.,]+)", raw_text)
    assessment_m = re.search(r"Forma zaliczenia\s+([^\n]+)", raw_text)
    language_m = re.search(r"Język wykładowy\s+([^\n]+)", raw_text)

    hours = {}
    hours_m = re.search(
        r"Liczba godzin zajęć\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)",
        raw_text,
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
        r"Odpowiedzialny za przedmiot\s+",
        [r"\nFormy zajęć\b", r"\nAktywność studenta\b"],
    )
    goal = _extract_between(
        raw_text,
        r"Cel przedmiotu\s+",
        [r"\nEfekty uczenia się\b", r"\nTreści przedmiotu\b"],
    )
    syllabus = _extract_between(
        raw_text,
        r"Treści przedmiotu\s+",
        [
            r"\nWymagania wstępne\b",
            r"\nSposoby i kryteria\b",
            r"\nZalecana lista lektur\b",
        ],
    )
    grading = _extract_between(
        raw_text,
        r"Sposób oceniania \(składowe\)\s+Próg zaliczeniowy\s+Składowa oceny końcowej\s*",
        [r"\nZalecana lista lektur\b", r"\nPrzykładowe zagadnienia\b", r"\nZajęcia praktyczne\b"],
    )

    parsed = {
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
    }

    # Jesli karta ma nietypowy szablon (np. inna uczelnia / brak pol), zachowaj skrot surowego tekstu
    if not goal and not syllabus:
        parsed["raw_excerpt"] = " ".join(raw_text.split())[:2000]

    return parsed


def subject_key(pdf_path: Path) -> str:
    match = SUBJECT_ID_RE.search(pdf_path.name)
    return match.group(1) if match else pdf_path.stem


def is_ignored(rel_path: Path) -> bool:
    return any(part in IGNORED_DIRS or part.startswith(".") for part in rel_path.parts)


def discover_pdf_groups(root_dir: Path) -> dict[str, dict[str, list[Path]]]:
    """Grupuje wszystkie PDF-y w strukture: course_name -> {spec_name: [pdf_paths]}."""
    all_pdfs: list[tuple[Path, Path]] = []
    for pdf in sorted(root_dir.rglob("*.pdf"), key=lambda p: str(p).lower()):
        if not pdf.is_file():
            continue
        rel = pdf.relative_to(root_dir)
        if is_ignored(rel):
            continue
        all_pdfs.append((pdf, rel))

    if not all_pdfs:
        return {}

    depths = {len(rel.parts) - 1 for _, rel in all_pdfs}
    single_course_with_specs = depths == {1}

    grouped: dict[str, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))
    for pdf, rel in all_pdfs:
        parent_parts = rel.parts[:-1]
        if len(parent_parts) == 0:
            course_name = root_dir.resolve().name
            spec_name = ""
        elif len(parent_parts) == 1:
            if single_course_with_specs:
                course_name = root_dir.resolve().name
                spec_name = parent_parts[0]
            else:
                course_name = parent_parts[0]
                spec_name = ""
        else:
            course_name = parent_parts[0]
            spec_name = " / ".join(parent_parts[1:])

        grouped[course_name][spec_name].append(pdf)

    return {
        course: {spec: sorted(paths, key=lambda p: p.name.lower()) for spec, paths in sorted(specs.items())}
        for course, specs in sorted(grouped.items(), key=lambda kv: kv[0].lower())
    }


def scan_root(root_dir: Path, include_full_text: bool = False) -> dict:
    grouped = discover_pdf_groups(root_dir)
    parsed_cache: dict[str, tuple[dict, str]] = {}
    courses_out = []
    global_cards: dict[str, dict] = {}

    for course_name, specs_map in grouped.items():
        spec_names = [s for s in specs_map.keys() if s]
        spec_to_ids: dict[str, list[str]] = {}
        course_card_specs: dict[str, list[str]] = defaultdict(list)

        for spec_name, pdfs in specs_map.items():
            label = spec_name or "(bez specjalności)"
            ids_in_spec: list[str] = []
            for pdf in pdfs:
                sid = subject_key(pdf)
                if sid not in ids_in_spec:
                    ids_in_spec.append(sid)
                if label not in course_card_specs[sid]:
                    course_card_specs[sid].append(label)

                if sid not in global_cards:
                    if sid not in parsed_cache:
                        raw = extract_pdf_text(pdf)
                        parsed_cache[sid] = (parse_ects_card(raw, pdf.name), raw)
                    card_fields, raw = parsed_cache[sid]
                    entry = {
                        "subject_id": sid,
                        "filename": pdf.name,
                        "paths": [str(pdf.relative_to(root_dir))],
                        **card_fields,
                    }
                    if include_full_text:
                        entry["full_text"] = raw
                    global_cards[sid] = entry
                else:
                    rel_str = str(pdf.relative_to(root_dir))
                    if rel_str not in global_cards[sid]["paths"]:
                        global_cards[sid]["paths"].append(rel_str)

            spec_to_ids[label] = ids_in_spec

        if len(spec_names) >= 2:
            common_ids = [
                sid for sid, labels in course_card_specs.items() if len(labels) == len(spec_names)
            ]
            spec_only_ids = {
                spec: [sid for sid in spec_to_ids[spec] if sid not in common_ids]
                for spec in spec_names
            }
        else:
            common_ids = list(course_card_specs.keys())
            spec_only_ids = {}

        courses_out.append(
            {
                "course": course_name,
                "specializations": spec_names,
                "total_unique_cards": len(course_card_specs),
                "common_card_ids": common_ids,
                "specialization_only_card_ids": spec_only_ids,
                "all_card_ids_by_group": spec_to_ids,
            }
        )

    return {
        "root": str(root_dir.resolve()),
        "total_courses": len(courses_out),
        "total_unique_cards": len(global_cards),
        "courses": courses_out,
        "cards": global_cards,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Rekurencyjnie wyciaga dane ze wszystkich kart przedmiotow ECTS (PDF) w workspace lub wskazanym folderze."
    )
    parser.add_argument(
        "target_dir",
        nargs="?",
        type=Path,
        default=Path("."),
        help="Folder do przeskanowania (domyslnie: biezacy workspace '.').",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Sciezka wyjsciowego pliku JSON (jesli pominieto, wypisuje JSON na stdout).",
    )
    parser.add_argument(
        "--full-text",
        action="store_true",
        help="Dolacz rowniez pelny surowy tekst kazdej karty PDF.",
    )
    args = parser.parse_args(argv)

    if not args.target_dir.is_dir():
        print(f"Blad: nie znaleziono folderu: {args.target_dir}", file=sys.stderr)
        return 1

    result = scan_root(args.target_dir, include_full_text=args.full_text)
    if result["total_unique_cards"] == 0:
        print(f"Nie znaleziono zadnych plikow PDF w: {args.target_dir.resolve()}", file=sys.stderr)
        return 1

    payload = json.dumps(result, ensure_ascii=False, indent=2)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
        course_summary = ", ".join(
            f"{c['course']} ({len(c['specializations'])} spec., {c['total_unique_cards']} kart)"
            for c in result["courses"]
        )
        print(
            f"Wyekstrahowano {result['total_unique_cards']} unikalnych kart z "
            f"{result['total_courses']} kierunkow [{course_summary}] -> {args.output}"
        )
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
