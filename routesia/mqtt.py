"""
routesia/mqtt.py - MQTT broker
"""

import asyncio
from dataclasses import dataclass
from enum import IntEnum
import inspect
import logging
import paho.mqtt.client as mqtt

from routesia.event import Event
from routesia.service import Provider


logger = logging.getLogger("mqtt")


@dataclass
class MQTTEvent(Event):
    topic: str
    payload: bytes = None


class MQTTState(IntEnum):
    STOPPED = 0
    CONNECTING = 1
    WAIT_CONNECT = 2
    BACKOFF = 3
    CONNECTED = 4


class MQTT(Provider):
    """
    Handles a connection to an MQTT broker.

    STOPPED -> start() -> CONNECTING
    CONNECTING -> connect() fails -> BACKOFF
    CONNECTING -> connect() succeeds -> WAIT_CONNECT
    WAIT_CONNECT -> on_connect(rc=0) -> CONNECTED
    WAIT_CONNECT -> on_connect(rc!=0) -> BACKOFF
    WAIT_CONNECT -> on_disconnect() -> BACKOFF
    WAIT_CONNECT -> timeout -> BACKOFF
    CONNECTED -> on_disconnect() -> CONNECTING
    BACKOFF -> delay elapses -> CONNECTING
    ANY -> stop() -> STOPPED
    """

    def __init__(
        self,
        host='localhost',
        port=1883,
        client=mqtt.Client,
        initial_backoff_delay=1,
        max_backoff_delay=60,
        loop_interval=1,
        connect_timeout=10,
    ):
        super().__init__()
        self.host = host
        self.port = port
        self.initial_backoff_delay = initial_backoff_delay
        self.max_backoff_delay = max_backoff_delay
        self.loop_interval = loop_interval
        self.connect_timeout = connect_timeout
        self.subscribers = {}
        self.loop = asyncio.get_running_loop()
        self.client = client()
        self.client.on_socket_open = self.on_socket_open
        self.client.on_socket_close = self.on_socket_close
        self.client.on_socket_register_write = self.on_socket_register_write
        self.client.on_socket_unregister_write = self.on_socket_unregister_write
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client_task: asyncio.Task | None = None
        self.state = MQTTState.STOPPED
        self.connected_event = asyncio.Event()
        self.consecutive_failure_count = 0
        self.messagequeue = asyncio.Queue()

    @property
    def backoff_delay(self):
        """
        Get the current backoff delay in seconds.
        """
        failures = max(self.consecutive_failure_count - 1, 0)
        return min(
            self.initial_backoff_delay * 2 ** failures, self.max_backoff_delay
        )

    async def wait_connect(self):
        """
        Wait for client to connect. If it is already connected, return immediately.
        """
        await self.connected_event.wait()

    def on_socket_open(self, client, userdata, sock):
        self.loop.add_reader(sock, self.handle_socket_read)

    def handle_socket_read(self):
        self.client.loop_read()

    def on_socket_close(self, client, userdata, sock):
        self.loop.remove_reader(sock)

    def on_socket_register_write(self, client, userdata, sock):
        self.loop.add_writer(sock, self.handle_write)

    def handle_write(self):
        self.client.loop_write()

    def on_socket_unregister_write(self, client, userdata, sock):
        self.loop.remove_writer(sock)

    def on_connect(self, client, obj, flags, rc):
        if self.state != MQTTState.WAIT_CONNECT:
            logger.warning("Ignoring CONNACK in state %s", self.state.name)
            return
        if rc:
            logger.warning("Connection refused by MQTT broker: %s", rc)
            self.consecutive_failure_count += 1
            self.state = MQTTState.BACKOFF
            return

        logger.info("Connected to MQTT broker")
        self.state = MQTTState.CONNECTED
        self.consecutive_failure_count = 0
        for topic in self.subscribers:
            self.client.subscribe(topic)
        self.connected_event.set()

    def on_disconnect(self, client, obj, rc):
        logger.info("Disconnected from MQTT broker")
        if self.state == MQTTState.CONNECTED:
            self.connected_event.clear()
            self.state = MQTTState.CONNECTING
        elif self.state == MQTTState.WAIT_CONNECT:
            self.consecutive_failure_count += 1
            self.state = MQTTState.BACKOFF

    def on_message(self, client, obj, message):
        logger.debug(f"Received {message.topic}")
        self.messagequeue.put_nowait(MQTTEvent(message.topic, message.payload))

    def subscribe(self, topic, callback):
        if topic in self.subscribers:
            self.subscribers[topic].append(callback)
        else:
            self.subscribers[topic] = [callback]
            if self.state == MQTTState.CONNECTED:
                self.client.subscribe(topic)

    def publish(self, topic, **kwargs):
        logger.debug(f"Publishing {topic}")
        return self.client.publish(topic, **kwargs)

    async def handle_message(self, message_event):
        try:
            for topic, callbacks in self.subscribers.items():
                if mqtt.topic_matches_sub(topic, message_event.topic):
                    for callback in callbacks:
                        await callback(message_event)
        except Exception:
            logger.exception("Exception in MQTT message event handler")

    async def start(self):
        """
        Start MQTT client.
        """
        if self.state != MQTTState.STOPPED:
            return
        self.state = MQTTState.CONNECTING
        self.connected_event.clear()
        self.client_task = self.loop.create_task(self.client_loop(), name="MQTT provider client task")

    async def stop(self):
        self.state = MQTTState.STOPPED
        self.connected_event.clear()
        if self.client_task:
            self.client_task.cancel()
            await self.client_task
            self.client_task = None

    async def client_loop(self):
        try:
            while True:
                if self.state == MQTTState.STOPPED:
                    return
                elif self.state == MQTTState.CONNECTING:
                    try:
                        self.client.connect(self.host, port=self.port)
                    except OSError as e:
                        logger.warning(
                            "Could not connect to MQTT broker %s:%s: %s",
                            self.host,
                            self.port,
                            e,
                        )
                        self.consecutive_failure_count += 1
                        self.state = MQTTState.BACKOFF
                    else:
                        self.state = MQTTState.WAIT_CONNECT
                elif self.state == MQTTState.BACKOFF:
                    await asyncio.sleep(self.backoff_delay)
                    self.state = MQTTState.CONNECTING
                elif self.state == MQTTState.CONNECTED:
                    ret = self.client.loop_misc()
                    if ret != mqtt.MQTT_ERR_SUCCESS:
                        logger.error(f"MQTT loop error: {mqtt.error_string(ret)}")
                    await asyncio.sleep(self.loop_interval)
                elif self.state == MQTTState.WAIT_CONNECT:
                    await asyncio.sleep(self.connect_timeout)
                    if self.state == MQTTState.WAIT_CONNECT:
                        logger.warning("Timed out waiting for CONNACK")
                        self.consecutive_failure_count += 1
                        self.state = MQTTState.BACKOFF
        except asyncio.CancelledError:
            pass

    async def main(self):
        try:
            while True:
                await self.handle_message(await self.messagequeue.get())
        except asyncio.CancelledError:
            pass
