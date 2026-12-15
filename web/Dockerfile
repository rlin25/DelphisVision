# Build context: repo root (see /.dockerignore), so design/tokens.css is available.
FROM node:22.16.0-alpine AS build
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY design/tokens.css /app/design/tokens.css
COPY seed/seed.json /app/seed/seed.json
COPY web/ ./
RUN npm run build && npm prune --omit=dev

FROM node:22.16.0-alpine AS runtime
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1
WORKDIR /app/web
COPY --from=build --chown=node:node /app/web ./
USER node
EXPOSE 3000
HEALTHCHECK --interval=5s --timeout=3s --retries=10 \
  CMD ["node", "-e", "fetch('http://127.0.0.1:3000/delphisvision').then(r=>process.exit(r.ok?0:1),()=>process.exit(1))"]
CMD ["npm", "start"]
