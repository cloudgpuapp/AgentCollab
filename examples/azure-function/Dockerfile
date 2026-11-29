# The Function app as a container: what runs in the sandbox is what you deploy (Functions, or Azure Container Apps).
FROM mcr.microsoft.com/azure-functions/python:4-python3.12
ENV AzureWebJobsScriptRoot=/home/site/wwwroot \
    AzureFunctionsJobHost__Logging__Console__IsEnabled=true \
    FUNCTIONS_WORKER_RUNTIME=python
COPY requirements.txt /
RUN pip install --no-cache-dir -r /requirements.txt
COPY function_app.py host.json /home/site/wwwroot/
