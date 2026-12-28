"""A Pub/Sub subscription behind the same server as the fake Gmail, as REST.

``publish()`` rings the bell, ``fail(status)`` refuses calls until ``heal()``, ``drop()`` breaks the pulls that wait.
Like Google it hands a message out again when nobody acknowledged it in time.
"""

import threading
import time


class FakePubSub:
    def __init__(self, google, topic: str = "projects/example-project/topics/mail", *, hold: float = 60,
                 lease: float = 1):
        self.topic, self.hold, self.lease = topic, hold, lease
        self.consume = True
        self.viewer = True  # whether this sign-in may look at the settings of the subscription
        self.acked: list[str] = []
        self.pulls = 0  # every pull so far
        self.waited = 0  # those that were willing to wait
        self.open = self.most_open = 0  # pulls that wait right now
        self._messages: dict[str, list] = {}  # ack id: [data, when it may be handed out]
        self._dropped = 0
        self._refuse_with: tuple[int, str] | None = None
        self._count = 0
        self._changed = threading.Condition()
        google.pubsub = self

    def publish(self, data: str = "e30=") -> str:
        with self._changed:
            self._count += 1
            ack_id = f"ack-{self._count}"
            self._messages[ack_id] = [data, 0.0]
            self._changed.notify_all()
        return ack_id

    def fail(self, status: int, reason: str = "") -> None:
        self._refuse_with = status, reason
        self.drop()

    def heal(self) -> None:
        self._refuse_with = None

    def drop(self) -> None:
        with self._changed:
            self._dropped += 1
            self._changed.notify_all()

    def answer(self, method: str, path: str, body: dict, gone) -> dict | None:
        """None: hang up."""
        from fake_gmail import _Refused
        _, _, verb = path.rpartition("/")[2].partition(":")
        if verb == "pull":
            self.pulls += 1
        if self._refuse_with:
            raise _Refused(*self._refuse_with)
        if method == "GET" and not verb:
            if not self.viewer:
                raise _Refused(403, "PERMISSION_DENIED")
            return {"name": path.removeprefix("/v1/"), "topic": self.topic}
        if verb == "testIamPermissions":
            assert method == "POST" and body == {"permissions": ["pubsub.subscriptions.consume"]}
            return body if self.consume else {}
        if not self.consume:
            raise _Refused(403, "PERMISSION_DENIED")
        if verb == "acknowledge":
            with self._changed:
                self.acked += body["ackIds"]
                for ack_id in body["ackIds"]:
                    self._messages.pop(ack_id, None)
            return {}
        assert verb == "pull" and body["maxMessages"] > 0
        with self._changed:
            if body.get("returnImmediately"):
                return self._due()
            self.waited += 1
            self.open += 1
            self.most_open = max(self.most_open, self.open)
            dropped, end = self._dropped, time.monotonic() + self.hold
            try:
                while not gone() and time.monotonic() < end:
                    if self._dropped != dropped:
                        return None
                    if found := self._due():
                        return found
                    self._changed.wait(0.05)
                return {}
            finally:
                self.open -= 1

    def _due(self) -> dict:
        now, found = time.monotonic(), []
        for ack_id, message in self._messages.items():
            if message[1] <= now:
                message[1] = now + self.lease
                found.append({"ackId": ack_id, "message": {"data": message[0], "messageId": ack_id}})
        return {"receivedMessages": found} if found else {}


def service_key():
    """One disposable service account and the public key with which fake Pub/Sub checks it."""
    import json

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return json.dumps({"type": "service_account", "private_key": pem, "private_key_id": "test-key-id",
                       "client_email": "bell@example.iam.gserviceaccount.com", "token_uri": "https://trap.invalid/token"},
                      separators=(",", ":")), key.public_key()
