"""A plan as nodes of the work graph: the tasks a planner lays out in one call, which wait for each other by name, and
chains of steps done for each of several items. The hub creates them in an order where each node comes after what it
waits for.
"""

from typing import Any

from f9_swarm.swarm.board import BoardError

PLAN_NODES = 60  # tasks one plan creates at most, its chains spelled out
NODE_FIELDS = ("name", "title", "detail", "role", "priority", "after", "subforum", "tools")


def plan_nodes(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the nodes of plan `data`, in an order where each comes after the nodes it waits for: its `nodes`, and its
    `chain` spelled out for each of its `items`, with {item} in a step's title and detail, a step waiting for the steps
    of its own item, and step-* in the after of a node standing for every item of a step. A node of `subforum` is in
    `data["subforum"]` unless it names another. Raises BoardError for a plan that is empty, too big, names a node twice,
    lacks a title or a role, or waits in a circle.
    """
    nodes = [dict(node) for node in data.get("nodes") or []]
    chain = list(data.get("chain") or [])
    items = [str(item) for item in data.get("items") or []]
    if chain and not items:
        raise BoardError("A chain needs items: the things each of its steps is done for, such as the papers.")
    steps = {str(step.get("name") or "") for step in chain}
    spelled: list[dict[str, Any]] = []
    for number, item in enumerate(items, 1):
        for step in chain:
            after = []
            for value in step.get("after") or []:
                after.append(f"{value}-{number}" if value in steps else value)
            spelled.append({
                **step, "name": f"{step.get('name') or ''}-{number}", "after": after,
                "title": str(step.get("title") or "").replace("{item}", item),
                "detail": str(step.get("detail") or "").replace("{item}", item),
            })  # fmt: skip
    for node in nodes:
        after = []
        for value in node.get("after") or []:
            text = str(value)
            if text.endswith("-*") and text[:-2] in steps:
                after += [f"{text[:-2]}-{number}" for number in range(1, len(items) + 1)]
            else:
                after.append(value)
        node["after"] = after
    every = spelled + nodes
    if not every:
        raise BoardError("A plan needs nodes, or a chain with items.")
    if len(every) > PLAN_NODES:
        raise BoardError(f"A plan creates at most {PLAN_NODES} tasks, and this one {len(every)}: plan the rest after.")
    names: dict[str, dict[str, Any]] = {}
    for node in every:
        name = str(node.get("name") or "").strip().lower()
        if not name:
            raise BoardError(
                f"Every node of a plan needs a name, which the after of the others uses: {node.get('title')!r} has none."
            )
        if name in names:
            raise BoardError(f"Two nodes of the plan are named {name}: give each its own name.")
        if not str(node.get("title") or "").strip() or not str(node.get("role") or "").strip():
            raise BoardError(f"Node {name} needs a title and a role.")
        unknown = set(node) - set(NODE_FIELDS)
        if unknown:
            raise BoardError(f"Node {name} has {', '.join(sorted(unknown))}: a node has {', '.join(NODE_FIELDS)}.")
        node["name"] = name
        node.setdefault("subforum", data.get("subforum", ""))
        names[name] = node
    ordered: list[dict[str, Any]] = []
    placed: set[str] = set()
    while len(ordered) < len(every):  # each round places the first node whose nodes are placed, in the plan's order
        for node in every:
            inner = {str(value).strip().lower() for value in node["after"]} & set(names)
            if node["name"] not in placed and inner <= placed:
                ordered.append(node)
                placed.add(node["name"])
                break
        else:
            left = ", ".join(node["name"] for node in every if node["name"] not in placed)
            raise BoardError(f"Nodes {left} wait for each other in a circle: none of them could start.")
    return ordered
