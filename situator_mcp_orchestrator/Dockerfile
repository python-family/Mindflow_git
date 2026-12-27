FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

ENV PORT=8090
ENV HOST=0.0.0.0
EXPOSE 8090

CMD ["python", "server.py"]
