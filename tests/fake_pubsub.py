"""A Pub/Sub subscription on 127.0.0.1, spoken to by the real client library.

Set ``PUBSUB_EMULATOR_HOST`` to ``FakePubSub().host`` and the library connects here, without credentials. ``publish()``
rings the bell, ``fail(code)`` refuses streams until ``heal()``, ``drop()`` breaks the open ones.
"""

import queue
import threading
from concurrent.futures import ThreadPoolExecutor

import grpc
from google.pubsub_v1 import types


class FakePubSub:
    def __init__(self, topic: str = "projects/example-project/topics/mail"):
        self.topic = topic
        self.acked: list[str] = []
        self.beats = 0  # requests after the first one of a stream
        self.opened = 0  # streams so far
        self.most_open = 0
        self._streams: set[queue.Queue] = set()
        self._refuse_with: grpc.StatusCode | None = None
        self._count = 0
        self._lock = threading.Lock()
        self._server = grpc.server(ThreadPoolExecutor(20))
        self._server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("google.pubsub.v1.Subscriber", {
            "StreamingPull": grpc.stream_stream_rpc_method_handler(
                self._pull, types.StreamingPullRequest.deserialize, types.StreamingPullResponse.serialize),
            "GetSubscription": grpc.unary_unary_rpc_method_handler(
                self._get, types.GetSubscriptionRequest.deserialize, types.Subscription.serialize),
        }),))
        self.host = f"127.0.0.1:{self._server.add_insecure_port('127.0.0.1:0')}"
        self._server.start()

    @property
    def open(self) -> int:
        return len(self._streams)

    def publish(self, data: bytes = b"{}") -> str:
        self._count += 1
        ack_id = f"ack-{self._count}"
        for stream in list(self._streams):
            stream.put((ack_id, data))
        return ack_id

    def fail(self, code: grpc.StatusCode) -> None:
        self._refuse_with = code
        self.drop()

    def heal(self) -> None:
        self._refuse_with = None

    def drop(self) -> None:
        for stream in list(self._streams):
            stream.put(None)

    def close(self) -> None:
        self.drop()
        self._server.stop(grace=0).wait()

    def _refused(self, context) -> None:
        if self._refuse_with:
            context.abort(self._refuse_with, "secret detail")

    def _pull(self, requests, context):
        with self._lock:
            self.opened += 1
        self._refused(context)
        assert next(requests).subscription
        threading.Thread(target=self._take_acks, args=(requests,), daemon=True).start()
        stream: queue.Queue = queue.Queue()
        with self._lock:
            self._streams.add(stream)
            self.most_open = max(self.most_open, len(self._streams))
        context.add_callback(lambda: stream.put(None))
        try:
            while item := stream.get():
                ack_id, data = item
                yield types.StreamingPullResponse(received_messages=[types.ReceivedMessage(
                    ack_id=ack_id, message=types.PubsubMessage(data=data, message_id=ack_id))])
            self._refused(context)
            if context.is_active():
                context.abort(grpc.StatusCode.UNAVAILABLE, "secret detail")
        finally:
            with self._lock:
                self._streams.discard(stream)

    def _take_acks(self, requests) -> None:
        try:
            for request in requests:
                self.acked += request.ack_ids
                self.beats += 1
        except Exception:  # the stream is over
            pass

    def _get(self, request, context):
        self._refused(context)
        return types.Subscription(name=request.subscription, topic=self.topic)
