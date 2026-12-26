# What runs inside each sandbox: Python 3.12 and a small HTTP server that runs
# commands. No packages beyond the standard library, non-root.
FROM python:3.12-slim-bookworm
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox
WORKDIR /app
COPY main.py ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001
EXPOSE 8888
CMD ["python3", "/app/main.py"]
