FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN useradd --create-home --uid 10001 modelguard
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[api,identity]"
RUN mkdir -p /data && chown -R modelguard:modelguard /app /data && chmod 700 /data
USER modelguard
ENV MODELGUARD_DATABASE=/data/modelguard.db
EXPOSE 8000
CMD ["uvicorn","modelguard.api:create_app","--factory","--host","0.0.0.0","--port","8000"]
