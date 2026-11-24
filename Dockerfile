# Lattice API server. Build:  docker build -t lattice .
# Run:  docker run -p 8765:8765 -v lattice-data:/data -e LATTICE_API_KEYS="<key>:<tenant>" \
#         -e LATTICE_OLLAMA_HOST=http://host.docker.internal:11434 lattice
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY lattice ./lattice
COPY skills ./skills
RUN pip install --no-cache-dir . && useradd --create-home --uid 10001 lattice && mkdir /data && chown lattice /data
USER lattice
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8765/v1/health', timeout=2)"
# Keys come from the environment, never the image. Terminate TLS in a reverse proxy in front of this.
CMD ["python", "-m", "lattice.server", "--host", "0.0.0.0", "--port", "8765", "--data-dir", "/data", "--skills", "/app/skills"]
