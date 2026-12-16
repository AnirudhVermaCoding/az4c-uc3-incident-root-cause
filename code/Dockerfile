# One image for the job API, the Celery workers, Flower and the approval screen (see docker-compose.yml).
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/app PYTHONPATH=/app/code
WORKDIR /app/code
COPY requirements.txt requirements-async.txt ./
RUN pip install --no-cache-dir -r requirements-async.txt
COPY . .
RUN useradd --uid 1000 --create-home uc3 && mkdir -p /app/mock_system out && chown -R uc3 /app/mock_system out
USER uc3
EXPOSE 8000 8765 5555
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
