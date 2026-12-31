# 03_streaming/kafka/services/consumer/Dockerfile
# Custom Python consumer: one worker per contract in config/consumer/, topic -> MySQL table.
# The contracts are mounted by docker-compose, so adding one needs a restart, not a rebuild.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY services/consumer/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY services/consumer/*.py ./
RUN useradd --uid 1000 consumer
USER consumer
ENTRYPOINT ["python", "main.py"]
