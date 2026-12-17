#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pypdf>=5.0.0"]
# ///
"""Ekstraktor danych z kart przedmiotow ECTS Politechniki Gdanskiej (PDF).

Obsluguje dowolna liczbe kierunkow i specjalnosci oraz metadane z manifest.json:
- data/<Kierunek>/<Specjalnosc>/*.pdf (+ manifest.json)
- data/<Kierunek>/*.pdf (kierunek bez specjalnosci)
- <root>/*.pdf (plaskie pliki PDF w katalogu glownym)

Uzycie:
    uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py
    uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py data -o .cache/cards_summary.json --compact
    uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py --input .cache/cards_summary.json --list
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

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
    r"(?:Data wygenerowania|Generation date|Date of generation|Generated on):"
    r".*?(?:Strona|Page)\s+\d+\s+(?:z|of)\s*\n?\s*\d+\s*",
    re.DOTALL | re.IGNORECASE,
)
FOOTER_RE = re.compile(
    r"(?:Dokument wygenerowany elektronicznie|Document generated electronically|Electronically generated document)"
    r"\.?[^\n]*",
    re.IGNORECASE,
)

PG_CODE_RE = re.compile(r",?\s*\bPG_[A-Za-z0-9]+\b", re.IGNORECASE)
PG_CODE_CAPTURE_RE = re.compile(r"\b(PG_[A-Za-z0-9]+)\b", re.IGNORECASE)

EXAM_NEGATION_RE = re.compile(
    r"\b(?:bez\s+egzaminu|brak\s+egzaminu|nie\s+ma\s+egzaminu|no\s+exam)\b",
    re.IGNORECASE,
)
EXAM_WORD_RE = re.compile(r"\b(?:egzamin\w*|exams?)\b", re.IGNORECASE)

ATTENDANCE_NEGATION_RE = re.compile(
    r"\b(?:obecność\s+nieobowiązkowa|nieobowiązkowa\s+obecność|"
    r"attendance\s+(?:is\s+)?not\s+(?:mandatory|required)|no\s+mandatory\s+attendance)\b",
    re.IGNORECASE,
)
ATTENDANCE_WORD_RE = re.compile(r"\b(?:obecnoś\w*|attendance)\b", re.IGNORECASE)

GRADING_ROW_RE = re.compile(
    r"(.*?)\s+([\d.,]+)\s*%\s+([\d.,]+)\s*%",
    re.DOTALL,
)


def _fs_path(path: Path) -> Path:
    """Apply Windows \\\\?\\ extended path prefix when path length approaches MAX_PATH."""
    if os.name != "nt":
        return path
    raw = str(path)
    if raw.startswith("\\\\?\\"):
        return path
    resolved = str(path.resolve())
    if len(resolved) >= 245:
        if resolved.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + resolved[2:])
        return Path("\\\\?\\" + resolved)
    return path


def _collapse_ws(text: str | None) -> str | None:
    if not text:
        return None
    collapsed = " ".join(text.split())
    return collapsed or None


def _num_or_int(val: float) -> int | float:
    return int(val) if val.is_integer() else round(val, 2)


def has_pdf_files(target_dir: Path) -> bool:
    if not _fs_path(target_dir).is_dir():
        return False
    walk_root = str(_fs_path(target_dir.resolve()))
    for _dirpath, dirnames, filenames in os.walk(walk_root):
        dirnames[:] = [
            d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")
        ]
        if any(fname.lower().endswith(".pdf") for fname in filenames):
            return True
    return False


def extract_pdf_text(pdf_path: Path) -> str:
    reader = PdfReader(str(_fs_path(pdf_path)))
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


def strip_pg_code(name: str | None) -> str:
    if not name:
        return ""
    stripped = PG_CODE_RE.sub("", name)
    return " ".join(stripped.split())


def normalize_subject_name(name: str | None) -> str:
    """Normalizuje nazwe przedmiotu do klucza deduplikacji (usuwa PG_xxxxxxxx, zachowuje cyfry rzymskie)."""
    if not name:
        return ""
    stripped = PG_CODE_RE.sub("", name)
    return " ".join(stripped.lower().split())


def _classify_subject_group(raw_group: str | None) -> str | None:
    if not raw_group:
        return None
    low = raw_group.lower()
    if (
        "specjalnościow" in low
        or "specialization" in low
        or "specialisation" in low
    ):
        return "specialization"
    if (
        "obowiązkow" in low
        or "mandatory" in low
        or "compulsory" in low
        or "obligatory" in low
    ):
        return "mandatory"
    if "fakultatywn" in low or "elective" in low or "optional" in low:
        return "elective"
    return None


def _parse_grading_rows(grading: str | None) -> list[tuple[str, float | None, float | None]]:
    if not grading:
        return []
    rows: list[tuple[str, float | None, float | None]] = []
    last_end = 0
    for m in GRADING_ROW_RE.finditer(grading):
        comp = " ".join(m.group(1).split())
        try:
            pass_pct = float(m.group(2).replace(",", "."))
        except ValueError:
            pass_pct = None
        try:
            weight_pct = float(m.group(3).replace(",", "."))
        except ValueError:
            weight_pct = None
        if comp or pass_pct is not None or weight_pct is not None:
            rows.append((comp, pass_pct, weight_pct))
        last_end = m.end()

    tail = grading[last_end:].strip()
    if tail:
        for line in tail.splitlines():
            line_clean = " ".join(line.split())
            if not line_clean:
                continue
            single_pct = re.search(r"^(.*?)\s+([\d.,]+)\s*%$", line_clean)
            if single_pct:
                comp = single_pct.group(1).strip()
                try:
                    pct_val = float(single_pct.group(2).replace(",", "."))
                except ValueError:
                    pct_val = None
                rows.append((comp, pct_val, None))
            else:
                rows.append((line_clean, None, None))
    return rows


def compute_grading_flags(assessment: str | None, grading: str | None) -> dict[str, Any]:
    assess_clean = EXAM_NEGATION_RE.sub(" ", (assessment or "").lower())
    official_exam = bool(EXAM_WORD_RE.search(assess_clean))

    grading_clean = EXAM_NEGATION_RE.sub(" ", (grading or "").lower())
    hidden_exam = (not official_exam) and bool(EXAM_WORD_RE.search(grading_clean))
    has_any_exam = official_exam or hidden_exam

    rows = _parse_grading_rows(grading)
    pass_thresholds = [p for _comp, p, _w in rows if p is not None]
    max_pass_threshold: float | None = (
        round(max(pass_thresholds), 2) if pass_thresholds else None
    )
    high_pass_threshold = (
        max_pass_threshold is not None and max_pass_threshold >= 75.0
    )

    attendance_mandatory = False
    attendance_graded = False
    attendance_weights: list[float] = []

    for comp, pass_pct, weight_pct in rows:
        comp_clean = ATTENDANCE_NEGATION_RE.sub(" ", comp.lower())
        if ATTENDANCE_WORD_RE.search(comp_clean):
            attendance_mandatory = True
            if (weight_pct is not None and weight_pct > 0.0) or (
                pass_pct is not None and pass_pct > 0.0
            ):
                attendance_graded = True
                if weight_pct is not None and weight_pct > 0.0:
                    attendance_weights.append(weight_pct)

    if not rows and grading:
        # Fallback if grading had no parseable lines/rows
        g_att_clean = ATTENDANCE_NEGATION_RE.sub(" ", grading.lower())
        if ATTENDANCE_WORD_RE.search(g_att_clean):
            attendance_mandatory = True

    summary_parts: list[str] = []
    if official_exam:
        summary_parts.append("egzamin")
    elif hidden_exam:
        summary_parts.append("ukryty egzamin")

    if attendance_graded:
        if attendance_weights:
            max_w = max(attendance_weights)
            w_str = f"{int(max_w) if max_w.is_integer() else max_w}%"
            summary_parts.append(f"obecność oceniana ({w_str})")
        else:
            summary_parts.append("obecność oceniana")
    elif attendance_mandatory:
        summary_parts.append("obecność obowiązkowa")

    if high_pass_threshold and max_pass_threshold is not None:
        t_str = (
            f"{int(max_pass_threshold) if max_pass_threshold.is_integer() else max_pass_threshold}%"
        )
        summary_parts.append(f"wysoki próg zaliczenia ({t_str})")

    return {
        "official_exam": official_exam,
        "hidden_exam": hidden_exam,
        "has_any_exam": has_any_exam,
        "attendance_mandatory": attendance_mandatory,
        "attendance_graded": attendance_graded,
        "high_pass_threshold": high_pass_threshold,
        "max_pass_threshold": max_pass_threshold,
        "summary": "; ".join(summary_parts) if summary_parts else None,
    }


def parse_ects_card(raw_text: str, filename: str) -> dict[str, Any]:
    """Wyciaga kluczowe pola z karty przedmiotu PG ECTS bez szumu formalnego (efektow PRK itp.)."""
    name = _collapse_ws(
        _extract_between(
            raw_text,
            r"(?:Nazwa i kod przedmiotu|Course name and code)[ \t]*",
            [r"\nKierunek studiów\b", r"\nField of study\b"],
        )
    )
    course_pdf = _collapse_ws(
        _extract_between(
            raw_text,
            r"(?:Kierunek studiów|Field of study)[ \t]*",
            [
                r"\nData rozpoczęcia studiów\b",
                r"\nDate of starting studies\b",
                r"\nStart date\b",
                r"\nRok akademicki\b",
                r"\nAcademic year\b",
                r"\nPoziom kształcenia\b",
                r"\nEducation level\b",
                r"\nLevel of education\b",
                r"\nPoziom studiów\b",
                r"\nLevel of study\b",
                r"\nForma studiów\b",
                r"\nForm of study\b",
                r"\nSpecjalność\b",
                r"\nSpecialization\b",
            ],
        )
    )
    start_date = _collapse_ws(
        _extract_between(
            raw_text,
            r"(?:Data rozpoczęcia studiów|Date of starting studies|Start date)[ \t]*",
            [
                r"\s+Rok akademicki\b",
                r"\s+Academic year\b",
                r"\nPoziom kształcenia\b",
                r"\nPoziom studiów\b",
                r"\nEducation level\b",
                r"\nLevel of education\b",
                r"\nLevel of study\b",
                r"\n",
            ],
        )
    )
    study_level = _collapse_ws(
        _extract_between(
            raw_text,
            r"(?:Poziom kształcenia|Poziom studiów|Education level|Level of education|Level of study)[ \t]*",
            [
                r"\s+Grupa zajęć\b",
                r"\s+Course group\b",
                r"\nForma studiów\b",
                r"\nForm of study\b",
                r"\nSposób realizacji\b",
                r"\nMethod of implementation\b",
                r"\nRok studiów\b",
                r"\nYear of study\b",
                r"\n",
            ],
        )
    )
    subject_group_raw = _collapse_ws(
        _extract_between(
            raw_text,
            r"(?:Grupa zajęć|Course group)[ \t]*",
            [
                r"\nForma studiów\b",
                r"\nForm of study\b",
                r"\nSposób realizacji\b",
                r"\nMethod of implementation\b",
                r"\nRok studiów\b",
                r"\nYear of study\b",
            ],
        )
    )
    subject_group = _classify_subject_group(subject_group_raw)

    spec_pdf = _collapse_ws(
        _extract_between(
            raw_text,
            r"(?:Specjalność|Specialization)[ \t]*",
            [
                r"\nSemestr studiów\b",
                r"\nSemester of stud(?:ies|y)\b",
                r"\nForma studiów\b",
                r"\nForm of study\b",
            ],
        )
    )

    semester_m = re.search(
        r"(?:Semestr studiów|Semester of stud(?:ies|y))\s+(\d+)",
        raw_text,
        re.IGNORECASE,
    )
    ects_m = re.search(
        r"(?:Liczba punktów ECTS|ECTS credits)\s+([\d.,]+)",
        raw_text,
        re.IGNORECASE,
    )
    assessment_m = re.search(
        r"(?:Forma zaliczenia|Assessment method)[ \t]+([^\n]+)",
        raw_text,
        re.IGNORECASE,
    )
    language_m = re.search(
        r"(?:Język wykładowy|Language of instruction)[ \t]+([^\n]+)",
        raw_text,
        re.IGNORECASE,
    )
    department = _collapse_ws(
        _extract_between(
            raw_text,
            r"(?:Jednostka prowadząca|Organi[sz]ational unit|Conducting unit|Teaching unit)[ \t]*",
            [
                r"\nImię i nazwisko\b",
                r"\nLecturer\b",
                r"\nOdpowiedzialny za przedmiot\b",
                r"\nPerson responsible\b",
                r"\nFormy zajęć\b",
                r"\nForms of classes\b",
            ],
        )
    )

    hours: dict[str, int | float] = {}
    hours_m = re.search(
        r"(?:Liczba godzin zajęć|Number of class hours)"
        r"(?:\s+(?:W|C|Ć|L|P|S|Razem|Total|Lectures?|Tutorials?|Exercises?|Lab|Laboratory|Project|Seminar|Wykład|Ćwiczenia|Laboratorium|Projekt|Seminarium))*"
        r"\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)\s+([\d.,]+)",
        raw_text,
        re.IGNORECASE,
    )
    if hours_m:
        vals = [float(v.replace(",", ".")) for v in hours_m.groups()]
        hours = {
            "W": _num_or_int(vals[0]),
            "C": _num_or_int(vals[1]),
            "L": _num_or_int(vals[2]),
            "P": _num_or_int(vals[3]),
            "S": _num_or_int(vals[4]),
            "total": _num_or_int(vals[5]),
        }

    remote_m = re.search(
        r"(?:W tym liczba godzin zajęć na odległość|Including[^:\n]*?(?:remote|distance|online)[^:\n]*?)\s*:?\s*([\d.,]+)",
        raw_text,
        re.IGNORECASE,
    )
    remote_hours: int | float | None = None
    if remote_m:
        try:
            remote_hours = _num_or_int(float(remote_m.group(1).replace(",", ".")))
        except ValueError:
            remote_hours = None

    lecturers = _extract_between(
        raw_text,
        r"(?:Odpowiedzialny za przedmiot|Person responsible for the course)[ \t]*",
        [
            r"\nFormy zajęć\b",
            r"\nAktywność studenta\b",
            r"\nForms of classes\b",
            r"\nStudent activity\b",
        ],
    )
    goal = _extract_between(
        raw_text,
        r"(?:Cel przedmiotu|Course objectives?)[ \t]*",
        [
            r"\nEfekty uczenia się\b",
            r"\nTreści przedmiotu\b",
            r"\nLearning outcomes\b",
            r"\nCourse content\b",
        ],
    )
    syllabus = _extract_between(
        raw_text,
        r"(?:Treści przedmiotu|Course content)[ \t]*",
        [
            r"\nWymagania wstępne\b",
            r"\nSposoby i kryteria\b",
            r"\nZalecana lista lektur\b",
            r"\nPrerequisites\b",
            r"\nAssessment methods\b",
            r"\nRecommended reading\b",
        ],
    )
    prerequisites = _extract_between(
        raw_text,
        r"(?:Wymagania wstępne(?:\s+i dodatkowe)?|Prerequisites(?:\s+and additional requirements)?)[ \t]*",
        [
            r"\nSposoby i kryteria\b",
            r"\nZalecana lista lektur\b",
            r"\nAssessment methods\b",
            r"\nRecommended reading\b",
        ],
    )
    grading = _extract_between(
        raw_text,
        r"(?:Sposób oceniania \(składowe\)\s+Próg zaliczeniowy\s+Składowa oceny końcowej|"
        r"Grading system \(components\)\s+Pass threshold\s+Component of final grade)[ \t]*",
        [
            r"\nZalecana lista lektur\b",
            r"\nPrzykładowe zagadnienia\b",
            r"\nZajęcia praktyczne\b",
            r"\nRecommended reading\b",
            r"\nSample topics\b",
            r"\nPractical classes\b",
        ],
    )

    assessment = assessment_m.group(1).strip() if assessment_m else None
    grading_flags = compute_grading_flags(assessment, grading)

    return {
        "name": name or filename,
        "semester": int(semester_m.group(1)) if semester_m else None,
        "ects": float(ects_m.group(1).replace(",", ".")) if ects_m else None,
        "assessment": assessment,
        "language": language_m.group(1).strip() if language_m else None,
        "study_level": study_level,
        "start_date": start_date,
        "subject_group_raw": subject_group_raw,
        "subject_group": subject_group,
        "department": department,
        "hours": hours,
        "remote_hours": remote_hours,
        "prerequisites": prerequisites,
        "lecturers": lecturers,
        "goal": goal,
        "syllabus": syllabus,
        "grading": grading,
        "grading_flags": grading_flags,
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
    manifest_path = _fs_path(folder / "manifest.json")
    if not manifest_path.is_file():
        return None
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _norm_match(text: str | None) -> str:
    return " ".join((text or "").lower().split())


def discover_pdf_groups(
    root_dir: Path,
    parsed_cache: dict[str, tuple[dict, str]],
    include_cycle1: bool = False,
) -> tuple[
    dict[str, dict[str, list[Path]]],
    dict[tuple[str, str], dict],
]:
    """Grupuje PDF-y w strukture: course_name -> {spec_name: [pdf_paths]}.

    Priorytet zrodel nazw kierunku i specjalnosci:
    1. manifest.json w folderze z plikami PDF,
    2. Struktura katalogow (z pominieciem wiodacego 'data' przy skanowaniu '.'),
    3. Pola 'Kierunek studiow' i 'Specjalnosc' w karcie PDF (fallback dla plaskich folderow).
    """
    root_resolved = root_dir.resolve()
    explicit_cycle1_target = "_1st_cycle" in root_resolved.parts
    walk_root_str = str(_fs_path(root_resolved))

    pdfs_by_folder: dict[Path, list[tuple[Path, Path]]] = defaultdict(list)

    for dirpath, dirnames, filenames in os.walk(walk_root_str):
        rel_dir_str = os.path.relpath(dirpath, walk_root_str)
        rel_dir = Path() if rel_dir_str == "." else Path(rel_dir_str)

        filtered_dirs = []
        for d in dirnames:
            if d in IGNORED_DIRS or d.startswith("."):
                continue
            if not include_cycle1 and not explicit_cycle1_target and d == "_1st_cycle":
                continue
            filtered_dirs.append(d)
        dirnames[:] = sorted(filtered_dirs, key=str.lower)

        pdf_names = sorted(
            (f for f in filenames if f.lower().endswith(".pdf")),
            key=str.lower,
        )
        if not pdf_names:
            continue

        folder_path = root_dir / rel_dir
        for fname in pdf_names:
            rel = rel_dir / fname
            if is_ignored(rel):
                continue
            if (
                not include_cycle1
                and not explicit_cycle1_target
                and "_1st_cycle" in rel.parts
            ):
                continue
            pdf_path = root_dir / rel
            if _fs_path(pdf_path).is_file():
                pdfs_by_folder[folder_path].append((pdf_path, rel))

    grouped: dict[str, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))
    manifest_by_folder_and_sid: dict[tuple[str, str], dict] = {}

    for folder, items in sorted(
        pdfs_by_folder.items(), key=lambda kv: str(kv[0]).lower()
    ):
        folder_key = str(folder.resolve())
        manifest = load_manifest(folder)

        if manifest and not include_cycle1 and not explicit_cycle1_target:
            cycle_val = str(manifest.get("cycle") or "").strip().upper()
            if cycle_val == "I":
                continue

        course_name: str | None = None
        spec_name: str | None = None

        if manifest:
            course_name = manifest.get("course_name") or None
            if manifest.get("specialization_name") is not None:
                spec_name = manifest.get("specialization_name") or ""
            for subj in manifest.get("subjects", []):
                sid = str(subj.get("subject_id") or "")
                if sid:
                    manifest_by_folder_and_sid[(folder_key, sid)] = subj

        if not course_name and items:
            first_pdf, sample_rel = items[0]
            cache_key = str(first_pdf.resolve())
            if cache_key not in parsed_cache:
                raw = extract_pdf_text(first_pdf)
                parsed_cache[cache_key] = (parse_ects_card(raw, first_pdf.name), raw)
            first_fields, _ = parsed_cache[cache_key]

            parent_parts = sample_rel.parts[:-1]
            if (
                root_resolved.name.lower() != "data"
                and len(parent_parts) >= 2
                and parent_parts[0].lower() == "data"
            ):
                parent_parts = parent_parts[1:]

            if len(parent_parts) >= 2:
                course_name = parent_parts[0]
                if spec_name is None:
                    spec_name = first_fields.get("_spec_pdf") or " / ".join(
                        parent_parts[1:]
                    )
            else:
                course_counts: Counter[str] = Counter()
                for pdf_item, _ in items:
                    ck = str(pdf_item.resolve())
                    if ck not in parsed_cache:
                        raw_item = extract_pdf_text(pdf_item)
                        parsed_cache[ck] = (
                            parse_ects_card(raw_item, pdf_item.name),
                            raw_item,
                        )
                    cf, _ = parsed_cache[ck]
                    cpdf = cf.get("_course_pdf")
                    if cpdf:
                        course_counts[cpdf] += 1
                majority_course_pdf = (
                    course_counts.most_common(1)[0][0] if course_counts else None
                )

                if len(parent_parts) == 1:
                    root_norm = _norm_match(root_resolved.name)
                    parent_norm = _norm_match(parent_parts[0])
                    maj_norm = _norm_match(majority_course_pdf)
                    root_matches_maj = bool(maj_norm) and (
                        maj_norm == root_norm
                        or root_norm in maj_norm
                        or maj_norm in root_norm
                    )
                    parent_matches_maj = bool(maj_norm) and (
                        maj_norm == parent_norm or parent_norm in maj_norm
                    )
                    if root_matches_maj and not parent_matches_maj:
                        course_name = root_resolved.name
                        if spec_name is None:
                            spec_name = (
                                first_fields.get("_spec_pdf") or parent_parts[0]
                            )
                    else:
                        course_name = parent_parts[0]
                        if spec_name is None:
                            spec_name = first_fields.get("_spec_pdf") or ""
                else:
                    course_name = majority_course_pdf or root_resolved.name
                    if spec_name is None:
                        spec_name = first_fields.get("_spec_pdf") or ""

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


def _infer_expected_ects(
    study_levels: list[str | None], max_sem: int | None
) -> tuple[float | None, str | None]:
    non_empty = [s for s in study_levels if s]
    if not non_empty:
        return None, None
    study_level = Counter(non_empty).most_common(1)[0][0]
    if max_sem is None or max_sem <= 0:
        return None, study_level

    low = study_level.lower()
    if re.search(r"\b(?:ii|2|second|2nd|master\w*|magistersk\w*)\b", low):
        expected = 90.0 if max_sem <= 3 else 120.0
        return expected, study_level
    if re.search(r"\b(?:i|1|first|1st|bachelor\w*|inżyniersk\w*|licencjack\w*)\b", low):
        expected = 180.0 if max_sem <= 6 else 210.0
        return expected, study_level
    return None, study_level


def _compute_variants_and_metrics(
    card_ids: list[str],
    status_map: dict[str, dict[str, Any]],
    global_cards: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Compute variant_groups, elective_pools, and deduplicated metrics for a card set."""
    non_elective_ids: list[str] = []
    elective_ids: list[str] = []
    unknown_elective_count = 0

    for cid in card_ids:
        st = status_map.get(cid, {})
        is_elec = st.get("is_elective")
        if is_elec is True:
            elective_ids.append(cid)
        else:
            non_elective_ids.append(cid)
            if is_elec is None:
                unknown_elective_count += 1

    # Variant groups ("choose 1 of N") among non-elective cards
    by_variant_key: dict[str, list[str]] = defaultdict(list)
    for cid in non_elective_ids:
        card = global_cards[cid]
        norm_name = normalize_subject_name(card.get("name"))
        if not norm_name:
            continue
        sem = card.get("semester")
        ects = card.get("ects")
        vkey = f"{norm_name}|sem:{sem}|ects:{ects}"
        by_variant_key[vkey].append(cid)

    variant_groups: list[dict[str, Any]] = []
    skip_variants: set[str] = set()

    for vkey, cids in by_variant_key.items():
        if len(cids) > 1:
            rep_id = cids[0]
            rep_card = global_cards[rep_id]
            hours_sigs = {
                tuple(sorted((global_cards[c].get("hours") or {}).items()))
                for c in cids
            }
            vg_entry: dict[str, Any] = {
                "group_key": vkey,
                "name": strip_pg_code(rep_card.get("name")) or rep_card.get("name"),
                "semester": rep_card.get("semester"),
                "ects": rep_card.get("ects"),
                "choose": 1,
                "card_ids": list(cids),
                "representative_card_id": rep_id,
                "hours_varies": len(hours_sigs) > 1,
            }
            if len(hours_sigs) > 1:
                vg_entry["hours_by_card"] = {
                    c: global_cards[c].get("hours") or {} for c in cids
                }
            variant_groups.append(vg_entry)
            for secondary in cids[1:]:
                skip_variants.add(secondary)

    # Elective pools
    pools_map: dict[str, list[str]] = defaultdict(list)
    for cid in elective_ids:
        st = status_map.get(cid, {})
        eg = st.get("elective_group") or "(unspecified elective pool)"
        pools_map[eg].append(cid)

    elective_pools: list[dict[str, Any]] = [
        {
            "elective_group": eg,
            "card_ids": cids,
            "ects_values": [global_cards[c].get("ects") for c in cids],
        }
        for eg, cids in pools_map.items()
    ]

    # Deduplicated non-elective cards for metrics
    dedup_ids = [cid for cid in non_elective_ids if cid not in skip_variants]

    def _empty_sem_bucket() -> dict[str, Any]:
        return {
            "ects": 0.0,
            "hours": {
                "W": 0,
                "C": 0,
                "L": 0,
                "P": 0,
                "S": 0,
                "total": 0,
                "C_plus_L": 0,
                "remote": 0,
            },
            "card_count": 0,
            "exam_count": 0,
            "hidden_exam_count": 0,
            "attendance_flag_count": 0,
        }

    by_sem_raw: dict[str, dict[str, Any]] = {}
    totals_hours: dict[str, float] = {
        "W": 0.0,
        "C": 0.0,
        "L": 0.0,
        "P": 0.0,
        "S": 0.0,
        "total": 0.0,
        "C_plus_L": 0.0,
        "remote": 0.0,
    }
    total_ects = 0.0
    total_exams = 0
    total_hidden_exams = 0
    total_attendance_flags = 0

    for cid in dedup_ids:
        card = global_cards[cid]
        sem = card.get("semester")
        sem_key = str(sem) if sem is not None else "unknown"
        if sem_key not in by_sem_raw:
            by_sem_raw[sem_key] = _empty_sem_bucket()
        bucket = by_sem_raw[sem_key]

        ects_val = card.get("ects")
        if ects_val is not None:
            bucket["ects"] = round(bucket["ects"] + float(ects_val), 2)
            total_ects = round(total_ects + float(ects_val), 2)

        hrs = card.get("hours") or {}
        for hkey in ("W", "C", "L", "P", "S", "total"):
            hval = float(hrs.get(hkey) or 0)
            bucket["hours"][hkey] = _num_or_int(bucket["hours"][hkey] + hval)
            totals_hours[hkey] = _num_or_int(totals_hours[hkey] + hval)

        c_plus_l = float(hrs.get("C") or 0) + float(hrs.get("L") or 0)
        bucket["hours"]["C_plus_L"] = _num_or_int(
            bucket["hours"]["C_plus_L"] + c_plus_l
        )
        totals_hours["C_plus_L"] = _num_or_int(totals_hours["C_plus_L"] + c_plus_l)

        rem_val = float(card.get("remote_hours") or 0)
        bucket["hours"]["remote"] = _num_or_int(bucket["hours"]["remote"] + rem_val)
        totals_hours["remote"] = _num_or_int(totals_hours["remote"] + rem_val)

        bucket["card_count"] += 1

        gf = card.get("grading_flags") or {}
        if gf.get("official_exam"):
            bucket["exam_count"] += 1
            total_exams += 1
        if gf.get("hidden_exam"):
            bucket["hidden_exam_count"] += 1
            total_hidden_exams += 1
        if gf.get("attendance_mandatory") or gf.get("attendance_graded"):
            bucket["attendance_flag_count"] += 1
            total_attendance_flags += 1

    sorted_sem_keys = sorted(
        by_sem_raw.keys(),
        key=lambda k: (0, int(k)) if k.isdigit() else (1, 0),
    )
    by_semester = {k: by_sem_raw[k] for k in sorted_sem_keys}

    all_sems = [
        global_cards[cid]["semester"]
        for cid in card_ids
        if isinstance(global_cards[cid].get("semester"), int)
    ]
    max_sem = max(all_sems) if all_sems else None
    study_levels = [global_cards[cid].get("study_level") for cid in card_ids]
    expected_ects, inferred_level = _infer_expected_ects(study_levels, max_sem)

    if expected_ects is not None:
        missing_ects: float | None = round(max(0.0, expected_ects - total_ects), 2)
        is_complete: bool | None = total_ects >= expected_ects
    else:
        missing_ects = None
        is_complete = None

    metrics = {
        "by_semester": by_semester,
        "totals": {
            "ects": round(total_ects, 2),
            "hours": {k: _num_or_int(v) for k, v in totals_hours.items()},
            "card_count": len(dedup_ids),
            "elective_card_count": len(elective_ids),
            "unknown_elective_count": unknown_elective_count,
            "variant_group_count": len(variant_groups),
            "exam_count": total_exams,
            "hidden_exam_count": total_hidden_exams,
            "attendance_flag_count": total_attendance_flags,
        },
        "ects_check": {
            "observed_ects": round(total_ects, 2),
            "expected_ects": expected_ects,
            "missing_ects": missing_ects,
            "is_complete": is_complete,
            "study_level": inferred_level,
            "max_semester": max_sem,
        },
    }
    return variant_groups, elective_pools, metrics


