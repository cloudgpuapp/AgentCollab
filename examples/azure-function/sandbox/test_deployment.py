"""The deployment definition (infra/main.bicep), checked against what ran in this sandbox.

The Bicep CLI compiles the file against Azure's published resource schemas: a misspelt property, a wrong type or a
value out of range fails here. The other tests compare the definition with the container the sandbox just
exercised: the same port, probe paths that answer, the settings the code reads, credentials only by reference.

What this cannot tell: whether the deployment goes through (quota, permissions, network rules, the image being in
the registry) and whether the revision becomes healthy in Azure. `az deployment group what-if` against a real
subscription is the next step, in the release pipeline."""
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CREDENTIALS = {"COSMOS_KEY", "AZURE_STORAGE_CONNECTION_STRING", "AzureWebJobsStorage", "REDIS_URL"}


@pytest.fixture(scope="module")
def template() -> dict:
    built = subprocess.run(["bicep", "build", str(ROOT / "infra" / "main.bicep"), "--stdout"], capture_output=True,
                           text=True, timeout=300, check=False)
    assert built.returncode == 0 and not built.stderr.strip(), built.stderr      # no error, and no warning either
    return json.loads(built.stdout)


@pytest.fixture(scope="module")
def app(template) -> dict:
    resources = template["resources"]
    apps = [r for r in (resources.values() if isinstance(resources, dict) else resources)
            if r["type"] == "Microsoft.App/containerApps" and not r.get("existing")]
    assert len(apps) == 1, [r["type"] for r in apps]
    return apps[0]


def plain(template: dict, value):
    """A compiled value as written in the Bicep file when it only names a variable: [variables('port')] -> 80."""
    named = re.fullmatch(r"\[variables\('(\w+)'\)\]", value) if isinstance(value, str) else None
    return template["variables"][named.group(1)] if named else value


def container(app: dict) -> dict:
    (only,) = app["properties"]["template"]["containers"]
    return only


def test_it_is_a_functions_container_app_that_is_not_public_unless_asked(template, app):
    assert app["kind"] == "functionapp"
    ingress = app["properties"]["configuration"]["ingress"]
    assert ingress["allowInsecure"] is False
    assert ingress["external"] == "[parameters('publicIngress')]"
    assert template["parameters"]["publicIngress"]["defaultValue"] is False
    assert container(app)["image"] == "[parameters('image')]"
    assert "defaultValue" not in template["parameters"]["image"]     # a release names its image: no silent :latest


def test_the_port_and_the_probe_paths_are_the_ones_the_container_answered_on(template, app, api):
    port = plain(template, app["properties"]["configuration"]["ingress"]["targetPort"])
    assert port == (urlsplit(os.environ["FUNCTION_URL"]).port or 80)             # where these tests reached it
    probes = container(app)["probes"]
    assert {"Startup", "Liveness"} <= {probe["type"] for probe in probes}
    for probe in probes:
        assert plain(template, probe["httpGet"]["port"]) == port, probe
        assert api("GET", probe["httpGet"]["path"])[0] == 200, probe


def test_the_app_gets_the_settings_the_code_reads_and_every_one_was_exercised_here(app):
    reads = set(re.findall(r'os\.environ\["(\w+)"\]', (ROOT / "function_app.py").read_text()))
    reads.add("AzureWebJobsStorage")                                             # the Functions host needs it
    deployed = {setting["name"] for setting in container(app)["env"]}
    compose = yaml.safe_load((ROOT / "compose.sandbox.yml").read_text())
    exercised = set(compose["services"]["func"]["environment"])
    assert reads <= deployed, f"the code reads settings the container app does not get: {sorted(reads - deployed)}"
    assert deployed <= exercised, f"settings no sandbox run has seen: {sorted(deployed - exercised)}"


def test_credentials_come_from_key_vault_by_reference_never_as_values(template, app):
    secrets = {secret["name"]: secret for secret in app["properties"]["configuration"]["secrets"]}
    for name, secret in secrets.items():
        assert "value" not in secret and secret["keyVaultUrl"] and secret["identity"], name
    for setting in container(app)["env"]:
        if setting["name"] in CREDENTIALS:
            assert "value" not in setting and setting["secretRef"] in secrets, setting["name"]
    assert "listKeys" not in json.dumps(template)
    assert not [name for name, spec in template["parameters"].items() if spec["type"].lower().startswith("secure")]


def test_scaling_is_left_to_the_function_triggers_within_set_limits(template, app):
    scale = app["properties"]["template"]["scale"]
    assert "rules" not in scale                         # a Functions container app scales on its triggers itself
    assert (scale["minReplicas"], scale["maxReplicas"]) == ("[parameters('minReplicas')]",
                                                            "[parameters('maxReplicas')]")
    limits = template["parameters"]
    assert 0 <= limits["minReplicas"]["defaultValue"] <= limits["maxReplicas"]["defaultValue"]
