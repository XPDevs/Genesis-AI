#!/usr/bin/env python3
"""Local bridge between Genesis-AI and Genesis-WordGen.

Genesis-AI is a static site: its chat engine runs in the browser, so it cannot
import a Python package. Genesis-WordGen (https://github.com/XPDevs/Genesis-WordGen)
is a Python engine. This script is the small HTTP server in between, so the
"Genesis-WordGen" entry in Genesis-AI's custom model loader has something to
talk to.

Endpoints (all responses are JSON):

    GET  /health                 is the engine alive, and what does it count?
    POST /chat                   {"message": "...", "session": "..."} -> one turn
    POST /reset                  {"session": "..."} -> forget that dialogue state
    POST /model                  raw .gwm bytes -> load that portable model file

Loading a .gwm upload is how the "Genesis-WordGen" tab of the custom model
loader uses a model file the user built with build_model.py: the bundle carries
its own word list, knowledge records, vocabulary and counted cells, and this
process opens it with Genesis-WordGen's own loader.

Usage, from a Genesis-AI checkout next to a Genesis-WordGen checkout:

    python3 tools/wordgen_bridge.py --wordgen ../Genesis-WordGen

Then open Genesis-AI, choose Settings -> Model -> Upload Custom..., pick the
Genesis-WordGen tab and connect to http://127.0.0.1:8765.

Only the standard library is used, exactly like Genesis-WordGen itself.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import traceback
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 256 * 1024
# A portable model is a ZIP of counts; the experimental bundle is about 74 MiB.
MAX_MODEL_BYTES = 1024 * 1024 * 1024
UPLOAD_CHUNK = 1024 * 1024


class BridgeError(Exception):
    """An error the client should see, with a status code."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _capabilities(engine: Any) -> dict[str, Any]:
    """A small, stable summary of what the engine counts."""
    try:
        capacity = engine.predictor.capacity()
    except Exception:  # a portable model may expose a different predictor
        capacity = {}
    stats = {}
    try:
        stats = engine.predictor.stats()
    except Exception:
        pass
    return {
        "learned_units": capacity.get("learned_units"),
        "contexts": capacity.get("contexts"),
        "vocabulary": capacity.get("vocabulary"),
        "order": capacity.get("orders_counted"),
        "tokens": stats.get("tokens"),
        "cells": stats.get("counted_continuations"),
    }


