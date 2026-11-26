
New chat
⌘
K
My Kimi
Plugins
Scheduled
Inspiration
Slides
3D Make

More

Projects

New project

Chats
Find chats
Podłączenie do Android Studio

Android Studio Support

Mobile App Development Help


Invite to Earn
Get K3.1 Pro Benefits

Kimi Doodle
md
drafts

MD
1.5 KB
yml
run-agent

YML
2.02 KB
py
payment_server

PY
12.41 KB
txt
requirements

TXT
248 Bytes


Instant
High



Explore inspiration


run-agent.yml
name: E-book Monetization Agent

on:
  # 1. Automatyczne uruchomienie po opłaceniu zamówienia (webhook Stripe -> repository_dispatch)
  repository_dispatch:
    types: [new_ebook_order]

  # 2. Ręczne uruchomienie z zakładki Actions na GitHubie
  workflow_dispatch:
    inputs:
      niche:
        description: "Temat / nisza e-booka"
        required: true
        default: "Automatyzacja pracy z AI dla małych firm"
      customer_email:
        description: "E-mail klienta (opcjonalnie)"
        required: false
        default: ""
      order_id:
        description: "ID zamówienia"
        required: false
        default: "manual-run"

jobs:
  generate-product:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: |
          pip install --upgrade pip
          pip install -r requirements.txt

      - name: Run E-book Agent
        env:
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          GEMINI_MODEL: ${{ vars.GEMINI_MODEL || 'gemini-4-hydrogen' }}
          SMTP_HOST: ${{ secrets.SMTP_HOST }}
          SMTP_PORT: ${{ secrets.SMTP_PORT }}
          SMTP_USER: ${{ secrets.SMTP_USER }}
          SMTP_PASS: ${{ secrets.SMTP_PASS }}
          SMTP_FROM: ${{ secrets.SMTP_FROM }}
        run: |
          NICHE="${{ github.event.client_payload.niche || github.event.inputs.niche }}"
          ORDER_ID="${{ github.event.client_payload.order_id || github.event.inputs.order_id || github.run_id }}"
          EMAIL="${{ github.event.client_payload.customer_email || github.event.inputs.customer_email }}"
          python runner.py --niche "$NICHE" --order-id "$ORDER_ID" --customer-email "$EMAIL" --output-dir output

      - name: Upload generated e-book artifacts
        uses: actions/upload-artifact@v4
        with:
          name: ebook-${{ github.run_id }}
          path: output/
          retention-days: 30
