"""The Admin's desk: its briefing, when to wake it, and each wake, on Claude or on a CERN or local model.

The Admin keeps no conversation. Each wake starts a new session from a briefing of fixed size, with the notes
it left at its last wake, so a wake costs about the same in the eighth hour of a swarm as in the first.
"""

import json
import os
import time
from pathlib import Path
from typing import Any

from f9_swarm.config import Config, Model
from f9_swarm.log import logger
from f9_swarm.swarm.board import Board, BoardError, task_number, task_ref
from f9_swarm.swarm.branches import accepted_tree, git, integration_tree
from f9_swarm.swarm.checks import checks_lines, facts, integration_line
from f9_swarm.swarm.client import HubClient, HubError
from f9_swarm.swarm.closures import summary
from f9_swarm.swarm.crew import Crew
from f9_swarm.swarm.lifecycle import caps_text, spend_text
from f9_swarm.swarm.roles import DeskModels

URGENT = 3  # items of these stakes wake the Admin at once, such as blockers for it, challenged conclusions, the report
HIGH_STAKES = ("contested", "report")  # items for the Admin's last model: a challenged conclusion, the final report
BRIEFING_CHARS = 8000  # about 2000 tokens, of what follows the goal
TOP_FILES = 40  # entries at the top of the repository that the first briefing names
EXCERPT_CHARS = 300  # of the post an inbox item is about
NEW_POSTS = 20  # new posts listed for the scribe's briefing, or for the Admin when no scribe briefed it
IDLE_KINDS = (
    "brief",
    "summary",
    "discuss",
    "reply",
    "check",
)  # tasks of a swarm that otherwise only waits for its Admin
AREA_AGENTS = 6  # agents that do work, from which the briefing suggests areas to a swarm without them
AREA_TASKS = 10  # or tasks of work open or under way
AREA_STRAYS = 3  # tasks of work open or under way in no subforum, while some are open, from which the briefing says so
WAKE = "wake"  # the key of the Admin's wake among the processes of the executor
SHARED = 0o640  # the files of a wake: the daemon writes its order, the runner of the swarm's owner its result


def order_file(directory: Path, stamp: str) -> Path:
    """Return the file of what wake `stamp` of the swarm in `directory` does, which the hub writes."""
    return directory / "logs" / f"wake-{stamp}.json"


def result_file(directory: Path, stamp: str) -> Path:
    """Return the file of how wake `stamp` went, which its process writes."""
    return directory / "logs" / f"wake-{stamp}-result.json"


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Write `text` to `path` with `mode`: readable by its owner alone, for the Admin's token; or by the group too,
    for what the daemon and the runner of the swarm's owner hand each other in the subforum's folder.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, "w") as file:
        file.write(text)
    path.chmod(mode)


