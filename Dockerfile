# ChannelFinWatcher Production Dockerfile
# This creates a single container with both backend and frontend services
# using supervisor to manage multiple processes

# =============================================================================
# Stage 1: Build Frontend
# =============================================================================
FROM node:22-alpine AS frontend-builder

WORKDIR /app/frontend

# Install frontend dependencies
COPY frontend/package*.json ./
RUN npm ci

# Copy frontend source and build
COPY frontend/ ./
RUN npm run build

# =============================================================================
# Stage 2: Build Backend Dependencies
# =============================================================================
FROM python:3.11-slim AS backend-builder

WORKDIR /app

# Install build dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies globally (not --user)
# This way they work regardless of UID changes
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# =============================================================================
# Stage 3: Final Production Image
# =============================================================================
FROM python:3.11-slim

# Install runtime dependencies
RUN apt-get update && apt-get install -y \
    ffmpeg \
    supervisor \
    curl \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 22 for running frontend AND yt-dlp EJS (External JavaScript)
# yt-dlp requires Node.js 22+ to solve YouTube's JavaScript challenges
# See: https://github.com/yt-dlp/yt-dlp/wiki/EJS
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y nodejs && \
    rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd -m -u 1000 appuser

# Set working directory
WORKDIR /app

# Copy Python dependencies from builder (installed globally)
COPY --from=backend-builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=backend-builder /usr/local/bin /usr/local/bin

# Fail the build if yt-dlp rejects this Node.js as a JS runtime.
# yt-dlp raises its minimum Node version over time, and an unsupported runtime
# does not error: yt-dlp silently falls back to a client YouTube refuses, so
# every download fails with "This video is not available".
RUN runtimes="$(yt-dlp -v --js-runtimes node 2>&1 | grep 'JS runtimes:')"; \
    echo "$runtimes"; \
    echo "$runtimes" | grep -q 'node-' && ! echo "$runtimes" | grep -q 'unsupported'

# Copy backend application
COPY --chown=appuser:appuser backend/ ./backend/

# Copy frontend build from builder stage
COPY --from=frontend-builder --chown=appuser:appuser /app/frontend/.next ./frontend/.next
COPY --from=frontend-builder --chown=appuser:appuser /app/frontend/node_modules ./frontend/node_modules
COPY --from=frontend-builder --chown=appuser:appuser /app/frontend/package*.json ./frontend/
COPY --from=frontend-builder --chown=appuser:appuser /app/frontend/next.config.js ./frontend/

# Create data directories with proper permissions. The frontend files keep this
# owner under any PUID (see docker/entrypoint.sh), so they must be readable by
# everyone, even when built from a checkout made with a strict umask.
RUN mkdir -p /app/data /app/media /app/temp && \
    chown -R appuser:appuser /app && \
    chmod a+r /app/frontend/*.js*

# Copy supervisor configuration
COPY --chown=appuser:appuser docker/supervisord.conf /etc/supervisor/conf.d/supervisord.conf

# Create startup script
COPY --chown=appuser:appuser docker/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# `cfw` maintenance commands; they switch to appuser themselves, so plain
# `docker exec channelfinwatcher cfw ...` is safe
COPY docker/cfw /usr/local/bin/cfw
RUN chmod 755 /usr/local/bin/cfw

# Expose ports
EXPOSE 3000 8000

# Health check - checks both services
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:3000 && curl -f http://localhost:8000/health || exit 1

# Set default environment variables
ENV PYTHONPATH=/app/backend \
    DATABASE_URL=sqlite:////app/data/app.db \
    MEDIA_DIR=/app/media \
    TEMP_DIR=/app/temp \
    CONFIG_FILE=/app/data/config.yaml \
    COOKIES_FILE=/app/data/cookies.txt \
    NODE_ENV=production \
    NEXT_PUBLIC_API_URL=http://127.0.0.1:8000 \
    UMASK=022

# Use entrypoint script for initialization
ENTRYPOINT ["/app/entrypoint.sh"]

# Run supervisor to manage both processes
CMD ["/usr/bin/supervisord", "-c", "/etc/supervisor/conf.d/supervisord.conf"]
