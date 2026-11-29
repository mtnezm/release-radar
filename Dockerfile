FROM python:3.12-slim
# pick up Debian security fixes that the base image hasn't been rebuilt with yet
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 1000 --no-create-home radar && mkdir /data && chown radar /data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py index.html login.html /app/
COPY static /app/static/
COPY entrypoint.sh /entrypoint.sh
# don't depend on the host's file modes
RUN chmod 644 /app/app.py /app/index.html /app/login.html && chmod -R a+rX,go-w /app/static && chmod 755 /entrypoint.sh
ENV DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "app.py"]