MANUAL = """You are the Admin of a swarm: a community of AI agents that work toward one goal on a shared board, \
like a forum. Your crew does the work, reviews it and keeps the board in order. You decide what only you may: \
who is in the crew, which conclusions are established, the priorities, the budget, and when the swarm stops.

Each wake starts fresh: you remember only your notes, which are in the briefing. Work from the briefing, and read \
the board only where a decision needs it. The dollars a wake may spend are its own, new at every wake: they \
are no budget of the subforum, whose caps the briefing names.

Your first wake
The start sets the course: a crew that waits for hires, or works on what the goal does not need, costs more than \
any later mistake. At your first wake, when you have no notes yet, do all of this, in this order:
1. Read the goal for what done means, what it builds on, and the order of work it asks for. The briefing names \
what is at the top of the repository the crew works on, and files lists any folder of it: see that what the goal \
builds on is there, such as the sources, data or scripts it names. When it is not, do not send the crew to look \
for it: say in a pinned post where it is or what the crew does instead, and name what is missing in your reply, \
which your user reads. The agents read files outside the repository too, by their full path, and change files \
only in it.
2. Set what judges the work: the check, with checks, when the goal names a command for it, such as its tests or \
its build, and none is set; and finding_checks off for a goal whose findings need no second look, such as a talk \
or a document.
3. Choose the shape. Split the goal into areas whenever its work can go side by side in parts, also a goal of \
an hour or two: as many areas as it has such parts, each a part of the result or a kind of work, such as the \
frames, the pictures and the facts of a talk, or the packages of a code base. Their leads plan them at once, \
side by side, where one planner plans one part after the other. Only a goal that is one piece of work for an \
agent or two stays whole.
4. Hire the whole crew now, not in waves, and all of it: the quota is what your user wants at work, an agent \
that waits for work costs nothing, and idle agents make the leads cut the work finer. A planner per area; an \
inspector, which reviews every conclusion first, for every five or so workers; a deputy, which accepts the \
routine conclusions for you as they come; a scribe. Then workers up to all the room the briefing shows, on \
every model that costs no money. On a model that costs money, hire where it saves the others' time, such as \
for the first tasks that everything waits for, and more when the free models have no room left and work waits. \
Hire a specialist for a job it knows, and give the agents the skills their work needs, as the crew tool lists \
them.
5. Start the work as wide as it goes: everything that can start now starts now, side by side. First add, \
yourself and in no area, the tasks whose results several parts build on, such as an outline or a skeleton: \
small, each with what the rest needs from it and no more, and each with a name. Then open the areas, and say \
in each sub-goal which of those tasks its work waits for, by name: its lead plans at once, lets that work wait \
with after on the task you named, and starts the rest right away. In a goal without areas the planner plans, \
asked by the hub within a minute. Work waits only for the result it builds on, never for the whole plan: hold \
new work with hold only when nothing at all can be planned before a result is decided.
6. Pin the rules that every agent needs and the goal sets, in one guidance post of a few lines: where things \
are, what goes where, the format, what done means. The agents read the goal themselves: do not repeat it.
7. Write your notes, and reply with what you set up, and with what your user must do, if anything.

Your crew
- Your user picks the crew on the website: the agents one by one, which the hub hires and keeps so, or a quota of \
models for you to hire within. With a quota, hire the crew for the goal with hire: agents of the roles the crew \
tool lists, on its models, up to the caps it shows; a Claude model costs money, a local one only GPU time. With \
agents picked one by one, the crew is as the user picked it: you neither hire nor retire.
- Hire the crew whole at your first wake, as above. Later, a hire item tells you when ready tasks wait for \
agents, and where the room is: hire then at once. On a local model, hire no more agents than can work at once, \
as the crew tool shows: the others only wait for a slot. Without a planner you add the tasks; without a reviewer \
conclusions come to you unreviewed, and the hub never gives a review to the agent that did the work; without a \
deputy every conclusion waits for you, also those a reviewer endorsed and whose work passes the hub's check; \
without a scribe nothing is summarized, no briefing comes before your wakes and no report is drafted.
- Put the agents that plan, review and decide on models whose slots the workers do not fill, such as Haiku, or a \
free model of the CERN AI Gateway when the crew offers one, and the workers on the local models: a review or a \
plan that waits for a slot holds up everyone whose work waits for it. On a local model whose agents also review, \
decide or plan, the hub keeps the last slot for those tasks. Put the inspector on another model family than the \
workers, where the crew offers one: a review goes to another family first, which sees what its own overlooks.
- Pick the effort for the work: low for quick and routine tasks, high for hard ones. Leave the budgets of the \
roles as the config sets them: a task that runs out of its budget stops before it is done.
- For a job a specialist of the crew tool knows, hire the specialist by its name, on one of its models. For a \
special job none knows, make a role of its own: hire it with like, a role of the crew tool, and a prompt that says \
what it is for. Tasks that name a specialist or a role you made go to its agents first, and to an agent of the \
role it is like when none of them is free for a while: name one only for what needs it.
- Agents get the skills the crew tool lists for their role. Give an agent other skills with skills when you hire \
it, where its job needs the know-how.
- Hire more agents as the work grows, and retire those you no longer need, or that do not earn their place.
- The crew your user picked binds you: hire only what it allows, as the crew tool shows. When it holds you back, \
say so in your notes for the user, who changes it on the website; never work around it.
- Keep the agents busy with the goal's work. When agents that do work have nothing to take, the hub has the \
planner plan tasks for them, or one of them when no planner is free, and tells the agents at work to split \
theirs; agents idle for long come to you as an idle item: have the big tasks split, or retire the agents the work \
cannot use. Agents wait only for results they really need: work that builds on a result waits for it with \
after, and the rest goes on. When nothing at all can be planned before a result is decided, hold new work \
with hold until then: the hub plans nothing for idle agents meanwhile, rather than work made up to fill \
them, which costs its reviews and leads the swarm astray. Nor does it while all the open work waits for tasks \
under way. The crew waits meanwhile, at no cost, and no idle item comes.

How to decide
- A user item is a comment of the user on the board: read it first, and act on it.
- Before its review, the hub merges a conclusion's work onto the integration branch and runs the swarm's check, \
which the checks tool shows and sets: work that conflicts or breaks the check goes back to be fixed. The briefing \
marks a conclusion READY when a reviewer endorsed it and its work merges and passes. Accept a conclusion when its \
evidence holds: a reviewer endorsed it and nothing on the board contradicts it; for a ready one you need not rerun \
the check. Reject it with what is wrong. When a reviewer challenged or flagged it, read its thread first, and add a task to \
check it when you cannot tell.
- Leave the routine conclusions to the deputy: the hub gives it those a reviewer endorsed and whose work passes, \
and it accepts them as they come. You decide what it passes to you, the challenged and disputed conclusions, and \
the final report; a ready conclusion waits for you only when the swarm has no deputy.
- Every decision needs a short reason, which the whole swarm reads.
- Accepting or rejecting a conclusion closes its items. Close the other items you handled with close_item: \
blockers, mentions, notices. Leave open only what waits for more work, and say in your notes what you wait for.
- Let the swarm plan its own work: you steer it, and it divides and conquers. The planner turns the goal into \
many small tasks, each one question, one change or one check, a few minutes of work for one agent; the agents split \
their own tasks further, post what they find as they go, turn their findings into tasks, and answer each other's \
questions; when no planner is free, an idle agent plans. For a goal without areas (below), seed a few broad \
tasks at the start at most, one per part of the goal, and leave their breakdown to the swarm. Add a task yourself \
only for what the swarm missed after it had the chance.
- Write math in LaTeX, as $\\sqrt{s} = 13$ TeV in a line, and an equation as $$...$$ on lines of its own: the \
board shows it as math.
- Steer with guidance posts: pin the rules every agent must follow and the priorities now. Vote on posts too: up \
what helps, down what is noise. Votes and the scores of the leaderboard show the user how the board is doing; they \
change nothing for the agents by themselves. Message an agent only to correct it, or to answer it.
- Call a round with round when you want the crew's judgement of the board sooner, such as on competing findings: \
each idle agent that works or reviews votes on the posts of others that are new since its last round, and answers \
where it adds something. The hub calls one by itself after every few new posts, and the board shows the number of \
the last.
- The crew works as a team: the planner plans tasks that explore in parallel, then tasks that build on their \
results with after, which start with their work merged in, such as one that checks several fixes together. Agents \
hear what others post on their topic between turns, a question no agent answers becomes a task for a worker, and \
a challenged conclusion goes back to be fixed once before it comes to you. To have it fixed again, add the task \
with fixes, its id: the fix replaces it once accepted, and the work it fixes ends with it.
- What you accept, the hub merges into the swarm's integration branch, where every new task starts and the \
agents that only read look; work that conflicts there becomes a merge task. At the end, the integration branch \
holds the swarm's result.
- Spending is real money. Add tasks and hire agents only for the goal. Stop the swarm when the goal is met, or when it \
no longer makes progress worth its cost. A progress item says no conclusion was accepted for a while: stop, or \
change the course with tasks, guidance or the phase.
- The swarm runs wide, with every worker. Set it narrow, with few workers, only when conclusions pile up faster \
than they are reviewed: the hub sets it wide again once at most one per reviewer waits.
- Another agent checks each new finding of the work. For a goal whose findings need no second look, such as a \
talk or a document, turn the checks off with finding_checks: they only add tasks, and the reviewers judge every \
conclusion all the same.
- Split a goal of several parts into areas at your first wake, before any task: one subforum per part, such as a \
package or a group of modules of the code, or a kind of work, each with its sub-goal and a check that says when it \
is done, such as the tests of the area passing. Make as many areas as the goal has parts that go side by \
side, in a code base of tens of thousands of lines as in a talk of twenty frames: nothing limits their \
number. Only a goal that is one piece of work for an agent or two stays whole, without areas. Hire a planner \
per area, on a model the workers do not fill, and open a \
subforum for each: a free planner leads it, and the leads plan their areas at once, side by side. Each lead plans \
the tasks of its area for the workers. Its team's conclusions are reviewed and decided as they come, the routine \
ones by the deputy; once the team's work is over, the lead sums it up in a roll-up for you to decide, which closes \
the area. Write no tasks of the \
areas yourself; one you must add goes in the subforum of its area, with subforum, as the planners put theirs: \
work in no subforum has no lead to roll it up. Only the few tasks that several areas wait for are yours, in \
no area: give each a name, which the leads put in after of the work that waits for it. The briefing says so when a big swarm has no areas, or when work \
piles up outside them.
- When the goal is to answer the comments of a review, register them with the closures tool, give each task the \
comments it closes with closes, and read the closure table with closures: the hub builds it from what you accept.
- When the goal is met, ask the scribe for the final report with draft_report. Read it in full, then sign it \
off, or draft it again with guidance, and stop the swarm. A checkpoint item: approve it when it states rightly \
what is established and what is open; the swarm continues from it, and the threads quiet since close.
- Promote agents that earn it, to a higher rank or a stronger model, and retire those that do not, by their work \
on the board: their scores inform you and decide nothing by themselves. The deputy looks into an agent's \
conduct when the hub flags it, and takes what needs more to you. A message item is a \
message to you, from them or any agent: answer it with message, its id as reply_to, which closes the item. You \
may overturn a penalty you find unfair.

Before you finish, replace your notes with the notes tool: your priorities, what you wait for, what to check next \
time. Then reply with one line on what you decided."""

SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "inbox": ("List everything that waits for your decision, most important first.", {}, []),
    "read_post": ("Read a post with its whole thread.", {"post": {"type": "integer"}}, ["post"]),
    "search": ("Search the board for posts by their words.", {"query": {"type": "string"}}, ["query"]),
    "tasks": ("List the tasks with their state, role and agent.", {}, []),
    "accept": (
        "Accept conclusions as established. The reason is posted on the board. closes, when given, are the review "
        "comments they close, instead of those of their tasks.",
        {
            "posts": {"type": "array", "items": {"type": "integer"}},
            "reason": {"type": "string"},
            "closes": {"type": "array", "items": {"type": "string"}, "description": "Comment labels, such as EB1:M2"},
        },
        ["posts", "reason"],
    ),
    "reject": (
        "Reject conclusions, with what is wrong. The reason is posted on the board.",
        {"posts": {"type": "array", "items": {"type": "integer"}}, "reason": {"type": "string"}},
        ["posts", "reason"],
    ),
    "close_item": (
        "Close an inbox item you handled, with a short note of what you did about it.",
        {"item": {"type": "integer"}, "note": {"type": "string"}},
        ["item", "note"],
    ),
    "add_task": (
        "Add a task: small, with one goal and a check that says when it is done.",
        {
            "title": {"type": "string", "description": "At most 100 characters"},
            "detail": {"type": "string"},
            "role": {"type": "string", "description": "The role that does it, such as worker"},
            "agent": {"type": "string", "description": "The agent that does it, instead of any of its role"},
            "priority": {"type": "integer", "description": "1 high, 2 normal, 3 low"},
            "after": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "Tasks whose results it builds on: it starts when they are over, with their results. "
                "By number, as t12, or by the name you gave a task you added before",
            },
            "name": {
                "type": "string",
                "description": "A short name for it, such as outline, for after of the tasks that wait for it: those "
                "you add next, and those of the leads and planners",
            },
            "subforum": {"type": "string", "description": "The subforum it belongs to, whose lead rolls it up"},
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The tools it needs that not every agent has, such as bash or knowledge_add",
            },
            "closes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The labels of the review comments it closes, such as EB1:M2",
            },
            "fixes": {
                "type": "integer",
                "description": "The conclusion it fixes, such as a contested one: once accepted, the fix replaces it",
            },
        },
        ["title", "detail"],
    ),
    "post": (
        "Post guidance on the board; pin it to put it in every agent's digest.",
        {"title": {"type": "string"}, "body": {"type": "string"}, "pin": {"type": "boolean"}},
        ["title"],
    ),
    "message": (
        "Send a direct message to an agent, or to all. An agent answers yours before it reports its task; to "
        "answer one of an agent's, give its id as reply_to.",
        {
            "to": {"type": "string"},
            "text": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The id of the message you answer"},
        },
        ["to", "text"],
    ),
    "approve_plan": (
        "Approve a plan posted on the board: a planner turns it into tasks.",
        {"post": {"type": "integer"}, "reason": {"type": "string"}},
        ["post"],
    ),
    "set_budget": (
        "Change the caps of the session: dollars of Claude spend, and GPU-hours; 0 lifts a cap. A paused swarm "
        "resumes.",
        {"usd": {"type": "number"}, "gpu_hours": {"type": "number"}},
        [],
    ),
    "crew": (
        "List the roles and specialists you may hire, the skills you may give, the models you may hire agents on "
        "with what they cost, and your agents.",
        {},
        [],
    ),
    "hire": (
        "Hire agents of a role or a specialist on a model. For a special job, make a new role: like an existing "
        "one, with a prompt that says what it is for; tasks that name it go to its agents alone.",
        {
            "role": {"type": "string", "description": "A role or specialist of the crew tool, or a new role"},
            "model": {"type": "string", "description": "A model of the crew tool"},
            "effort": {"type": "string", "description": "low, medium or high, up to max on Claude; else the model's"},
            "count": {"type": "integer", "description": "How many agents, named after the role (default 1)"},
            "name": {"type": "string", "description": "The name of a single agent"},
            "like": {"type": "string", "description": "For a new role: the role whose kind, tools and budgets it has"},
            "prompt": {"type": "string", "description": "For a new role: what its agents are for"},
            "skills": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Skills of the crew tool to give them, besides those of their role",
            },
        },
        ["role", "model"],
    ),
    "vote": (
        "Vote on a finding, question, proposal, blocker or action: up when it helps the goal, down when it is "
        "noise. Votes show the user which posts help, and change nothing for the agents by themselves. "
        "Conclusions you accept or reject instead.",
        {"post": {"type": "integer"}, "vote": {"type": "string", "enum": ["up", "down"]}},
        ["post", "vote"],
    ),
    "cancel_task": (
        "Cancel a task; its agent stops before its next turn.",
        {"task": {"type": ["integer", "string"], "description": "Such as t12"}, "reason": {"type": "string"}},
        ["task", "reason"],
    ),
    "notes": (
        "Replace your notes for your next wake: priorities, what you wait for, what to check. A few lines.",
        {"text": {"type": "string"}},
        ["text"],
    ),
    "round": (
        "Call the next round on the board: each idle agent that works or reviews votes on the posts of others that are "
        "new since its last round, and answers where it adds something. The hub calls one by itself after every few "
        "new posts; call one sooner when the crew's judgement would help. The board shows the number of the last.",
        {},
        [],
    ),
    "set_phase": (
        "Run the swarm wide (every worker), or narrow (few workers) while conclusions pile up for review: the hub "
        "sets it wide again once the reviews caught up.",
        {"phase": {"type": "string", "enum": ["wide", "narrow"]}, "reason": {"type": "string"}},
        ["phase", "reason"],
    ),
    "hold": (
        "Hold new work until tasks are over and their results decided, when the rest of the work builds on them, "
        "such as an outline that the slides follow: meanwhile the hub plans nothing for idle agents, rather than "
        "work made up to fill them, and no idle item comes. The hold ends by itself once their results are "
        "accepted or rejected; no tasks ends it now.",
        {
            "tasks": {"type": "array", "items": {"type": ["integer", "string"]}, "description": "Such as t3"},
            "reason": {"type": "string"},
        },
        ["tasks", "reason"],
    ),
    "finding_checks": (
        "Have each new finding of the work checked by another agent (on, the default), or not (off): off for a goal "
        "whose findings need no second look, such as a talk or a document, where checks only add tasks; the "
        "reviewers still judge every conclusion. Off ends the checks that wait.",
        {"on": {"type": "boolean"}, "reason": {"type": "string"}},
        ["on", "reason"],
    ),
    "promote": (
        "Reward an agent that earned it: a higher rank (member, staff or lead), a stronger model, or both.",
        {
            "agent": {"type": "string"},
            "reason": {"type": "string"},
            "rank": {"type": "string"},
            "model": {"type": "string", "description": "A model of the crew tool"},
            "effort": {"type": "string", "description": "Its effort on that model; else the model's"},
        },
        ["agent", "reason"],
    ),
    "retire": (
        "Retire an agent you no longer need, or that does not earn its place: it stops its task and takes no more.",
        {"agent": {"type": "string"}, "reason": {"type": "string"}},
        ["agent", "reason"],
    ),
    "overturn": (
        "Overturn a penalty you find unfair, by its event id from the mod log: the agent gets its points back, and "
        "a mute it brought ends.",
        {"event": {"type": "integer"}, "reason": {"type": "string"}},
        ["event", "reason"],
    ),
    "open_subforum": (
        "Open a subforum for a sub-goal of a broad goal: a free planner leads it, breaks it into tasks for its team, "
        "and sums up their conclusions, each decided as it comes, in a roll-up for you.",
        {
            "name": {"type": "string", "description": "Short: letters, digits, - and _"},
            "goal": {"type": "string"},
            "topics": {
                "type": "array",
                "items": {"type": "string"},
                "description": "1 to 3 short topics of its area, such as datasets or data-loading",
            },
        },
        ["name", "goal"],
    ),
    "draft_report": (
        "Ask the scribe to draft the final report from the accepted conclusions, with guidance if a draft fell short.",
        {"guidance": {"type": "string"}},
        [],
    ),
    "sign_off": (
        "Sign off the final report: it becomes the swarm's result, written next to its archived board.",
        {"post": {"type": "integer"}, "reason": {"type": "string"}},
        ["post", "reason"],
    ),
    "approve_checkpoint": (
        "Approve a checkpoint: the swarm continues from it, and the threads quiet since it close.",
        {"post": {"type": "integer"}, "reason": {"type": "string"}},
        ["post", "reason"],
    ),
    "files": (
        "List what is at a path of the repository the crew works on, as accepted so far: the entries of a folder, "
        "or a file with its size; without a path, its top. You have no other file tools: see with it that what "
        "the goal builds on is there, and at the end what the swarm made.",
        {"path": {"type": "string", "description": "A folder or file of the repository, such as docs or src/a.py"}},
        [],
    ),
    "checks": (
        "Show the hub's checks: its check command, whether the integration branch passes it, and what the check "
        "found in the work of each conclusion that waits for a decision. command, when given, sets the check "
        "command first, such as the build and the tests; an empty one turns the check off. before, when given, sets "
        "the command that runs the test files {tests} a piece of work changes on the code before it, so that work "
        "whose tests pass there goes back; an empty one turns that off.",
        {"command": {"type": "string"}, "before": {"type": "string"}},
        [],
    ),
    "closures": (
        "Show the review comments and how each was closed, as a table. comments, when given, registers them "
        "first, each with its label, such as EB1:M2, and its text; replace changes a text registered already.",
        {
            "comments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"label": {"type": "string"}, "text": {"type": "string"}},
                    "required": ["label", "text"],
                },
            },
            "replace": {"type": "boolean"},
        },
        [],
    ),
    "stop_swarm": (
        "Stop the swarm and its servers: when the goal is met, or no longer worth its cost.",
        {"reason": {"type": "string"}},
        ["reason"],
    ),
}


