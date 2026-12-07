import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Model:
    """A local wire fixture. Only real native clients read and expand the skills."""

    def __init__(self, entries):
        self.entries = entries
        self.observed = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def handler(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, payload, content_type):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def send_json(self, data):
                self.send(json.dumps(data).encode(), "application/json")

            def do_GET(self):
                self.send_json({"object": "list", "data": []})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                data = json.loads(raw)
                if "count_tokens" in self.path:
                    self.send_json({"input_tokens": 256})
                    return
                # Only inspect the input actually transmitted by the native client.
                context = json.dumps([data.get(key) for key in ("system", "instructions", "messages", "input")],
                                     ensure_ascii=False)
                catalog = [name for name, (description, _) in fixture.entries.items()
                           if name in context and description[:56] in context]
                bodies = [name for name, (_, body_line) in fixture.entries.items() if body_line in context]
                fixture.observed.append((catalog, bodies))
                print("Loopback request:", self.path, "catalog =", catalog, "full-body evidence =", bodies,
                      flush=True)
                marker = "PAPERSPINE_NATIVE_OK"
                if "responses" in self.path:
                    message = {"id": "msg_ci", "type": "message", "role": "assistant", "status": "completed",
                               "content": [{"type": "output_text", "text": marker, "annotations": []}]}
                    response = {"object": "response", "id": "resp_ci", "created_at": 1, "status": "completed",
                                "model": data.get("model", "fixture"), "output": [message],
                                "usage": {"input_tokens": 128, "output_tokens": 8, "total_tokens": 136}}
                    events = [
                        ("response.created", {"response": {**response, "status": "in_progress", "output": []}}),
                        ("response.output_item.added", {"output_index": 0, "item": {**message,"content":[]}}),
                        ("response.content_part.added", {"item_id":"msg_ci","output_index":0,"content_index":0,
                                                        "part":{"type":"output_text","text":"","annotations":[]}}),
                        ("response.output_text.delta", {"item_id":"msg_ci","output_index":0,"content_index":0,
                                                        "delta":marker}),
                        ("response.output_item.done", {"output_index": 0, "item": message}),
                        ("response.completed", {"response": response})]
                else:
                    response = {"id": "msg_ci", "type": "message", "role": "assistant",
                                "model": data.get("model", "fixture"), "content": [{"type":"text","text":marker}],
                                "stop_reason":"end_turn", "stop_sequence": None,
                                "usage":{"input_tokens":128,"output_tokens":8}}
                    events = [
                        ("message_start", {"message":{**response, "content":[], "stop_reason":None}}),
                        ("content_block_start", {"index":0,"content_block":{"type":"text","text":""}}),
                        ("content_block_delta", {"index":0,"delta":{"type":"text_delta","text":marker}}),
                        ("content_block_stop", {"index":0}),
                        ("message_delta", {"delta":{"stop_reason":"end_turn","stop_sequence":None},
                                           "usage":{"output_tokens":8}}),
                        ("message_stop", {})]
                if not data.get("stream"):
                    self.send_json(response)
                    return
                stream = ""
                for index, (kind, payload) in enumerate(events):
                    event = {"type": kind, **payload}
                    if "responses" in self.path:
                        event["sequence_number"] = index
                    stream += "event: " + kind + "\ndata: " + json.dumps(event) + "\n\n"
                self.send(stream.encode(), "text/event-stream")

        return Handler
