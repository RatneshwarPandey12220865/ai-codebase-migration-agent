# Target runtime for Python migrations (Python 3). Network is disabled at run
# time, so test tooling is baked into the image.
FROM python:3.12-slim
RUN pip install --no-cache-dir "pytest>=8" && useradd -m -u 1000 runner
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER runner
WORKDIR /workspace
