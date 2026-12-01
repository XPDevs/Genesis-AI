"""Adapter that runs a Genesis-WordGen .gwm bundle inside Pyodide.

The Genesis-AI page loads this module into a Python runtime in the browser and
calls the functions below. The engine itself is the real Genesis-WordGen
package (js/wordgen/), so replies come from the same grammar, planning and
word-by-word generation the Python project uses.
"""

import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

_state = {"engine": None, "manifest": {}, "path": None, "holder": None, "load_seconds": 0.0}


def _capabilities(engine):
    try:
        capacity = engine.predictor.capacity()
    except Exception:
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


def health():
    engine = _state["engine"]
    manifest = _state["manifest"] or {}
    return {
        "ok": engine is not None,
        "engine": "Genesis-WordGen",
        "name": getattr(engine, "model_name", None) or _identity_name(engine) or "Genesis-SPT-7.0",
        "version": _version(),
        "model_file": os.path.basename(_state["path"]) if _state["path"] else None,
        "model_manifest": {
            "format": manifest.get("format"),
            "created": manifest.get("created"),
            "engine": manifest.get("engine"),
            "cells": manifest.get("cells"),
            "contexts": manifest.get("contexts"),
            "tokens": manifest.get("tokens"),
            "vocabulary": manifest.get("vocabulary"),
            "order": manifest.get("order"),
        } if manifest else None,
        "capacity": _capabilities(engine) if engine is not None else {},
        "load_seconds": round(_state["load_seconds"], 2),
    }


def _version():
    try:
        import wordgen

        return getattr(wordgen, "__version__", "")
    except Exception:
        return ""


def _identity_name(engine):
    try:
        identity = getattr(engine.knowledge_base, "identity", {}) or {}
        return identity.get("name")
    except Exception:
        return None


def load(path):
    """Open a portable model bundle and make it the active engine."""
    from wordgen.modelfile import ModelFileError, load_engine

    started = time.perf_counter()
    try:
        engine, manifest, holder = load_engine(path)
    except ModelFileError as exc:
        raise ValueError(str(exc))
    except Exception as exc:  # damaged archive, unexpected data, ...
        raise ValueError(f"not a readable model file: {exc}")
    _state.update(engine=engine, manifest=manifest, holder=holder, path=path,
                  load_seconds=time.perf_counter() - started)
    return json.dumps(health())


def reset():
    """Forget the dialogue state by reopening the same bundle."""
    if not _state["path"]:
        return False
    load(_state["path"])
    return True


def chat(message):
    """One engine turn, as JSON for the page."""
    engine = _state["engine"]
    if engine is None:
        raise RuntimeError("no model is loaded")
    text = str(message or "").strip()
    if not text:
        raise ValueError("message is empty")
    result = engine.process(text)
    prediction = result.prediction.to_dict() if result.prediction else {}
    trace = [
        {"stage": step.stage, "result": step.result}
        for step in result.reasoning_trace
    ]
    intent = result.intent.to_dict() if result.intent else None
    return json.dumps({
        "ok": True,
        "response": result.response,
        "intent": {"name": intent.get("name"), "confidence": intent.get("confidence")} if intent else None,
        "response_score": prediction.get("response_score"),
        "tokens": len((prediction.get("generation") or {}).get("steps") or []),
        "trace": trace,
        "capacity": _capabilities(engine),
    })
