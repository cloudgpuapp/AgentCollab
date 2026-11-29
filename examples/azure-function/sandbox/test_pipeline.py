"""The Data Factory pipeline (adf/pipeline/import_orders.json), without a Data Factory.

Nothing emulates Azure Data Factory, so the pipeline is tested in two layers:

1. Microsoft's data-factory-testing-framework evaluates the definition: which activities run, in which order,
   with which evaluated settings (it supports the Data Factory expression language and needs a .NET runtime).
2. For a whole run, the test does each activity's work against the sandbox: it lists and reads the landing files
   in Blob Storage and sends the request the pipeline built to the Function app next door.

What this cannot tell: whether the linked services connect in Azure (identity, firewall, integration runtime) and
how the real connectors read a file. That takes a run in a real factory."""
import json
import os
import re
import uuid
from pathlib import Path

import pytest
from azure.cosmos import CosmosClient
from azure.storage.blob import BlobServiceClient
from data_factory_testing_framework import TestFramework, TestFrameworkType
from data_factory_testing_framework.exceptions import DataFactoryElementEvaluationError, ParameterNotFoundError
from data_factory_testing_framework.models import DataFactoryElement
from data_factory_testing_framework.state import DependencyCondition, PipelineRunState, RunParameter, RunParameterType

ADF = Path(__file__).resolve().parent.parent / "adf"


def location(reference: dict) -> str:
    """Where a dataset points once it has the parameters an activity passed: container/folder[/file]."""
    dataset = json.loads((ADF / "dataset" / f"{reference['referenceName']}.json").read_text())["properties"]
    state = PipelineRunState(parameters=[RunParameter(RunParameterType.Dataset, name, getattr(value, "result", value))
                                         for name, value in reference.get("parameters", {}).items()])
    place = dataset["typeProperties"]["location"]
    return "/".join([place["container"]] + [DataFactoryElement(place[part]["value"]).evaluate(state)
                                            for part in ("folderPath", "fileName") if part in place])


def play(day: str, api_url: str, list_files, read_file, send) -> list[tuple]:
    """Evaluate import_orders for a day; let the three functions do what Get Metadata, Lookup and the Web activity
    would do. Returns every activity that ran, in order, with what it was evaluated to."""
    factory = TestFramework(TestFrameworkType.DataFactory, root_folder_path=str(ADF))
    run = factory.evaluate_pipeline(factory.get_pipeline_by_name("import_orders"), [
        RunParameter(RunParameterType.Pipeline, "day", day),
        RunParameter(RunParameterType.Global, "order_api_url", api_url)])
    ran = []
    for activity in run:                       # the next activity is evaluated with the results set here
        settings = activity.type_properties
        if activity.type == "SetVariable":
            ran.append((activity.name, settings["value"].result))
        elif activity.type == "GetMetadata":
            where = location(settings["dataset"])
            names = list_files(where)
            activity.set_result(DependencyCondition.SUCCEEDED, {"childItems": [{"name": n, "type": "File"}
                                                                               for n in names]})
            ran.append((activity.name, where))
        elif activity.type == "Lookup":
            where = location(settings["dataset"])
            activity.set_result(DependencyCondition.SUCCEEDED, {"firstRow": read_file(where)})
            ran.append((activity.name, where))
        elif activity.type == "WebActivity":
            request = (settings["method"], settings["url"].result, settings["body"].result)
            status, _ = send(*request)
            activity.set_result(DependencyCondition.SUCCEEDED if status < 400 else DependencyCondition.FAILED)
            ran.append((activity.name, *request, status))
        else:
            raise AssertionError(f"this test does not know what a {activity.type} activity does: {activity.name}")
    return ran


# ---------------------------------------------------------------- the definition alone
def test_the_pipeline_reads_the_days_folder_and_sends_each_file_as_the_api_expects_it():
    files = {"a.json": {"order_id": "A-1001", "customer_code": "ACME", "amount": "42.50", "currency": "EUR"},
             "b.json": {"order_id": "A-1002", "customer_code": "Globex", "amount": "7"}}
    sent = []
    ran = play("2026-11-29T23:10:00Z", "https://orders.example",
               list_files=lambda where: sorted(files),
               read_file=lambda where: files[where.rsplit("/", 1)[1]],
               send=lambda *request: sent.append(request) or (201, ""))
    assert [step[0] for step in ran] == ["Set folder", "List order files", "Read order", "Store order", "Read order",
                                         "Store order"]
    assert ran[0][1] == "orders/2026/11/29"                                 # from the day, whatever its time part
    assert ran[1][1] == "landing/orders/2026/11/29" and ran[2][1] == "landing/orders/2026/11/29/a.json"
    assert sent == [("POST", "https://orders.example/api/orders", {"id": "A-1001", "customer": "acme", "total": 42.5}),
                    ("POST", "https://orders.example/api/orders", {"id": "A-1002", "customer": "globex", "total": 7})]


