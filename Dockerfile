FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 DATALABS_OUTPUTS_DIR=/data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 1000 -m exporter && mkdir -p /data && chown exporter /data
COPY jira_export.py s3_sync.py app.py ui.html run_headless.sh ./
USER exporter
VOLUME /data
EXPOSE 8805
# UI by default. Headless: docker run ... jira-exporter ./run_headless.sh
CMD ["python", "app.py", "--host", "0.0.0.0", "--port", "8805"]
