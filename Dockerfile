# Pure-stdlib Python service — no pip dependencies, so the image is tiny and reproducible.
FROM python:3.11-slim
WORKDIR /app
COPY . /app
ENV DATA_DIR=/documents OUT_DIR=/out PORT=8080
EXPOSE 8080
# Serve the reconciliation API. `GET /reconcile` (or `make reconcile`) writes out/<study>/*.json.
CMD ["python", "-m", "service.serve"]
