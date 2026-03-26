# syntax=docker/dockerfile:1
FROM python:3.11-slim-bookworm

# Install system dependencies required for psycopg2, pgvector compilation, and celery
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    gcc \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Upgrade pip
RUN pip install --upgrade pip

# Install requirements first to cache docker layer
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Explicitly install celery and redis 
RUN pip install --no-cache-dir celery redis playwright

# Install playwright chromium
RUN playwright install chromium
RUN playwright install-deps chromium

COPY . .

# Explicitly ensure the app runs in unbuffered log mode
ENV PYTHONUNBUFFERED=1

EXPOSE 8000
