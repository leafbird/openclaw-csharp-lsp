#!/usr/bin/env python3
"""Minimal stdio LSP server used by tests/unit_test.py.

It needs no .NET SDK. It remembers the text of each open document and answers:
  - textDocument/hover      -> "first line: <first line of the text it holds>"
  - workspace/symbol        -> one symbol named after the query, located in the
                               workspace root it was initialized with
It publishes empty diagnostics on didOpen so lsp-query does not wait.
"""
import json
import sys

docs = {}
root_uri = ""


def read_msg():
    length = 0
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        k, v = line.decode("ascii").split(":", 1)
        if k.strip().lower() == "content-length":
            length = int(v.strip())
    return json.loads(sys.stdin.buffer.read(length).decode("utf-8"))


def send(obj):
    body = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    sys.stdout.buffer.flush()


while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    params = msg.get("params", {})
    mid = msg.get("id")
    if method == "initialize":
        root_uri = params.get("rootUri", "")
        send({"jsonrpc": "2.0", "id": mid, "result": {"capabilities": {}}})
    elif method == "textDocument/didOpen":
        td = params["textDocument"]
        docs[td["uri"]] = td["text"]
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": td["uri"], "diagnostics": []}})
    elif method == "textDocument/didClose":
        docs.pop(params["textDocument"]["uri"], None)
    elif method == "textDocument/hover":
        text = docs.get(params["textDocument"]["uri"])
        first = text.splitlines()[0] if text else "<not open>"
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"contents": {"kind": "plaintext", "value": f"first line: {first}"}}})
    elif method == "workspace/symbol":
        send({"jsonrpc": "2.0", "id": mid, "result": [{
            "name": params.get("query", ""), "kind": 5,
            "location": {"uri": root_uri + "/Found.cs",
                         "range": {"start": {"line": 0, "character": 0},
                                   "end": {"line": 0, "character": 1}}},
        }]})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": mid, "result": None})
    elif method == "exit":
        break
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "result": None})
