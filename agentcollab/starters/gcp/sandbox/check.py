"""Does this sandbox's Google Cloud side work? One round trip per service, through the official clients."""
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


PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "sandbox")


def storage() -> None:
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage as gcs
    client = gcs.Client(project=PROJECT, credentials=AnonymousCredentials())   # goes to STORAGE_EMULATOR_HOST
    bucket = client.create_bucket("b-" + uuid.uuid4().hex[:12])
    bucket.blob("hello.txt").upload_from_string("hello")
    same(bucket.blob("hello.txt").download_as_bytes(), b"hello")


def pubsub() -> None:
    from google.cloud import pubsub_v1
    publisher, subscriber = pubsub_v1.PublisherClient(), pubsub_v1.SubscriberClient()   # PUBSUB_EMULATOR_HOST
    topic = publisher.topic_path(PROJECT, "t-" + uuid.uuid4().hex[:12])
    subscription = subscriber.subscription_path(PROJECT, "s-" + uuid.uuid4().hex[:12])
    publisher.create_topic(name=topic)
    subscriber.create_subscription(name=subscription, topic=topic)
    publisher.publish(topic, b"hello").result(timeout=20)
    got = subscriber.pull(subscription=subscription, max_messages=1, timeout=20).received_messages
    same([m.message.data for m in got], [b"hello"])
    subscriber.acknowledge(subscription=subscription, ack_ids=[m.ack_id for m in got])


def firestore() -> None:
    from google.cloud import firestore as fs
    doc = fs.Client(project=PROJECT).collection("orders").document(uuid.uuid4().hex[:12])   # FIRESTORE_EMULATOR_HOST
    doc.set({"customer": "acme", "total": 42})
    same(doc.get().to_dict(), {"customer": "acme", "total": 42})


if __name__ == "__main__":
    results = [check("Cloud Storage: upload, download", storage), check("Pub/Sub: publish, pull", pubsub),
               check("Firestore: write, read", firestore)]
    sys.exit(0 if all(results) else 1)
