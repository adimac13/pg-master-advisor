---
name: ects-doradca-studiow
description: >-
  Przeprowadza wywiad z użytkownikiem o jego zainteresowaniach, celach zawodowych
  i stylu nauki, a następnie analizuje pobrane karty przedmiotów ECTS (PDF)
  z kierunków i specjalności w workspace oraz tworzy szczegółowy raport Markdown (.md)
  z rankingiem specjalności i szczerą oceną przedmiotów (najlepsze, najfajniejsze,
  słabe, nudne, wymagające). Użyj tego skilla, gdy użytkownik chce wybrać
  specjalność lub kierunek studiów, przeanalizować karty przedmiotów ECTS pod kątem
  swoich zainteresowań albo wygenerować raport porównawczy z kart przedmiotów.
---

# Doradca Studiów i Specjalności ECTS

Ten skill prowadzi użytkownika od krótkiego wywiadu o jego zainteresowaniach aż do gotowego, szczerego raportu w pliku `.md`, oceniającego wszystkie dostępne karty przedmiotów (PDF) względem jego profilu.

## Krok 1: Sprawdź wszystkie dostępne karty przedmiotów

1. Przeskanuj **cały** bieżący workspace w poszukiwaniu wszystkich folderów i podfolderów zawierających pliki `.pdf` z kartami przedmiotów (mogą być zarówno w jednym kierunku, w wielu kierunkach `<Kierunek>/<Specjalność>/*.pdf`, w kierunkach bez specjalności `<Kierunek>/*.pdf`, jak i luzem w folderze).
2. Jeśli w workspace nie ma jeszcze żadnych kart PDF, zapytaj użytkownika o link(i) do kierunków na `ects.pg.edu.pl` (i w razie potrzeby uruchom `scrape_ects.py`).
3. Zanotuj wszystkie znalezione kierunki i specjalności, żeby móc odnieść się do nich w wywiadzie.

## Krok 2: Wywiad z użytkownikiem (obowiązkowo przed analizą)

Zanim zaczniesz oceniać przedmioty lub pisać raport, poznaj profil użytkownika. Zadaj konkretne, zwięzłe pytania (najlepiej w 1–2 krótkich rundach z użyciem `ask_question`, z możliwością dopisania własnych szczegółów).

Kluczowe obszary, o które musisz dopytać:

1. **Zainteresowania tematyczne** — co najbardziej kręci użytkownika (np. programowanie, AI/ML, robotyka i sprzęt/embedded, sterowanie i matematyka, przetwarzanie sygnałów/obrazów, przemysł i automatyka, badania naukowe, optymalizacja)?
2. **Cel studiów i plany zawodowe** — po co robi te studia (np. praca w R&D/AI/IT, praca jako inżynier w przemyśle, doktorat, rozwój własnych projektów, zdobycie tytułu mgr inż. przy równoległej pracy)?
3. **Preferowany styl nauki i zajęć** — czy woli projekty i laboratoria praktyczne, czy wykłady i teorię; pracę indywidualną czy zespołową; zaliczenia projektowe czy egzaminy?
4. **Czego NIE lubi / chce unikać** — tzw. deal-breakery (np. dużo suchej matematyki/dowodów, elektronika/sprzęt, dużo egzaminów, przedmioty typowo „teoretyczno-pamięciowe”, mało praktycznego kodowania, duże obciążenie godzinowe)?
5. **Zakres i styl raportu** — które z wykrytych kierunków/specjalności porównać (domyślnie wszystkie w workspace) oraz czy raport ma być w bezpośrednim, szczerym tonie (bez korpomowy i lania wody).

Jeśli odpowiedzi użytkownika są bardzo ogólne, zadaj maksymalnie 1 krótką rundę pytań doprecyzowujących, po czym przejdź od razu do analizy.

## Krok 3: Wyciągnij i przeanalizuj treści wszystkich kart PDF

1. Uruchom skrypt pomocniczy [extract_cards.py](./scripts/extract_cards.py) na całym workspace `.` (lub wybranym podfolderze, jeśli użytkownik zawęził zakres), aby szybko i bez duplikatów wyciągnąć tekst ze wszystkich plików PDF zawierających karty przedmiotów:
   ```powershell
   uv run .agents/skills/ects-doradca-studiow/scripts/extract_cards.py . -o "<ścieżka_tymczasowa.json>"
   ```
   Skrypt rekurencyjnie znajduje wszystkie PDF-y w workspace (pomijając ukryte katalogi typu `.agents`/`.git`), grupuje je po kierunkach i specjalnościach, automatycznie rozróżnia przedmioty **wspólne** i **specjalnościowe** oraz deduplikuje powtarzające się karty.
