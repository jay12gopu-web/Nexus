FROM python:3.12-slim
WORKDIR /app
COPY backend ./backend
COPY frontend ./frontend
RUN mkdir -p /app/data && useradd -m nexus && chown -R nexus:nexus /app/data
USER nexus
ENV NEXUS_HOST=0.0.0.0 NEXUS_PORT=8000 PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["python","backend/server.py"]