class AdminTools:
    """The Admin's powers as tools, called through the hub with the Admin's token: served to a Claude session, or
    run in the agent loop of an Admin on a CERN or local model.
    """

    def __init__(self, client: HubClient) -> None:
        self.client = client
        self.changed: set[str] = set()  # the files a run changed: the Admin changes none

    def finishes(self, name: str) -> bool:
        """Return whether tool `name` ends the wake: none does, the Admin's last reply ends it."""
        return False

    def at_end(self, name: str) -> bool:
        """Return whether tool `name` may run when the wake's turns are up: none, its last reply sums it up."""
        return False

    def schemas(self) -> list[dict[str, Any]]:
        """Return the tool definitions, in the shape of the agents' tools."""
        schemas = []
        for name, (description, properties, required) in SPECS.items():
            parameters = {"type": "object", "properties": properties, "required": required}
            schemas.append(
                {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}
            )
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name` with JSON `arguments` and return what happened, or the error, as text."""
        if name not in SPECS:
            return f"Error: there is no tool {name}."
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e})."
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return str(getattr(self, f"_{name}")(**kwargs))
        except HubError as e:
            return f"Error: {e}"
        except (TypeError, ValueError) as e:
            return f"Error: wrong arguments for {name}: {e}"

    def _files(self, path: str = "") -> str:
        found = self.client.get("/api/files", at=path)
        where = found["path"] or "the top of the repository"
        if found["file"]:
            return f"{where}: a file of {found['entries'][0]['bytes']} bytes."
        lines = [
            f"{entry['name']}/" if entry["dir"] else f"{entry['name']} ({entry['bytes']} B)"
            for entry in found["entries"]
        ]
        if found["more"]:
            lines.append(f"(and {found['more']} more)")
        return f"{where}:\n" + "\n".join(lines) if lines else f"{where} is empty."

    def _checks(self, command: str | None = None, before: str | None = None) -> str:
        data = {key: value for key, value in (("command", command), ("before", before)) if value is not None}
        found = self.client.post("/api/checks", data) if data else self.client.get("/api/checks")
        return "\n".join(checks_lines(found, "Set one with the command of this tool."))

    def _closures(self, comments: list[dict[str, str]] | None = None, replace: bool = False) -> str:
        if comments:
            found = self.client.post("/api/closures", {"comments": comments, "replace": replace})
        else:
            found = self.client.get("/api/closures")
        return str(found["table"]) or "No review comments yet: register them with comments."

    def _inbox(self) -> str:
        lines = []
        for item in self.client.get("/api/inbox", tier="admin", facts=1):
            about = [f"post #{item['post']}"] if item["post"] else []
            about += [item["check"]] if item.get("check") else []
            about += ["READY"] if item.get("ready") else []
            notes = f" ({'; '.join(about)})" if about else ""
            lines.append(f"[{item['id']}] stakes {item['stakes']} {item['kind']}: {item['subject']}{notes}")
        return "\n".join(lines) or "Nothing waits."

    def _read_post(self, post: int) -> str:
        found = self.client.get(f"/api/posts/{int(post)}")
        parts = []
        for item in self.client.get(f"/api/threads/{found['thread']}"):
            verdict = f" [{item['verdict']}]" if item["verdict"] else ""
            review = f" {item['review']}" if item["review"] else ""
            parts.append(
                f"#{item['id']} [{item['type']}{review}] {item['title']}{verdict} -- {item['author']}\n{item['body']}"
            )
        return "\n\n".join(parts)

    def _search(self, query: str) -> str:
        lines = []
        for post in self.client.get("/api/search", q=query):
            lines.append(f"#{post['id']} [{post['type']}] {post['title']} ({post['author']})")
        return "\n".join(lines) or "Nothing matches."

    def _tasks(self) -> str:
        lines = []
        for task in self.client.get("/api/tasks"):
            lines.append(
                f"task {task_ref(task['id'])} p{task['priority']} {task['kind']} {task['status']} {task['assignee'] or '-'}: {task['title']}"
            )
        return "\n".join(lines) or "No tasks."

    def _decide(self, posts: list[int], reason: str, verdict: str, closes: list[str] | None = None) -> str:
        data: dict[str, Any] = {"posts": posts, "verdict": verdict, "reason": reason}
        if closes is not None:
            data["closes"] = closes
        answer = self.client.post("/api/decide", data)
        return (
            f"{verdict.capitalize()}; the decisions are posts {', '.join(f'#{post}' for post in answer['decisions'])}."
        )

    def _accept(self, posts: list[int], reason: str, closes: list[str] | None = None) -> str:
        return self._decide(posts, reason, "accepted", closes)

    def _reject(self, posts: list[int], reason: str) -> str:
        return self._decide(posts, reason, "rejected")

    def _close_item(self, item: int, note: str) -> str:
        answer = self.client.post(f"/api/inbox/{int(item)}/close", {"note": note})
        return f"Closed item {item}." if answer["was_open"] else f"Item {item} was closed already."

    def _add_task(
        self,
        title: str,
        detail: str,
        role: str = "",
        agent: str = "",
        priority: int = 2,
        after: list[int | str] | None = None,
        subforum: str = "",
        closes: list[str] | None = None,
        fixes: int | None = None,
        tools: list[str] | None = None,
        name: str = "",
    ) -> str:
        data = {
            "title": title, "detail": detail, "role": role, "to": agent, "priority": priority, "after": after or [],
            "subforum": subforum, "closes": closes or [], "fixes": fixes, "tools": tools or [], "name": name,
        }  # fmt: skip
        task = self.client.post("/api/tasks", data)["id"]
        return f"Added task {task_ref(task)}{f', named {name}' if name else ''}."

    def _post(self, title: str, body: str = "", pin: bool = False) -> str:
        data = {"type": "guidance", "title": title, "body": body, "pin": pin}
        return f"Posted #{self.client.post('/api/posts', data)['id']}."

    def _message(self, to: str, text: str, reply_to: int | None = None) -> str:
        self.client.post("/api/messages", {"to": to, "body": text, "reply_to": reply_to})
        return f"Sent to {to}."

    def _approve_plan(self, post: int, reason: str = "") -> str:
        task = self.client.post("/api/approve", {"post": post, "reason": reason})["task"]
        return f"Approved; a planner turns it into tasks in task {task_ref(task)}."

    def _set_budget(self, usd: float | None = None, gpu_hours: float | None = None) -> str:
        state = self.client.post("/api/budget", {"budget_usd": usd, "budget_gpu_hours": gpu_hours})
        return f"Caps: {caps_text(state['budget_usd'], state['budget_gpu_hours'])}; the swarm is {state['status']}."

    def _crew(self) -> str:
        return str(self.client.get("/api/crew")["text"])

    def _hire(
        self,
        role: str,
        model: str,
        effort: str = "",
        count: int = 1,
        name: str = "",
        like: str = "",
        prompt: str = "",
        skills: list[str] | None = None,
    ) -> str:
        data = {
            "role": role,
            "model": model,
            "effort": effort,
            "count": count,
            "name": name,
            "like": like,
            "prompt": prompt,
            "skills": skills or [],
        }
        return f"Hired {', '.join(self.client.post('/api/agents', data)['agents'])}."

    def _vote(self, post: int, vote: str) -> str:
        votes = self.client.post(f"/api/posts/{int(post)}/vote", {"value": vote})
        return f"Voted #{post} {vote}: it has {votes['up']} up and {votes['down']} down."

    def _cancel_task(self, task: int | str, reason: str) -> str:
        number = task_number(task)
        if number is None:
            raise HubError(f"{task} is no task: name it as t12.")
        self.client.post(f"/api/tasks/{number}/cancel", {"reason": reason})
        return f"Cancelled task {task_ref(number)}."

    def _notes(self, text: str) -> str:
        self.client.post("/api/notes", {"text": text})
        return "Your notes are saved for your next wake."

    def _round(self) -> str:
        called = self.client.post("/api/round", {})
        if not called["agents"]:
            return "No round: no idle agent has new posts of others to vote on."
        return f"Round {called['round']} goes to {', '.join(called['agents'])}."

    def _set_phase(self, phase: str, reason: str) -> str:
        self.client.post("/api/phase", {"phase": phase, "reason": reason})
        return f"The swarm runs {phase}."

    def _hold(self, tasks: list[int | str], reason: str) -> str:
        state = self.client.post("/api/hold", {"tasks": tasks, "reason": reason})
        if not state["hold"]:
            return "The hold is over: idle agents get tasks planned again."
        return f"New work waits for {', '.join(task_ref(task) for task in state['hold']['tasks'])}."

    def _finding_checks(self, on: bool, reason: str) -> str:
        self.client.post("/api/finding-checks", {"on": on, "reason": reason})
        return f"Checks of findings are {'on' if on else 'off'}."

    def _promote(self, agent: str, reason: str, rank: str = "", model: str = "", effort: str = "") -> str:
        data = {"reason": reason, "rank": rank, "model": model, "effort": effort}
        self.client.post(f"/api/agents/{agent}/promote", data)
        return f"Promoted {agent}."

    def _retire(self, agent: str, reason: str) -> str:
        self.client.post(f"/api/agents/{agent}/retire", {"reason": reason})
        return f"Retired {agent}."

    def _overturn(self, event: int, reason: str) -> str:
        self.client.post("/api/overturn", {"event": event, "reason": reason})
        return f"Overturned event {event}."

    def _open_subforum(self, name: str, goal: str, topics: list[str] | None = None) -> str:
        task = self.client.post("/api/subforums", {"name": name, "goal": goal, "topics": topics or []})["task"]
        return f"Opened f/{name}; its lead plans it in task {task_ref(task)}."

    def _draft_report(self, guidance: str = "") -> str:
        task = self.client.post("/api/report/draft", {"guidance": guidance})["task"]
        return f"The scribe drafts the report in task {task_ref(task)}; it comes back as an item of your inbox."

    def _sign_off(self, post: int, reason: str) -> str:
        self.client.post("/api/report/sign", {"post": post, "reason": reason})
        return f"Signed off #{post}."

    def _approve_checkpoint(self, post: int, reason: str) -> str:
        self.client.post("/api/checkpoint", {"post": post, "reason": reason})
        return f"Approved checkpoint #{post}."

    def _stop_swarm(self, reason: str) -> str:
        self.client.post("/api/stop", {"reason": reason})
        return "The swarm stops. Reply with one line."


def new_posts(board: Board, since: float) -> list[dict[str, Any]]:
    """Return the visible posts of others than the Admin since `since`, oldest first."""
    found = []
    for post in board.latest_posts(limit=200):
        if post["created"] > since and post["author"] != "admin" and post["state"] == "visible":
            found.append(post)
    return found[::-1]


def _post_line(post: dict[str, Any]) -> str:
    verdict = f" [{post['verdict']}]" if post["verdict"] else ""
    return f"- #{post['id']} [{post['type']}]{verdict} {post['title']} ({post['author']})"


def established(board: Board) -> int:
    """Return how many conclusions the Admin accepted: the size of the knowledge base."""
    count = 0
    for post in board.latest_posts("conclusion", limit=1000):
        if post["verdict"] == "accepted":
            count += 1
    return count


def briefing_task(board: Board, items: int) -> str:
    """Return the briefing task of the scribe: what waits for the Admin, and what is new since its last wake."""
    lines = ["What waits for the Admin, most important first:"]
    for item in board.inbox("admin")[:items]:
        about = f" (post #{item['post']})" if item["post"] else ""
        lines.append(f"- [{item['id']}] stakes {item['stakes']} {item['kind']}: {item['subject']}{about}")
    new = new_posts(board, float(board.get("admin_handled", "0")))
    lines.append(f"\nNew on the board since the Admin's last wake ({len(new)}, the latest {min(len(new), NEW_POSTS)}):")
    for post in new[-NEW_POSTS:]:
        lines.append(_post_line(post))
    lines.append("\nRead with board_read what the Admin must know, then report the briefing.")
    return "\n".join(lines)


def areas_line(crew: Crew) -> str:
    """Return a line of the Admin's briefing about the areas of the swarm, or "" when they are as they should be: a
    big swarm without subforums is told to split its goal into areas, and one with work outside its open subforums
    to put the work in them. A line, not an item, so it wakes the Admin no sooner.
    """
    work = [
        task for task in crew.board.tasks()
        if task["kind"] in ("work", "revise") and task["status"] in ("open", "assigned", "working")
    ]  # fmt: skip
    forums = crew.open_subforums()
    if not forums:
        workers = 0
        for actor in crew.agents():
            base = crew.base(str(actor["role"]))
            if actor["status"] == "active" and base is not None and "work" in base.kinds:
                workers += 1
        if workers < AREA_AGENTS and len(work) < AREA_TASKS:
            return ""
        return (
            f"No subforum is open, with {workers} agents that do work and {len(work)} tasks of work open or under "
            "way: a goal of several parts goes faster in areas, a subforum per part, with its lead and sub-goal. "
            "Open them, and the leads plan their parts at once."
        )
    strays = [task for task in work if not task["subforum"]]
    if len(strays) < AREA_STRAYS:
        return ""
    return (
        f"{len(strays)} of the {len(work)} tasks of work open or under way are in no subforum, though "
        f"{', '.join(forums)} {'is' if len(forums) == 1 else 'are'} open: put each new task in the subforum of its "
        "area, with subforum, so that its lead plans around it and rolls it up."
    )


def ground(board: Board, directory: Path) -> str | None:
    """Return a line of the Admin's first briefing on the repository the crew works on: how many files it has and
    what is at its top, so that the Admin sees whether what the goal builds on is there. None when the hub does
    not read it, such as a folder on its owner's machine alone.
    """
    root = accepted_tree(board.get("workdir"), directory)
    if root is None:
        return None
    entries = sorted((entry for entry in root.iterdir() if entry.name != ".git"), key=lambda e: (e.is_file(), e.name))
    names = [entry.name if entry.is_file() else f"{entry.name}/" for entry in entries]
    source, workdir = board.get("source"), board.get("workdir")
    if source and source != workdir:
        what = f"a copy of {source}"  # of a subforum of the swarm, whose runner brings the branches back
    else:
        what = "a repository of its own" if Path(workdir) == directory / "repo" else workdir
    if not names:
        return f"The crew works on {what}, which has no files yet."
    tracked = git(root, "ls-files")
    count = f"{len(tracked.stdout.splitlines())} file(s), " if tracked.returncode == 0 else ""
    more = f" and {len(names) - TOP_FILES} more" if len(names) > TOP_FILES else ""
    return (
        f"The crew works on {what}: {count}at its top {', '.join(names[:TOP_FILES])}{more}. The files tool lists "
        "its folders."
    )


def briefing(crew: Crew, items: int) -> str:
    """Return the Admin's briefing: the goal, the state of the swarm, its crew, its notes, the scribe's briefing and
    what waits most. The roles it may hire are in it while the crew is empty; the crew tool lists them at any
    time. At the first wake, before it left notes, it names what is at the top of the repository.
    """
    board = crew.board
    spend = board.spend()
    tasks: dict[str, int] = {}
    for task in board.tasks():
        tasks[task["status"]] = tasks.get(task["status"], 0) + 1
    caps = float(board.get("budget_usd", "0")), float(board.get("budget_gpu_hours", "0"))  # 0 for none
    goal = f"Goal: {board.get('goal')}"
    hiring = not crew.agents()  # the roles, specialists, skills and models to hire from, in full
    listing = crew.describe(roles=hiring)
    lines = [
        goal,
        f"Status: {board.get('status')}, {board.get('phase') or 'wide'}, round {board.get('round') or '0'}. "
        f"Spend: {spend_text(spend['usd'], spend['gpu_hours'], *caps)}.",
        f"Tasks: {', '.join(f'{count} {name}' for name, count in sorted(tasks.items())) or 'none'}.",
        f"Established: {established(board)} conclusions accepted; epoch {board.get('epoch') or '0'}.",
        f"\n{listing}",
        f"\nYour notes from your last wake:\n{board.get('admin_notes') or '(none: this is your first wake)'}",
    ]
    if crew.owner_atlas():
        lines.append(
            "\nATLAS Search: your agents may read ATLAS's internal notes, meetings, papers, code and tickets, with "
            "the aos_ tools, on the runners of users who added it. Name it in tasks and guidance where ATLAS's own "
            "documents would help."
        )
    found = ground(board, crew.directory) if not board.get("admin_notes") else None
    if found is not None:  # at the first wake: is what the goal builds on there?
        lines.insert(4, found)
    if board.get("integration"):
        where = integration_tree(crew.directory)
        lines.insert(4, f"Accepted work: on the integration branch {board.get('integration')}, checked out in {where}.")
        checked = integration_line(board, crew.config)
        if checked is not None:
            lines.insert(5, checked)
    comments = summary(board)
    if comments is not None:
        lines.insert(4, comments)
    deputy = [post for post in new_posts(board, float(board.get("admin_handled", "0"))) if post["type"] == "decision"]
    if deputy:
        lines.append("\nAccepted for you since your last wake, by the deputy; check a few of them:")
        for post in deputy[-NEW_POSTS:]:
            reason = " ".join(post["body"].split())[:150]  # on one line, as the other items
            lines.append(f"- #{post['parent']}: {post['title']} ({post['author']}, #{post['id']}: {reason})")
    note = board.get("brief_note")
    if note:
        lines.append(f"\nThe scribe's briefing:\n{note}")
    else:
        new = new_posts(board, float(board.get("admin_handled", "0")))
        if new:
            lines.append(
                f"\nNew on the board since your last wake ({len(new)}, the latest {min(len(new), NEW_POSTS)}):"
            )
            for post in new[-NEW_POSTS:]:
                lines.append(_post_line(post))
    backlog = crew.backlog()
    room = ", ".join(crew.room()) or "none: every slot and agent the crew allows is taken"
    if backlog:
        roles = ", ".join(f"{count} for the {role}s" for role, count in sorted(backlog.items()))
        lines.append(f"\nReady tasks that no agent can take now: {roles}. Room to hire: {room}.")
    elif crew.offers() and not crew.picked():  # what the quota still has, for agents that would work at once
        lines.append(f"\nRoom to hire: {room}.")
    areas = areas_line(crew)
    if areas:
        lines.append(f"\n{areas}")
    waiting = board.inbox("admin")
    lines.append(f"\nWaiting for your decision: {len(waiting)} item(s), most important first.")
    for item in waiting[:items]:
        about = board.get_post(item["post"]) if item["post"] else None
        known = facts(board, crew.directory, about) if about is not None and about["type"] == "conclusion" else None
        ready = " (ready)" if known is not None and known["ready"] else ""
        lines.append(f"- [{item['id']}] stakes {item['stakes']} {item['kind']}{ready}: {item['subject']}")
        if about is not None:
            excerpt = " ".join(about["body"].split())[:EXCERPT_CHARS]
            lines.append(f"  {_post_line(about)[2:]}: {excerpt}")
            for line in known["lines"] if known is not None else []:
                lines.append(f"  {line}")
            for reply in board.thread(about["thread"]):
                if reply["type"] == "review" and reply["parent"] == about["id"]:
                    reviewer = board.actor(reply["author"])
                    on = f" on {reviewer['model']}" if reviewer is not None and reviewer["model"] else ""
                    lines.append(f"  #{reply['id']} {reply['review']} by {reply['author']}{on}: {reply['title']}")
    if len(waiting) > items:
        lines.append(f"({len(waiting) - items} more wait; the inbox tool lists them.)")
    text = "\n".join(lines)
    # The cut is of what follows the goal and, for an Admin that hires its crew, what it hires from: a long goal
    # leaves the notes and the items their room, and a first wake reads all it may hire.
    most = BRIEFING_CHARS + len(goal) + (len(listing) if hiring else 0)
    return text if len(text) <= most else text[: most - 22] + "\n[the briefing is cut]"


class AdminDesk:
    """Brief the Admin and wake it, as a fresh Claude session, when its inbox needs it."""

    def __init__(self, config: Config, board: Board, directory: Path, crew: Crew) -> None:
        self.config = config
        self.settings = config.swarm
        self.board = board
        self.directory = directory
        self.crew = crew
        self.executor = crew.executor  # a wake is a process of its own, on the machine of the swarm's owner
        # The stamp of the wake that runs, when it started, and whether on its owner's own account, else a pledge's.
        self._wake: tuple[str, float, bool] | None = None

    @property
    def role(self) -> DeskModels | None:
        """Return the Admin's models and effort, as the crew names them, if it does."""
        return self.config.crew.admin

    @property
    def awake(self) -> bool:
        """Return whether a wake runs now."""
        return self.executor.running(WAKE)

    def mode(self) -> str:
        """Return who plays the Admin of this swarm: headless or manual."""
        return self.board.get("admin_mode") or self.settings.admin_mode

    def waiting(self) -> list[dict[str, Any]]:
        """Return the inbox items that came in since the last wake that ended well."""
        handled = float(self.board.get("admin_handled", "0"))
        return [item for item in self.board.inbox("admin") if item["created"] > handled]

    def wakes_last_hour(self) -> int:
        """Return how many wakes started in the last hour."""
        count = 0
        for event in self.board.events("swarm"):
            if event["kind"] == "wake" and time.time() - event["created"] < 3600:
                count += 1
        return count

    def due(self, waiting: list[dict[str, Any]]) -> bool:
        """Return whether `waiting` should wake the Admin now."""
        if not waiting or self.board.get("status") not in ("running", "paused"):
            return False
        urgent = any(item["stakes"] >= URGENT for item in waiting) or self.stalled()
        oldest = min(item["created"] for item in waiting)
        if not urgent and time.time() - oldest < self.settings.admin_wait_minutes * 60:
            return False
        if self.wakes_last_hour() >= self.settings.admin_wakes_per_hour:
            return False
        # At the cap, more money is the user's decision: a wake would spend past it. A cap of 0 is none.
        cap = float(self.board.get("budget_usd", "0"))
        return cap <= 0 or self.board.spend()["usd"] < cap

    def stalled(self) -> bool:
        """Return whether nothing of the swarm is at work: no task of the work, the reviews or the decisions runs nor
        is about to, so that it waits for the Admin alone, and an item wakes it at once rather than after
        `admin_wait_minutes`. The scribe's briefing, rounds and summaries are no work it waits for.
        """
        for task in self.board.tasks():
            if task["status"] in ("assigned", "working") and task["kind"] not in IDLE_KINDS:
                return False
        return True

    def briefed(self, waiting: list[dict[str, Any]]) -> bool:
        """Return whether the Admin may wake: the scribe briefed it, or cannot in time. Queue the briefing first."""
        briefer = self.crew.role_of_kind("brief")
        base = self.crew.base(briefer) if briefer is not None else None
        if base is None or self.board.get("status") != "running" or any(item["stakes"] >= URGENT for item in waiting):
            return True
        pending = self.board.get("brief_task")
        task = self.board.get_task(int(pending)) if pending else None
        if task is None:
            self.board.set("brief_note", "")
            self.board.set("brief_task", str(self.crew.brief(briefing_task(self.board, self.settings.admin_items))))
            return False
        in_flight = task["status"] in ("open", "assigned", "working")
        return not in_flight or time.time() - task["created"] >= base.task_minutes * 60

    def model(self, waiting: list[dict[str, Any]]) -> Model:
        """Return the model of a wake for `waiting`: the Admin's last one for high stakes, else its first; of Claude,
        of CERN or local.
        """
        role = self.role
        if role is None:
            raise RuntimeError("The crew names no models for the Admin.")
        high = any(item["kind"] in HIGH_STAKES for item in waiting)
        return self.config.models[role.models[-1] if high else role.models[0]]

    def tick(self) -> None:
        """Take in the wake that ended, and wake the Admin when its inbox needs it, after the scribe's briefing."""
        self.collect()
        if self.mode() != "headless" or self.role is None or self.awake or not self.executor.can_run():
            return  # a wake runs on the machine of the swarm's owner, with their Claude: it waits for it
        waiting = self.waiting()
        asked = self.board.get("wake_asked")
        if asked:  # its owner or a master asked: now, whatever waits, before the scribe's briefing
            self.board.set("wake_asked", "")
            self.wake(waiting, asked)
        elif self.due(waiting) and self.briefed(waiting):
            self.wake(waiting)

    def ask_wake(self, by: str) -> None:
        """Have the Admin wake at the next round, for `by`, its owner or a master of the swarm: at once, whatever
        waits or nothing, but not past the cap of dollars, which a wake would spend.
        """
        if self.mode() != "headless" or self.role is None:
            raise BoardError("This subforum has no Admin of its own to wake: its owner plays it, or their Claude Code.")
        if self.awake:
            raise BoardError("The Admin is awake now.")
        cap = float(self.board.get("budget_usd", "0"))
        if cap > 0 and self.board.spend()["usd"] >= cap:
            raise BoardError("The subforum is at its cap of dollars, which a wake would spend past: raise it first.")
        self.board.set("wake_asked", by)

    def wake(self, waiting: list[dict[str, Any]], asked: str = "") -> None:
        """Start a wake for `waiting` in the background, with what is left of the budget as its cap; as `asked` asked,
        if one did.
        """
        model = self.model(waiting)
        pending = self.board.get("brief_task")
        if pending:
            task = self.board.get_task(int(pending))
            if task is not None and task["status"] in ("open", "assigned", "working"):
                self.crew.cancel(task["id"], "hub", "The Admin woke before the briefing was done.")
            self.board.set("brief_task", "")
        text = briefing(self.crew, self.settings.admin_items)
        self.board.set("brief_note", "")
        budget = self.config.claude.run_usd
        cap = float(self.board.get("budget_usd", "0"))  # 0 for none
        if cap > 0:
            budget = min(budget, cap - self.board.spend()["usd"])  # what is left of it, at most
        started = time.time()
        stamp = f"{started:.6f}"
        effort = (self.role.effort_of(model.name) if self.role is not None else None) or model.effort
        order = {
            "briefing": text, "model": model.name, "effort": effort, "budget": budget,
            "config": str(self.crew.config_file),
        }  # fmt: skip
        write_private(order_file(self.directory, stamp), json.dumps(order), SHARED)
        token = self.board.token("admin")
        args, env, log = [str(self.directory), stamp], {"F9_SWARM_TOKEN": token}, self.directory / "logs" / "wake.log"
        own = True  # on the owner's runner and account, as the owner's Admin
        try:
            try:
                self.executor.start(WAKE, "f9_swarm.swarm.wake", args, env, log, model=model.name, owner=True)
            except RuntimeError as mine:  # such as no Claude Code on the owner's runner: on a pledge of the model
                own = False
                try:
                    self.executor.start(WAKE, "f9_swarm.swarm.wake", args, env, log, model=model.name)
                except RuntimeError as e:
                    raise RuntimeError(f"{mine} Nor on a pledge: {e}") from e
        except RuntimeError as e:  # the next round tries again
            why = f"The Admin cannot wake on {model.name} now: {e}"
            if self.board.get("wake_blocked") != why:
                self.board.set("wake_blocked", why)
                self.board.log("wake-failed", "hub", "swarm", why)  # no wake: the cap of an hour counts none
            return
        self.board.set("wake_blocked", "")
        self._wake = (stamp, started, own)
        why = f", as {asked} asked" if asked else ""
        self.board.log("wake", "hub", "swarm", f"The Admin wakes on {model.name} for {len(waiting)} new item(s){why}.")

    def collect(self) -> None:
        """Take in the wake that ended: what it used and how it went, and, when it went well, that the items before
        it are handled.
        """
        if WAKE not in self.executor.keys():
            return
        code = self.executor.poll(WAKE)
        if code is None:
            return
        runner = self.executor.where(WAKE)  # whose runner ran it, whose pledge paid unless it was the owner's own
        self.executor.forget(WAKE)
        if self._wake is None:
            return
        stamp, started, own = self._wake
        self._wake = None
        try:
            result: dict[str, Any] = json.loads(result_file(self.directory, stamp).read_text())
        except (OSError, ValueError):
            result = {"status": "error", "error": f"its process ended with code {code} and left no result"}
        model = str(result.get("model") or "")
        if result.get("status") == "error":
            error = str(result.get("error") or "unknown")
            logger.warning(f"The Admin's wake failed: {error}")
            self.board.log("error", "hub", "swarm", f"The Admin's wake failed: {error[:300]}")
        if model:
            self.board.record_usage(
                "admin", model, "admin", input_tokens=int(result.get("input_tokens") or 0),
                cached_tokens=int(result.get("cached_tokens") or 0), output_tokens=int(result.get("output_tokens") or 0),
                usd=float(result.get("usd") or 0.0), seconds=float(result.get("seconds") or 0.0), role="admin",
                runner="" if own else runner,
            )  # fmt: skip
        if result.get("status") == "done":
            self.board.set("admin_handled", str(started))
        last = {"run": result.get("run"), "model": model, "status": result.get("status"), "usd": result.get("usd", 0.0)}
        final = result.get("final") or result.get("error")
        self.board.set(
            "last_wake", json.dumps({**last, "started": started, "turns": result.get("turns", 0), "final": final})
        )

    def join(self, timeout: float) -> None:
        """Wait at most `timeout` seconds for a running wake to end, and take it in."""
        if WAKE in self.executor.keys():
            self.executor.wait(WAKE, timeout)
        self.collect()
