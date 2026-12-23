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
  --error-on METHOD  answer METHOD with a JSON-RPC error
  --no-diagnostics   never publish diagnostics
  --recode-uris      publish one warning per opened file, with the URI encoded
                     differently from the client: lowercase hex, "#" left as is
  --load-seconds N   act like csharp-ls loading a solution for N seconds: report
                     it through $/progress, meanwhile ignore didOpen and answer
                     queries with empty results
  --load-on-demand   start loading at the first request, not at "initialized"
  --no-project       act like csharp-ls in a directory without a project
  --exit-on-load     exit at the first request; with --no-project, log the
                     missing project first, like csharp-ls 0.28
  --hover-text T     answer hover with T
  --log FILE         append this process's pid to FILE on startup
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from urllib.parse import quote, unquote

parser = argparse.ArgumentParser()
parser.add_argument("--die-on")
parser.add_argument("--hang-on")
parser.add_argument("--error-on")
parser.add_argument("--no-diagnostics", action="store_true")
parser.add_argument("--recode-uris", action="store_true")
parser.add_argument("--load-seconds", type=float)
parser.add_argument("--load-on-demand", action="store_true")
parser.add_argument("--no-project", action="store_true")
parser.add_argument("--exit-on-load", action="store_true")
parser.add_argument("--hover-text")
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


send_lock = threading.Lock()


def send(obj):
    body = json.dumps(obj).encode("utf-8")
    with send_lock:
        sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        sys.stdout.buffer.flush()


load_state = "loaded" if opts.load_seconds is None else "not started"


def progress(kind, message):
    send({"jsonrpc": "2.0", "method": "$/progress",
          "params": {"token": "load", "value": {"kind": kind, "message": message}}})


def start_loading():
    global load_state
    load_state = "loading"

    def finish():
        global load_state
        load_state = "loaded"
        progress("end", "done")

    progress("begin", "project 1/3")
    timer = threading.Timer(opts.load_seconds, finish)
    timer.daemon = True
    timer.start()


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
    if method == opts.error_on:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "mock failure"}})
        continue
    if method == "initialize":
        root_uri = params.get("rootUri", "")
        result = {"capabilities": {}}
        if opts.load_seconds is not None or opts.no_project or opts.exit_on_load:
            result["serverInfo"] = {"name": "csharp-ls"}
        send({"jsonrpc": "2.0", "id": mid, "result": result})
        continue
    if load_state == "not started" and (
            mid is not None if opts.load_on_demand else method == "initialized"):
        start_loading()
    if load_state != "loaded" and method not in ("shutdown", "exit"):
        if mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "result": None})
        continue
    if opts.no_project and (mid is not None if opts.exit_on_load else method == "initialized"):
        send({"jsonrpc": "2.0", "method": "window/logMessage", "params": {
            "type": 3, "message": "csharp-ls: no or .csproj/.fsproj or sln files found on /x"}})
    if opts.exit_on_load and mid is not None:
        os._exit(134)
    if method == "textDocument/didOpen":
        td = params["textDocument"]
        docs[td["uri"]] = td["text"]
        diag_uri, diags = td["uri"], []
        if opts.recode_uris:
            diag_uri = recode(diag_uri)
            diags = [{"range": {"start": {"line": 0, "character": 0}},
                      "severity": 2, "message": "mock warning"}]
        if not opts.no_diagnostics:
            send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                  "params": {"uri": diag_uri, "diagnostics": diags}})
    elif method == "textDocument/didClose":
        docs.pop(params["textDocument"]["uri"], None)
    elif method == "textDocument/hover":
        text = docs.get(params["textDocument"]["uri"])
        first = text.splitlines()[0] if text else "<not open>"
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"contents": {"kind": "plaintext", "value": opts.hover_text or f"first line: {first}"}}})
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
