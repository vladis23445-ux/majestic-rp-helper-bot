FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Moscow

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py search.py websearch.py wiki.py store.py synonyms.json ./
COPY data ./data

VOLUME ["/app/data"]

CMD ["python", "-u", "bot.py"]
