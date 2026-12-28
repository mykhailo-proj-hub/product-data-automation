FROM mcr.microsoft.com/playwright/python:v1.62.0-noble@sha256:aa81288e738725378becba5b3e06cb0f3a7f012a610e87e8d767a090ea3f740d

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libmagic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml ./
COPY constraints.txt ./

RUN python -m pip install --requirement constraints.txt

COPY parser-requirements.txt ./
RUN --network=none --mount=type=bind,source=wheelhouse,target=/wheelhouse,ro python -m pip install --no-index --find-links=/wheelhouse --require-hashes --requirement parser-requirements.txt

COPY src ./src

COPY build-requirements.txt ./
RUN --network=none --mount=type=bind,source=wheelhouse,target=/wheelhouse,ro \
    python -m pip install --no-index --find-links=/wheelhouse --require-hashes --target=/tmp/worker-build --requirement build-requirements.txt \
    && PYTHONPATH=/tmp/worker-build python -m pip install --no-index --no-deps --no-build-isolation "." \
    && rm -rf /tmp/worker-build

COPY tests ./tests

RUN mkdir -p /app/storage/raw /app/storage/media /app/storage/exports /app/storage/config \
    /app/storage/m02 \
    && chown -R pwuser:pwuser /app \
    && chmod 700 /app/storage/m02

USER pwuser

EXPOSE 8000

CMD ["uvicorn", "product_mvp.api:app", "--host", "0.0.0.0", "--port", "8000"]
