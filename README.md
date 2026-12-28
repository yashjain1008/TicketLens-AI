# TicketLens AI

Production-ready **AI Support Ticket Triage & Streaming API** built with **FastAPI** and the official **Google GenAI SDK (`google-genai`)**, paired with a zero-dependency **Web UI** for testing structured classification and live Server-Sent Events (SSE) streaming.

---

## Features

- **Structured Ticket Triage (`POST /v1/triage`)**: Uses Gemini constrained JSON decoding (`response_schema`) validated by Pydantic v2 to return `category`, `priority`, `sentiment`, `summary`, `key_entities`, `suggested_reply`, `requires_human_escalation`, `confidence_score`, and token/latency telemetry.
- **Live Token Streaming (`POST /v1/triage/stream`)**: Streams customer reply drafts token-by-token over SSE (`event: token`, `event: done`, `event: error`) with Time-To-First-Token (TTFT) tracking and clean client-disconnect handling.
- **Built-in Lightweight Web UI (`GET /`)**: Static HTML/CSS/JS frontend served same-origin with sample presets, live schema validation, rate-limit countdowns, dark/light mode, and in-memory run history.
- **Resilience & Backpressure**:
  - Shared async Gemini client (`lifespan`-managed connection pooling)
  - Concurrency cap (`asyncio.Semaphore`)
  - Selective exponential backoff + jitter retries (`tenacity`) for `429` / `5xx` / timeouts
  - Timeout defense-in-depth (SDK `HttpOptions` + `asyncio.wait_for`)
- **Security & Observability**:
  - Constant-time `X-API-Key` authentication (`hmac.compare_digest`)
  - Pure-ASGI request size limit (`413`) and security headers (`nosniff`, `DENY`, `X-Request-ID`)
  - Per-IP sliding-window rate limiting (`429` with `Retry-After`)
  - XML delimiter fencing (`<untrusted_ticket>`) against prompt injection
  - Structured JSON logging with automatic PII scrubbing (emails, phone numbers, card numbers)
- **Zero-Cost Test Suite**: Fast `pytest` suite using a mocked LLM service (`FakeTriageService`).

---

## Prerequisites

