FROM python:3.12-slim

WORKDIR /app

# tzdata je nujen za ZoneInfo("Europe/Ljubljana")
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# namesti odvisnosti
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# koda
COPY script.py .

# (ne obvezno) neroot uporabnik – preskočimo zaradi enostavnosti
# USER 1001

ENV PYTHONUNBUFFERED=1
CMD ["python", "-u", "script.py"]
