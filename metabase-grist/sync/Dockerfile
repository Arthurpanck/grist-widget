ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY grist_metabase_sync.py .
# Runs as any non-root user (OpenShift assigns a random UID): the service writes nothing to disk.
USER 1001
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "grist_metabase_sync.py"]
