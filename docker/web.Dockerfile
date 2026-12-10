# syntax=docker/dockerfile:1
# Static SPA build served by nginx; /api is proxied to the api service.
# Build context: repo root.  docker build -f docker/web.Dockerfile .
ARG NODE_IMAGE=node:22.24.0-slim
ARG NGINX_IMAGE=nginx:1.30.9-alpine

FROM ${NODE_IMAGE} AS build
# The repo pins no packageManager; this is the pnpm the lockfile was last written with (dev shell).
# Installed from npm rather than via corepack: no signature-key lookups, and the version is explicit.
ARG PNPM_VERSION=12.9.0
RUN npm install --global "pnpm@${PNPM_VERSION}"
WORKDIR /web
COPY web/package.json web/pnpm-lock.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store \
    pnpm install --frozen-lockfile
COPY web/ ./
# Baked into the bundle: these are what the BROWSER uses, so they must be host-reachable URLs.
ARG VITE_OIDC_AUTHORITY=http://localhost:8180/realms/hollow
ARG VITE_OIDC_CLIENT_ID=hollow-web
ENV VITE_OIDC_AUTHORITY=${VITE_OIDC_AUTHORITY} \
    VITE_OIDC_CLIENT_ID=${VITE_OIDC_CLIENT_ID}
RUN pnpm build

FROM ${NGINX_IMAGE}
# Rendered by the image's entrypoint (envsubst) into /etc/nginx/conf.d/default.conf.
ENV NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1
COPY docker/nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /web/dist /usr/share/nginx/html
EXPOSE 5173
