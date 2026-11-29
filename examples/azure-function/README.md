# An Azure Function, tested in a sandbox

An HTTP-triggered Function (Python) that writes an order to Cosmos DB, a receipt to Blob Storage and a value to
Azure Cache for Redis. `compose.sandbox.yml` starts the function's container next to emulators of those three
services; `sandbox/test_orders.py` calls the function and checks all three.

```bash
agentcollab sandbox-try --repo examples/azure-function --service tests \
  --test "sh -c 'pip install -q --root-user-action=ignore -r sandbox/requirements.txt && python -m pytest -q -p no:cacheprovider sandbox'"
```

As a project in the hub, the same test command goes into the settings
(`agentcollab sandbox <workspace> --service tests --test "…" --required on --verify on`), and every task's
change is then started and tested like this by the author's worker and again by the reviewer's.

What this does not cover: the deployment itself (Bicep, `az containerapp`), identity and network rules, and
Azure Data Factory, which has no emulator. Those need a real dev subscription.
