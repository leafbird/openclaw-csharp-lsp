#!/usr/bin/env python3
"""Minimal stdio LSP server used by tests/unit_test.py.

It needs no .NET SDK. It remembers the text of each open document and answers:
  - textDocument/hover      -> "first line: <first line of the text it holds>"
  - workspace/symbol        -> one symbol named after the query, located in the
                               workspace root it was initialized with
It publishes empty diagnostics on didOpen so lsp-query does not wait.

Options (passed through LSP_SERVER):
  --die-on METHOD    exit without answering when METHOD arrives
  --hang-on METHOD   never answer METHOD
  --recode-uris      publish one warning per opened file, with the URI encoded
                     differently from the client: lowercase hex, "#" left as is
  --log FILE         append this process's pid to FILE on startup
"""
import argparse
import json
import os
import re
import sys
import time
from urllib.parse import quote, unquote

parser = argparse.ArgumentParser()
parser.add_argument("--die-on")
parser.add_argument("--hang-on")
parser.add_argument("--recode-uris", action="store_true")
parser.add_argument("--log")
opts = parser.parse_args()

if opts.log:
    with open(opts.log, "a") as f:
        f.write(f"{os.getpid()}\n")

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


def recode(uri):
    encoded = quote(unquote(uri), safe="/:#")
    return re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), encoded)


while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    params = msg.get("params", {})
    mid = msg.get("id")
    if method == opts.die_on:
        sys.exit(3)
    if method == opts.hang_on:
        time.sleep(300)
    if method == "initialize":
        root_uri = params.get("rootUri", "")
        send({"jsonrpc": "2.0", "id": mid, "result": {"capabilities": {}}})
    elif method == "textDocument/didOpen":
        td = params["textDocument"]
        docs[td["uri"]] = td["text"]
        diag_uri, diags = td["uri"], []
        if opts.recode_uris:
            diag_uri = recode(diag_uri)
            diags = [{"range": {"start": {"line": 0, "character": 0}},
                      "severity": 2, "message": "mock warning"}]
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": diag_uri, "diagnostics": diags}})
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
