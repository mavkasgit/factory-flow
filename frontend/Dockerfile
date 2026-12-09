# Stage 1: Build
FROM node:26-alpine AS builder

WORKDIR /app

COPY package.json package-lock.json* ./
COPY shared-ui ./shared-ui
RUN npm ci

COPY . .
RUN npx vite build

# Stage 2: Serve
FROM nginx:alpine

# Ревизия для `npm run prod:status`: её передаёт `scripts/prod-up.mjs`
# через `build.args` (OCI-метка, канон provenance).
ARG GIT_REVISION=unknown
LABEL org.opencontainers.image.revision=$GIT_REVISION

COPY --from=builder /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
