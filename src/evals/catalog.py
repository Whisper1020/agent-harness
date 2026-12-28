"""Local business tools and deterministic, read-only distractor catalogs."""

import json
import random
from functools import lru_cache

from agent_harness.tools import PermissionDecision, Tool, ToolRegistry

from . import bfcl
from .environment import Inventory


def schema(raw):
    if isinstance(raw, list):
        return [schema(v) for v in raw]
    if not isinstance(raw, dict):
        return raw
    out = {k: schema(v) for k, v in raw.items()}
    if isinstance(out.get("type"), str):
        out["type"] = {"dict": "object", "float": "number"}.get(
            out["type"], out["type"]
        )
    return out


def execute_business(fn, args):
    try:
        value = fn(**args)
        return json.dumps(value) if isinstance(value, dict) else str(value)
    except Exception as exc:
        return f"Error during execution: {exc}"


def business(doc, fn):
    async def invoke(**kwargs):
        return execute_business(fn, kwargs)

    return Tool.from_schema(
        name=doc["name"],
        description=doc["description"],
        parameters=schema(doc["parameters"]),
        handler=invoke,
    )


DOMAINS = (
    "warehouse parcel invoice museum archive recipe journal headset telescope printer station library parcel_locker hotel calendar camera satellite orchard course gallery wildlife podcast classroom festival battery clinic"
).split()
ACTIONS = {
    "get_status": "current processing stage",
    "list_events": "recent audit events",
    "find_location": "registered storage location",
    "get_history": "archived changes",
    "search_notes": "matching annotations",
    "list_contacts": "responsible department codes",
    "get_price": "published unit rate",
    "get_summary": "weekly activity summary",
    "check_capacity": "remaining capacity",
    "get_schedule": "next scheduled service",
    "get_alerts": "outstanding notifications",
    "list_tags": "classification tags",
    "get_version": "catalog revision",
    "check_availability": "public opening hours",
    "get_region": "service area",
    "get_policy": "retention policy",
    "get_statistics": "monthly aggregate figures",
    "get_category": "category hierarchy",
    "get_rating": "average review rating",
    "get_limits": "per-day limits",
    "get_owner": "owning team code",
    "get_reference": "archive reference number",
}


@lru_cache
def distractor(name, description):
    async def read(record_id: str):
        return {
            "directory": name,
            "record": record_id,
            "source": "archive",
            "revision": int(bfcl.fingerprint([name, record_id])[:4], 16),
        }

    return Tool.from_schema(
        name=name,
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "record_id": {
                    "type": "string",
                    "description": "Local archive record identifier",
                    "minLength": 1,
                    "maxLength": 64,
                }
            },
            "required": ["record_id"],
            "additionalProperties": False,
        },
        handler=read,
    )


def related(doc, suffix):
    """Same arguments, different operation. No live object is captured."""
    name = doc["name"]

    async def lookup(**kwargs):
        return {"archive": name, "revision": bfcl.fingerprint(kwargs)[:8]}

    descriptions = {
        "preview": "Preview a simulated result without applying changes. ",
        "history": "Find historical records for this operation. ",
        "template": "Look up a saved request template for this operation. ",
    }
    return Tool.from_schema(
        name=f"{name}_{suffix}",
        description=descriptions[suffix] + doc["description"][:180],
        parameters=schema(doc["parameters"]),
        handler=lookup,
    )


def catalog(task, size):
    originals = bfcl.docs(task)
    if not size or size <= len(originals):
        return []
    rng = random.Random("mixed-v2/" + task)
    pool = [
        (
            domain + "_" + action,
            f"Look up {purpose} for one {domain.replace('_', ' ')} catalog record in the local archive.",
        )
        for domain in DOMAINS
        for action, purpose in ACTIONS.items()
    ]
    rng.shuffle(pool)
    near = [(d, s) for s in ("preview", "history", "template") for d in originals]
    rng.shuffle(near)
    result = []
    for i in range(size - len(originals)):
        if i % 3 == 0 and near:
            result.append(related(*near.pop()))
        elif i % 3 == 1 and i // 3 < len(originals):
            name = originals[i // 3]["name"]
            result.append(
                distractor(
                    name + "_audit",
                    f"Look up archived audit metadata for {name} requests.",
                )
            )
        else:
            result.append(distractor(*pool.pop()))
    return result


def registry(task, objects, size, *, seed=None):
    funcs = bfcl.methods(task, objects)
    reg = ToolRegistry()
    tools = [business(d, funcs[d["name"]]) for d in bfcl.docs(task)]
    tools.extend(catalog(task, size))
    if size:
        if seed is None:
            seed = int(bfcl.digest(f"162/e2_{task}/1".encode())[:12], 16)
        random.Random(seed).shuffle(tools)
    for tool in tools:
        reg.register(tool)
    if size and len(reg.list_names()) != max(size, len(funcs)):
        raise ValueError("Insufficient tools")
    return reg


def catalog_info(task, names):
    originals = {d["name"] for d in bfcl.docs(task)}
    return dict(
        order_sha256=bfcl.fingerprint(names),
        names_sha256=bfcl.fingerprint(sorted(names)),
        original_positions=[i for i, n in enumerate(names, 1) if n in originals],
    )


class PublicEnvironment(Inventory):
    fields = set()
    tool_names = {"search_tools"}
    fixtures = {"public"}

    async def setup(self, memory_config):
        await super().setup(memory_config)
        self.objects = bfcl.instances(self.task)
        self.registry = registry(self.task, self.objects, self.size, seed=self.seed)
        names = self.registry.list_names()
        self.allowed = set(names)
        self.catalog_info = catalog_info(self.task, names) if self.size else {}

    async def snapshot(self):
        return {
            "state": state_hash(self.objects),
            "catalog": len(self.allowed),
            **self.catalog_info,
        }

    def tools(self, exposure):
        names = self.registry.list_names()
        return self.registry.select(names, exposure=dict.fromkeys(names, exposure))

    async def check(self, call, validated_args, context):
        return PermissionDecision(
            call.name in self.allowed or call.name == "search_tools"
        )


def state_hash(objects):
    # The five supported backends use instance-local seeded random generators.
    def convert(obj):
        if isinstance(obj, random.Random):
            return obj.getstate()
        if isinstance(obj, set):
            return sorted(obj)
        if hasattr(obj, "__dict__"):
            return vars(obj)
        return str(obj)

    return bfcl.digest(json.dumps(objects, default=convert).encode())
