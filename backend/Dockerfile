FROM python:3.13-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 4040

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "4040", "--timeout-keep-alive", "90"]
