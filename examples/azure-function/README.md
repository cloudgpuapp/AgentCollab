# An Azure project, tested in a sandbox

One small order system, the way an agent would work on it: the app, the pipeline that feeds it and the definition
that deploys it sit in one repository, and one sandbox run checks all three.

| Part | Files | What the sandbox run checks | With what |
|---|---|---|---|
| **Azure Function** (Python, HTTP): writes an order to Cosmos DB, a receipt to Blob Storage, a value to Redis | `function_app.py`, `Dockerfile` | The built container is called over HTTP; each of the three services is then read back | Cosmos DB emulator, Azurite, Redis |
| **Data Factory pipeline**: every order file dropped for a day goes to the order API | `adf/` | The definition is evaluated activity by activity (order, folders, the request body), and a whole run is played against the sandbox: the files are listed and read in Blob Storage and the request the pipeline built is sent to the Function | Microsoft's [data-factory-testing-framework](https://github.com/microsoft/data-factory-testing-framework), Azurite, the Function's container |
| **Container App definition**: the Function's image as a Functions container app | `infra/main.bicep` | It compiles without a warning against Azure's resource schemas; its port, probe paths and settings are the ones the container in the sandbox answered on and was given; credentials come from Key Vault by reference | Bicep CLI, the Function's container |

```bash
agentcollab sandbox-try --repo examples/azure-function --service tests --up-timeout 900 \
  --test "python -m pytest -q -p no:cacheprovider sandbox"
```

The first run builds two images (the Function app, and the test runner in `sandbox/Dockerfile`: Python, the .NET
runtime the Data Factory expression engine needs, the Bicep CLI) and pulls the emulators, so give it a few minutes.
The run starts only when Cosmos DB, Blob Storage, Redis and the Function app all answer: the test runner's
healthcheck (`sandbox/ready.py`) asks them, and `docker compose up --wait` waits for it.

As a project in the hub, the same command goes into the settings
(`agentcollab sandbox <workspace> --service tests --test "…" --up-timeout 900 --required on --verify on`). Every
task's change is then started and tested like this by the author's worker, and again by the reviewer's, before it
can merge.

## Why the pipeline test is built this way

Nothing emulates Azure Data Factory. The testing framework (open source from Microsoft, community-supported, no
SLA) does not run a pipeline either: it evaluates the definition (it supports the Data Factory expression
language) and tells the test which activity comes next and what its settings evaluate to. `sandbox/test_pipeline.py` uses that in two ways:

- **The definition alone.** Given two order files, the pipeline asks for `landing/orders/2026/11/29`, reads each
  file and posts `{"id", "customer", "total"}` to `<order API>/api/orders`. A file without an amount stops the run.
  Every dataset, linked service, parameter, variable and activity the definitions name must exist.
- **A whole run.** The test uploads order files to Azurite and then does each activity's work itself: Get Metadata
  becomes a blob listing, Lookup a blob download, the Web activity a real HTTP call to the Function. The orders
  must then be in Cosmos DB and the receipts in Blob Storage.

## What this run cannot tell you

| Not covered | Why | Where to check it |
|---|---|---|
| Linked services connecting (identity, firewall, integration runtime) | There is no Data Factory here, only its definitions | A debug run in a dev factory |
| How the real Lookup and Copy connectors read a file | The test reads the file itself | A debug run in a dev factory |
| The deployment going through (quota, permissions, network, the image being in the registry) | Compiling is not deploying | `az deployment group what-if`, then a deployment to a dev resource group |
| The revision becoming healthy in Container Apps | Same container, different platform | The deployment's own health checks |
| Access control: the example API has no authentication | Out of scope for the example | Keep `publicIngress` off, or put Microsoft Entra authentication in front before turning it on |

`infra/main.bicep` expects what already exists in the resource group: the Container Apps environment, a
user-assigned identity with `AcrPull` on the registry and `Key Vault Secrets User` on the vault, and the three
secrets named in the file.
