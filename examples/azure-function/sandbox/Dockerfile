# The test runner of this sandbox: Python for the tests, the .NET runtime for Microsoft's Data Factory expression
# engine (data-factory-testing-framework needs it), and the Bicep CLI for the deployment definition.
# Nothing is installed with a package manager: the build needs the two base images, GitHub and PyPI, nothing else.

# Bicep CLI v0.49.2. The build stops if the download is not byte for byte the release asset: change the version
# and both sums together.
FROM scratch AS bicep-amd64
ADD --chmod=755 --checksum=sha256:0ab9de90c2493f206f8281bae74f9ee2d5ed3605548dab1adf41fef185e1f7c5 \
    https://github.com/Azure/bicep/releases/download/v0.49.2/bicep-linux-x64 /bicep
FROM scratch AS bicep-arm64
ADD --chmod=755 --checksum=sha256:48d8f152bd78c8848a41a07ac2d12b573306d9329fc961a85354a98a95cc275e \
    https://github.com/Azure/bicep/releases/download/v0.49.2/bicep-linux-arm64 /bicep
FROM bicep-${TARGETARCH} AS bicep

FROM python:3.12-slim
COPY --from=mcr.microsoft.com/dotnet/runtime:10.0 /usr/share/dotnet /usr/share/dotnet
COPY --from=bicep /bicep /usr/local/bin/bicep
# .NET without the ICU libraries: culture-neutral formatting, which is what the tests want anyway
ENV DOTNET_ROOT=/usr/share/dotnet \
    DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 \
    PATH=/usr/share/dotnet:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
WORKDIR /work
CMD ["sleep", "infinity"]
