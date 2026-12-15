# ECTS Study Advisor

Tools and an AI agent skill for downloading course cards (PDF) from the Gdańsk University of Technology (`ects.pg.edu.pl`) ECTS catalog, extracting structured syllabus data, and generating personalized comparison reports across degree programs and specializations.

## Contents

- `scrape_ects.py` — downloads all subject cards (`.pdf`) from every specialization of a given `ects.pg.edu.pl` degree program into `<Course>/<Specialization>/*.pdf`.
- `.agents/skills/ects-doradca-studiow/` — agent skill (`SKILL.md` + `scripts/extract_cards.py`) that interviews the student about their interests, career goals, and study preferences, extracts and deduplicates all PDF cards, and generates a detailed Markdown comparison report.
- `raport_studiow.md` — sample generated comparison report.

> **Note:** Downloaded ECTS PDF files and course folders are intentionally excluded via `.gitignore` and are not committed to the repository.

## Usage

### 1. Download ECTS cards locally

```bash
uv run scrape_ects.py https://ects.pg.edu.pl/pl/courses/18676
```

Options:
- `-o, --output <dir>` — destination directory (default: `.`)
- `-w, --workers <n>` — parallel downloads (default: `5`)
- `--overwrite` — re-download existing PDFs

### 2. Extract structured data from PDFs

```bash
uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py . -o cards_summary.json
```

### 3. Generate a personalized report with the agent skill

Ask your coding agent to run the `ects-doradca-studiow` skill after downloading the ECTS cards into the workspace.
