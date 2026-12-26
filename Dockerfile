FROM node:22-alpine AS frontend-builder

WORKDIR /frontend
RUN corepack enable
# 部署到子路径（如 /stock-agent/）时用 --build-arg VITE_BASE=/stock-agent/ 传入
ARG VITE_BASE=/
ENV VITE_BASE=${VITE_BASE}
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml frontend/.npmrc ./
RUN pnpm install --frozen-lockfile
COPY frontend ./
RUN pnpm run build

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple/ \
    PIP_DEFAULT_TIMEOUT=60 \
    PIP_RETRIES=5

WORKDIR /app
COPY pyproject.toml README.md ./
COPY stock_agent ./stock_agent
COPY app.py ./
COPY evaluation_assets ./evaluation_assets
COPY --from=frontend-builder /frontend/dist ./frontend/dist
RUN pip install --no-cache-dir .

VOLUME ["/app/data"]
EXPOSE 8766
CMD ["python", "app.py"]
