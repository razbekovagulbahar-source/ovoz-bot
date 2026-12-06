FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --quiet -r requirements.txt

COPY bot.py .

# Bot faqat webhook rejimida ishlaydi.
# Manzil WEBHOOK_URL yoki RENDER_EXTERNAL_URL / RAILWAY_PUBLIC_DOMAIN dan olinadi.
EXPOSE 8080

CMD ["python", "bot.py"]