class Model:
    """Loads Genesis-WordGen and keeps one engine per browser session.

    A session engine owns the dialogue state (focus topic, remembered facts,
    the question it asked), so two sessions do not see each other's turns.
    Engines are cheap to create once the count cache exists, but each holds
    its own counts, so only the most recent sessions are kept.
    """

    def __init__(self, home: Path, model_path: str | None, max_sessions: int = 8) -> None:
        self.home = home
        self.model_path = model_path
        self.bundle_path: Path | None = Path(model_path).expanduser().resolve() if model_path else None
        self.bundle_manifest: dict[str, Any] = {}
        self.max_sessions = max_sessions
        self._engines: OrderedDict[str, Any] = OrderedDict()
        self._lock = threading.Lock()
        self._turn_lock = threading.Lock()
        self._holder: Any = None  # keeps a portable model's buffers alive
        self.version = ""
        self.name = "Genesis-WordGen"
        self._load_package()
        started = time.perf_counter()
        probe = self.get("warmup")
        self.load_seconds = round(time.perf_counter() - started, 2)
        self.capacity = _capabilities(probe)

    def _load_package(self) -> None:
        if not (self.home / "wordgen" / "engine.py").exists():
            raise SystemExit(
                f"error: {self.home} does not look like a Genesis-WordGen checkout "
                "(wordgen/engine.py is missing). Pass --wordgen PATH."
            )
        sys.path.insert(0, str(self.home))
        try:
            import wordgen
            from wordgen.engine import Engine
        except Exception as exc:  # pragma: no cover - environment problem
            raise SystemExit(f"error: cannot import Genesis-WordGen from {self.home}: {exc}")
        self._Engine = Engine
        self.version = getattr(wordgen, "__version__", "")

    def _new_engine(self) -> Any:
        if self.bundle_path is not None:
            from wordgen.modelfile import load_engine

            engine, manifest, holder = load_engine(self.bundle_path)
            self._holder = holder
            self.bundle_manifest = manifest
            return engine
        return self._Engine()

    def load_bundle(self, path: Path) -> dict[str, Any]:
        """Switch every session to a portable .gwm model file.

        The bundle is validated before anything is replaced, so a damaged or
        unsupported file leaves the running model in place.
        """
        from wordgen.modelfile import ModelFileError, read_manifest

        try:
            manifest = read_manifest(path)
        except ModelFileError as exc:
            raise BridgeError(str(exc)) from exc
        previous = self.bundle_path
        with self._lock:
            self.bundle_path = path
            self.bundle_manifest = manifest
            self._engines.clear()
        if previous is not None and previous != path and previous.parent.name.startswith("genesis-gwm-upload-"):
            # The previous file came from this bridge's own upload folder.
            import shutil

            shutil.rmtree(previous.parent, ignore_errors=True)
        probe = self.get("warmup")
        self.capacity = _capabilities(probe)
        self.capacity["bundle_cells"] = int(manifest.get("cells") or 0)
        return self.health()

    def get(self, session: str) -> Any:
        with self._lock:
            engine = self._engines.get(session)
            if engine is not None:
                self._engines.move_to_end(session)
                return engine
            engine = self._new_engine()
            identity = getattr(engine.knowledge_base, "identity", {}) or {}
            if identity.get("name"):
                self.name = str(identity["name"])
            self._engines[session] = engine
            while len(self._engines) > self.max_sessions:
                self._engines.popitem(last=False)
            return engine

    def drop(self, session: str) -> bool:
        with self._lock:
            return self._engines.pop(session, None) is not None

    def count(self) -> int:
        with self._lock:
            return len(self._engines)

    def turn(self, message: str, session: str) -> dict[str, Any]:
        engine = self.get(session)
        # One turn at a time per bridge: a turn takes milliseconds, and the
        # engine mutates dialogue state and its session counts.
        with self._turn_lock:
            result = engine.process(message)
        prediction = result.prediction.to_dict() if result.prediction else {}
        trace = [step.to_dict() for step in result.reasoning_trace]
        return {
            "ok": True,
            "session": session,
            "response": result.response,
            "intent": result.intent.to_dict() if result.intent else None,
            "prediction": {
                "response_score": prediction.get("response_score"),
                "candidates": prediction.get("candidates", [])[:5],
                "generation": prediction.get("generation", {}),
            },
            "capacity": self.capacity,
            "trace": trace,
        }

    def health(self) -> dict[str, Any]:
        bundle = self.bundle_manifest or {}
        return {
            "ok": True,
            "engine": "Genesis-WordGen",
            "name": self.name,
            "version": self.version,
            "model": str(self.bundle_path) if self.bundle_path else "project data (data/ + grammar corpus)",
            "model_file": self.bundle_path.name if self.bundle_path else None,
            "model_manifest": {
                "format": bundle.get("format"),
                "created": bundle.get("created"),
                "engine": bundle.get("engine"),
                "cells": bundle.get("cells"),
                "contexts": bundle.get("contexts"),
                "tokens": bundle.get("tokens"),
                "vocabulary": bundle.get("vocabulary"),
                "order": bundle.get("order"),
            } if bundle else None,
            "capacity": self.capacity,
            "sessions": self.count(),
            "load_seconds": self.load_seconds,
        }


