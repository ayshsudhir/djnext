# The djnext website as a container (e.g. for Hugging Face Spaces, where Docker Spaces need a PRO plan). Local test:
#   docker build -t djnext . && docker run -p 7860:7860 djnext
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Spaces run as user 1000
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH PYTHONUNBUFFERED=1
WORKDIR /home/user/app

COPY --chown=user requirements-site.txt ./
RUN pip install --no-cache-dir --user -r requirements-site.txt

COPY --chown=user pyproject.toml README.md LICENSE ./
COPY --chown=user src ./src
RUN pip install --no-cache-dir --user --no-deps .

# the listening model (18 MB), fetched once while building
RUN python -c "from djnext.ingest import listen; listen.ensure_model()"

ENV DJNEXT_DATA=/home/user/app/data/site
EXPOSE 7860
CMD ["djnext", "site", "--host", "0.0.0.0", "--port", "7860"]
