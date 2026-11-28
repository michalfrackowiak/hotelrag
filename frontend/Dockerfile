# Frontend image. Build from the repository root; only Streamlit and the two
# libraries it imports at runtime are installed here. Versions are read from the
# audited requirements.lock.txt so this image cannot drift from pip-audit.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.lock.txt /tmp/requirements.lock.txt

RUN pip install --no-cache-dir \
    "$(awk '/^streamlit==/{print $1; exit}' /tmp/requirements.lock.txt)" \
    "$(awk '/^requests==/{print $1; exit}' /tmp/requirements.lock.txt)" \
    "$(awk '/^plotly==/{print $1; exit}' /tmp/requirements.lock.txt)"

COPY frontend/ /app/

RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8501

CMD ["streamlit", "run", "main.py", "--server.address=0.0.0.0", "--server.port=8501"]
