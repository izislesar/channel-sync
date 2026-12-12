FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY channel_sync /app/channel_sync
RUN mkdir -p /data && chown 10001:10001 /data
USER 10001:10001
ENTRYPOINT ["python", "-m", "channel_sync.app", "--data", "/data"]
CMD ["run", "--live"]
