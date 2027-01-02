# 部署到子路径（如 /stock-agent/）时用 --build-arg VITE_BASE=/stock-agent/ 传入
# 国内网络构建可覆盖源：--build-arg NPM_REGISTRY=https://registry.npmmirror.com/ --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple/
FROM node:22-alpine AS frontend-builder

ARG VITE_BASE=/
ARG NPM_REGISTRY=https://registry.npmjs.org/
ENV VITE_BASE=${VITE_BASE} \
    npm_config_registry=${NPM_REGISTRY}
WORKDIR /frontend
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml frontend/.npmrc ./
RUN pnpm install --frozen-lockfile
COPY frontend ./
RUN pnpm run build

FROM python:3.15-slim

ARG PIP_INDEX_URL=https://pypi.org/simple/
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_DEFAULT_TIMEOUT=60 \
    PIP_RETRIES=5

WORKDIR /app
COPY pyproject.toml README.md LICENSE PRIVACY.md THIRD_PARTY_NOTICES.md ./
COPY stock_agent ./stock_agent
COPY app.py ./
COPY evaluation_assets ./evaluation_assets
COPY --from=frontend-builder /frontend/dist ./frontend/dist
RUN pip install --no-cache-dir .

# 非 root 运行；/app/data 归 app 用户，命名卷首次挂载会继承这个属主
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
    && mkdir -p /app/data \
    && chown -R app:app /app
USER app

VOLUME ["/app/data"]
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, sys, urllib.request; port = os.environ.get('APP_PORT', '8766'); r = urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3); sys.exit(0 if r.status == 200 else 1)"]
CMD ["python", "app.py"]
