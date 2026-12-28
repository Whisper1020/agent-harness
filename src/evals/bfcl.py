"""Pinned BFCL data, inert call conversion and official multi-turn scoring."""

import ast
import hashlib
import importlib
import importlib.util
import inspect
import json
import keyword
import os
import sys
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = ROOT / "datasets/public/bfcl"
PIN = "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8"
CATEGORIES = {"base": (5, 15), "miss_param": (1, 4), "long_context": (4, 11)}
ALLOWED = {"VehicleControlAPI", "TradingBot", "MessageAPI", "TwitterAPI", "TicketAPI"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return digest(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    )


def checkout():
    return (
        Path(os.getenv("BFCL_ROOT", ROOT.parent / "bfcl-upstream")).resolve()
        / "berkeley-function-call-leaderboard/bfcl_eval"
    )


def verify():
    base = checkout()
    raw = (PUBLIC / "upstream.json").read_bytes().replace(b"\r\n", b"\n")
    if (
        digest(raw)
        != "bf91554b83dbaf56a69cd9ab2a72dd291993d5a897b7427c94863e0e3a4d0c25"
    ):
        raise ValueError("Changed upstream lock")
    lock = json.loads(raw)
    if lock["commit"] != PIN:
        raise ValueError("Unknown upstream")
    for name, expected in lock["files"].items():
        if digest((base / name).read_bytes().replace(b"\r\n", b"\n")) != expected:
            raise ValueError("BFCL file mismatch: " + name)
    return base


@lru_cache(maxsize=1)
def upstream():
    # Optional verified checkout, without adding the upstream repository to sys.path.
    base = verify()
    if "bfcl_eval" in sys.modules:
        raise RuntimeError("Use a fresh interpreter for the pinned BFCL source")
    spec = importlib.util.spec_from_file_location("bfcl_eval", base / "__init__.py")
    package = importlib.util.module_from_spec(spec)
    sys.modules["bfcl_eval"] = package
    spec.loader.exec_module(package)
    from bfcl_eval.constants.executable_backend_config import (
        CLASS_FILE_PATH_MAPPING,
        MULTI_TURN_FUNC_DOC_FILE_MAPPING,
    )
    from bfcl_eval.eval_checker.multi_turn_eval import (
        multi_turn_checker,
        multi_turn_utils,
    )

    docs = {}
    classes = {}
    for name in sorted(ALLOWED):
        module = importlib.import_module(CLASS_FILE_PATH_MAPPING[name])
        classes[name] = getattr(module, name)
        docs[name] = lines(
            base / "data/multi_turn_func_doc" / MULTI_TURN_FUNC_DOC_FILE_MAPPING[name]
        )
    return classes, docs, multi_turn_checker, multi_turn_utils


def lines(path):
    return [
        json.loads(line) for line in path.read_text("utf8").splitlines() if line.strip()
    ]


@lru_cache
def records(category, answers=False):
    upstream()
    if category not in CATEGORIES:
        raise ValueError("Unsupported category")
    root = checkout() / "data"
    rows = lines(
        (root / "possible_answer" if answers else root)
        / f"BFCL_v4_multi_turn_{category}.json"
    )
    result = {r["id"]: r for r in rows}
    if len(result) != len(rows):
        raise ValueError("Duplicate BFCL ID")
    return result


def entry(task, answers=False):
    key = task.rsplit("_", 1)[0].removeprefix("multi_turn_")
    return deepcopy(records(key, answers)[task])


def reference(task):
    return entry(task, True)["ground_truth"]


def docs(task):
    return [d for name in entry(task)["involved_classes"] for d in upstream()[1][name]]


def steps(task):
    messages = entry(task)["question"]
    if not all(
        len(t) == 1 and t[0]["role"] == "user" and t[0]["content"].strip()
        for t in messages
    ):
        raise ValueError("Unsupported turn")
    return [t[0]["content"] for t in messages]


def instances(task):
    config = entry(task)
    result = {}
    for name in config["involved_classes"]:
        obj = upstream()[0][name]()
        obj._load_scenario(
            config["initial_config"].get(name, {}), long_context="long_context" in task
        )
        result[name] = obj
    return result


def methods(task, objects):
    result = {}
    for doc in docs(task):
        name = doc["name"]
        found = [getattr(x, name) for x in objects.values() if hasattr(x, name)]
        if (
            len(found) != 1
            or name in result
            or name.startswith("_")
            or not name.isidentifier()
        ):
            raise ValueError("Ambiguous function")
        result[name] = found[0]
    return result


def parse_call(text, available):
    # Only pinned reference calls reach this parser. Never evaluate a model string.
    node = ast.parse(text.strip(), mode="eval").body
    if (
        not isinstance(node, ast.Call)
        or not isinstance(node.func, ast.Name)
        or node.func.id not in available
        or any(k.arg is None for k in node.keywords)
    ):
        raise ValueError("Not an allowed call")
    fn = available[node.func.id]
    args = inspect.signature(fn).bind(
        *(ast.literal_eval(a) for a in node.args),
        **{k.arg: ast.literal_eval(k.value) for k in node.keywords},
    )
    return node.func.id, dict(args.arguments)


def render(name, args, allowed):
    if (
        name not in allowed
        or not isinstance(args, dict)
        or not all(
            isinstance(k, str)
            and k.isidentifier()
            and not keyword.iskeyword(k)
            and not k.startswith("_")
            and k.isascii()
            for k in args
        )
    ):
        raise ValueError("Unrepresentable business call")
    # Canonical JSON round-trip excludes executable objects and non-finite values.
    data = json.loads(json.dumps(args, allow_nan=False))
    return name + "(" + ", ".join(f"{k}={v!r}" for k, v in data.items()) + ")"


def official(task, batches, *, terminated=False):
    """Score decoded, structured batches. Keep runner and both grading worlds separate."""
    truth = reference(task)
    if terminated or len(batches) != len(truth):
        return {"valid": False, "error_type": "multi_turn:force_terminated"}
    names = {d["name"] for d in docs(task)}
    try:
        decoded = [
            [[render(n, a, names) for n, a in batch] for batch in turn if batch]
            for turn in batches
        ]
    except ValueError:
        return {"valid": False, "error_type": "adapter:unrepresentable_call"}
    return check_decoded(task, decoded)


def check_decoded(task, decoded):
    # BFCL uses module globals for state and Python expressions for execution.
    # Validate even the pinned references before passing them to the checker.
    _, _, checker, utils = upstream()
    truth = reference(task)
    allowed = methods(task, instances(task))
    for turn in truth:
        for call in turn:
            parse_call(call, allowed)
    for turn in decoded:
        for batch in turn:
            for text in batch:
                node = ast.parse(text, mode="eval").body
                if (
                    not isinstance(node, ast.Call)
                    or not isinstance(node.func, ast.Name)
                    or node.func.id not in allowed
                    or node.args
                    or any(not k.arg for k in node.keywords)
                ):
                    raise ValueError("Unsafe decoded call")
                for k in node.keywords:
                    ast.literal_eval(k.value)
    prefix = "trial" + uuid4().hex
    try:
        return checker.multi_turn_checker(
            decoded, truth, entry(task), task.rsplit("_", 1)[0], prefix
        )
    finally:
        for name in list(vars(utils)):
            if name.startswith(prefix + "_"):
                delattr(utils, name)


def reference_batches(task):
    available = methods(task, instances(task))
    return [
        [[parse_call(t, available) for t in turn]] if turn else []
        for turn in reference(task)
    ]
