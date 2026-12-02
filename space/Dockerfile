FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PERSIST_DIR=/data/relay \
    RETENTION_SECONDS=10800
EXPOSE 7860
# Attach Space Persistent Storage at /data for durability across rebuilds.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860"]
