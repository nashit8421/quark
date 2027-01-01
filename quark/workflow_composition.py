"""Pinned subflow and independent parallel graph composition.

Each named subflow contains a graph and optional typed inputs and outputs.
Calls bind inputs with {"from": "caller_value"} or {"value": literal} and
may map declared outputs to fresh caller names. No caller values are inherited.

Parallel branches are named graphs. They each inherit the same scalar inputs,
keep new values local, and report evidence in branch-name order.
"""

from concurrent.futures import ThreadPoolExecutor, wait
from threading import Event
from types import MappingProxyType


COMPOSITION_STEPS = {
    "subflow": {"name", "inputs"},
    "parallel": {"branches"},
}
MAX_SUBFLOWS = 32
MAX_PARALLEL_BRANCHES = 8
MAX_PARALLEL_WORKERS = 4


def child_graphs(step, subflows):
    """Yield (graph, multiplicity) for each directly nested graph."""
    kind = step["type"]
    if kind == "repeat":
        yield step["body"], step["times"]
    elif kind == "subflow":
        yield subflows[step["name"]]["graph"], 1
    elif kind == "parallel":
        for name in sorted(step["branches"]):
            yield step["branches"][name], 1


def step_counts(definition, kinds):
    """Conservatively count all reachable occurrences, including branch alternatives."""
    subflows = definition.get("subflows", {})
    memo = {}

    def count(graph):
        if id(graph) in memo:
            return memo[id(graph)]
        costs = dict.fromkeys(kinds, 0)
        for step in graph["nodes"].values():
            if step["type"] in costs:
                costs[step["type"]] += 1
            for nested, repetitions in child_graphs(step, subflows):
                for kind, amount in count(nested).items():
                    costs[kind] += amount * repetitions
        memo[id(graph)] = costs
        return costs

    return count(definition["graph"]) if "graph" in definition else dict.fromkeys(kinds, 0)


def iter_steps(definition):
    """Iterate reachable graph definitions once, for revision-level approval."""
    subflows = definition.get("subflows", {})
    seen = set()

    def visit(graph):
        if id(graph) in seen:
            return
        seen.add(id(graph))
        for step in graph["nodes"].values():
            yield step
            for nested, _ in child_graphs(step, subflows):
                yield from visit(nested)

    if "graph" in definition:
        yield from visit(definition["graph"])


class Subflows:
    def __init__(self, definitions, input_types, value_types, validate_graph, named, fields):
        if not isinstance(definitions, dict) or len(definitions) > MAX_SUBFLOWS or not all(map(named, definitions)):
            raise ValueError(f"Workflow subflows require at most {MAX_SUBFLOWS} named definitions.")
        self.definitions = definitions
        self.named = named
        self.fields = fields
        self.validate_graph = validate_graph
        self.inputs = {}
        self.outputs = {}
        self.exports = {}
        self.costs = {}
        self.active = []
        for name, spec in definitions.items():
            if not fields(spec, {"graph"}, {"inputs", "outputs"}):
                raise ValueError(f"Subflow {name} requires a graph and optional inputs and outputs.")
            self.inputs[name] = input_types(spec.get("inputs", {}))
            outputs = spec.get("outputs", {})
            if not isinstance(outputs, dict) or len(outputs) > 32:
                raise ValueError(f"Subflow {name} outputs must be an object with at most 32 entries.")
            self.outputs[name] = {}
            self.exports[name] = {}
            for output, export in outputs.items():
                if (not named(output) or not fields(export, {"from", "type"}) or not named(export["from"])
                        or not isinstance(export["type"], str) or export["type"] not in value_types):
                    raise ValueError(f"Subflow {name} needs named outputs with an explicit source and type.")
                self.outputs[name][output] = value_types[export["type"]]
                source, expected = export["from"], self.outputs[name][output]
                if self.exports[name].setdefault(source, expected) is not expected:
                    raise ValueError(f"Subflow {name} cannot export a source with conflicting types.")

    def validate(self, name, depth, parallel=False):
        if name in self.active:
            raise ValueError(f"Recursive subflow call: {' -> '.join((*self.active, name))}.")
        key = (name, depth, parallel)
        if key not in self.costs:
            self.active.append(name)
            try:
                self.costs[key] = self.validate_graph(
                    self.definitions[name]["graph"], self.inputs[name], depth, subflows=self,
                    parallel=parallel, exports=self.exports[name],
                )
            finally:
                self.active.pop()
        return self.costs[key]

    def declare_call(self, step, node, declared):
        name = step["name"]
        if not self.named(name) or name not in self.definitions:
            raise ValueError(f"Node {node} requires a known pinned subflow name.")
        outputs = step.get("outputs", {})
        if not isinstance(outputs, dict) or outputs.keys() - self.outputs[name].keys():
            raise ValueError(f"Subflow call {node} has unknown output bindings.")
        for destination in outputs.values():
            if not self.named(destination) or destination in declared:
                raise ValueError(f"Subflow call {node} requires unique output identifiers.")
            declared.add(destination)

    def validate_call(self, step, node, values, depth, parallel):
        name = step["name"]
        bindings = step["inputs"]
        schema = self.definitions[name].get("inputs", {})
        if not isinstance(bindings, dict) or bindings.keys() - schema.keys():
            raise ValueError(f"Subflow call {node} has unknown input bindings.")
        for param, expected in self.inputs[name].items():
            if param not in bindings:
                if "default" in schema[param]:
                    continue
                raise ValueError(f"Subflow call {node} is missing input {param}.")
            binding = bindings[param]
            if self.fields(binding, {"from"}):
                source = binding["from"]
                valid = self.named(source) and values.get(source) is expected
            elif self.fields(binding, {"value"}):
                valid = type(binding["value"]) is expected
            else:
                valid = False
            if not valid:
                raise ValueError(f"Subflow call {node} input {param} needs a matching literal or typed source "
                                 "available on every path.")
        for output, destination in step.get("outputs", {}).items():
            values[destination] = self.outputs[name][output]
        return self.validate(name, depth, parallel)


def subflow_values(spec, bindings, values):
    passed = {name: item["default"] for name, item in spec.get("inputs", {}).items() if "default" in item}
    for name, binding in bindings.items():
        passed[name] = values[binding["from"]] if "from" in binding else binding["value"]
    return passed


def parallel_branches(branches, values, run_branch, consume, check_cancelled):
    """Run isolated branches and commit buffered outcomes in identifier order."""
    snapshot = MappingProxyType(values.copy())
    stop = Event()

    check_cancelled()
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_WORKERS, len(branches))) as pool:
        futures = [pool.submit(run_branch, name, branches[name], snapshot, stop) for name in sorted(branches)]
        try:
            for future in futures:
                while not wait((future,), timeout=0.1).done:
                    check_cancelled()
                consume(future.result())
        finally:
            stop.set()
            for future in futures:
                future.cancel()
