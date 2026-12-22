ARG PYTHON_BASE_IMAGE=python:3.11-slim
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    ASSISTANT_PROFILE=dev \
    ASSISTANT_RUNTIME_DIR=/runtime \
    ASSISTANT_ENABLE_WEB=1 \
    ASSISTANT_WEB_HOST=0.0.0.0 \
    ASSISTANT_WEB_PORT=8800

WORKDIR /app

RUN groupadd --system --gid 10001 assistant \
    && useradd --system --uid 10001 --gid assistant --create-home assistant \
    && mkdir -p /runtime/data /runtime/logs /runtime/configs \
    && chown -R assistant:assistant /runtime

COPY requirements.txt ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 git \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install -r requirements.txt

COPY src ./src
COPY migrations ./migrations
COPY configs ./configs

USER assistant

EXPOSE 8800
VOLUME ["/runtime"]

CMD ["python", "-m", "src.main"]
