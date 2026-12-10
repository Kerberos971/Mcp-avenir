FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

ENV DATA_DIR=/data \
    MCP_PORT=8080

VOLUME ["/data"]
EXPOSE 8080

CMD ["python", "server.py"]
