# PG ECTS Study Advisor (`ects-doradca-studiow`)

CLI tools and an AI agent skill for scraping Gdańsk University of Technology (`ects.pg.edu.pl`) ECTS course cards, extracting structured curriculum metrics, and generating an honest, personalized study program comparison report.

## Architecture Overview

The workflow has three components:

1. **Scraper (`.agents/skills/ects-doradca-studiow/scripts/scrape_ects.py`)** — searches the `ects.pg.edu.pl` catalog or fetches a direct course URL, downloads PDF course cards and `manifest.json` metadata into `data/<Course>/<Specialization>/`, and isolates 1st-cycle degree structures under `data/_1st_cycle/`.
2. **Extractor (`.agents/skills/ects-doradca-studiow/scripts/extract_cards.py`)** — parses PDF cards and `manifest.json` into `.cache/cards_summary.json` (handling "choose 1 of N" variant deduplication, per-semester hours/ECTS, missing-ECTS checks, prerequisites, and grading/attendance flags) and exposes `--list` / `--show` CLI views.
3. **Agent Skill (`.agents/skills/ects-doradca-studiow/SKILL.md`)** — guides a coding agent through Step 0 onboarding, a blind-by-default adaptive interview, a two-score ranking (`Substance` + `Practicality/Workload`), and a layered Markdown report (`raport_studiow.md` or `analiza_<course>.md`).

## Prerequisites

- **Python** `>= 3.10`
- **[`uv`](https://docs.astral.sh/uv/)** (resolves dependencies automatically from `pyproject.toml` and PEP 723 script headers)
- **`pypdf >= 5.0.0`** (installed on demand by `uv run`)
- **A compatible AI coding agent** (to run the `ects-doradca-studiow` skill)

## Quick Start

All commands below work in Windows PowerShell 5.1 as well as macOS/Linux shells. Add `--offline` after `uv run` when running against a populated local `uv` cache without network access.

### 1. Scrape ECTS course cards (`scrape_ects.py`)

Download all specializations from a direct course URL (reuses cached `data/` files unless `--overwrite` is passed):

```powershell
uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py https://ects.pg.edu.pl/pl/courses/18676
```

Search the catalog (automatically selects the nearest upcoming intake, with an explicit fallback to the latest available cohort):

```powershell
uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py --search "Informatyka" --cycle II --list-only
uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py --search "Informatyka" --cycle II --limit 5
```

Fetch only the lightweight HTML structure (`manifest.json`, zero PDFs) for a 1st-cycle degree, and optionally download individual 1st-cycle cards ad hoc for prerequisite checks:

```powershell
uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py --search "Informatyka" --cycle I --structure-only --limit 1
uv run .agents/skills/ects-doradca-studiow/scripts/scrape_ects.py --output data/_1st_cycle --subject-id 400459
```

Useful options:
- `-o, --output <dir>` — destination directory (default: `data/`)
- `-w, --workers <n>` — parallel downloads (default: `5`)
- `--mode {stacjonarne,niestacjonarne,full-time,part-time}`, `--lang {pl,en}`, `--intake <nearest|latest|substring>`
- `--spec <substring ...>` — filter specializations by name or `subcourse_id`
- `--all` — download all matched catalog entries instead of stopping on multi-match safety check
- `--overwrite` — re-download existing PDFs

### 2. Extract and inspect structured data (`extract_cards.py`)

Build the compact JSON summary (skips `_1st_cycle/` by default unless `--include-cycle1` is passed):

```powershell
uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py data -o .cache/cards_summary.json --compact
```

List programs, specializations, card counts, semester breakdowns, and missing-ECTS checks:

```powershell
uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py --input .cache/cards_summary.json --list
```

Inspect full untruncated card details (`goal`, `syllabus`, `prerequisites`, `hours`, `remote_hours`, `grading_flags`):

```powershell
uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py --input .cache/cards_summary.json --course "Informatyka" --common --show --mandatory-only
uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py --input .cache/cards_summary.json --course "Informatyka" --spec "Uczenie maszynowe" --show --mandatory-only --include-unknown
```

Useful options:
- `--full-text` — include full raw PDF text in JSON output
- `--subject-id <id ...>` — filter `--show` to specific card IDs
- `--mandatory-only` — keep only confirmed mandatory cards (`is_elective: false`)
- `--include-unknown` — include `[UNKNOWN]` cards (`is_elective: null`, e.g., folders without `manifest.json`) alongside `--mandatory-only`

### 3. Run the `ects-doradca-studiow` agent skill

Ask your coding agent to run the `ects-doradca-studiow` skill. It checks `data/`, optionally fetches missing 2nd-cycle programs and your 1st-cycle structure, conducts a blind-by-default adaptive interview, scores every option on **Substance** and **Practicality/Workload**, and writes a layered Markdown report (`raport_studiow.md` or `analiza_<course>.md`) in the repository root.

### 4. Run the offline test suite

The regression tests in `tests/` run 100% offline using local fixtures (no requests to `ects.pg.edu.pl`):

```powershell
uv run --offline --no-project --with "pypdf>=5.0.0,<7.0.0" --with pytest pytest -v
```

*(If running in an online environment without pre-cached wheels, omit `--offline`.)*

## Artifacts & `.gitignore`

| Artifact | Default Path | Git-tracked |
| :--- | :--- | :--- |
| Downloaded 2nd-cycle PDFs & manifests | `data/<Course>/.../` | No (`.gitignore`) |
| 1st-cycle structure & ad-hoc PDFs | `data/_1st_cycle/<Course>/` | No (`.gitignore`) |
| Extracted summary JSON | `.cache/cards_summary.json` | No (`.gitignore`) |
| Generated comparison reports | `raport_studiow.md`, `analiza_*.md` | No (`.gitignore`) |
