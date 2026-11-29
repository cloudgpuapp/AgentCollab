"""Does this sandbox's Azure messaging side work? One round trip per service, through the official SDKs."""
import os
import sys
import threading
import time
import uuid


def check(name: str, round_trip, wait: float = 90) -> bool:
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


SERVICEBUS = os.environ["SERVICEBUS_CONNECTION_STRING"]
EVENTHUBS = os.environ["EVENTHUBS_CONNECTION_STRING"]


def queue() -> None:
    from azure.servicebus import ServiceBusClient, ServiceBusMessage
    mark = uuid.uuid4().hex
    with ServiceBusClient.from_connection_string(SERVICEBUS) as client:
        with client.get_queue_sender("orders") as sender:
            sender.send_messages(ServiceBusMessage(mark))
        with client.get_queue_receiver("orders", max_wait_time=20) as receiver:
            for message in receiver:
                receiver.complete_message(message)
                if str(message) == mark:
                    return
    raise ValueError("the message sent to the queue did not come back")


def topic() -> None:
    from azure.servicebus import ServiceBusClient, ServiceBusMessage
    mark = uuid.uuid4().hex
    with ServiceBusClient.from_connection_string(SERVICEBUS) as client:
        with client.get_topic_sender("events") as sender:
            sender.send_messages(ServiceBusMessage(mark, subject="order-created"))
        with client.get_subscription_receiver("events", "audit", max_wait_time=20) as receiver:
            for message in receiver:
                receiver.complete_message(message)
                if str(message) == mark:
                    return
    raise ValueError("the message published to the topic did not reach its subscription")


def hub() -> None:
    from azure.eventhub import EventData, EventHubConsumerClient, EventHubProducerClient
    mark = uuid.uuid4().hex
    with EventHubProducerClient.from_connection_string(EVENTHUBS, eventhub_name="orders") as producer:
        batch = producer.create_batch()
        batch.add(EventData(mark))
        producer.send_batch(batch)
    arrived = threading.Event()
    consumer = EventHubConsumerClient.from_connection_string(EVENTHUBS, consumer_group="audit", eventhub_name="orders")

    def on_event(_partition, event) -> None:
        if event is not None and event.body_as_str() == mark:
            arrived.set()
    reader = threading.Thread(target=consumer.receive, daemon=True,
                              kwargs={"on_event": on_event, "starting_position": "-1"})   # -1: from the first event
    reader.start()
    came = arrived.wait(45)
    consumer.close()
    reader.join(15)
    if not came:
        raise ValueError("the event sent to the hub was not received")


if __name__ == "__main__":
    results = [check("Service Bus queue: send, receive", queue, wait=180),
               check("Service Bus topic: publish, receive on a subscription", topic),
               check("Event Hubs: send, receive in a consumer group", hub, wait=180)]
    sys.exit(0 if all(results) else 1)
