"""Registration and boundaries shared by the frozen suites."""

from .catalog import PublicEnvironment
from .drivers import Driver
from .public import grade


def register():
    from .controlled import Ledger, Release
    from .drivers import DRIVERS
    from .environment import ENVIRONMENTS

    ENVIRONMENTS.update(ledger=Ledger, release=Release)
    ENVIRONMENTS["bfcl"] = PublicEnvironment
    DRIVERS["bfcl"] = Driver("multi")
    from .fault import Fault

    ENVIRONMENTS["fault"] = Fault
    from .project import Project

    ENVIRONMENTS["project"] = Project
    DRIVERS["project"] = Driver("project")


def prepare_suite(cfg, model, provider):
    register()
    if (
        model.id != "gpt-6.2-sol"
        or provider.api_protocol != "openai-responses"
        or cfg.window
    ):
        raise ValueError("Frozen experiments require Sol/Responses and native capacity")
    return {"bfcl": grade}


def check_frozen(cfg, path):
    import json

    from .bfcl import ROOT, digest

    manifest = json.loads((ROOT / "datasets/manifest.json").read_text("utf8"))
    for name, expected in manifest["files"].items():
        if digest((ROOT / name).read_bytes().replace(b"\r\n", b"\n")) != expected:
            raise ValueError("Frozen file changed: " + name)
    (original,) = (ROOT / "examples/evaluation").glob(cfg.suite + "_*.json")
    default = type(cfg).model_validate_json(original.read_text("utf8"))
    if cfg.experiment_id.startswith("study_"):
        # The Dev baseline may only run the separately locked variants.
        from .bfcl import fingerprint

        variants = ROOT / "examples/baseline"
        allowed = [
            type(cfg).model_validate_json(p.read_text("utf8"))
            for p in variants.glob("dev_*.json")
            if p.relative_to(ROOT).as_posix() in manifest["files"]
        ]

        def identity(exp):
            return fingerprint(exp.model_dump(exclude={"output_dir", "mode"}))

        if cfg.split != "dev" or not any(
            identity(exp) == identity(cfg) for exp in allowed
        ):
            raise ValueError("Changed baseline plan")
        default = cfg
    # A run may select cases, repetitions and an output location. It may not
    # change tools, permissions, model metadata, scoring, or the split map.
    free = {
        "case_ids",
        "categories",
        "split",
        "repetitions",
        "output_dir",
        "dataset",
        "models_file",
        "on_error",
        "mode",
        "order",
    }
    if cfg.suite == "e2":
        if not cfg.catalog_size:
            raise ValueError("Catalog size required")
        free.add("catalog_size")
    if cfg.model_dump(exclude=free) != default.model_dump(exclude=free):
        raise ValueError("Changed frozen profile")
    for field in ("dataset", "models_file"):
        if (path.parent / getattr(cfg, field)).resolve() != (
            original.parent / getattr(default, field)
        ).resolve():
            raise ValueError("Expected pinned input")
