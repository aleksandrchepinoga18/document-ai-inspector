# syntax=docker/dockerfile:1
FROM python:3.12.12-slim-bookworm AS inspector-python

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/home/inspector

RUN groupadd --gid 10001 inspector \
    && useradd --uid 10001 --gid inspector --create-home inspector

WORKDIR /app

FROM inspector-python AS migrations
COPY requirements.in requirements-c1.txt requirements-c1-migrations.txt ./
RUN --mount=type=cache,id=inspector-pip,target=/root/.cache/pip \
    pip install --cache-dir /root/.cache/pip -r requirements-c1-migrations.txt \
    && pip check

COPY backend/__init__.py ./backend/
COPY backend/core/__init__.py backend/core/config.py ./backend/core/
COPY backend/references/__init__.py backend/references/database.py backend/references/roles.py backend/references/alembic.ini ./backend/references/
COPY backend/references/migrations/ ./backend/references/migrations/
USER inspector

FROM inspector-python AS inspector-base
ENV MLFLOW_DISABLE_TELEMETRY=true

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libreoffice-writer libreoffice-math fonts-opensymbol fonts-dejavu-core fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /app/results /mlflow/artifacts \
    && chown -R inspector:inspector /app /mlflow

COPY requirements.txt ./requirements.txt
RUN --mount=type=cache,id=inspector-pip,target=/root/.cache/pip \
    pip install --cache-dir /root/.cache/pip --require-hashes -r requirements.txt

EXPOSE 8000 8501 5000
CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM scratch AS inspector-source
# Deliberate allowlist: .env, local results and arbitrary DOCX are never copied.
COPY backend/ /backend/
COPY frontend/ /frontend/
COPY evaluation/ /evaluation/
COPY samples/ /samples/
COPY tests/ /tests/
COPY pytest.ini /pytest.ini

FROM inspector-base AS references
COPY requirements-c1.txt ./
RUN --mount=type=cache,id=inspector-pip,target=/root/.cache/pip \
    pip install --cache-dir /root/.cache/pip -r requirements-c1.txt

COPY requirements-b1-cpu.txt ./
# Fetch only the pinned CPU wheels here. Resolve their dependencies with Docling below.
RUN pip install --no-cache-dir --no-deps --only-binary=:all: \
    --index-url https://download.pytorch.org/whl/cpu -r requirements-b1-cpu.txt

COPY requirements.in requirements-b1.txt ./
RUN pip install --no-cache-dir -c requirements.in -r requirements-b1-cpu.txt -r requirements-b1.txt \
    && pip check \
    && python -c "import torch, torchvision; assert torch.version.cuda is None and torch.version.hip is None"
COPY --from=inspector-source --chown=inspector:inspector / /app/
USER inspector

FROM inspector-base AS standard
COPY --from=inspector-source --chown=inspector:inspector / /app/
USER inspector