def scan_root(
    root_dir: Path,
    include_full_text: bool = False,
    compact: bool = False,
    include_cycle1: bool = False,
) -> dict[str, Any]:
    parsed_cache: dict[str, tuple[dict, str]] = {}
    grouped, manifest_by_folder_and_sid = discover_pdf_groups(
        root_dir, parsed_cache, include_cycle1=include_cycle1
    )

    courses_out = []
    global_cards: dict[str, dict[str, Any]] = {}
    canonical_to_card_id: dict[str, str] = {}
    observed_elective_values: dict[str, list[bool | None]] = defaultdict(list)

    for course_name, specs_map in grouped.items():
        spec_names = [s for s in specs_map if s]
        spec_to_ids: dict[str, list[str]] = {}
        course_card_specs: dict[str, list[str]] = defaultdict(list)
        card_status_by_group: dict[str, dict[str, dict[str, Any]]] = {}

        for spec_name, pdfs in specs_map.items():
            label = spec_name or "(bez specjalności)"
            ids_in_spec: list[str] = []
            seen_in_spec: dict[tuple[str, str, int | None, float | None], list[str]] = (
                defaultdict(list)
            )
            group_statuses: dict[str, dict[str, Any]] = {}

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

                subject_group = card_fields.get("subject_group")
                if "is_elective" in m_meta and m_meta.get("is_elective") is not None:
                    is_elective: bool | None = bool(m_meta["is_elective"])
                    is_elective_source = "manifest"
                else:
                    if subject_group == "mandatory":
                        is_elective = False
                        is_elective_source = "pdf_group"
                    elif subject_group == "elective":
                        is_elective = True
                        is_elective_source = "pdf_group"
                    elif subject_group == "specialization":
                        is_elective = None
                        is_elective_source = "pdf_group"
                    else:
                        is_elective = None
                        is_elective_source = "unknown"

                elective_group = (
                    m_meta.get("elective_group") if "elective_group" in m_meta else None
                )

                raw_name = card_fields.get("name") or ""
                pg_m = PG_CODE_CAPTURE_RE.search(raw_name)
                pg_code = pg_m.group(1).upper() if pg_m else ""
                norm_name = normalize_subject_name(raw_name)

                if norm_name:
                    seen_key = (norm_name, pg_code, semester_val, ects_val)
                    if sid not in seen_in_spec[seen_key]:
                        seen_in_spec[seen_key].append(sid)
                    occ = seen_in_spec[seen_key].index(sid)
                    canonical_key = (
                        f"{norm_name}|pg:{pg_code}|sem:{semester_val}|ects:{ects_val}|occ:{occ}"
                    )
                else:
                    canonical_key = f"id:{sid}"

                card_id = canonical_to_card_id.get(canonical_key, sid)
                canonical_to_card_id[canonical_key] = card_id

                if card_id not in ids_in_spec:
                    ids_in_spec.append(card_id)
                if label not in course_card_specs[card_id]:
                    course_card_specs[card_id].append(label)

                group_statuses[card_id] = {
                    "is_elective": is_elective,
                    "is_elective_source": is_elective_source,
                    "elective_group": elective_group,
                    "subject_group": subject_group,
                }
                observed_elective_values[card_id].append(is_elective)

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

                    entry: dict[str, Any] = {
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
                        not global_cards[card_id].get("elective_group")
                        and elective_group
                    ):
                        global_cards[card_id]["elective_group"] = elective_group

            spec_to_ids[label] = ids_in_spec
            card_status_by_group[label] = group_statuses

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
            common_ids = []
            spec_only_ids = {label: list(ids) for label, ids in spec_to_ids.items()}

        variant_groups_by_group: dict[str, list[dict[str, Any]]] = {}
        elective_pools_by_group: dict[str, list[dict[str, Any]]] = {}
        metrics_by_group: dict[str, dict[str, Any]] = {}

        for spec_label, ids in spec_to_ids.items():
            vgroups, epools, metrics = _compute_variants_and_metrics(
                ids, card_status_by_group[spec_label], global_cards
            )
            variant_groups_by_group[spec_label] = vgroups
            elective_pools_by_group[spec_label] = epools
            metrics_by_group[spec_label] = metrics

        common_status_map: dict[str, dict[str, Any]] = {}
        for cid in common_ids:
            vals = [
                card_status_by_group[s][cid]["is_elective"]
                for s in spec_to_ids
                if cid in card_status_by_group[s]
            ]
            if vals and all(v is True for v in vals):
                c_elec: bool | None = True
            elif vals and all(v is False for v in vals):
                c_elec = False
            else:
                c_elec = None
            first_st = next(
                (
                    card_status_by_group[s][cid]
                    for s in spec_to_ids
                    if cid in card_status_by_group[s]
                ),
                {},
            )
            common_status_map[cid] = {
                "is_elective": c_elec,
                "is_elective_source": first_st.get("is_elective_source", "unknown"),
                "elective_group": first_st.get("elective_group"),
                "subject_group": first_st.get("subject_group"),
            }

        common_variant_groups, _common_pools, common_metrics = (
            _compute_variants_and_metrics(common_ids, common_status_map, global_cards)
        )

        courses_out.append(
            {
                "course": course_name,
                "specializations": spec_names,
                "total_unique_cards_in_course": len(course_card_specs),
                "common_card_ids": common_ids,
                "specialization_only_card_ids": spec_only_ids,
                "all_card_ids_by_group": spec_to_ids,
                "card_status_by_group": card_status_by_group,
                "variant_groups_by_group": variant_groups_by_group,
                "elective_pools_by_group": elective_pools_by_group,
                "common_variant_groups": common_variant_groups,
                "common_metrics": common_metrics,
                "metrics_by_group": metrics_by_group,
            }
        )

    # Set backward-compatible global_cards[cid]["is_elective"]
    for cid, card in global_cards.items():
        obs = observed_elective_values.get(cid, [])
        if obs and all(v is True for v in obs):
            card["is_elective"] = True
        elif obs and all(v is False for v in obs):
            card["is_elective"] = False
        else:
            card["is_elective"] = None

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


