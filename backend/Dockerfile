FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt requirements-prod.txt ./
RUN pip install -r requirements.txt -r requirements-prod.txt

COPY app ./app
COPY workers ./workers
COPY mcp_server.py ./mcp_server.py

EXPOSE 8000

# Default runs unified Gateway + Control Plane + embedded trace/eval consumers.
# In multi-service docker-compose, override CMD per service.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
