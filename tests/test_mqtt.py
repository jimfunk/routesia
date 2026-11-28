import asyncio

import pytest

from routesia.mqtt import MQTT, MQTTEvent, MQTTState


async def test_handler(mqtt, mqttbroker, service):
    events = []
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    async def handler(event):
        events.append(event)
        future.set_result(True)

    mqtt.subscribe("foo", handler)

    mqttbroker.publish("foobar", "baz")
    mqttbroker.publish("foo", "bar")

    await future
    assert len(events) == 1
    assert isinstance(events[0], MQTTEvent)
    assert events[0].topic == "foo"
    assert events[0].payload == "bar"


@pytest.fixture
def mqtt_with_dead_server(mqtt_client, mqtt_deps):
    # Set the server as dead at fixture resolution time before the provider starts
    # before the test body
    mqtt_client.server_alive = False
    return mqtt_client


async def test_connects_after_broker_becomes_available(
    mqtt, mqtt_with_dead_server, wait_until
):
    assert await wait_until(
        lambda: mqtt.state == MQTTState.BACKOFF
    ), "client did not enter backoff"

    mqtt_with_dead_server.server_alive = True

    assert await wait_until(
        lambda: mqtt.state == MQTTState.CONNECTED
    ), "client did not connect after the server came up"
    assert mqtt.consecutive_failure_count == 0


async def test_disconnect_enters_connecting(mqtt):
    await mqtt.wait_connect()

    mqtt.on_disconnect(mqtt.client, None, 0)

    assert mqtt.state == MQTTState.CONNECTING


@pytest.mark.parametrize(
    "failures,delay",
    [
        (1, 1),
        (2, 2),
        (3, 4),
        (6, 32),
        (7, 60),
        (20, 60),
    ],
)
async def test_backoff_delay(mqtt_client, failures, delay):
    mqtt = MQTT(client=lambda: mqtt_client)
    mqtt.consecutive_failure_count = failures
    assert mqtt.backoff_delay == delay


async def test_failed_connect_enters_backoff(
    mqtt, mqtt_with_dead_server, wait_until
):
    assert await wait_until(
        lambda: mqtt.state == MQTTState.BACKOFF
    ), "client did not enter backoff"
    assert mqtt.consecutive_failure_count > 0


async def test_refused_connack_enters_backoff(mqtt):
    await mqtt.wait_connect()
    mqtt.on_disconnect(mqtt.client, None, 0)
    mqtt.state = MQTTState.WAIT_CONNECT

    mqtt.on_connect(mqtt.client, None, {}, 5)

    assert mqtt.state == MQTTState.BACKOFF
    assert mqtt.consecutive_failure_count == 1
    assert not mqtt.connected_event.is_set()


async def test_connack_after_stop_is_ignored(mqtt):
    await mqtt.wait_connect()
    await mqtt.stop()

    mqtt.on_connect(mqtt.client, None, {}, 0)

    assert mqtt.state == MQTTState.STOPPED
    assert not mqtt.connected_event.is_set()


async def test_disconnect_waiting_for_connack_enters_backoff(mqtt):
    await mqtt.wait_connect()
    mqtt.state = MQTTState.WAIT_CONNECT

    mqtt.on_disconnect(mqtt.client, None, 0)

    assert mqtt.state == MQTTState.BACKOFF
    assert mqtt.consecutive_failure_count == 1


async def test_restart_clears_connected_event(mqtt):
    await mqtt.wait_connect()
    await mqtt.stop()
    assert not mqtt.connected_event.is_set()

    await mqtt.start()
    assert mqtt.state == MQTTState.CONNECTING
    assert not mqtt.connected_event.is_set()

    task = mqtt.client_task
    await mqtt.start()
    assert mqtt.client_task is task
