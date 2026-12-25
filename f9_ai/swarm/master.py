"""F9 AI's masters: the users who steer the whole swarm, such as the one who runs its daemon.

A master pauses, resumes, stops or deletes any subforum and changes its caps; kills the processes the runners run;
stops a model server on a GPU pc; drains, restarts or disconnects a runner; signs a user out, or blocks them; resets
every cost of F9 AI to zero. Every action needs a reason: the master's log keeps it, and the subforum concerned
hears of it on its own log.
"""

import json
from typing import TYPE_CHECKING, Any

from f9_ai.agents.claude import ClaudeModel
from f9_ai.compute.hosts import LocalModel
from f9_ai.gitlab import GitLabError
from f9_ai.log import logger
from f9_ai.swarm.allocations import ALL, MAX_AGENTS, MAX_WEIGHT, Allocations, span_of
from f9_ai.swarm.board import BoardError, task_ref
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.pool import GPU_OWNER, MAX_BUDGET
from f9_ai.swarm.powers import Actor

if TYPE_CHECKING:
    from f9_ai.swarm.daemon import Swarm
    from f9_ai.swarm.hub import Hub

KIND = "master"  # the kind of the events that keep the masters' actions
LOG = 100  # the masters' latest actions on their page
FORUM_ACTIONS = ("pause", "resume", "stop", "budget", "crew", "wake", "delete")
RUNNER_ACTIONS = {
    "drain": "drained the runner of {user}: it takes no new work, and what it runs finishes",
    "undrain": "gave the runner of {user} new work again",
    "disconnect": "disconnected the runner of {user}",
    "restart": "asked the runner of {user} to restart on F9 AI's code of now, once it runs nothing",
}
USER_ACTIONS = ("signout", "block", "unblock")
ALLOCATION_ACTIONS = ("weight", "cap", "reserve", "gpu", "pc", "hours")
RESET = "reset"  # what a master types to clear the books of F9 AI


def _number(value: Any, name: str) -> float:
    """Return `value` as a number, or say that `name` must be one."""
    try:
        return float(value)
    except (TypeError, ValueError):
        raise BoardError(f"{name} must be a number, not {value!r}.") from None


def budget_models(swarm: "Swarm") -> list[dict[str, Any]]:
    """Return the models the masters' budget gives agents of, for their page: of the GPU pcs, which F9 pledges, of
    Claude and of CERN, each with its price, and the users whose runner gives what it runs on now.
    """
    supply = swarm.pool.supply()
    found: list[dict[str, Any]] = []
    for model in swarm.config.models.values():
        if isinstance(model, LocalModel):
            if model.kind == "chat":
                found.append({"name": model.name, "backend": model.backend, "price": None, "users": [GPU_OWNER]})
            continue
        users = list(supply.get(model.name, {}).get("givers", []))
        price = [model.input_usd, model.output_usd] if isinstance(model, ClaudeModel) else None
        found.append({"name": model.name, "backend": model.backend, "price": price, "users": users})
    return found


def process_name(process: str) -> str:
    """Return what process `process` of a subforum is, for people: the work of a task, or the Admin's session."""
    if process.startswith("t") and process[1:].isdigit():
        return f"the process of task {task_ref(process[1:])}"
    return "the Admin's session" if process == "wake" else f"process {process}"


