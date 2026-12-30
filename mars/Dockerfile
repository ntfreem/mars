# MARS (Multi API Router Service). Built by BridgeBot's docker-compose.yml (service "mars"); runs on its own too:
#   docker build -t mars . && docker run --rm -p 127.0.0.1:8099:8099 -e MARS_CONFIG=config/weather.yaml \
#     -e MARS_REQUIRE_CALLER_KEY=false -e ANTHROPIC_API_KEY=... mars
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY mars/ mars/
COPY config/ config/
COPY specs/ specs/

RUN useradd --system --uid 10001 --home /app mars && chown -R mars /app
USER mars

EXPOSE 8099
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8099/api/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "mars.server:app", "--host", "0.0.0.0", "--port", "8099"]