def _get_card_status(
    course: dict[str, Any],
    spec_label: str | None,
    cid: str,
    cards: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    status_by_group = course.get("card_status_by_group") or {}
    if spec_label and spec_label in status_by_group and cid in status_by_group[spec_label]:
        return status_by_group[spec_label][cid]
    if spec_label is None and status_by_group:
        vals = [
            grp[cid].get("is_elective")
            for grp in status_by_group.values()
            if cid in grp
        ]
        if vals and all(v is True for v in vals):
            c_elec: bool | None = True
        elif vals and all(v is False for v in vals):
            c_elec = False
        else:
            c_elec = None
        first = next(
            (grp[cid] for grp in status_by_group.values() if cid in grp), {}
        )
        return {
            "is_elective": c_elec,
            "is_elective_source": first.get("is_elective_source", "unknown"),
            "elective_group": first.get("elective_group"),
            "subject_group": first.get("subject_group"),
        }
    card = cards.get(cid, {})
    return {
        "is_elective": card.get("is_elective"),
        "is_elective_source": "unknown",
        "elective_group": card.get("elective_group"),
        "subject_group": card.get("subject_group"),
    }


def _format_hours_short(hrs: dict[str, Any] | None) -> str:
    if not hrs:
        return "brak"
    return (
        f"W:{hrs.get('W', 0)} C:{hrs.get('C', 0)} L:{hrs.get('L', 0)} "
        f"P:{hrs.get('P', 0)} S:{hrs.get('S', 0)} Razem:{hrs.get('total', 0)}"
    )


def _filter_courses(
    data: dict[str, Any], course_filter: str | None
) -> list[dict[str, Any]]:
    courses = data.get("courses") or []
    if not course_filter:
        return courses
    needle = course_filter.lower()
    return [c for c in courses if needle in (c.get("course") or "").lower()]


def _matching_specs(
    course: dict[str, Any], spec_filter: str | None
) -> list[str]:
    all_specs = list((course.get("all_card_ids_by_group") or {}).keys())
    if not spec_filter:
        return all_specs
    needle = spec_filter.lower()
    return [s for s in all_specs if needle in s.lower()]


def _render_list(
    data: dict[str, Any],
    course_filter: str | None,
    spec_filter: str | None,
    common_only: bool,
    mandatory_only: bool,
    include_unknown: bool,
) -> int:
    cards = data.get("cards") or {}
    courses = _filter_courses(data, course_filter)
    if not courses:
        print("Brak kierunkow spelniajacych kryteria filtrowania.")
        return 0

    excluded_unknown = 0
    lines: list[str] = [
        f"Root: {data.get('root', '')} | Kierunki: {len(courses)} | Unikalne karty: {data.get('total_unique_cards', len(cards))}"
    ]

    for course in courses:
        cname = course.get("course", "")
        specs = course.get("specializations") or []
        common_ids = course.get("common_card_ids") or []
        lines.append("")
        lines.append(
            f"=== {cname} (specjalnosci: {len(specs)}, unikalnych kart: {course.get('total_unique_cards_in_course', 0)}) ==="
        )

        if common_only or (not spec_filter and len(specs) >= 2):
            cm = course.get("common_metrics") or {}
            cm_tot = cm.get("totals") or {}
            cm_hrs = cm_tot.get("hours") or {}
            cm_vgroups = course.get("common_variant_groups") or []
            lines.append(
                f"  [Baza wspolna] karty={len(common_ids)} (dedup={cm_tot.get('card_count', len(common_ids))}, "
                f"warianty_1zN={len(cm_vgroups)}), ECTS={cm_tot.get('ects', 0)}, "
                f"{_format_hours_short(cm_hrs)}, C+L={cm_hrs.get('C_plus_L', 0)}, zdalne={cm_hrs.get('remote', 0)}"
            )
            if common_only:
                if mandatory_only and not include_unknown:
                    for cid in common_ids:
                        if _get_card_status(course, None, cid, cards).get("is_elective") is None:
                            excluded_unknown += 1
                continue

        target_specs = _matching_specs(course, spec_filter)
        if not target_specs:
            lines.append("  (brak specjalnosci pasujacych do --spec)")
            continue

        for slabel in target_specs:
            ids = (course.get("all_card_ids_by_group") or {}).get(slabel, [])
            mand_cnt = 0
            elec_cnt = 0
            unk_cnt = 0
            for cid in ids:
                val = _get_card_status(course, slabel, cid, cards).get("is_elective")
                if val is False:
                    mand_cnt += 1
                elif val is True:
                    elec_cnt += 1
                else:
                    unk_cnt += 1
            if mandatory_only and not include_unknown:
                excluded_unknown += unk_cnt

            vgroups = (course.get("variant_groups_by_group") or {}).get(slabel, [])
            epools = (course.get("elective_pools_by_group") or {}).get(slabel, [])
            metrics = (course.get("metrics_by_group") or {}).get(slabel, {})
            tot = metrics.get("totals") or {}
            hrs = tot.get("hours") or {}
            ects_chk = metrics.get("ects_check") or {}

            exp = ects_chk.get("expected_ects")
            obs = ects_chk.get("observed_ects")
            miss = ects_chk.get("missing_ects")
            if exp is not None:
                ects_str = f"{obs}/{exp} ECTS (brak: {miss})"
            else:
                ects_str = f"{obs}/? ECTS (poziom studiow nieznany)"

            lines.append(
                f"  - {slabel}: karty={len(ids)} [obow={mand_cnt}, obier={elec_cnt}, niezn={unk_cnt}], "
                f"grupy_1zN={len(vgroups)}, pule_obier={len(epools)}, {ects_str}, "
                f"{_format_hours_short(hrs)}, C+L={hrs.get('C_plus_L', 0)}, zdalne={hrs.get('remote', 0)}"
            )
            by_sem = metrics.get("by_semester") or {}
            for sem_k, sem_d in by_sem.items():
                sh = sem_d.get("hours") or {}
                lines.append(
                    f"      sem {sem_k}: karty={sem_d.get('card_count', 0)}, ECTS={sem_d.get('ects', 0)}, "
                    f"{_format_hours_short(sh)}, C+L={sh.get('C_plus_L', 0)}, zdalne={sh.get('remote', 0)}, "
                    f"egz={sem_d.get('exam_count', 0)}, ukryte_egz={sem_d.get('hidden_exam_count', 0)}, "
                    f"obecnosc={sem_d.get('attendance_flag_count', 0)}"
                )

    print("\n".join(lines))
    if excluded_unknown > 0:
        print(
            f"[Ostrzezenie] --mandatory-only: wykluczono {excluded_unknown} kart(y) o nieznanym statusie "
            f"(is_elective=None, np. brak manifest.json). Uzyj --include-unknown, aby je uwzglednic.",
            file=sys.stderr,
        )
    return 0


def _render_show(
    data: dict[str, Any],
    course_filter: str | None,
    spec_filter: str | None,
    common_only: bool,
    subject_ids_filter: list[str] | None,
    mandatory_only: bool,
    include_unknown: bool,
) -> int:
    cards = data.get("cards") or {}
    courses = _filter_courses(data, course_filter)
    if not courses:
        print("Brak kierunkow spelniajacych kryteria filtrowania.")
        return 0

    sid_set = set(subject_ids_filter) if subject_ids_filter else None
    excluded_unknown = 0
    shown_count = 0
    out_blocks: list[str] = []

    for course in courses:
        cname = course.get("course", "")
        targets: list[tuple[str, str | None, list[str], list[dict[str, Any]]]] = []

        if common_only:
            targets.append(
                (
                    "Common (shared base)",
                    None,
                    course.get("common_card_ids") or [],
                    course.get("common_variant_groups") or [],
                )
            )
        else:
            for slabel in _matching_specs(course, spec_filter):
                targets.append(
                    (
                        slabel,
                        slabel,
                        (course.get("all_card_ids_by_group") or {}).get(slabel, []),
                        (course.get("variant_groups_by_group") or {}).get(slabel, []),
                    )
                )

        for display_group, status_spec, ids, vgroups in targets:
            vg_by_cid: dict[str, dict[str, Any]] = {}
            for vg in vgroups:
                for vcid in vg.get("card_ids") or []:
                    vg_by_cid[vcid] = vg

            for cid in ids:
                card = cards.get(cid)
                if not card:
                    continue
                if sid_set is not None:
                    card_sids = {cid, *(str(s) for s in (card.get("subject_ids") or []))}
                    if not (card_sids & sid_set):
                        continue

                st = _get_card_status(course, status_spec, cid, cards)
                is_elec = st.get("is_elective")
                if mandatory_only:
                    if is_elec is True:
                        continue
                    if is_elec is None and not include_unknown:
                        excluded_unknown += 1
                        continue

                if is_elec is False:
                    tag = "[MANDATORY]"
                elif is_elec is True:
                    tag = "[ELECTIVE]"
                else:
                    tag = "[UNKNOWN]"

                shown_count += 1
                vg = vg_by_cid.get(cid)
                gf = card.get("grading_flags") or {}
                block = [
                    "=" * 72,
                    f"{tag} {card.get('name', '')} (ID: {cid}; all_ids: {', '.join(card.get('subject_ids') or [cid])})",
                    f"Kierunek: {cname} | Grupa: {display_group}",
                    f"Semestr: {card.get('semester')} | ECTS: {card.get('ects')} | Zaliczenie: {card.get('assessment')} | Jezyk: {card.get('language')}",
                    f"Poziom: {card.get('study_level')} | Start: {card.get('start_date')}",
                    f"Grupa zajec: {st.get('subject_group')} (zrodlo: {st.get('is_elective_source')}) | Raw: {card.get('subject_group_raw')}",
                    f"Pula obieralna: {st.get('elective_group')}",
                    f"Jednostka: {card.get('department')}",
                    f"Godziny: {_format_hours_short(card.get('hours'))} | Zdalne: {card.get('remote_hours')}",
                ]
                if vg:
                    block.append(
                        f"Wariant 1 z {len(vg.get('card_ids') or [])}: {vg.get('group_key')} "
                        f"(reprezentant: {vg.get('representative_card_id')}, ID wariantow: {', '.join(vg.get('card_ids') or [])})"
                    )
                block.append(
                    f"Flagi oceniania: summary={gf.get('summary')} | "
                    f"official_exam={gf.get('official_exam')}, hidden_exam={gf.get('hidden_exam')}, "
                    f"attendance_mandatory={gf.get('attendance_mandatory')}, attendance_graded={gf.get('attendance_graded')}, "
                    f"high_pass_threshold={gf.get('high_pass_threshold')} (max={gf.get('max_pass_threshold')})"
                )
                block.append(f"Wymagania wstepne:\n{card.get('prerequisites') or '(brak)'}")
                block.append(f"Cel przedmiotu:\n{card.get('goal') or '(brak)'}")
                block.append(f"Tresci przedmiotu:\n{card.get('syllabus') or '(brak)'}")
                if card.get("lecturers"):
                    block.append(f"Wykladowcy:\n{card.get('lecturers')}")
                if card.get("grading"):
                    block.append(f"Sposob oceniania:\n{card.get('grading')}")
                out_blocks.append("\n".join(block))

    if out_blocks:
        print("\n\n".join(out_blocks))
    else:
        print(f"Brak kart spelniajacych kryteria filtrowania (wyswietlono: {shown_count}).")

    if excluded_unknown > 0:
        print(
            f"[Ostrzezenie] --mandatory-only: wykluczono {excluded_unknown} kart(y) o nieznanym statusie "
            f"(is_elective=None, np. brak manifest.json). Uzyj --include-unknown, aby je uwzglednic.",
            file=sys.stderr,
        )
    return 0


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
        default=None,
        help="Sciezka wyjsciowego pliku JSON (domyslnie: .cache/cards_summary.json bez --list/--show; uzyj '-' dla stdout).",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Wczytaj istniejacy plik JSON podsumowania zamiast ponownego skanowania PDF-ow.",
    )
    parser.add_argument(
        "--full-text",
        action="store_true",
        help="Dolacz rowniez pelny surowy tekst kazdej karty PDF.",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Pomin pola lecturers, grading i raw_excerpt, aby zmniejszyc rozmiar JSON (zachowuje grading_flags).",
    )
    parser.add_argument(
        "--include-cycle1",
        action="store_true",
        help="Uwzglednij foldery _1st_cycle oraz manifesty z cycle='I' podczas skanowania.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Wypisz zwiezle podsumowanie kierunkow, specjalnosci, semestrow i brakow ECTS na stdout.",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Wypisz pelne szczegoly kart (bez ucinania goal/syllabus) na stdout.",
    )
    parser.add_argument(
        "--course",
        type=str,
        default=None,
        help="Filtruj po nazwie kierunku (podciag bez rozrozniania wielkosci liter).",
    )
    parser.add_argument(
        "--spec",
        type=str,
        default=None,
        help="Filtruj po nazwie specjalnosci (podciag bez rozrozniania wielkosci liter).",
    )
    parser.add_argument(
        "--common",
        action="store_true",
        help="Wybierz wspolna baze (common_card_ids) wybranego kierunku.",
    )
    parser.add_argument(
        "--subject-id",
        nargs="+",
        default=None,
        help="Filtruj --show do wskazanych ID przedmiotow.",
    )
    parser.add_argument(
        "--mandatory-only",
        action="store_true",
        help="Uwzglednij wylacznie karty obowiazkowe (is_elective is False); ostrzega na stderr przy odrzuceniu kart None.",
    )
    parser.add_argument(
        "--include-unknown",
        action="store_true",
        help="W polaczeniu z --mandatory-only uwzglednij takze karty o statusie is_elective=None (oznaczone [UNKNOWN]).",
    )
    args = parser.parse_args(argv)

    if args.input is not None:
        in_path = _fs_path(args.input)
        if not in_path.is_file():
            print(f"Blad: nie znaleziono pliku JSON: {args.input}", file=sys.stderr)
            return 1
        try:
            result = json.loads(in_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as err:
            print(f"Blad odczytu pliku JSON {args.input}: {err}", file=sys.stderr)
            return 1
    else:
        target_dir = args.target_dir
        if target_dir is None:
            target_dir = Path("data") if has_pdf_files(Path("data")) else Path(".")

        if not _fs_path(target_dir).is_dir():
            print(f"Blad: nie znaleziono folderu: {target_dir}", file=sys.stderr)
            return 1

        result = scan_root(
            target_dir,
            include_full_text=args.full_text,
            compact=args.compact,
            include_cycle1=args.include_cycle1,
        )
        if result["total_unique_cards"] == 0:
            print(
                f"Nie znaleziono zadnych plikow PDF w: {target_dir.resolve()}",
                file=sys.stderr,
            )
            return 1

    # Write JSON only if -o is explicitly provided, or if neither --list nor --show is active
    output_path: Path | None = args.output
    if output_path is None and not args.list and not args.show:
        output_path = Path(".cache/cards_summary.json")

    if output_path is not None:
        payload = json.dumps(result, ensure_ascii=False, indent=2)
        if str(output_path) == "-":
            print(payload)
        else:
            out_fs = _fs_path(output_path)
            _fs_path(output_path.parent).mkdir(parents=True, exist_ok=True)
            out_fs.write_text(payload, encoding="utf-8")
            print(
                f"Zapisano podsumowanie {result['total_unique_cards']} unikalnych kart "
                f"({result['total_courses']} kierunkow) do: {output_path}",
                file=sys.stderr if (args.list or args.show) else sys.stdout,
            )

    if args.list:
        return _render_list(
            result,
            course_filter=args.course,
            spec_filter=args.spec,
            common_only=args.common,
            mandatory_only=args.mandatory_only,
            include_unknown=args.include_unknown,
        )

    if args.show:
        return _render_show(
            result,
            course_filter=args.course,
            spec_filter=args.spec,
            common_only=args.common,
            subject_ids_filter=args.subject_id,
            mandatory_only=args.mandatory_only,
            include_unknown=args.include_unknown,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