class Master:
    """What the masters of `swarm` see and do."""

    def __init__(self, swarm: "Swarm") -> None:
        self.swarm = swarm

    def overview(self) -> dict[str, Any]:
        """Return all a master steers: the subforums, the processes the runners run, the GPU pcs with their servers,
        the runners, the users, and the masters' latest actions.
        """
        swarm = self.swarm
        forums = swarm.forums_of()
        for forum in forums:
            board = swarm.board.scope(forum["forum"])
            forum["paused_by"] = board.get("paused_by")
            forum["budget_usd"] = float(board.get("budget_usd") or 0)
            forum["budget_gpu_hours"] = float(board.get("budget_gpu_hours") or 0)
            forum["time_limit_minutes"] = float(board.get("time_limit_minutes") or 0)
            forum["admin"] = (json.loads(board.get("crew") or "null") or {}).get("admin")  # its model and effort
        jobs = swarm.pool.running()
        for job in jobs:
            job["what"] = process_name(job["process"])
            if job["process"].startswith("t") and job["process"][1:].isdigit():
                task = swarm.board.scope(job["forum"]).get_task(int(job["process"][1:]))
                if task is not None:
                    job["what"] = f"{task_ref(task['id'])} {task['title']}"
                    job["task"], job["agent"] = task["id"], task["assignee"]
        owned: dict[str, int] = {}
        for forum in forums:
            owned[forum["owner"]] = owned.get(forum["owner"], 0) + 1
        runners = {runner["user"]: runner for runner in swarm.pool.listing()}
        spent = {row["user"]: row["usd"] for row in swarm.costs()["by_user"]}
        pledges = swarm.board.pledges()
        users = [
            {**user, "master": swarm.is_master(user["name"]), "subforums": owned.get(user["name"], 0),
             "pledge": pledges.get(user["name"]), "runner": runners.get(user["name"], {}).get("host"),
             "usd": spent.get(user["name"], 0.0)}
            for user in swarm.board.users()
        ]  # fmt: skip
        log = [event for event in swarm.board.events(limit=LOG * 3) if event["kind"] == KIND][:LOG]
        return {
            "forums": forums, "jobs": jobs, "hosts": swarm.compute(), "runners": list(runners.values()),
            "users": users, "log": log, "allocations": swarm.pool.allocations.as_dict(), "budget": swarm.pool.budget,
            "models": budget_models(swarm), "max_budget": MAX_BUDGET, "indico_daily": swarm.indico_daily.state(),
            "reviews": swarm.reviews is not None,
            "service_account": swarm.reviews.account.state() if swarm.reviews is not None else None,
        }  # fmt: skip

    def record(self, master: str, did: str, reason: str = "", forum: str = "") -> None:
        """Keep in the masters' log that `master` `did` something, and why if they said, and tell subforum `forum` on
        its log.
        """
        text = f"F9 AI's master {master} {did}" + (f": {reason}" if reason else "")
        self.swarm.board.log(KIND, master, forum or "swarm", text)
        logger.info(text)
        if forum and forum in self.swarm.board.forums():
            self.swarm.board.scope(forum).log(KIND, master, "swarm", text)

    def act(self, master: str, parts: list[str], data: dict[str, Any]) -> dict[str, Any]:
        """Do what master `master` asks, `parts` naming what and whom, with the reason and the rest in `data`."""
        reason = " ".join(str(data.get("reason") or "").split())
        if not reason:
            raise BoardError("Say why: the masters' log keeps the reason of every action, and the subforum hears it.")
        if len(parts) == 3 and parts[0] == "forums" and parts[2] in FORUM_ACTIONS:
            return self.forum(master, parts[1], parts[2], reason, data)
        if parts == ["jobs", "kill"]:
            return self.kill(master, reason, data)
        if parts == ["servers", "stop"]:
            return self.stop_server(master, reason, data)
        if len(parts) == 3 and parts[0] == "runners" and parts[2] in RUNNER_ACTIONS:
            return self.runner(master, parts[1], parts[2], reason)
        if len(parts) == 3 and parts[0] == "users" and parts[2] in USER_ACTIONS:
            return self.user(master, parts[1], parts[2], reason)
        if len(parts) == 2 and parts[0] == "allocations" and parts[1] in ALLOCATION_ACTIONS:
            return self.allocate(master, parts[1], reason, data)
        if parts == ["costs", "reset"]:
            return self.reset_costs(master, reason, data)
        if parts == ["budget"]:
            return self.set_budget(master, reason, data)
        if len(parts) == 2 and parts[0] == "indico" and parts[1] in ("on", "off"):
            self.swarm.indico_daily.turn(master, parts[1] == "on")
            how = f"on, through the runner of {master}" if parts[1] == "on" else "off"
            self.record(master, f"turned the daily import of Indico {how}", reason)
            return {"indico_daily": self.swarm.indico_daily.state()}
        if len(parts) == 2 and parts[0] == "service-account" and parts[1] in ("add", "remove"):
            return self.service_account(master, parts[1], reason, data)
        raise NotFound(f"No action of the masters {'/'.join(parts)}.")

    def service_account(self, master: str, action: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
        """Add the service account that posts the reviews on GitLab, by its token, or remove it. The token goes to
        the daemon's folder alone: no log and no answer has it.
        """
        reviews = self.swarm.reviews
        if reviews is None:
            raise BoardError("F9 AI has no code base to review: set swarm.code_dir in its config.")
        if action == "add":
            try:
                found = reviews.account.add(str(data.get("token") or ""), master)
            except GitLabError as e:
                raise BoardError(str(e)) from None
            self.record(master, f"added the service account {found['username']} on GitLab, which posts reviews", reason)
        else:
            reviews.account.remove()
            self.record(master, "removed the service account on GitLab", reason)
        return {"service_account": reviews.account.state()}

    def set_budget(self, master: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
        """Set the agent budget for everyone, agents at once of each Claude and CERN model, as master `master` gives
        it in `data`, and return it: the pledges give a share of a Claude week and the CERN models, and this the rest.
        """
        try:
            budget = self.swarm.pool.set_budget(data.get("budget"))
        except ValueError as e:
            raise BoardError(str(e)) from None
        given = ", ".join(f"{name} x{count}" for name, count in budget.items()) or "no Claude or CERN agent"
        self.record(master, f"set the agent budget to {given}", reason)
        self.swarm.show_now()  # the front page shows it
        return {"budget": budget}

    def reset_costs(self, master: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
        """Clear the books of the whole swarm to zero, once the master typed RESET: the Costs tab, each subforum's
        costs and what its caps count, and each pledge's spend today. Every open subforum hears of it.
        """
        if str(data.get("confirm") or "").strip() != RESET:
            raise BoardError(
                f"Type {RESET} to clear every cost of F9 AI to zero: the Costs tab, each subforum's costs and what "
                "its caps count. It cannot be undone; the board's backups keep the old."
            )
        swarm = self.swarm
        cleared = swarm.board.clear_costs()
        swarm.show_now()  # the Costs tab and the subforums' spend show zero at once
        did = (
            f"reset every cost of F9 AI to zero ({cleared['calls']} calls and {cleared['gpu']} records of GPU time "
            "cleared): each subforum's costs and what its caps count start again from zero"
        )
        self.record(master, did, reason)
        text = f"F9 AI's master {master} {did}: {reason}"
        for forum in list(swarm.hubs):  # the open ones, whose caps count anew
            swarm.board.scope(forum).log(KIND, master, "swarm", text)
        return {"reset": True, **cleared}

    def forum(self, master: str, forum: str, action: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
        """Pause, resume, stop or delete subforum `forum` of any user, or change its caps."""
        swarm = self.swarm
        if forum not in swarm.board.forums():
            raise NotFound(f"No subforum {forum}.")
        board = swarm.board.scope(forum)
        owner = board.get("owner")
        if action == "delete":
            if data.get("confirm") != forum:
                raise BoardError(f"Type the name of the subforum, {forum}, to delete it for good.")
            answer = swarm.delete_forum(forum, master, master=True)
            self.record(master, f"deleted subforum {forum} of {owner}", reason)
            return answer
        hub = swarm.hubs.get(forum)
        if hub is None:
            raise BoardError(f"Subforum {forum} is {board.get('status') or 'closed'}: it runs no more.")
        if action == "pause":
            hub.pause(master, reason)
            did = f"paused subforum {forum} of {owner}: the tasks that run finish, and nothing new starts"
        elif action == "resume":
            hub.resume(master, reason)
            did = f"resumed subforum {forum} of {owner}"
        elif action == "stop":
            board.log("stop", master, "swarm", reason)
            hub.stop()
            did = f"stopped subforum {forum} of {owner}"
        elif action == "crew":
            did = self.crew(forum, hub, data)
        elif action == "wake":
            hub.desk.ask_wake(master)
            did = f"woke the Admin of subforum {forum}"
        else:
            hub.set_budget(Actor(master, "admin"), data)
            minutes, percent = data.get("time_limit_minutes"), data.get("wrap_up_percent")
            if minutes is not None or percent is not None:
                hub.set_time(master, minutes, percent)
            keys = ("budget_usd", "budget_gpu_hours", "time_limit_minutes", "wrap_up_percent")
            caps = ", ".join(f"{key} {data[key]}" for key in keys if data.get(key) is not None)
            did = f"set the caps of subforum {forum} of {owner}: {caps or 'unchanged'}"
        self.record(master, did, reason, forum)
        return {"forum": forum, "status": board.get("status"), "paused_by": board.get("paused_by")}

    def crew(self, forum: str, hub: "Hub", data: dict[str, Any]) -> str:
        """Set the crew of subforum `forum` as its owner would: the whole crew, or with `admin` its Admin alone, its
        model and effort; and return what changed.
        """
        from f9_ai.swarm.daemon import owner_actor  # the daemon imports this module

        settings = json.loads(hub.board.get("crew") or "null")
        if data.get("crew") is not None:
            settings = data["crew"]
        elif data.get("admin") is not None:
            if settings is None:
                raise BoardError(f"Subforum {forum} has no crew yet: give it a whole crew, or let its owner pick one.")
            settings = {**settings, "admin": data["admin"]}
        else:
            raise BoardError("Give the crew, or the model and effort of its Admin.")
        crew = hub.set_crew(Actor(owner_actor(hub.board), "user"), settings)
        admin = crew["settings"]["admin"]
        effort = f" at effort {admin['effort']}" if admin.get("effort") else ""
        return f"set the crew of subforum {forum}: its Admin on {admin['model']}{effort}"

    def kill(self, master: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
        """Kill, or terminate, the processes that run: one by its key, or those of a subforum or of a user's runner;
        with `cancel`, cancel their tasks too, else the hub hands them out again.
        """
        kind = "terminate" if data.get("terminate") else "kill"
        try:
            killed = self.swarm.pool.kill(
                kind, key=str(data.get("key") or ""), forum=str(data.get("forum") or ""), user=str(data.get("user") or "")
            )  # fmt: skip
        except ValueError as e:
            raise BoardError(str(e)) from e
        if not killed:
            raise NotFound("No process that runs matches.")
        cancelled = []
        for name in killed:
            forum, process = name.split("/", 1)
            did = f"{'killed' if kind == 'kill' else 'terminated'} {process_name(process)} of subforum {forum}"
            hub = self.swarm.hubs.get(forum)
            if data.get("cancel") and hub is not None and process.startswith("t") and process[1:].isdigit():
                try:
                    hub.crew.cancel(int(process[1:]), master, f"cancelled by F9 AI's master: {reason}")
                    cancelled.append(name)
                    did += ", and cancelled its task"
                except BoardError:
                    pass  # it ended meanwhile
            self.record(master, did, reason, forum)
        return {"killed": killed, "cancelled": cancelled}

    def stop_server(self, master: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
        """Stop the server of a model on a GPU pc: the runner of the user who started it stops it."""
        host, model = str(data.get("host") or ""), str(data.get("model") or "")
        found = next((known for known in self.swarm.hosts if known.name == host), None)
        if found is None or model not in found.servers:
            raise NotFound(f"No server of {model or 'no model'} on {host or 'no pc'}.")
        asked = self.swarm.pool.stop_server(host, model, f"F9 AI's master {master} asked: {reason}")
        if not asked:
            raise BoardError("No runner reaches the GPU pcs now, to stop it.")
        self.record(master, f"stopped the server of {model} on {host}", reason)
        return {"asked": asked}

    def runner(self, master: str, user: str, action: str, reason: str) -> dict[str, Any]:
        """Drain the runner of `user`, give it work again, restart it or disconnect it."""
        pool = self.swarm.pool
        if action == "disconnect":
            connected = pool.disconnect(user, f"F9 AI's master {master} disconnected it: {reason}")
        elif action == "restart":
            try:
                connected = pool.restart(user, f"F9 AI's master {master} restarts it: {reason}")
            except ValueError as e:
                raise BoardError(str(e)) from e
        else:
            connected = pool.drain(user, action == "drain")
        if not connected:
            raise NotFound(f"No runner of {user} is connected.")
        self.record(master, RUNNER_ACTIONS[action].format(user=user), reason)
        return {"runner": user, "action": action}

    def allocate(self, master: str, kind: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
        """Change what the masters allocate, by `kind`: the weight of a user or subforum, a cap or a reserve of one on
        a model, whether a subforum runs on the GPU pcs, whether a pc serves a model, or the hours of the day a pc
        is used. Return the allocations.
        """
        swarm = self.swarm
        rules = Allocations.load(swarm.pool.allocations.dump())  # a copy, which takes the change
        forum = ""  # the subforum concerned, which hears of it on its log
        if kind in ("weight", "cap", "reserve"):
            who = self.who(str(data.get("who") or ""))
            forum = who.removeprefix("forum:") if who.startswith("forum:") else ""
        if kind == "weight":
            weight = _number(data.get("weight"), "weight")
            if not 0 < weight <= MAX_WEIGHT:
                raise BoardError(f"A weight is more than 0 and at most {MAX_WEIGHT:g}, not {weight:g}.")
            if weight == 1:
                rules.weights.pop(who, None)
            else:
                rules.weights[who] = weight
            did = f"weighed {who} at {weight:g} in the fair share of each model"
        elif kind in ("cap", "reserve"):
            model = self.model(str(data.get("model") or ""), kind)
            table = rules.caps if kind == "cap" else rules.reserves
            key = f"{who}|{model}"
            agents = data.get("agents")
            if agents is None or (kind == "reserve" and not agents):
                table.pop(key, None)
                did = f"lifted the {kind} of {who} on {model}"
            else:
                count = int(_number(agents, "agents"))
                if not 0 <= count <= MAX_AGENTS:
                    raise BoardError(f"A {kind} is 0 to {MAX_AGENTS} agents, not {count}.")
                table[key] = count
                did = (f"capped {who} at {count} agent(s) at once on {'every model' if model == ALL else model}"
                       if kind == "cap" else f"reserved {count} slot(s) of {model} for {who}, while it wants them")  # fmt: skip
        elif kind == "gpu":
            forum = str(data.get("forum") or "")
            if forum not in swarm.board.forums():
                raise NotFound(f"No subforum {forum or 'named'}.")
            if data.get("allowed"):
                rules.no_gpu = [name for name in rules.no_gpu if name != forum]
                did = f"let subforum {forum} run on the GPU pcs again"
            else:
                rules.no_gpu = sorted({*rules.no_gpu, forum})
                did = f"kept subforum {forum} off the GPU pcs: it runs on Claude and CERN models"
        elif kind == "hours":
            pc = str(data.get("pc") or "")
            if pc not in {host.name for host in swarm.hosts}:
                raise NotFound(f"No pc {pc or 'named'} of F9 AI.")
            start, end = str(data.get("start") or "").strip(), str(data.get("end") or "").strip()
            if not start and not end:
                rules.hours.pop(pc, None)
                did = f"let pc {pc} be used at any hour again"
            else:
                span = f"{start}-{end}"
                if span_of(span) is None:
                    raise BoardError(f"Give the hours as HH:MM to HH:MM, such as 23:00 to 07:00, not {start} to {end}.")
                rules.hours[pc] = span
                did = (
                    f"let pc {pc} take agents only from {start} to {end}: the rest of the day no new agent starts on it"
                )
        else:
            pc, model = str(data.get("pc") or ""), str(data.get("model") or ALL)
            hosts = {host.name: host for host in swarm.hosts}
            if pc not in hosts:
                raise NotFound(f"No pc {pc or 'named'} of F9 AI.")
            if model != ALL and model not in hosts[pc].servers:
                raise BoardError(f"{pc} serves no {model}: it serves {', '.join(hosts[pc].servers) or 'nothing'}.")
            models = set(rules.out.get(pc, []))
            what = "every model" if model == ALL else model
            if data.get("out"):
                models.add(model)
                did = f"took pc {pc} out of {what}: no agent starts on it there, and its server stops once idle"
            else:
                models.discard(model)
                did = f"put pc {pc} back into {what}"
            if models:
                rules.out[pc] = sorted(models)
            else:
                rules.out.pop(pc, None)
        swarm.pool.allocate(rules)
        self.record(master, did, reason, forum)
        return rules.as_dict()

    def who(self, text: str) -> str:
        """Return `text` when it names a user of F9 AI, user:NAME, or a subforum, forum:NAME."""
        kind, _, name = text.partition(":")
        if kind == "user" and name in {user["name"] for user in self.swarm.board.users()}:
            return text
        if kind == "forum" and name in self.swarm.board.forums():
            return text
        raise BoardError(f"Name a user of F9 AI as user:NAME, or a subforum as forum:NAME, not {text or 'nobody'}.")

    def model(self, name: str, kind: str) -> str:
        """Return model `name` when a `kind` of the allocations may name it: any model agents run on, or every one
        for a cap; a local model for a reserve, whose slots it keeps.
        """
        if kind == "cap" and name == ALL:
            return name
        found = self.swarm.config.models.get(name)
        if found is None:
            raise BoardError(
                f"{name or 'No model'} is no model of F9 AI{', nor * for every one' if kind == 'cap' else ''}."
            )
        if kind == "reserve" and not isinstance(found, LocalModel):
            raise BoardError(f"A reserve keeps slots of a model of the GPU pcs, and {name} is none.")
        return name

    def user(self, master: str, name: str, action: str, reason: str) -> dict[str, Any]:
        """Sign user `name` out, with a new token, and stop their runner, or block them, or unblock them."""
        board = self.swarm.board
        if name not in {user["name"] for user in board.users()}:
            raise NotFound(f"No user {name}.")
        if action == "signout":
            board.renew_user_token(name)
            self.swarm.pool.disconnect(name, f"F9 AI's master {master} signed {name} out: {reason}")
            did = f"signed {name} out: their links, sign-in and runner work no more, until they sign in again"
        elif action == "block":
            if self.swarm.is_master(name):
                raise BoardError(f"{name} is a master of F9 AI, whom no one blocks.")
            board.block_user(name, f"{master}: {reason}")
            self.swarm.pool.disconnect(name, f"F9 AI's master {master} blocked {name}: {reason}")
            did = f"blocked {name}: nothing they ask is done, and their runner stops"
        else:
            board.block_user(name, "")
            did = f"unblocked {name}"
        self.record(master, did, reason)
        return {"user": name, "blocked": board.blocked(name)}
