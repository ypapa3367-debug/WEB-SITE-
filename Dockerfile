FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-web.txt ./requirements-web.txt
RUN pip install --no-cache-dir -r requirements-web.txt
COPY . .
ENV PYTHONUNBUFFERED=1 DATA_DIR=/var/data
EXPOSE 10000
CMD ["gunicorn","-w","1","--threads","4","--timeout","3600","-b","0.0.0.0:10000","app:app"]
