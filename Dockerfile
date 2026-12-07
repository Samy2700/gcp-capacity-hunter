FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir -e .

COPY start.sh ./
RUN chmod +x start.sh

ENV PORT=8080 PYTHONUNBUFFERED=1
CMD ["./start.sh"]
