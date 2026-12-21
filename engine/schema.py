"""Loading and validation for the three YAML configuration layers.

This module is the only place that understands the on-disk schema shape.
Nothing here is subsystem-specific.
"""
import json
import pathlib

import jsonschema
import yaml

SCHEMA_DIR = pathlib.Path(__file__).resolve().parent.parent / "schemas"


def _load_schema(name):
    with open(SCHEMA_DIR / name) as f:
        return json.load(f)


def _load_yaml(path):
    with open(path) as f:
        return yaml.safe_load(f)


def load_config(path):
    data = _load_yaml(path)
    jsonschema.validate(data, _load_schema("config.schema.json"))
    return data


def load_protocol(path):
    data = _load_yaml(path)
    jsonschema.validate(data, _load_schema("protocol.schema.json"))
    return data


def load_dest_tb(path):
    data = _load_yaml(path)
    jsonschema.validate(data, _load_schema("dest_tb.schema.json"))
    return data


def check_consistency(config, protocol):
    """Cross-layer check: every role Layer 2 references must be declared in Layer 1.

    Catching this at config-load time (rather than failing deep inside
    extraction) is part of what makes the framework safe to retarget at a
    new subsystem: a typo'd role name fails immediately with a clear error.
    """
    known_roles = {s["role"] for s in config["signals"]}
    qualifier = protocol["qualifier"]
    phase_quals = [qualifier] if "signals" in qualifier else [qualifier["request"], qualifier["response"]]

    referenced = {f["source"] for f in protocol["fields"]}
    for pq in phase_quals:
        referenced |= set(pq["signals"])
        referenced |= {flt["role"] for flt in pq.get("filters", [])}
    unknown = referenced - known_roles
    if unknown:
        raise ValueError(
            f"protocol.yaml references role(s) not declared in config.yaml: {sorted(unknown)}"
        )
