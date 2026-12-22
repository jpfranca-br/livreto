FROM node:22-alpine
WORKDIR /app
COPY server.mjs .
RUN mkdir -p /data && chown node:node /data
USER node
ENV DATA_DIR=/data LIBRARY_DIR=/library PORT=8080 NODE_OPTIONS=--no-warnings=ExperimentalWarning
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1
CMD ["node", "server.mjs"]
