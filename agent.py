#!/usr/bin/env python3
"""
E-book & Digital Product Monetization Agent (Human-in-the-Loop)
---------------------------------------------------------------
Interaktywny agent w Pythonie wykorzystujący chińskie AI (Qwen/DeepSeek, gdy
skonfigurowane) z fallbackiem na Gemini API (google-genai),
który pomaga przejść od pomysłu na niszę do gotowego pakietu produktu cyfrowego:
1. Analiza niszy i propozycje dochodowych tematów
2. Spis treści (outline) z Twoją akceptacją
3. Generowanie treści e-booka (Markdown)
4. Pakiet sprzedażowy (opis na Gumroad/Lemon Squeezy + posty + maile)
5. Eksport do gotowego do druku HTML (oraz opcjonalnie PDF przez WeasyPrint)
"""

import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from google import genai

from ai_provider import any_ai_key_configured, chinese_chat, chinese_provider

load_dotenv()

DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen")
OUTPUT_ROOT = Path(__file__).parent / "output"

SYSTEM_INSTRUCTION = (
    "Jesteś doświadczonym strategiem produktów cyfrowych, copywriterem i autorem bestsellerowych "
    "e-booków oraz poradników praktycznych. Piszesz konkretnie, bez lania wody, w języku polskim "
    "(chyba że użytkownik poprosi o inny język). Skupiasz się na realnej wartości dla kupującego, "
    "jasnej strukturze i wysokiej konwersji sprzedażowej."
)


def slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text)
    return text[:50] or "produkt-cyfrowy"


def ask_approval(step_name: str) -> Optional[str]:
    """
    Zwraca None, jeśli użytkownik zatwierdził etap,
    lub tekst z uwagami do poprawy.
    """
    print(f"\n{'=' * 60}")
    print(f"ETAP: {step_name} — oczekiwanie na Twoją decyzję")
    print("[Enter / t] Zatwierdź i przejdź dalej")
    print("[p]         Poproś agenta o poprawki")
    print("[q]         Zakończ i zapisz dotychczasową pracę")
    choice = input("Twój wybór (t/p/q): ").strip().lower()

    if choice in ("", "t", "tak", "y", "yes"):
        return None
    if choice == "q":
        print("Zakończono na życzenie użytkownika.")
        sys.exit(0)
    feedback = input("Wpisz swoje uwagi / co zmienić: ").strip()
    return feedback or "Popraw i ulepsz poprzednią propozycję."


def call_ai(
    client: Optional[genai.Client],
    prompt: str,
    previous_interaction_id: Optional[str] = None,
) -> tuple[str, str]:
    """Chinese provider first (public e-book text, sanitized), Gemini fallback.

    `client` may be None when only a Chinese key is configured. The returned
    id continues the conversation on whichever provider answered.
    """
    if chinese_provider():
        text, conversation_id, error = chinese_chat(
            SYSTEM_INSTRUCTION, prompt, previous_interaction_id)
        if text:
            return text, conversation_id or ""
        print(f"Chińskie AI niedostępne ({error}); fallback na Gemini.")
    if client is None:
        raise RuntimeError(
            "Brak działającego dostawcy AI: ustaw QWEN_API_KEY, "
            "DEEPSEEK_API_KEY lub GEMINI_API_KEY.")
    kwargs = {
        "model": DEFAULT_MODEL,
        "input": prompt,
        "system_instruction": SYSTEM_INSTRUCTION,
    }
    # A Chinese conversation id is meaningless to Gemini; start fresh there.
    if previous_interaction_id and not previous_interaction_id.startswith(("qwen-", "deepseek-")):
        kwargs["previous_interaction_id"] = previous_interaction_id
    interaction = client.interactions.create(**kwargs)
    return interaction.output_text or "", interaction.id


# Backwards-compatible alias (runner and older callers).
call_gemini = call_ai