- **Python 3.12+** (tested with Python 3.12 & 3.13; Docker image uses `python:3.12-slim`)
- A **Google AI Studio API key** from [aistudio.google.com/apikey](https://aistudio.google.com/apikey)
- *(Optional)* **Docker** for containerized runs

---

## Quick Start (Local Development)

### 1. Clone the repository

```bash
git clone https://github.com/yashjain1008/TicketLens-AI.git
cd TicketLens-AI
```

### 2. Create a virtual environment and install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate        # macOS / Linux
# .venv\Scripts\activate         # Windows (PowerShell / CMD)

pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Configure environment variables

Copy `.env.example` to `.env`:

```bash
cp .env.example .env
```

Generate a strong `APP_API_KEY` for authenticating requests to your API:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Edit `.env` and set your real values:

```env
GEMINI_API_KEY=your_google_ai_studio_key
APP_API_KEY=your_generated_app_secret
```

> **Note:** The app fails fast at startup if `GEMINI_API_KEY` or `APP_API_KEY` is missing or still set to the `replace_with_...` placeholder. Never commit `.env` to Git.

### 4. Run the server

```bash
uvicorn app.main:app --reload
```

Once started:

- **Web UI:** [http://127.0.0.1:8000/](http://127.0.0.1:8000/)
- **Swagger Docs:** [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) *(disabled when `APP_ENV=production`)*
- **Health Check:** [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)
- **Readiness Check:** [http://127.0.0.1:8000/ready](http://127.0.0.1:8000/ready)

In the Web UI, paste your `APP_API_KEY` into the **`X-API-Key`** field (stored in `sessionStorage` for the current browser tab only), pick a sample ticket or enter your own, and click **Analyze Ticket** or **Stream Reply**.

---

## API Usage (`curl`)

Both AI endpoints require the `X-API-Key` header matching `APP_API_KEY` in `.env`.

### Structured Triage (`POST /v1/triage`)

```bash
curl -s -X POST http://127.0.0.1:8000/v1/triage \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_APP_API_KEY" \
  -d '{
    "ticket_text": "I was charged twice on invoice #INV-9921 after upgrading to Pro.",
    "customer_tier": "standard"
  }'
```

### Live Streaming Reply (`POST /v1/triage/stream`)

```bash
curl -N -X POST http://127.0.0.1:8000/v1/triage/stream \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_APP_API_KEY" \
  -d '{
    "ticket_text": "It broke again after the update. What details do you need from me?",
    "customer_tier": "enterprise"
  }'
```

### Request Contract

| Field | Type | Rules |
| --- | --- | --- |
| `ticket_text` | `string` | Required, `10`–`8000` characters (control characters stripped; must have ≥ 10 printable chars) |
| `customer_tier` | `string` | Optional: `"free"`, `"standard"` (default), or `"enterprise"` |

Unexpected fields are rejected (`extra="forbid"`).

---

## Running Tests

The test suite uses mocked Gemini responses (`FakeTriageService`), so it runs offline in under a second with zero API cost:

```bash
pytest -v
```

---

## Docker

Build and run the container using your `.env` file:

```bash
docker build -t ticketlens-ai .
docker run --rm -p 8000:8000 --env-file .env ticketlens-ai
```

Then open [http://127.0.0.1:8000/](http://127.0.0.1:8000/).

---

## Environment Variables

| Variable | Required | Default (`config.py` / `.env.example`) | Description |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Yes | — | Google AI Studio API key |
| `APP_API_KEY` | Yes | — | Secret expected in `X-API-Key` header |
| `GEMINI_MODEL` | No | `gemini-4-hydrogen` | Gemini model ID |
| `GEMINI_TIMEOUT_SECONDS` | No | `30` (`60` in `.env.example`) | Per-attempt timeout in seconds (`5`–`120`) |
| `APP_ENV` | No | `development` | `development`, `staging`, or `production` |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `MAX_CONCURRENT_LLM_CALLS` | No | `10` | Max simultaneous in-flight Gemini calls (`1`–`100`) |
| `MAX_REQUEST_BODY_BYTES` | No | `65536` | Max request payload size in bytes |
| `RATE_LIMIT_REQUESTS` | No | `20` | Max requests per IP per window |
| `RATE_LIMIT_WINDOW_SECONDS` | No | `60` | Rate-limit sliding window in seconds |
| `ALLOWED_ORIGINS` | No | `["http://localhost:3000","http://127.0.0.1:3000"]` | JSON array of allowed CORS origins (only needed if calling the API from a separate frontend; the built-in UI is served same-origin on port `8000`) |

---

## Project Structure

```text
ticketlens-ai/
├── app/
│   ├── main.py            # FastAPI app factory, lifespan, routes, exception handlers
│   ├── config.py          # Pydantic settings & startup validation
│   ├── schemas.py         # Request/response & Gemini structured output schemas
│   ├── prompts.py         # Versioned prompts & XML prompt-injection fencing
│   ├── llm_service.py     # Async Gemini client, retries, timeouts, SSE streaming
│   ├── security.py        # API key auth, rate limiter, body-size & security middlewares
│   ├── exceptions.py      # Domain exceptions mapped to clean HTTP status codes
│   ├── logging_config.py  # Structured JSON logging + PII redaction
│   └── static/            # Lightweight vanilla HTML/CSS/JS frontend served at `/`
│       ├── index.html
│       ├── styles.css
│       └── app.js
├── tests/
│   └── test_api.py        # Automated pytest suite (mocked Gemini)
├── .env.example           # Environment template
├── Dockerfile             # Multi-stage non-root production container
├── LICENSE                # MIT License
└── requirements.txt       # Python dependencies
```

---

## Production Notes

- Setting `APP_ENV=production` hides `/docs` and `/redoc`.
- The built-in `InMemoryRateLimiter` is per-process. When scaling horizontally across multiple Uvicorn workers or container replicas, replace it with a shared store such as Redis.

---

## License

This project is licensed under the [MIT License](LICENSE).
