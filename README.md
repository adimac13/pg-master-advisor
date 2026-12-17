# PG ECTS Study Advisor (`ects-doradca-studiow`)

Tools and an AI agent skill for downloading course cards (PDF) from the Gdańsk University of Technology (`ects.pg.edu.pl`) catalog and generating a personalized, honest study program comparison report.

## Contents

- `scrape_ects.py` — downloads all subject cards (`.pdf`) and generates `manifest.json` (with semester, ECTS, and elective block metadata) for every specialization of a given `ects.pg.edu.pl` degree program into `data/<Course>/<Specialization>/*.pdf`.
- `.agents/skills/ects-doradca-studiow/` — agent skill (`SKILL.md` + `scripts/extract_cards.py`) that interviews the student about their interests, career goals, and study preferences, extracts and deduplicates all PDF cards, and generates a detailed Markdown comparison report.
- `raport_studiow.md`, `analiza_*.md` — generated comparison reports (created locally, ignored by Git).

> **Note:** Downloaded ECTS PDF files, manifests (`data/`), extraction summaries (`.cache/`), and generated reports are excluded via `.gitignore` and are not committed to the repository.

## Usage

### 1. Download ECTS course cards

Requires [`uv`](https://docs.astral.sh/uv/) (uses standard library only):

```bash
uv run scrape_ects.py [https://ects.pg.edu.pl/pl/courses/18676](https://ects.pg.edu.pl/pl/courses/18676)
```

Options:
- `-o, --output <dir>` — destination directory (default: `data/`)
- `-w, --workers <n>` — parallel downloads (default: `5`)
- `--overwrite` — re-download existing PDFs

### 2. Extract structured data from PDFs

```bash
uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py
```

Options:
- `[target_dir]` — folder to scan (default: `data/`, falls back to `.` if no PDFs exist in `data/`)
- `-o, --output <path>` — output JSON path (default: `.cache/cards_summary.json`; use `-` for stdout)
- `--compact` — omit `lecturers`, `grading`, and `raw_excerpt` fields to keep output smaller
- `--full-text` — include full raw PDF text

### 3. Generate a personalized report with the agent skill

Ask your coding agent to run the `ects-doradca-studiow` skill after downloading the ECTS cards into `data/`. The skill will:
1. Interview you about your interests, career plans, and deal-breakers.
2. Extract and analyze all downloaded PDFs (taking `is_elective` modules into account).
3. Save a detailed Markdown report (`raport_studiow.md` or `analiza_<kierunek>.md`) in the workspace root.

## File Locations Summary

| Artifact | Default Path | Git-tracked? |
| :--- | :--- | :--- |
| Downloaded PDFs & manifests | `data/<Course>/.../` | No (`.gitignore`) |
| Extraction summary JSON | `.cache/cards_summary.json` | No (`.gitignore`) |
| Generated Markdown reports | `raport_studiow.md`, `analiza_*.md` | No (`.gitignore`) |