def test_a_day_without_files_sends_nothing():
    ran = play("2026-11-30", "https://orders.example", list_files=lambda where: [], read_file=None, send=None)
    assert [step[0] for step in ran] == ["Set folder", "List order files"]


def test_a_file_without_an_amount_stops_the_run_at_that_order():
    sent = []       # the expression engine refuses to read a property that is not there, as Data Factory does
    with pytest.raises((ParameterNotFoundError, DataFactoryElementEvaluationError), match="amount"):
        play("2026-11-29", "https://orders.example", list_files=lambda where: ["a.json"],
             read_file=lambda where: {"order_id": "A-1", "customer_code": "ACME"},
             send=lambda *request: sent.append(request) or (201, ""))
    assert sent == []


def definitions(kind: str) -> dict:
    return {path.stem: json.loads(path.read_text())["properties"] for path in sorted((ADF / kind).glob("*.json"))}


def every_object(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from every_object(value)
    elif isinstance(node, list):
        for value in node:
            yield from every_object(value)


def test_everything_the_definitions_refer_to_exists():
    """What Data Factory checks when you publish, checked here before anything is deployed."""
    datasets, services = definitions("dataset"), definitions("linkedService")
    global_parameters = {name for factory in definitions("factory").values() for name in factory["globalParameters"]}
    for name, pipeline in definitions("pipeline").items():
        objects, text = list(every_object(pipeline)), json.dumps(pipeline)
        activities = {o["name"] for o in objects if "typeProperties" in o}
        for reference in (o for o in objects if o.get("type") == "DatasetReference"):
            assert reference["referenceName"] in datasets, f"{name}: no dataset {reference['referenceName']}"
            declared = datasets[reference["referenceName"]].get("parameters", {})
            assert set(reference.get("parameters", {})) == set(declared), f"{name}: {reference['referenceName']}"
        assert {o["referenceName"] for o in objects if o.get("type") == "LinkedServiceReference"} <= set(services)
        assert {d["activity"] for o in objects for d in o.get("dependsOn", [])} <= activities, name
        assert set(re.findall(r"activity\('([^']+)'\)", text)) <= activities, name
        assert set(re.findall(r"variables\('(\w+)'\)", text)) <= set(pipeline.get("variables", {})), name
        assert set(re.findall(r"pipeline\(\)\.parameters\.(\w+)", text)) <= set(pipeline.get("parameters", {})), name
        assert set(re.findall(r"globalParameters\.(\w+)", text)) <= global_parameters, name
    for name, dataset in datasets.items():
        assert dataset["linkedServiceName"]["referenceName"] in services, name
        assert set(re.findall(r"dataset\(\)\.(\w+)", json.dumps(dataset))) <= set(dataset.get("parameters", {})), name


# ---------------------------------------------------------------- a whole run against the sandbox
def test_a_days_files_become_orders_through_the_function(api):
    storage = BlobServiceClient.from_connection_string(os.environ["AZURE_STORAGE_CONNECTION_STRING"])
    landing = storage.get_container_client("landing")
    if not landing.exists():
        landing.create_container()
    run = uuid.uuid4().hex[:8]
    for n, (customer, amount) in enumerate((("ACME", "42.50"), ("Globex", "7")), start=1):
        landing.upload_blob(f"orders/2026/11/29/{run}-{n}.json", overwrite=True, data=json.dumps(
            {"order_id": f"{run}-{n}", "customer_code": customer, "amount": amount, "currency": "EUR"}))

    def list_files(where: str) -> list[str]:        # what Get Metadata returns as childItems
        container, folder = where.split("/", 1)
        blobs = storage.get_container_client(container).list_blobs(name_starts_with=folder + "/")
        return sorted(blob.name.rsplit("/", 1)[1] for blob in blobs)

    def read_file(where: str) -> dict:              # what Lookup returns as firstRow
        container, blob = where.split("/", 1)
        return json.loads(storage.get_blob_client(container, blob).download_blob().readall())

    ran = play("2026-11-29", os.environ["FUNCTION_URL"], list_files, read_file, send=api)

    mine = [step for step in ran if step[0] == "Store order" and step[3]["id"].startswith(run)]
    assert [step[4] for step in mine] == [201, 201], mine            # the function accepted what the pipeline built
    cosmos = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"], enable_endpoint_discovery=False)
    orders = cosmos.get_database_client("shop").get_container_client("orders")
    assert orders.read_item(f"{run}-1", "acme")["total"] == 42.5
    assert orders.read_item(f"{run}-2", "globex")["total"] == 7
    receipt = storage.get_blob_client("receipts", f"{run}-2.json").download_blob().readall()
    assert json.loads(receipt) == {"id": f"{run}-2", "customer": "globex", "total": 7}
