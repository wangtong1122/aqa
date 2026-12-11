# syntax=docker/dockerfile:1
# 构建上下文：services/provider-proxy
#   docker build -t aqa/provider-proxy:dev services/provider-proxy

FROM node:20-bookworm-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY tsconfig.json tsconfig.build.json ./
COPY src ./src
RUN npm run build && npm prune --omit=dev --no-audit --no-fund

FROM node:20-bookworm-slim AS runtime
ENV NODE_ENV=production \
    AQA_HOME=/data \
    AQA_MODELS_CONFIG=/etc/aqa/models.yaml \
    AQA_PROXY_PORT=8790
WORKDIR /app
# 应用文件归 root 所有且只读；进程以非 root uid 10000 运行，仅写入挂载的 /data（usage / trace）。
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/dist ./dist
COPY package.json ./
USER 10000:10000
EXPOSE 8790
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD ["node", "-e", "fetch('http://127.0.0.1:'+(process.env.AQA_PROXY_PORT||8790)+'/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
CMD ["node", "dist/server.js"]
