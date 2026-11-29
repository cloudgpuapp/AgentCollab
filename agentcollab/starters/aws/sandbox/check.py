"""Does this sandbox's AWS side work? One round trip per service, through boto3."""
import os
import sys
import time
import uuid


def check(name: str, round_trip, wait: float = 60) -> bool:
    """Run one round trip. A service may still be starting, so a failure is retried for a while before it counts."""
    deadline = time.monotonic() + wait
    while True:
        try:
            round_trip()
            print(f"PASS  {name}", flush=True)
            return True
        except Exception as exc:
            if time.monotonic() > deadline:
                print(f"FAIL  {name}: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
                return False
            time.sleep(3)


def same(got, want) -> None:
    if got != want:
        raise ValueError(f"got {got!r}, wanted {want!r}")


def client(service: str):
    import boto3
    from botocore.config import Config
    return boto3.client(service, endpoint_url=os.environ["AWS_ENDPOINT_URL"],
                        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}))


def s3() -> None:
    bucket = "b-" + uuid.uuid4().hex[:12]
    client("s3").create_bucket(Bucket=bucket)
    client("s3").put_object(Bucket=bucket, Key="hello.txt", Body=b"hello")
    same(client("s3").get_object(Bucket=bucket, Key="hello.txt")["Body"].read(), b"hello")


def sqs() -> None:
    url = client("sqs").create_queue(QueueName="q-" + uuid.uuid4().hex[:12])["QueueUrl"]
    client("sqs").send_message(QueueUrl=url, MessageBody="hello")
    got = client("sqs").receive_message(QueueUrl=url, WaitTimeSeconds=2).get("Messages", [])
    same([m["Body"] for m in got], ["hello"])


def dynamodb() -> None:
    table = "t-" + uuid.uuid4().hex[:12]
    db = client("dynamodb")
    db.create_table(TableName=table, BillingMode="PAY_PER_REQUEST",
                    KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                    AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
    db.put_item(TableName=table, Item={"id": {"S": "1"}, "total": {"N": "42"}})
    same(db.get_item(TableName=table, Key={"id": {"S": "1"}})["Item"]["total"]["N"], "42")


def secrets() -> None:
    name = "s-" + uuid.uuid4().hex[:12]
    client("secretsmanager").create_secret(Name=name, SecretString="hello")
    same(client("secretsmanager").get_secret_value(SecretId=name)["SecretString"], "hello")


if __name__ == "__main__":
    results = [check("S3: put, get", s3), check("SQS: send, receive", sqs),
               check("DynamoDB: put, get", dynamodb), check("Secrets Manager: create, read", secrets)]
    sys.exit(0 if all(results) else 1)
