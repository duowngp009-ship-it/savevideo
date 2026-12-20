FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY static ./static
ENV HOST=0.0.0.0 VIDEOSAVE_DIR=/tmp/downloads
EXPOSE 8000
CMD ["sh", "-c", "python3 app.py"]
