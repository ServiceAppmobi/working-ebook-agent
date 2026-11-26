#!/usr/bin/env python3
"""
Serwer płatności Stripe + Stripe Connect Express + wyzwalacz GitHub Actions (FastAPI).
-------------------------------------------------------------------------------------
1. POST /connect/onboard -> tworzy konto Stripe Express i zwraca link do podpięcia
   konta bankowego (onboarding hostowany przez Stripe).
2. GET  /connect/dashboard -> generuje jednorazowy link do panelu Stripe Express
   (podgląd salda i automatycznych przelewów na konto bankowe).
3. POST /create-checkout-session -> generuje link do płatności Stripe Checkout (BLIK, P24, karta).
   Jeśli ustawiono STRIPE_EXPRESS_ACCOUNT_ID, środki są automatycznie przekazywane
   na konto Stripe Express (destination charge).
4. POST /webhook/stripe -> odbiera potwierdzenie płatności (checkout.session.completed),
   weryfikuje podpis i automatycznie uruchamia agenta na GitHub Actions (repository_dispatch).
"""

import os
from typing import Optional

import httpx
import stripe
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, EmailStr

load_dotenv()

stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_EXPRESS_ACCOUNT_ID = os.getenv("STRIPE_EXPRESS_ACCOUNT_ID", "")  # np. acct_1234...
STRIPE_EXPRESS_COUNTRY = os.getenv("STRIPE_EXPRESS_COUNTRY", "PL")
STRIPE_PLATFORM_FEE_GROSZE = int(os.getenv("STRIPE_PLATFORM_FEE_GROSZE", "0"))

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_REPO = os.getenv("GITHUB_REPO", "")  # format: "twoj-login/nazwa-repo"
PRODUCT_PRICE_GROSZE = int(os.getenv("PRODUCT_PRICE_GROSZE", "4900"))  # 49.00 PLN
CURRENCY = os.getenv("PRODUCT_CURRENCY", "pln")
APP_BASE_URL = os.getenv("APP_BASE_URL", "https://twoja-strona.pl")
SUCCESS_URL = os.getenv("SUCCESS_URL", f"{APP_BASE_URL}/dziekujemy")
CANCEL_URL = os.getenv("CANCEL_URL", f"{APP_BASE_URL}/anulowano")

app = FastAPI(title="E-book Agent Payment & Stripe Express Server")


class CheckoutRequest(BaseModel):
    niche: str
    customer_email: EmailStr


class OnboardRequest(BaseModel):
    email: Optional[EmailStr] = None
    account_id: Optional[str] = None


