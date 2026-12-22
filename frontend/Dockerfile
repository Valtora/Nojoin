# Pinned by digest for reproducible builds; Dependabot keeps the tag comment current.
FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS base

# Install dependencies only when needed
FROM base AS deps
WORKDIR /app
COPY package.json package-lock.json* ./
# Use the npm bundled with the pinned node:26-alpine base for reproducible
# installs. Do not reintroduce `npm install -g npm@latest`: it pulls an
# unpinned npm over the network on every build and undermines reproducibility.
RUN npm ci

# Rebuild the source code only when needed
FROM base AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

ARG NEXT_PUBLIC_API_URL
ENV NEXT_PUBLIC_API_URL=${NEXT_PUBLIC_API_URL}
# "true" only for the public demo build in demo/; see src/lib/demo.ts.
ARG NEXT_PUBLIC_DEMO_MODE=false
ENV NEXT_PUBLIC_DEMO_MODE=${NEXT_PUBLIC_DEMO_MODE}

RUN npm run build

# Production image, copy all the files and run next
FROM base AS runner
WORKDIR /app

ENV NODE_ENV=production
ENV PORT=14141
ENV HOSTNAME="0.0.0.0"

# The Node image can trail Alpine's own fixes: its busybox lacked the one for
# CVE-2026-124747 (HIGH), which the release's Trivy gate fails on. This takes
# the archive's newest builds whenever this layer is rebuilt, as the worker does.
RUN apk upgrade --no-cache

# Create a non-root user for security
RUN addgroup --system --gid 1001 nodejs
RUN adduser --system --uid 1001 nextjs

# The runtime only runs `node server.js` and never needs npm. Remove the npm
# the node base image bundles so its vendored undici (a build-time-only DoS
# CVE surface, e.g. CVE-2026-12151) is absent from the published runtime image.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx

COPY --from=builder /app/public ./public

# Automatically leverage output traces to reduce image size
# https://nextjs.org/docs/advanced-features/output-file-tracing
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static
# Next exits 143 after a clean stop on SIGTERM; this preload makes that exit 0,
# so `docker stop` does not leave the container looking failed (#1182).
COPY scripts/stop-exit-code.mjs ./stop-exit-code.mjs

USER nextjs

EXPOSE 14141

CMD ["node", "--import", "./stop-exit-code.mjs", "server.js"]
