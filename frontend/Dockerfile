# Frontend image. Build from the repository root; only Streamlit and the two
# libraries it imports at runtime are installed here (versions match
# requirements.lock.txt). The backend dependency set is not needed.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir \
    streamlit==1.41.1 \
    requests==2.32.3 \
    plotly==6.0.0

COPY frontend/ /app/

RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8501

CMD ["streamlit", "run", "main.py", "--server.address=0.0.0.0", "--server.port=8501"]