async def trigger_github_agent(niche: str, order_id: str, customer_email: str) -> None:
    """Wysyła zdarzenie repository_dispatch do GitHub Actions."""
    if not GITHUB_TOKEN or not GITHUB_REPO:
        raise RuntimeError("Brak GITHUB_TOKEN lub GITHUB_REPO w zmiennych środowiskowych.")

    url = f"https://api.github.com/repos/{GITHUB_REPO}/dispatches"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {
        "event_type": "new_ebook_order",
        "client_payload": {
            "niche": niche,
            "order_id": order_id,
            "customer_email": customer_email,
        },
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code not in (200, 204):
            raise RuntimeError(f"GitHub dispatch failed: {resp.status_code} {resp.text}")


@app.post("/connect/onboard")
async def connect_express_onboard(req: OnboardRequest = OnboardRequest()):
    """
    Tworzy nowe konto Stripe Express (lub używa istniejącego account_id)
    i zwraca link do formularza Stripe, w którym podpinasz swoje konto bankowe.
    """
    if not stripe.api_key:
        raise HTTPException(status_code=500, detail="Brak STRIPE_SECRET_KEY")

    account_id = req.account_id or STRIPE_EXPRESS_ACCOUNT_ID
    if not account_id:
        create_kwargs = {
            "type": "express",
            "country": STRIPE_EXPRESS_COUNTRY,
            "capabilities": {
                "card_payments": {"requested": True},
                "transfers": {"requested": True},
            },
        }
        if req.email:
            create_kwargs["email"] = req.email
        account = stripe.Account.create(**create_kwargs)
        account_id = account.id

    account_link = stripe.AccountLink.create(
        account=account_id,
        refresh_url=f"{APP_BASE_URL}/connect/refresh",
        return_url=f"{APP_BASE_URL}/connect/complete",
        type="account_onboarding",
    )
    return {
        "express_account_id": account_id,
        "onboarding_url": account_link.url,
        "next_step": f"Po ukończeniu onboardingu wpisz STRIPE_EXPRESS_ACCOUNT_ID={account_id} do pliku .env",
    }


@app.get("/connect/dashboard")
async def connect_express_dashboard(account_id: Optional[str] = None):
    """Zwraca link logowania do panelu Stripe Express (saldo i automatyczne wypłaty)."""
    if not stripe.api_key:
        raise HTTPException(status_code=500, detail="Brak STRIPE_SECRET_KEY")

    target_account = account_id or STRIPE_EXPRESS_ACCOUNT_ID
    if not target_account:
        raise HTTPException(
            status_code=400,
            detail="Brak STRIPE_EXPRESS_ACCOUNT_ID. Najpierw wywołaj POST /connect/onboard.",
        )

    login_link = stripe.Account.create_login_link(target_account)
    return {"express_account_id": target_account, "dashboard_url": login_link.url}


@app.post("/create-checkout-session")
async def create_checkout_session(req: CheckoutRequest):
    """Tworzy sesję płatności Stripe Checkout z automatycznym przekazaniem na Stripe Express."""
    if not stripe.api_key:
        raise HTTPException(status_code=500, detail="Brak STRIPE_SECRET_KEY")

    session_kwargs = {
        "mode": "payment",
        "customer_email": req.customer_email,
        "line_items": [
            {
                "price_data": {
                    "currency": CURRENCY,
                    "unit_amount": PRODUCT_PRICE_GROSZE,
                    "product_data": {
                        "name": f"Spersonalizowany e-book: {req.niche[:80]}",
                        "description": "Kompletny poradnik PDF + pakiet wdrożeniowy generowany na zamówienie.",
                    },
                },
                "quantity": 1,
            }
        ],
        "metadata": {
            "niche": req.niche[:450],
            "customer_email": req.customer_email,
        },
        "success_url": SUCCESS_URL + "?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": CANCEL_URL,
    }

    # Jeśli skonfigurowano Stripe Connect Express, kieruj płatność na konto Express
    if STRIPE_EXPRESS_ACCOUNT_ID:
        payment_intent_data = {
            "transfer_data": {"destination": STRIPE_EXPRESS_ACCOUNT_ID},
        }
        if STRIPE_PLATFORM_FEE_GROSZE > 0:
            payment_intent_data["application_fee_amount"] = STRIPE_PLATFORM_FEE_GROSZE
        session_kwargs["payment_intent_data"] = payment_intent_data

    try:
        session = stripe.checkout.Session.create(**session_kwargs)
    except stripe.error.StripeError as exc:
        raise HTTPException(status_code=400, detail=str(exc.user_message or exc))

    return {
        "checkout_url": session.url,
        "session_id": session.id,
        "express_destination": STRIPE_EXPRESS_ACCOUNT_ID or None,
    }


@app.post("/webhook/stripe")
async def stripe_webhook(request: Request, stripe_signature: str = Header(default="")):
    """Odbiera webhook ze Stripe po opłaceniu zamówienia i uruchamia agenta na GitHubie."""
    payload = await request.body()
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=500, detail="Brak STRIPE_WEBHOOK_SECRET")

    try:
        event = stripe.Webhook.construct_event(payload, stripe_signature, STRIPE_WEBHOOK_SECRET)
    except ValueError:
        raise HTTPException(status_code=400, detail="Nieprawidłowy payload")
    except stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Nieprawidłowy podpis Stripe")

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        metadata = session.get("metadata") or {}
        niche = metadata.get("niche") or "produktywność z AI"
        customer_email = (
            metadata.get("customer_email")
            or (session.get("customer_details") or {}).get("email")
            or ""
        )
        order_id = session.get("id", "stripe-order")

        await trigger_github_agent(
            niche=niche,
            order_id=order_id,
            customer_email=customer_email,
        )

    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def landing_page():
    price_pln = PRODUCT_PRICE_GROSZE / 100
    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Spersonalizowany E-book AI — Zamów teraz</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 40px 16px; }}
    .card {{ max-width: 520px; margin: 0 auto; background: #fff; border-radius: 16px; padding: 32px; box-shadow: 0 10px 30px rgba(15,23,42,.08); }}
    h1 {{ margin: 0 0 8px; font-size: 1.7rem; }}
    p {{ color: #475569; line-height: 1.6; }}
    label {{ display: block; font-weight: 600; margin: 18px 0 6px; font-size: 0.95rem; }}
    input {{ width: 100%; box-sizing: border-box; padding: 12px 14px; border: 1px solid #cbd5e1; border-radius: 10px; font-size: 1rem; }}
    button {{ width: 100%; margin-top: 22px; padding: 14px; background: #2563eb; color: #fff; border: 0; border-radius: 10px; font-size: 1.05rem; font-weight: 600; cursor: pointer; }}
    button:hover {{ background: #1d4ed8; }}
    button:disabled {{ opacity: 0.6; cursor: wait; }}
    .err {{ color: #dc2626; margin-top: 12px; font-size: 0.95rem; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Spersonalizowany E-book na zamówienie</h1>
    <p>Wpisz temat, który Cię interesuje. Nasz agent AI przygotuje dla Ciebie kompletny poradnik z przykładami i checklistą wdrożeniową.</p>
    <form id="orderForm">
      <label for="niche">Temat e-booka</label>
      <input id="niche" type="text" required placeholder="np. AI w marketingu dla małych firm" />
      <label for="email">Twój adres e-mail</label>
      <input id="email" type="email" required placeholder="twoj@email.pl" />
      <button id="btn" type="submit">Zamów i zapłać ({price_pln:.0f} {CURRENCY.upper()})</button>
      <div id="err" class="err"></div>
    </form>
  </div>
  <script>
    document.getElementById("orderForm").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const btn = document.getElementById("btn");
      const err = document.getElementById("err");
      err.textContent = "";
      btn.disabled = true;
      btn.textContent = "Przekierowywanie do płatności Stripe...";
      try {{
        const res = await fetch("/create-checkout-session", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            niche: document.getElementById("niche").value,
            customer_email: document.getElementById("email").value
          }})
        }});
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "Błąd tworzenia płatności");
        window.location.href = data.checkout_url;
      }} catch (ex) {{
        err.textContent = ex.message;
        btn.disabled = false;
        btn.textContent = "Zamów i zapłać ({price_pln:.0f} {CURRENCY.upper()})";
      }}
    }});
  </script>
</body>
</html>"""


@app.get("/dziekujemy", response_class=HTMLResponse)
async def thank_you_page():
    return """<!DOCTYPE html><html lang="pl"><head><meta charset="UTF-8"><title>Dziękujemy!</title></head>
    <body style="font-family:sans-serif;max-width:520px;margin:60px auto;text-align:center;padding:24px;">
      <h1>Dziękujemy za zakup!</h1>
      <p>Twoje zamówienie zostało opłacone. Nasz agent AI właśnie generuje Twój spersonalizowany e-book.</p>
    </body></html>"""


@app.get("/anulowano", response_class=HTMLResponse)
async def cancel_page():
    return """<!DOCTYPE html><html lang="pl"><head><meta charset="UTF-8"><title>Płatność anulowana</title></head>
    <body style="font-family:sans-serif;max-width:520px;margin:60px auto;text-align:center;padding:24px;">
      <h1>Płatność została anulowana</h1>
      <p><a href="/">Wróć do formularza zamówienia</a></p>
    </body></html>"""


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "stripe_express_connected": bool(STRIPE_EXPRESS_ACCOUNT_ID),
    }
