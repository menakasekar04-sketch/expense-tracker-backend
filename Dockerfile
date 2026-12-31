FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
COPY uv.lock .

# Install dependencies
RUN pip install --upgrade pip && \
	pip install --no-cache-dir -r requirements.txt

 # Expose application port
EXPOSE 8000
COPY . .

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
