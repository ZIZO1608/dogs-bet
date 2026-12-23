FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /bot

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /bot/data

# Keep the database in the mounted folder. Without this, a plain Dockerfile deploy stores it
# inside the container and every redeploy wipes all balances.
ENV DATABASE_URL=sqlite+aiosqlite:////bot/data/dogs_bet.db

EXPOSE 8000

CMD ["python", "-m", "app"]