def make_handler(model: Model) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "GenesisWordGenBridge/1.0"
        protocol_version = "HTTP/1.1"

        # -- plumbing ---------------------------------------------------
        def _cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Model-Name")
            self.send_header("Access-Control-Max-Age", "600")

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY_BYTES:
                raise BridgeError("request body is too large", 413)
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise BridgeError("request body must be JSON")
            if not isinstance(data, dict):
                raise BridgeError("request body must be a JSON object")
            return data

        def _save_upload(self) -> Path:
            """Stream a raw .gwm body to a private temporary folder."""
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                raise BridgeError("an uploaded model must be sent with a Content-Length")
            if length > MAX_MODEL_BYTES:
                raise BridgeError("model file is too large", 413)
            name = os.path.basename(self.headers.get("X-Model-Name") or "uploaded.gwm")
            if not name.lower().endswith(".gwm"):
                raise BridgeError("a model file must be a .gwm bundle")
            folder = Path(tempfile.mkdtemp(prefix="genesis-gwm-upload-"))
            destination = folder / name
            remaining = length
            try:
                with destination.open("wb") as out:
                    while remaining > 0:
                        chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                        if not chunk:
                            raise BridgeError("the upload ended before the whole file arrived")
                        out.write(chunk)
                        remaining -= len(chunk)
            except Exception:
                import shutil

                shutil.rmtree(folder, ignore_errors=True)
                raise
            return destination

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write("[bridge] %s\n" % (fmt % args))

        # -- routes -----------------------------------------------------
        def do_OPTIONS(self) -> None:  # noqa: N802 (http.server naming)
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path in ("/", "/health"):
                self._send(200, model.health())
                return
            self._send(404, {"ok": False, "error": f"unknown path {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                if path == "/model":
                    uploaded = self._save_upload()
                    try:
                        health = model.load_bundle(uploaded)
                    except Exception:
                        import shutil

                        shutil.rmtree(uploaded.parent, ignore_errors=True)
                        raise
                    self._send(200, health)
                    return
                data = self._body()
                if path == "/chat":
                    message = str(data.get("message") or "").strip()
                    if not message:
                        raise BridgeError("message is required")
                    if len(message) > 4000:
                        raise BridgeError("message is too long")
                    session = str(data.get("session") or "default")[:120]
                    self._send(200, model.turn(message, session))
                    return
                if path == "/reset":
                    session = str(data.get("session") or "default")[:120]
                    self._send(200, {"ok": True, "session": session, "dropped": model.drop(session)})
                    return
                if path == "/health":
                    self._send(200, model.health())
                    return
                raise BridgeError(f"unknown path {path}", 404)
            except BridgeError as exc:
                self._send(exc.status, {"ok": False, "error": str(exc)})
            except Exception as exc:  # keep the bridge alive on engine errors
                traceback.print_exc()
                self._send(500, {"ok": False, "error": f"engine error: {exc}"})

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve Genesis-WordGen to Genesis-AI over HTTP (standard library only).",
    )
    parser.add_argument(
        "--wordgen",
        default=os.environ.get("WORDGEN_HOME", "../Genesis-WordGen"),
        help="path to a Genesis-WordGen checkout (default: $WORDGEN_HOME or ../Genesis-WordGen)",
    )
    parser.add_argument("--model", help="load a portable .gwm model bundle instead of data/")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port (default: {DEFAULT_PORT})")
    parser.add_argument("--max-sessions", type=int, default=8, help="dialogue sessions kept in memory")
    args = parser.parse_args(argv)

    home = Path(args.wordgen).expanduser().resolve()
    print(f"Loading Genesis-WordGen from {home} ...", flush=True)
    model = Model(home, args.model, max_sessions=max(1, args.max_sessions))
    print(
        f"{model.name} {model.version} ready: "
        f"{model.capacity.get('learned_units') or 0:,} counted cells "
        f"({model.capacity.get('contexts') or 0:,} contexts, order {model.capacity.get('order')}) "
        f"in {model.load_seconds}s",
        flush=True,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(model))
    server.daemon_threads = True
    print(f"Genesis-AI bridge listening on http://{args.host}:{args.port} (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