2. Jeśli z jakiegoś powodu nie da się uruchomić skryptu pomocniczego (np. brak dostępu do `pypdf`), odczytaj karty PDF bezpośrednio za pomocą narzędzia do czytania plików, zaczynając od przedmiotów różnicujących specjalności.
3. Przeanalizuj **każdy** przedmiot w odniesieniu do odpowiedzi użytkownika z Kroku 2:
   - Nie oceniaj po samej nazwie przedmiotu — zawsze sprawdzaj **Cel przedmiotu**, **Treści przedmiotu** (wykład/projekt/lab), **Formę zaliczenia** (egzamin vs zaliczenie) i **rozkład godzin** (np. 30h wykładu i 0h labów/projektu vs 15h wykładu + 15h projektu).
   - Zwróć szczególną uwagę na to, co **realnie odróżnia specjalności** (przedmioty wspólne student i tak musi przejść niezależnie od wyboru).
   - Bądź konkretny i szczery: jeśli przedmiot wygląda na suchą teorię, „zapychacz”, trudny egzamin matematyczny albo przestarzały sylabus względem preferencji użytkownika — napisz to wprost i poprzyj faktem z karty przedmiotu.

## Krok 4: Utwórz raport w pliku Markdown (`.md`)

Zapisz raport w czytelnie nazwanym pliku `.md` w katalogu głównym workspace (np. `raport_studiow.md` dla analizy wielu kierunków albo `analiza_<nazwa_kierunku>.md` dla jednego kierunku, lub pod nazwą wskazaną przez użytkownika).

Raport powinien zawierać poniższe sekcje (jeśli w workspace jest wiele kierunków, uwzględnij ranking zbiorczy wszystkich kierunków i specjalności, a następnie sekcje szczegółowe dla każdego kierunku):

1. **Profil i kryteria użytkownika** — krótkie podsumowanie ustaleń z wywiadu (co lubi, do czego dąży, czego unika).
2. **Szybki werdykt i ranking specjalności (TL;DR)** — tabela porównawcza specjalności:
   - Dopasowanie do profilu (np. skala 1–10)
   - Główne atuty (co najfajniejsze)
   - Główne wady / ryzyka (co może nudzić lub męczyć)
   - Praktyka vs teoria (godziny L/P/C vs W oraz liczba egzaminów)
   - Jednoznaczna rekomendacja: dla kogo dana specjalność i która wygrywa.
3. **Przedmioty wspólne (czekają Cię na każdej specjalności)** — krótkie podsumowanie bazy kierunku: które przedmioty wspólne będą najciekawsze, a które mogą być najsłabsze/najcięższe (plus ewentualne warianty projektów zespołowych, jeśli są w kartach).
4. **Szczegółowa ocena każdej specjalności** (dla każdej specjalności osobna sekcja skupiona na jej unikalnych przedmiotach):
   - **🔥 Najlepsze i najfajniejsze przedmioty** — topowe pozycje pod profil użytkownika (z konkretnymi tematami z kart, które sprawiają, że są wartościowe/ciekawe).
   - **👍 Solidne / w porządku** — przydatne, neutralne, bez większych wad.
   - **🥱 Słabe, nudne lub problematyczne** — co może męczyć (np. czysty wykład + egzamin, odległa tematyka, ciężka teoria), z uzasadnieniem z karty przedmiotu.
   - **📋 Pełna tabela przedmiotów specjalności** — każdy przedmiot w jednym miejscu:
     `Przedmiot | Sem. | ECTS | Godziny (W/C/L/P/S) | Zal. | Ocena (1-10) | Szczery komentarz`
5. **Konkretne wnioski i porady** — ostateczna rekomendacja wyboru, na co uważać w poszczególnych semestrach i jak maksymalnie wykorzystać studia pod cele użytkownika.

## Krok 5: Weryfikacja i podsumowanie

1. Sprawdź przed zakończeniem:
   - Czy uwzględniono wszystkie specjalności i wszystkie unikalne przedmioty z pobranych kart PDF?
   - Czy oceny i komentarze opierają się na rzeczywistych treściach kart (brak halucynacji co do tematów, godzin czy formy zaliczenia)?
   - Czy raport został zapisany jako poprawny, czytelny plik `.md`?
2. W odpowiedzi na czacie podaj klikalny link do wygenerowanego pliku `.md` oraz krótkie podsumowanie (3–5 zdań) z głównym werdyktem.
