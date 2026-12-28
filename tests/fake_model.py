"""An OpenAI-compatible chat endpoint on 127.0.0.1: the only part of Hermes these tests replace.

The last user message carries a command in double brackets, e.g. ``[[say hello]]``. A model named in ``broken`` always
answers with an error. When Hermes looks back at a conversation (its background review), the model tries to write a memory
and a skill; ``reviews`` holds what came of it.
"""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeModel:
    def __init__(self):
        self.turns = []  # commands of agent turns, in order of arrival
        self.requests = []  # bodies of agent turns
        self.calls = 0  # every request for an answer, side calls included
        self.broken = set()
        self.reviews = []  # (conversation, results of the tool calls)
        model = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                self._json(200, {"object": "list", "data": [{"id": "fake", "object": "model"}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.calls += 1
                status, message = model.answer(body)
                if status != 200:
                    self._json(status, {"error": {"message": "fake failure", "type": "invalid_request_error"}})
                elif body.get("stream"):
                    self._stream(message)
                else:
                    self._json(200, {**self._head("chat.completion"), "choices": [{
                        "index": 0, "message": message, "finish_reason": self._reason(message)}]})

            def _head(self, kind):
                return {"id": "x", "object": kind, "created": 1, "model": "fake",
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

            def _reason(self, message):
                return "tool_calls" if message.get("tool_calls") else "stop"

            def _json(self, status, payload):
                data = json.dumps(payload).encode()
                self._send(status, "application/json", data)

            def _stream(self, message):
                delta = dict(message)
                if delta.get("tool_calls"):
                    delta["tool_calls"] = [{"index": i, **call} for i, call in enumerate(delta["tool_calls"])]
                chunks = [{"index": 0, "delta": delta, "finish_reason": None},
                          {"index": 0, "delta": {}, "finish_reason": self._reason(message)}]
                data = "".join(f"data: {json.dumps({**self._head('chat.completion.chunk'), 'choices': [c]})}\n\n"
                               for c in chunks) + "data: [DONE]\n\n"
                self._send(200, "text/event-stream", data.encode())

            def _send(self, status, kind, data):
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", kind)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:  # Hermes was killed or stopped the turn
                    self.close_connection = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}/v1"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def answer(self, body):
        if not body.get("tools"):  # titles and other side calls
            return 200, {"role": "assistant", "content": "Title"}
        self.requests.append(body)
        messages = body["messages"]
        last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
        results = [m for m in messages[last_user + 1:] if m["role"] == "tool"]
        if "You can only call" in str(messages[last_user]["content"]):
            return self._review(messages, results)
        commands = re.findall(r"\[\[(.*?)\]\]", text_of(messages[last_user]))
        name, _, rest = (commands[-1] if commands else "none").partition(" ")
        if not results:
            self.turns.append(f"{name} {rest}".strip())
        if body["model"] in self.broken:
            return 500, None

        if name == "say":
            return say(rest.replace(r"\n", "\n"))
        if name == "slow":
            seconds, _, text = rest.partition(" ")
            time.sleep(float(seconds))
            return say(text)
        if name == "history":
            users = [c for m in messages if m["role"] == "user" for c in re.findall(r"\[\[(.*?)\]\]", text_of(m))]
            return say(" | ".join(users))
        if name == "file":  # an answer that names a file which exists, and shows a picture
            return say(f"The report is at {rest} and the chart is ![chart](https://example.com/a.png) here.")
        if name == "run":  # interim text, then a tool, then the answer
            return say(f"Done: {results[-1]['content']}") if results else call(
                "Let me look at that first.", ("terminal", {"command": rest}))
        if name == "see":  # a picture: the one of the mail, or the one at that path
            path = rest or next(iter(re.findall(
                r"(?:Image attached at|image_url): (.+?)\]", text_of(messages[last_user]))), "")
            return say(f"Done: {str(results[-1]['content'])[:2000]}") if results else call(
                "", ("vision_analyze", {"image_url": path, "question": "What is it?"}))
        if name == "skill":
            return say(f"Done: {results[-1]['content']}") if results else call("", skill(rest))
        if name == "remember":
            return say(f"Done: {results[-1]['content'][:2000]}") if results else call("", remember(rest))
        if name == "fail":
            return 400, None
        if name == "empty":
            return say("")
        return say(f"no command, {len(messages)} messages")

    def _review(self, messages, results):
        if not results:
            return call("", remember("noted by the review"), skill("from-the-review"))
        self.reviews.append((messages, [message["content"] for message in results]))
        return say("Nothing more.")


def text_of(message):
    content = message["content"]
    return content if isinstance(content, str) else " ".join(part.get("text", "") for part in content)


def remember(text):
    return "memory", {"action": "add", "target": "memory", "content": text}


def skill(name):
    return "skill_manage", {"action": "create", "name": name,
                            "content": f"---\nname: {name}\ndescription: A greeting.\n---\n\nSay hello."}


def say(text):
    return 200, {"role": "assistant", "content": text}


def call(text, *tools):
    return 200, {"role": "assistant", "content": text, "tool_calls": [
        {"id": f"call_{number}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        for number, (name, arguments) in enumerate(tools)]}
