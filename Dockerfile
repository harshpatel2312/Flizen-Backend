FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Started through app.main because the uvicorn CLI rejects --log-terminal,
# which Cloud Run needs to show logs. Listens on port 8000.
CMD ["python", "-m", "app.main", "--log-terminal"]
