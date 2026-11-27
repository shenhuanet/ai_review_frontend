FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends git gcc libpq-dev ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# 自建 GitLab 用自签证书，跳过 TLS 校验（仅限内网）
RUN git config --system http.sslVerify false

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd -m appuser && \
    mkdir -p /data/repos && \
    chown -R appuser:appuser /data

USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]