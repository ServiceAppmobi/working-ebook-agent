# Working E-book Agent

Generates an e-book (Markdown + HTML/PDF) and a sales package, interactively
(`agent.py`) or headless from GitHub Actions after a Stripe order
(`runner.py`, dispatched by `payment_server.py` on Render).

## AI providers

Chinese AI is the default for this public, non-personal text generation
(cost reduction, Pawel 2026-12-16): Qwen (`qwen-flash`, Singapore
OpenAI-compatible endpoint) first, then DeepSeek (`deepseek-chat`), with
Gemini as fallback. E-mail addresses and phone numbers are stripped from
prompts before they reach the Chinese provider; the customer e-mail is used
only for delivery, never in a prompt. Personal/GDPR data and AI Receptionist
voice stay on Gemini elsewhere.

Configure via environment (see `.env.example`): `QWEN_API_KEY`,
`DEEPSEEK_API_KEY`, optional `QWEN_BASE_URL`/`QWEN_MODEL`/
`DEEPSEEK_BASE_URL`/`DEEPSEEK_MODEL`, and `AI_TEXT_PROVIDER`
(`auto`|`qwen`|`deepseek`|`gemini`). With no Chinese key set, behaviour is
exactly as before (Gemini only).

### GitHub Actions secrets

The workflow (`.github/workflows/run-agent.yml`) cannot be updated by the
GitHub App integration, so add these lines to the "Run E-book Agent" step
`env:` manually, next to `GEMINI_API_KEY`, and create the matching
repository secrets:

```yaml
          QWEN_API_KEY: ${{ secrets.QWEN_API_KEY }}
          DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}
```

Until then the workflow keeps running on Gemini. `render.yaml` needs no AI
keys: the Render service only takes payment and dispatches the workflow.
