# One container: FastAPI app + MCP server + web page. The host sets PORT (Render: 10000).
FROM python:3.12-slim

RUN useradd -m -u 1000 user
WORKDIR /home/user/app
# WORKDIR makes the folder as root; without DATABASE_URL the app writes its SQLite file here.
RUN chown user .

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user . .
USER user

ENV PORT=7860 PYTHONUNBUFFERED=1
EXPOSE 7860
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
