FROM python:3.12.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml ./
COPY dv_api ./dv_api

# Test and lint image: `make test` and `make lint` mount the repo into it.
FROM base AS dev
RUN pip install --no-cache-dir ".[dev]"

FROM base AS runtime
RUN pip install --no-cache-dir . && useradd --system --uid 10001 app
USER app
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=3s --retries=10 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/delphisvision/api/healthz', timeout=2)"]
CMD ["uvicorn", "dv_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
