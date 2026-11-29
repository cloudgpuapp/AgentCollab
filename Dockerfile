FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY agentcollab ./agentcollab
RUN pip install --no-cache-dir ".[postgres]"
ENV AGENTCOLLAB_DB=/data/agentcollab.db AGENTCOLLAB_FILES=/data/files AGENTCOLLAB_HOST=0.0.0.0 AGENTCOLLAB_PORT=8765
VOLUME /data
EXPOSE 8765
CMD ["agentcollab", "serve"]
