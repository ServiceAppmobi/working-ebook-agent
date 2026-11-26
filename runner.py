#!/usr/bin/env python3
"""
Headless runner dla GitHub Actions.
Generuje e-booka (Markdown + HTML + pakiet sprzedażowy) bez interakcji z terminalem,
uruchamiany automatycznie po opłaceniu zamówienia przez Stripe (repository_dispatch)
lub ręcznie z zakładki Actions w GitHubie (workflow_dispatch).
"""

import argparse
import os
import smtplib
import sys
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from dotenv import load_dotenv
from google import genai

from agent import DEFAULT_MODEL, SYSTEM_INSTRUCTION, call_gemini, markdown_to_html, slugify, try_export_pdf

load_dotenv()


def send_email_with_attachments(
    recipient: str,
    subject: str,
    body: str,
    attachments: list[Path],
) -> bool:
    """Opcjonalna wysyłka gotowego produktu na e-mail klienta (SMTP)."""
    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASS")
    sender = os.getenv("SMTP_FROM", user or "")

    if not all([host, user, password, recipient]):
        print("Pominięto wysyłkę e-mail (brak konfiguracji SMTP lub adresu klienta).")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(body)

    for path in attachments:
        if path.exists():
            data = path.read_bytes()
            maintype = "application" if path.suffix == ".pdf" else "text"
            subtype = "pdf" if path.suffix == ".pdf" else "html"
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=path.name)

    with smtplib.SMTP(host, port) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(msg)

    print(f"Wysłano produkt na adres: {recipient}")
    return True


def run_headless(niche: str, order_id: str, customer_email: str, output_dir: Path) -> Path:
    if not os.getenv("GEMINI_API_KEY"):
        print("BŁĄD: Brak zmiennej GEMINI_API_KEY.", file=sys.stderr)
        sys.exit(1)

    client = genai.Client()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")
    project_dir = output_dir / f"{timestamp}_{order_id}_{slugify(niche)}"
    project_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/3] Tworzę spis treści dla zlecenia {order_id} (temat: {niche})...")
    outline, last_id = call_gemini(
        client,
        f"Przygotuj konkretny spis treści (5-6 rozdziałów + checklista bonusowa) dla praktycznego e-booka na temat: '{niche}'.",
    )
    (project_dir / "01_spis_tresci.md").write_text(outline, encoding="utf-8")

    print("[2/3] Generuję pełną treść e-booka...")
    ebook_md, last_id = call_gemini(
        client,
        "Na podstawie powyższego spisu treści napisz kompletną, gotową do publikacji treść e-booka w Markdownie "
        "(strona tytułowa, konkretne kroki, przykłady, podsumowania i bonusowa checklista na końcu).",
        last_id,
    )
    ebook_md_path = project_dir / "ebook.md"
    ebook_md_path.write_text(ebook_md, encoding="utf-8")

    print("[3/3] Generuję opis sprzedażowy i eksportuję HTML/PDF...")
    sales_md, _ = call_gemini(
        client,
        "Przygotuj krótki opis sprzedażowy (landing page / Gumroad) oraz 3 posty promocyjne dla tego e-booka w Markdownie.",
        last_id,
    )
    (project_dir / "pakiet_sprzedazowy.md").write_text(sales_md, encoding="utf-8")

    html_path = project_dir / "ebook.html"
    html_path.write_text(markdown_to_html(ebook_md, title=f"E-book: {niche}"), encoding="utf-8")

    pdf_path = project_dir / "ebook.pdf"
    attachments = [html_path]
    if try_export_pdf(html_path, pdf_path):
        attachments = [pdf_path]

    if customer_email:
        send_email_with_attachments(
            recipient=customer_email,
            subject=f"Twój e-book jest gotowy! (Zamówienie {order_id})",
            body=(
                f"Cześć!\n\nDziękujemy za zakup. W załączniku przesyłamy Twój spersonalizowany e-book "
                f"na temat: {niche}.\n\nPozdrawiamy!"
            ),
            attachments=attachments,
        )

    print(f"Gotowe! Pliki zapisano w: {project_dir}")
    return project_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="Headless runner agenta e-booków dla GitHub Actions")
    parser.add_argument("--niche", required=True, help="Temat / nisza e-booka z zamówienia")
    parser.add_argument("--order-id", default="manual", help="ID zamówienia (np. ze Stripe)")
    parser.add_argument("--customer-email", default="", help="E-mail klienta do wysyłki produktu")
    parser.add_argument("--output-dir", default="output", help="Katalog wyjściowy")
    args = parser.parse_args()

    run_headless(
        niche=args.niche,
        order_id=args.order_id,
        customer_email=args.customer_email,
        output_dir=Path(args.output_dir),
    )


if __name__ == "__main__":
    main()
