# Sandboxes for your project

Ready-made starting points ship with AgentCollab. Copy one into your repository and it runs as it is:

```bash
agentcollab sandbox-try --init azure --repo .        # try it here, no hub needed
agentcollab sandbox <workspace> --init azure --repo . --required on --verify on   # and make it the project's rule
```

| Starter | Services |
|---|---|
| `app` | PostgreSQL, Redis, a mocked external HTTP API (WireMock) |
| `azure` | Blob, Queue and Table Storage (Azurite), Cosmos DB (Microsoft's emulator), Azure Cache for Redis |
| `azure-messaging` | Service Bus and Event Hubs (Microsoft's emulators). Needs `ACCEPT_EULA=Y` in the environment it is started from: the licence terms are listed at the top of its compose file, and accepting them is yours to do |
| `aws` | S3, SQS, DynamoDB, Secrets Manager (MiniStack) |
| `gcp` | Pub/Sub and Firestore (Google's emulators), Cloud Storage (fake-gcs-server) |

Each brings a `compose.sandbox.yml`, and `sandbox/check.py` with one round trip per service through the official
SDK. Add your own service to the compose file (`app: {build: .}`) and replace the check with your integration
tests. `examples/azure-function` is a complete example: a Function app tested against Cosmos DB, Blob Storage
and Redis, its Data Factory pipeline evaluated and played against the same sandbox, and its Container App
definition (Bicep) compiled and compared with the container that ran.

`candidates/` holds all-in-one emulators that are being evaluated under the same checks (see the `sandboxes`
workflow); they are not part of the starters.