def markdown_to_html(md_text: str, title: str) -> str:
    """Konwertuje Markdown do estetycznego HTML gotowego do eksportu jako PDF."""
    try:
        import markdown  # type: ignore

        body = markdown.markdown(md_text, extensions=["extra", "toc", "sane_lists"])
    except ImportError:
        escaped = (
            md_text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br>\n")
        )
        body = f"<pre style='white-space: pre-wrap; font-family: inherit;'>{escaped}</pre>"

    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8" />
  <title>{title}</title>
  <style>
    @page {{ margin: 2.2cm; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      line-height: 1.7;
      color: #1f2937;
      max-width: 780px;
      margin: 40px auto;
      padding: 0 24px;
    }}
    h1 {{ font-size: 2.2em; color: #111827; border-bottom: 2px solid #e5e7eb; padding-bottom: 12px; page-break-before: always; }}
    h1:first-of-type {{ page-break-before: avoid; }}
    h2 {{ font-size: 1.5em; color: #1f2937; margin-top: 1.8em; }}
    h3 {{ font-size: 1.2em; color: #374151; }}
    blockquote {{
      border-left: 4px solid #2563eb;
      margin: 1.5em 0;
      padding: 0.5em 1em;
      background: #eff6ff;
      color: #1e3a8a;
    }}
    code {{ background: #f3f4f6; padding: 2px 6px; border-radius: 4px; }}
    ul, ol {{ padding-left: 1.5em; }}
    hr {{ border: 0; border-top: 1px solid #e5e7eb; margin: 2em 0; }}
  </style>
</head>
<body>
{body}
</body>
</html>
"""


def try_export_pdf(html_path: Path, pdf_path: Path) -> bool:
    try:
        from weasyprint import HTML  # type: ignore

        HTML(filename=str(html_path)).write_pdf(str(pdf_path))
        return True
    except Exception:
        return False


def main() -> None:
    if not any_ai_key_configured():
        print("BŁĄD: Brak klucza AI (QWEN_API_KEY, DEEPSEEK_API_KEY lub GEMINI_API_KEY).")
        print("Skopiuj .env.example do .env i wpisz klucz (Qwen/DeepSeek = taniej, Gemini = fallback).")
        sys.exit(1)

    client = genai.Client() if os.getenv("GEMINI_API_KEY") else None

    print("=" * 60)
    print("  AGENT PRODUKTÓW CYFROWYCH (E-booki + Pakiet Sprzedażowy)")
    provider = chinese_provider()
    print(f"  Model: {provider[0] + '/' + provider[3] if provider else DEFAULT_MODEL}")
    print("=" * 60)

    niche = input("\nW jakiej dziedzinie / niszy chcesz stworzyć e-book? (np. AI dla małych firm, finanse osobiste, fitness): ").strip()
    if not niche:
        niche = "produktywność i automatyzacja pracy z AI dla freelancerów"
        print(f"Używam domyślnej niszy: {niche}")

    # --- ETAP 1: Pomysły na produkt ---
    print("\n[1/4] Analizuję niszę i przygotowuję propozycje produktów...")
    prompt_ideas = (
        f"Zaproponuj 3 konkretne, dochodowe pomysły na praktyczny e-book / poradnik PDF w niszy: '{niche}'.\n"
        "Dla każdego pomysłu podaj:\n"
        "1. Chwytliwy tytuł i podtytuł\n"
        "2. Grupę docelową i jej główny ból/problem\n"
        "3. Sugerowaną cenę (PLN i USD) oraz platformę sprzedaży (np. Gumroad, Lemon Squeezy, własna strona)\n"
        "4. Dlaczego ludzie za to zapłacą (unikalna obietnica wartości)."
    )
    ideas_text, last_id = call_gemini(client, prompt_ideas)
    print("\n" + ideas_text)

    while True:
        feedback = ask_approval("Wybór pomysłu na e-book")
        if feedback is None:
            break
        ideas_text, last_id = call_gemini(client, f"Uwagi użytkownika: {feedback}\nZaktualizuj propozycje.", last_id)
        print("\n" + ideas_text)

    chosen = input("\nKtóry pomysł wybierasz (np. '1', '2', '3' lub własny tytuł)? ").strip() or "1"

    # --- ETAP 2: Spis treści ---
    print("\n[2/4] Tworzę szczegółowy spis treści (outline)...")
    prompt_outline = (
        f"Użytkownik wybrał opcję: {chosen}.\n"
        "Przygotuj szczegółowy spis treści (outline) dla tego e-booka:\n"
        "- Tytuł główny i podtytuł\n"
        "- 5 do 7 konkretnych rozdziałów z krótkim opisem, co czytelnik wyniesie z każdego z nich\n"
        "- Praktyczny bonus na końcu (np. checklista wdrożeniowa lub zestaw szablonów)."
    )
    outline_text, last_id = call_gemini(client, prompt_outline, last_id)
    print("\n" + outline_text)

    while True:
        feedback = ask_approval("Spis treści (Outline)")
        if feedback is None:
            break
        outline_text, last_id = call_gemini(client, f"Uwagi użytkownika do spisu treści: {feedback}\nZaktualizuj spis treści.", last_id)
        print("\n" + outline_text)

    # Katalog wyjściowy dla tego projektu
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")
    project_dir = OUTPUT_ROOT / f"{timestamp}_{slugify(niche)}"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "01_pomysly.md").write_text(ideas_text, encoding="utf-8")
    (project_dir / "02_spis_tresci.md").write_text(outline_text, encoding="utf-8")

    # --- ETAP 3: Treść e-booka ---
    print("\n[3/4] Piszę pełną treść e-booka w formacie Markdown (to może zająć chwilę)...")
    prompt_ebook = (
        "Na podstawie zatwierdzonego spisu treści napisz kompletną, gotową do publikacji treść e-booka w Markdownie.\n"
        "Wymagania:\n"
        "- Zacznij od strony tytułowej (# Tytuł, podtytuł, krótkie wprowadzenie)\n"
        "- Każdy rozdział ma być merytoryczny, zawierać konkretne kroki, przykłady i krótkie podsumowanie / zadanie do wykonania\n"
        "- Na końcu dołącz obiecany bonus (checklistę / szablony)\n"
        "- Pisz czystym, atrakcyjnym językiem bez zbędnych wypełniaczy."
    )
    ebook_md, last_id = call_gemini(client, prompt_ebook, last_id)
    ebook_md_path = project_dir / "ebook.md"
    ebook_md_path.write_text(ebook_md, encoding="utf-8")
    print(f"\nZapisano treść e-booka: {ebook_md_path} ({len(ebook_md)} znaków)")

    while True:
        feedback = ask_approval("Treść e-booka (możesz otworzyć ebook.md i sprawdzić)")
        if feedback is None:
            break
        ebook_md, last_id = call_gemini(client, f"Popraw e-booka zgodnie z uwagami i zwróć pełną zaktualizowaną wersję w Markdownie:\n{feedback}", last_id)
        ebook_md_path.write_text(ebook_md, encoding="utf-8")
        print(f"Zaktualizowano: {ebook_md_path} ({len(ebook_md)} znaków)")

    # --- ETAP 4: Pakiet sprzedażowy i marketingowy ---
    print("\n[4/4] Generuję opis sprzedażowy (Gumroad / landing page) oraz pakiet marketingowy...")
    prompt_sales = (
        "Przygotuj kompletny pakiet sprzedażowy dla tego e-booka w formacie Markdown:\n"
        "1. **Strona sprzedażowa (Sales Page / Gumroad / Lemon Squeezy)**: nagłówek, haczyk, sekcja 'Dla kogo jest ten poradnik', lista korzyści (bullet points), zawartość, sekcja FAQ (3-4 pytania), wezwanie do działania (CTA).\n"
        "2. **5 gotowych postów promocyjnych** (LinkedIn / X / Instagram) z hookiem i CTA.\n"
        "3. **Sekwencja 3 krótkich maili sprzedażowych** (edukacja -> case study / korzyść -> ostatnia szansa)."
    )
    sales_md, last_id = call_gemini(client, prompt_sales, last_id)
    sales_path = project_dir / "pakiet_sprzedazowy.md"
    sales_path.write_text(sales_md, encoding="utf-8")

    # --- ETAP 5: Eksport HTML (+ opcjonalnie PDF) ---
    html_content = markdown_to_html(ebook_md, title=f"E-book: {niche}")
    html_path = project_dir / "ebook.html"
    html_path.write_text(html_content, encoding="utf-8")

    pdf_path = project_dir / "ebook.pdf"
    pdf_ok = try_export_pdf(html_path, pdf_path)

    print("\n" + "=" * 60)
    print("GOTOWE! Wszystkie pliki zostały zapisane w:")
    print(f"  {project_dir}")
    print("\nWygenerowane materiały:")
    print(f"  - {ebook_md_path.name} (źródło Markdown)")
    print(f"  - {html_path.name} (otwórz w przeglądarce -> Drukuj -> Zapisz jako PDF)")
    if pdf_ok:
        print(f"  - {pdf_path.name} (gotowy plik PDF)")
    else:
        print("  - (PDF: zainstaluj opcjonalnie 'weasyprint' lub zapisz ebook.html jako PDF z przeglądarki)")
    print(f"  - {sales_path.name} (opis na Gumroad/Lemon Squeezy + posty + maile)")
    print("=" * 60)


if __name__ == "__main__":
    main()
