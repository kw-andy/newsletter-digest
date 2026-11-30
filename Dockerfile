FROM python:3.11-slim
ENV PIP_PROGRESS_BAR=off PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY digest.py config.yaml prompt.txt ./
VOLUME ["/app/data", "/app/site"]
ENTRYPOINT ["python", "-u", "digest.py"]
