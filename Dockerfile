FROM python:3.11-slim

RUN useradd -m -u 1000 user
WORKDIR /home/user/app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libsndfile1 ffmpeg build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user:user . .

# Persistent data directory — mount a volume here to survive container restarts
RUN mkdir -p /data && chown -R user:user /data

USER user

EXPOSE 7860
ENV PORT=7860
ENV PYTHONUNBUFFERED=1
# DATA_DIR points to the persistent volume mount
ENV DATA_DIR=/data

# Declare the volume so orchestrators know to persist it
VOLUME ["/data"]

CMD ["python", "app.py"]
