# TWG MCP Ping-Pong server — dependency-free, pure stdlib Python.
FROM python:3.12-slim

# Don't buffer stdout: structured logs must flush per line for the control plane.
ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY server.py .

# HTTP server: read PORT from env (default 8000) and bind 0.0.0.0.
ENV PORT=8000
EXPOSE 8000

# Container-native healthcheck (the control plane also probes GET /healthz).
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import os,urllib.request,sys; \
  sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/healthz').status==200 else 1)"

# Run as non-root.
RUN useradd --create-home --uid 10001 appuser
USER appuser

CMD ["python", "server.py"]
