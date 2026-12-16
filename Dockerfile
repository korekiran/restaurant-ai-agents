# One container: builds the React UI, then serves it and the API from FastAPI.
# Used for the free Render deployment; also runs anywhere Docker does.

# ---- 1. build the frontend ----
FROM node:22-slim AS ui
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ---- 2. backend + compiled UI ----
FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 LLM_PROVIDER=none
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/ backend/
COPY data/*.csv data/
COPY scripts/ scripts/
COPY --from=ui /app/frontend/dist frontend/dist
# The warehouse is rebuilt from the CSV extracts on every start (well under a
# second), so the app never depends on a disk that persists between restarts.
CMD python backend/load_data.py && python backend/seed_data.py --force \
    && python -m uvicorn main:app --app-dir backend --host 0.0.0.0 --port ${PORT:-8000}
