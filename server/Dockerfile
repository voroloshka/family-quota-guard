FROM python:3.11-slim

WORKDIR /app
COPY shared/ /app/shared/
COPY server/ /app/server/

ENV QUOTA_HOST=0.0.0.0
ENV QUOTA_PORT=8787
ENV QUOTA_DATA_DIR=/data

VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "-u", "/app/server/server.py"]
