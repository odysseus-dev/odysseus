FROM node:22-bookworm-slim
WORKDIR /opt/runtime
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund --ignore-scripts && mv node_modules /node_modules && npm cache clean --force
WORKDIR /workspace/frontend
USER 1000:1000
CMD ["node", "/node_modules/vite/bin/vite.js", "--configLoader", "runner"]
