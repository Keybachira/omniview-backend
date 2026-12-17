# OMNIVIEW Backend

FastAPI backend for OMNIVIEW.

## Development

1. Create a virtual environment:
   ```bash
   python -m venv .venv
   ```

2. Install dependencies:
   ```bash
   .venv/Scripts/pip install -r requirements.txt
   ```

3. Start the server:
   ```bash
   .venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
   ```

The API runs on `http://127.0.0.1:8765`. CORS allows the frontend dev server on `http://localhost:5173`.

## Tests

```bash
.venv/Scripts/python -m pytest tests -q
```