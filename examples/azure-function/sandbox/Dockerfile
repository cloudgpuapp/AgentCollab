# The test runner of this sandbox: Python for the tests, the .NET runtime for Microsoft's Data Factory expression
# engine (data-factory-testing-framework needs it), and the Bicep CLI for the deployment definition.
FROM mcr.microsoft.com/dotnet/runtime:10.0
ARG TARGETARCH
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/tests
# Bicep CLI v0.49.2, checked against the SHA-256 of the release asset: change the version and both sums together.
RUN case "${TARGETARCH:-amd64}" in \
      amd64) asset=bicep-linux-x64 sum=0ab9de90c2493f206f8281bae74f9ee2d5ed3605548dab1adf41fef185e1f7c5 ;; \
      arm64) asset=bicep-linux-arm64 sum=48d8f152bd78c8848a41a07ac2d12b573306d9329fc961a85354a98a95cc275e ;; \
      *) echo "no Bicep CLI for ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && curl -fsSL -o /usr/local/bin/bicep "https://github.com/Azure/bicep/releases/download/v0.49.2/${asset}" \
 && echo "${sum}  /usr/local/bin/bicep" | sha256sum -c - \
 && chmod 755 /usr/local/bin/bicep
ENV PATH=/opt/tests/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
WORKDIR /work
CMD ["sleep", "infinity"]
