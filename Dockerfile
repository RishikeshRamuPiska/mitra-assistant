FROM python:3.12-slim
WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# Install deps first for layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The service, its runtime config and prompts. evals/ ships too: demo mode serves the backend from the evals'
# made-up catalogue (src/agentic/demo/backend.py).
COPY pyproject.toml .
COPY src/ src/
COPY config/ config/
COPY prompts/ prompts/
COPY evals/ evals/
# Register the src/ package on the import path (deps already installed above).
RUN pip install --no-deps -e . && useradd --create-home --uid 10001 mitra
USER mitra

# APP_PROFILE selects config/application-prod.properties (non-secret config). Secrets (SARVAM_API_KEY, ...) come
# from the host's environment at run time; nothing secret is baked into the image.
ENV APP_PROFILE=prod \
    PYTHONPATH=/app/src:/app \
    PORT=8000
EXPOSE 8000

# One worker: demo mode keeps sessions and carts in process (REDIS_URL unset). With Redis, raise --workers.
CMD ["sh", "-c", "exec uvicorn agentic.agents.assistant.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers"]
