FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir /data && chown 10001 /data
COPY main.py schemas.py support.py store.py routes.py tracking.py limits.py demo.py simulate.py ./
COPY web/ ./web/
ENV DB_PATH=/data/tomato.db
USER 10001
CMD ["sh","-c","exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
