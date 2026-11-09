"""The swarm's masters: the users who steer the whole swarm, such as the one who runs its daemon.

A master pauses, resumes, stops or deletes any subforum and changes its caps; kills the processes the runners run;
stops a model server on a GPU pc; drains or disconnects a runner; signs a user out, or blocks them. Every action
needs a reason: the master's log keeps it, and the subforum concerned hears of it on its own log.
"""

import json
from typing import TYPE_CHECKING, Any

from f9_swarm.log import logger
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.hub import NotFound
from f9_swarm.swarm.powers import Actor

if TYPE_CHECKING:
    from f9_swarm.swarm.daemon import Swarm
    from f9_swarm.swarm.hub import Hub

KIND = "master"  # the kind of the events that keep the masters' actions
LOG = 100  # the masters' latest actions on their page
FORUM_ACTIONS = ("pause", "resume", "stop", "budget", "crew", "delete")
RUNNER_ACTIONS = {
    "drain": "drained the runner of {user}: it takes no new work, and what it runs finishes",
    "undrain": "gave the runner of {user} new work again",
    "disconnect": "disconnected the runner of {user}",
}
USER_ACTIONS = ("signout", "block", "unblock")


def process_name(process: str) -> str:
    """Return what process `process` of a subforum is, for people: the work of a task, or the Admin's wake."""
    if process.startswith("t") and process[1:].isdigit():
        return f"the process of task #{process[1:]}"
    return "the Admin's wake" if process == "wake" else f"process {process}"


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
            forum["admin"] = (json.loads(board.get("crew") or "null") or {}).get("admin")  # its models and effort
        jobs = swarm.pool.running()
        for job in jobs:
            job["what"] = process_name(job["process"])
            if job["process"].startswith("t") and job["process"][1:].isdigit():
                task = swarm.board.scope(job["forum"]).get_task(int(job["process"][1:]))
                if task is not None:
                    job["what"] = f"#{task['id']} {task['title']}"
                    job["task"], job["agent"], job["kind"] = task["id"], task["assignee"], task["kind"]
        owned: dict[str, int] = {}
        for forum in forums:
            owned[forum["owner"]] = owned.get(forum["owner"], 0) + 1
        runners = {runner["user"]: runner for runner in swarm.pool.listing()}
        spent = {row["user"]: row["usd"] for row in swarm.board.costs()["by_user"]}
        pledges = swarm.board.pledges()
        users = [
            {**user, "master": swarm.is_master(user["name"]), "subforums": owned.get(user["name"], 0),
             "pledge": pledges.get(user["name"], {}).get("models", {}), "runner": runners.get(user["name"], {}).get("host"),
             "usd": spent.get(user["name"], 0.0)}
            for user in swarm.board.users()
        ]  # fmt: skip
        log = [event for event in swarm.board.events(limit=LOG * 3) if event["kind"] == KIND][:LOG]
        return {
            "forums": forums, "jobs": jobs, "hosts": swarm.compute(), "runners": list(runners.values()),
            "users": users, "log": log,
        }  # fmt: skip

    def record(self, master: str, did: str, reason: str, forum: str = "") -> None:
        """Keep in the masters' log that `master` `did` something, and why, and tell subforum `forum` on its log."""
        text = f"The swarm's master {master} {did}: {reason}"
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
        raise NotFound(f"No action of the masters {'/'.join(parts)}.")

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
        else:
            hub.set_budget(Actor(master, "admin"), data)
            caps = ", ".join(
                f"{key} {data[key]}" for key in ("budget_usd", "budget_gpu_hours") if data.get(key) is not None
            )
            did = f"set the caps of subforum {forum} of {owner}: {caps or 'unchanged'}"
        self.record(master, did, reason, forum)
        return {"forum": forum, "status": board.get("status"), "paused_by": board.get("paused_by")}

    def crew(self, forum: str, hub: "Hub", data: dict[str, Any]) -> str:
        """Set the crew of subforum `forum` as its owner would: the whole crew, or with `admin` its Admin alone, its
        models and effort; and return what changed.
        """
        from f9_swarm.swarm.daemon import owner_actor  # the daemon imports this module

        settings = json.loads(hub.board.get("crew") or "null")
        if data.get("crew") is not None:
            settings = data["crew"]
        elif data.get("admin") is not None:
            if settings is None:
                raise BoardError(f"Subforum {forum} has no crew yet: give it a whole crew, or let its owner pick one.")
            settings = {**settings, "admin": data["admin"]}
        else:
            raise BoardError("Give the crew, or the models and effort of its Admin.")
        crew = hub.set_crew(Actor(owner_actor(hub.board), "user"), settings)
        admin = crew["settings"]["admin"] or {}
        effort = f" at effort {admin['effort']}" if admin.get("effort") else ""
        return f"set the crew of subforum {forum}: its Admin on {', '.join(admin.get('models') or ['nothing'])}{effort}"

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
                    hub.crew.cancel(int(process[1:]), master, f"cancelled by the swarm's master: {reason}")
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
        asked = self.swarm.pool.stop_server(host, model)
        if not asked:
            raise BoardError("No runner reaches the GPU pcs now, to stop it.")
        self.record(master, f"stopped the server of {model} on {host}", reason)
        return {"asked": asked}

    def runner(self, master: str, user: str, action: str, reason: str) -> dict[str, Any]:
        """Drain the runner of `user`, give it work again, or disconnect it."""
        pool = self.swarm.pool
        if action == "disconnect":
            connected = pool.disconnect(user, f"the swarm's master {master} disconnected it: {reason}")
        else:
            connected = pool.drain(user, action == "drain")
        if not connected:
            raise NotFound(f"No runner of {user} is connected.")
        self.record(master, RUNNER_ACTIONS[action].format(user=user), reason)
        return {"runner": user, "action": action}

    def user(self, master: str, name: str, action: str, reason: str) -> dict[str, Any]:
        """Sign user `name` out, with a new token, or block them, or unblock them."""
        board = self.swarm.board
        if name not in {user["name"] for user in board.users()}:
            raise NotFound(f"No user {name}.")
        if action == "signout":
            board.renew_user_token(name)
            did = f"signed {name} out: their links and sign-in work no more, until they sign in again"
        elif action == "block":
            if self.swarm.is_master(name):
                raise BoardError(f"{name} is a master of the swarm, whom no one blocks.")
            board.block_user(name, f"{master}: {reason}")
            self.swarm.pool.disconnect(name, f"the swarm's master {master} blocked {name}: {reason}")
            did = f"blocked {name}: nothing they ask is done, and their runner stops"
        else:
            board.block_user(name, "")
            did = f"unblocked {name}"
        self.record(master, did, reason)
        return {"user": name, "blocked": board.blocked(name)}
