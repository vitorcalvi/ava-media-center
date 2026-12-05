FROM python:3.12-slim-bookworm

# Install system dependencies: ffmpeg + certificates
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN groupadd -g 1000 appuser && useradd -u 1000 -g 1000 -m -s /bin/bash appuser

# Set up app directory
WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source files
COPY importer.py instagram_source.py export_source.py job_store.py web_worker.py ./

# Create directories with correct ownership
RUN mkdir -p /state /publish /input /tmp && \
    chown -R appuser:appuser /app /state /publish /input /tmp

# Switch to non-root user
USER appuser

# Environment defaults
ENV STATE_DIR=/state \
    PUBLISH_DIR=/publish \
    INPUT_DIR=/input \
    TMPDIR=/tmp \
    PYTHONUNBUFFERED=1

# Entrypoint and default command
ENTRYPOINT ["python", "-I", "/app/importer.py"]
CMD ["--help"]

# Security: read-only root filesystem, no new privileges
# These are enforced at runtime via docker run / compose