FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    REAGENT_HTTP_HOST=0.0.0.0 \
    REAGENT_HTTP_PORT=18322 \
    REAGENT_DATA_DIR=/app/data \
    REAGENT_DB_PATH=/app/data/reagent_synonym.sqlite \
    REAGENT_CONFIG_DIR=/app/configs

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 18322

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18322/healthz', timeout=3)"

CMD ["python3", "-m", "lab_reagent_synonym.cli", "serve", "--host", "0.0.0.0", "--port", "18322"]
