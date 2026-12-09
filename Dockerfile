# Voice-board NOR Flash controller service.
# Provides FastAPI (/docs) + Icarus Verilog simulation + Yosys synthesis
# tooling in one image so `docker compose up` is self-contained.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# Debian bookworm ships iverilog 12 and yosys 0.23.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        iverilog \
        yosys \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app    /app/app
COPY rtl    /app/rtl
COPY sim    /app/sim
COPY synth  /app/synth
COPY scripts /app/scripts

RUN mkdir -p /app/build /app/reports

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status==200 else 1)"

# Compile the simulation lazily on first request / at startup lifespan.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
