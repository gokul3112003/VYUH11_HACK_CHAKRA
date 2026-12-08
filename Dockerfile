FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    CHAKRA_PUBLIC_DEMO=1

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py voice_service.py clinical_pipeline.py clinical_access.py evaluation_map.py ./
COPY admin.html doctor.html phone.html ./
COPY static/ ./static/
COPY judge/ ./judge/

EXPOSE 8080
USER 65534:65534
CMD ["sh", "-c", "python -m uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
