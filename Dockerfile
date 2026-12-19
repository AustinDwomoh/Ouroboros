# One image for the three Ouroboros containers on the Tower (see compose.yaml):
# the Discord bot, the Ouroboros Media API (Cyan's backend + Spotify callback), and the media sync.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .
RUN useradd --create-home --uid 1000 bot && mkdir -p /app/logs && chown -R bot:bot /app
USER bot
CMD ["python", "main.py"]
