"""The public API must stay compatible with the last release.

`public_api.json` is a snapshot of the API of the last release. Everything in it
must still exist, and every callable must still accept the calls it accepted:
same parameter names, kinds and defaults, with new parameters only optional.

Regenerate the snapshot from a release, not from a working tree:

    uv run --no-project --with pyleak==X.Y.Z --with pytest python tests/test_public_api.py > tests/public_api.json
"""

import dataclasses
import enum
import importlib
import inspect
import json
import pkgutil
from pathlib import Path

SNAPSHOT = Path(__file__).with_name("public_api.json")

PROTOCOL_METHODS = {
    "__init__",
    "__call__",
    "__enter__",
    "__exit__",
    "__aenter__",
    "__aexit__",
    "__str__",
}


def _params(obj):
    try:
        signature = inspect.signature(obj)
    except (TypeError, ValueError):
        return None
    return [
        [
            p.name,
            p.kind.name,
            None if p.default is inspect.Parameter.empty else repr(p.default),
        ]
        for p in signature.parameters.values()
    ]


def _describe_class(cls):
    members = {}
    for name, value in vars(cls).items():
        if name.startswith("_") and name not in PROTOCOL_METHODS:
            continue
        if isinstance(value, property):
            members[name] = "property"
        elif isinstance(value, (staticmethod, classmethod)):
            members[name] = _params(value.__func__)
        elif callable(value):
            members[name] = _params(value)
    info = {"kind": "class", "members": members}
    if issubclass(cls, enum.Enum):
        info["enum"] = {member.name: member.value for member in cls}
    if dataclasses.is_dataclass(cls):
        info["fields"] = [f.name for f in dataclasses.fields(cls)]
    return info


def _instance_attrs(obj):
    return sorted(name for name in vars(obj) if not name.startswith("_"))


def collect_api():
    import pyleak

    api = {}
    modules = ["pyleak"] + [
        f"pyleak.{m.name}"
        for m in pkgutil.iter_modules(pyleak.__path__)
        if not m.name.startswith("_")
    ]
    for module_name in modules:
        module = importlib.import_module(module_name)
        for name, value in vars(module).items():
            if name.startswith("_") or inspect.ismodule(value):
                continue
            key = f"{module_name}.{name}"
            if inspect.isclass(value) or inspect.isfunction(value):
                if not getattr(value, "__module__", "").startswith("pyleak"):
                    continue
                if inspect.isclass(value):
                    api[key] = _describe_class(value)
                else:
                    api[key] = {"kind": "function", "params": _params(value)}
            elif name.isupper():
                api[key] = {"kind": "constant", "repr": repr(value)}

    # Objects users get back from the public entry points.
    from pyleak import no_event_loop_blocking, no_task_leaks, no_thread_leaks

    for factory in (no_event_loop_blocking, no_task_leaks, no_thread_leaks):
        manager = factory()
        api[f"{factory.__name__}()"] = {
            "kind": "instance",
            "attrs": _instance_attrs(manager),
            "class": _describe_class(type(manager)),
        }
    return api


def _check_params(key, old, new, problems):
    if old is None:
        return
    if new is None:
        problems.append(f"{key}: signature is no longer inspectable")
        return
    new_by_name = {p[0]: p for p in new}
    for name, kind, default in old:
        if name not in new_by_name:
            problems.append(f"{key}: parameter {name!r} was removed")
            continue
        _, new_kind, new_default = new_by_name[name]
        if new_kind != kind:
            problems.append(
                f"{key}: parameter {name!r} changed from {kind} to {new_kind}"
            )
        if new_default != default:
            problems.append(
                f"{key}: default of {name!r} changed from {default} to {new_default}"
            )
    old_names = [p[0] for p in old]
    positional = ("POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD")
    old_positional = [p[0] for p in old if p[1] in positional]
    new_positional = [p[0] for p in new if p[1] in positional]
    if new_positional[: len(old_positional)] != old_positional:
        problems.append(f"{key}: positional parameter order changed")
    for name, kind, default in new:
        if (
            name not in old_names
            and default is None
            and kind
            not in (
                "VAR_POSITIONAL",
                "VAR_KEYWORD",
            )
        ):
            problems.append(f"{key}: new parameter {name!r} is required")


def _check_class(key, old, new, problems):
    for member, params in old["members"].items():
        if member not in new["members"]:
            problems.append(f"{key}.{member} was removed")
        elif params == "property" or new["members"][member] == "property":
            if params != new["members"][member]:
                problems.append(f"{key}.{member} changed between method and property")
        else:
            _check_params(f"{key}.{member}", params, new["members"][member], problems)
    for name, value in old.get("enum", {}).items():
        if new.get("enum", {}).get(name) != value:
            problems.append(f"{key}.{name} enum member was removed or changed")
    missing = set(old.get("fields", [])) - set(new.get("fields", []))
    if missing:
        problems.append(f"{key}: dataclass fields removed: {sorted(missing)}")


def find_incompatibilities(old_api, new_api):
    problems = []
    for key, old in old_api.items():
        new = new_api.get(key)
        if new is None:
            problems.append(f"{key} was removed")
        elif new["kind"] != old["kind"]:
            problems.append(f"{key} changed from {old['kind']} to {new['kind']}")
        elif old["kind"] == "function":
            _check_params(key, old["params"], new["params"], problems)
        elif old["kind"] == "class":
            _check_class(key, old, new, problems)
        elif old["kind"] == "constant":
            if new["repr"] != old["repr"]:
                problems.append(f"{key} changed from {old['repr']} to {new['repr']}")
        elif old["kind"] == "instance":
            missing = set(old["attrs"]) - set(new["attrs"])
            if missing:
                problems.append(f"{key}: attributes removed: {sorted(missing)}")
            _check_class(f"{key} class", old["class"], new["class"], problems)
    return problems


def test_public_api_is_compatible_with_last_release():
    snapshot = json.loads(SNAPSHOT.read_text())
    problems = find_incompatibilities(snapshot["api"], collect_api())
    assert not problems, (
        f"Incompatible with pyleak {snapshot['version']}:\n" + "\n".join(problems)
    )


def test_compatibility_check_catches_breaking_changes():
    old = {
        "f": {"kind": "function", "params": [["a", "POSITIONAL_OR_KEYWORD", None]]},
        "g": {"kind": "function", "params": [["x", "KEYWORD_ONLY", "0.1"]]},
        "C": {"kind": "class", "members": {"m": []}, "enum": {"A": "a"}},
    }
    new = {
        "f": {
            "kind": "function",
            "params": [
                ["a", "POSITIONAL_OR_KEYWORD", None],
                ["b", "KEYWORD_ONLY", None],
            ],
        },
        "g": {"kind": "function", "params": [["x", "KEYWORD_ONLY", "0.2"]]},
        "C": {"kind": "class", "members": {}, "enum": {}},
    }
    problems = find_incompatibilities(old, new)
    assert any("'b' is required" in p for p in problems)
    assert any("default of 'x'" in p for p in problems)
    assert any("C.m was removed" in p for p in problems)
    assert any("C.A enum member" in p for p in problems)


if __name__ == "__main__":
    from importlib.metadata import version

    print(
        json.dumps(
            {"version": version("pyleak"), "api": collect_api()},
            indent=1,
            sort_keys=True,
        )
    )
