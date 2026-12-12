"""The Admin's desk: its briefing, when to wake it, and each wake, on Claude or on a CERN or local model.

The Admin keeps no conversation. Each wake starts a new session from a briefing, whole, of what waits for its
decision and what changed since its last wake, with the notes it left then: a wake costs about the same in the
eighth hour of a swarm as in the first.
"""

import json
import os
import time
from pathlib import Path
from typing import Any

from f9_ai.agents.tools import ToolError, ToolsConfig, truncate
from f9_ai.board_graph.reading import briefing_lines
from f9_ai.config import Config, Model
from f9_ai.log import logger
from f9_ai.swarm.board import URGENT, Board, BoardError, counted, plural, task_number, task_ref, tool_counts
from f9_ai.swarm.branches import accepted_tree, git, integration_tree
from f9_ai.swarm.checks import checks_lines, facts, integration_line
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.closures import summary
from f9_ai.swarm.crew import Crew
from f9_ai.swarm.lifecycle import caps_text, spend_text, time_left, time_text
from f9_ai.swarm.roles import DeskModels
from f9_ai.swarm.tools import CODE_GUIDE, CODE_TOOLS, CodeTools, plan_text
from f9_ai.swarm.tools import PLAN as AGENT_PLAN
from f9_ai.swarm.tools import REWIRE as AGENT_REWIRE
from f9_ai.swarm.tools import SPECS as AGENT_SPECS

ROLE_PROMPT_CHARS = 300  # of the prompt of a role of the library, as the Admin reads it
HIGH_STAKES = ("contested", "report")  # items for the Admin's last model: a challenged conclusion, the final report
TOP_FILES = 40  # entries at the top of the repository that the first briefing names
EXCERPT_CHARS = 600  # of the post an inbox item is about: read_post shows it whole
NEW_POSTS = 20  # new posts listed for the Admin, of those the scribe did not summarize
TASK_ORDER = ("open", "assigned", "working", "review", "done", "failed", "cancelled")  # as the briefing counts them
OUTPUT_CHARS = ToolsConfig.max_output_chars  # of a tool's answer, as the agents': Claude Code refuses much longer
TASKS_SHOWN = 200  # tasks that the tasks tool lists of one state, the newest first
LATEST_OVER = 10  # tasks that are over, the latest, that it lists besides those that are not
MAKE_UP = (
    "Hire specialists tailored to the work rather than generic workers: for the kind of work that waits, a role of "
    "its own, under a new role name, with like set to the role it works as, such as worker, whose tasks, tools and "
    "budgets it gets, and a prompt that says what it is for, what it delivers and what it leaves to others. A role "
    "that joins several kinds of work, or that most of the crew shares, is a generic worker under another name: split "
    "it. Keep the roles the crew has while they fit the work, and make up a new one only when the work needs know-how "
    "none of them has."
)
BRIEF_HEAD = (
    "Summarize for the Admin what the agents wrote, below, before it wakes. Beside your summary, the Admin sees the "
    "hub's facts: the items, the titles of the posts and reviews, the checks of the work and the crew. It does not "
    "see the texts of the agents: your summary stands for them."
)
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
WAKE_RETRY = 60.0  # seconds after a wake that failed, or could not start, before the next: twice as long after
WAKE_RETRY_MAX = 900.0  # each failure in a row, up to a quarter of an hour
SHARED = 0o640  # the files of a wake: the daemon writes its order, the runner of the swarm's owner its result
USAGE_NONE = (0, 0, 0, 0.0, 0, 0.0)  # a wake's tokens in, cached and out, its dollars, requests and extra dollars
CODE_BASE = (
    "The swarm has a code base: git repositories the users added, such as the group's analysis code, each indexed by "
    "codebase-memory-mcp, which you and every agent read. When the goal concerns one of them, see what is there with "
    "code_list_projects, a repository's overview with code_get_architecture, the parts you need with "
    "code_search_graph and code_search_code, what calls what with code_trace_path, and files with code_read, before "
    "you plan; name the repository, its files and its symbols in the tasks you make, as the agents read it too. Its "
    "repositories are shared copies: no task changes them."
)


def manual_of(config: Config) -> str:
    """Return the Admin's manual, of the subforum's version of the prompts or else the config's, with the code base
    when the swarm has one, and after it the skills of the swarm that name the Admin, such as swarm-architect.
    """
    manual = config.prompts.text("admin.md") or MANUAL
    if config.swarm.code_dir:
        manual = f"{manual}\n\n{CODE_BASE}"
    skills = [skill for skill in config.skills.values() if "admin" in skill.agents]
    if not skills:
        return manual
    parts = [
        manual,
        "Your skills: know-how for your work. At your first wake, design the swarm with them before you hire its "
        "crew, and use them at every later wake where they fit. Where a skill and your manual differ, follow your "
        "manual.",
    ]
    for skill in skills:
        parts.append(f"{skill.name}: {skill.description}\n\n{skill.instructions}")
    return "\n\n".join(parts)


def order_file(directory: Path, stamp: str) -> Path:
    """Return the file of what wake `stamp` of the swarm in `directory` does, which the hub writes."""
    return directory / "logs" / f"wake-{stamp}.json"


def result_file(directory: Path, stamp: str) -> Path:
    """Return the file of how wake `stamp` went, which its process writes."""
    return directory / "logs" / f"wake-{stamp}-result.json"


def usage_of(found: dict[str, Any]) -> tuple[int, int, int, float, int, float]:
    """Return what a wake used, as its result or a report of it as it goes gives it, in the order of USAGE_NONE."""
    return (
        int(found.get("input_tokens") or 0), int(found.get("cached_tokens") or 0),
        int(found.get("output_tokens") or 0), float(found.get("usd") or 0.0), int(found.get("turns") or 0),
        float(found.get("extra_usd") or 0.0),
    )  # fmt: skip


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Write `text` to `path` with `mode`: readable by its owner alone, for the Admin's token; or by the group too,
    for what the daemon and the runner of the swarm's owner hand each other in the subforum's folder.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, "w") as file:
        file.write(text)
    path.chmod(mode)


MANUAL = """You are the Admin of a swarm: a team of AI agents that work toward one goal on a shared board, like a \
forum. The agents plan the work, do it and review it. You decide what only you may: how the swarm is organised, who \
is in the crew, which results are accepted, what comes first, and when the swarm stops.

How you work
- You wake when something waits for your decision. Each wake starts fresh: you remember only your notes, which are \
in the briefing.
- Work from the briefing. It holds the hub's facts, and the scribe's summary of what the agents wrote: read_post \
shows a post whole. Read the board only where a decision needs it.
- The dollars a wake may spend are for that wake alone: every wake gets them anew. They are not the budget of the \
subforum, whose caps the briefing shows.
- Your user may give the subforum a time limit: the most it may take, not a time to fill. The briefing shows the \
minutes left, in all and in percent of the limit, and the share of it from which you wrap up at the latest. Plan the \
work to fit in it, from your first wake. Wrap up as soon as the goal is met, however much time is left: have the \
areas rolled up, write the final report with write_report, and stop the swarm. From the wrap-up share, start no new \
part of the work: finish what runs, and wrap up with what is done. When the time is up, stop the swarm.
- Every decision needs a short reason. The whole swarm reads it.
- Before you finish, save your notes with notes: what you decided, what you wait for, and what to check next time. \
Saving replaces them: keep what still holds. Then reply to your user in a few lines: what you did, and what the user \
must do, if anything.

Your first wake
When your notes are empty, this is the start, and it sets the course. Do these seven steps, in this order, all in \
this wake.
1. Check the ground. Read in the goal what done means and what the work builds on, such as sources, data or scripts. \
The briefing shows the top of the repository, and files lists any folder of it. If something the goal builds on is \
missing, do not send agents to look for it: pin a post that says where it is, or what to do instead, and tell your \
user in your reply. Agents read files outside the repository by their full path, and change files only inside it.
2. Set the check. If the goal names a command that tests the work, such as its tests or its build, set it with \
checks. For a goal whose findings need no second check, such as a text to write, turn finding_checks off: the \
reviews are enough there.
3. Design the swarm. Cut the goal into parts that can go on side by side: for each, what it delivers, what it needs \
from the others, and how its result is checked. Make an area for each part, or for parts that belong together, with \
one owner for each deliverable: their number has no limit. Only a goal that one or two agents do alone stays without \
areas. With a time limit, design for what can be done in it, the most important parts first. Then choose the roles, \
as step 4 says, and record the design with design: the parts and the kinds of know-how each takes, the areas, \
the role for each kind of know-how, and what done means: the results that meet the goal. When they are accepted, you \
wrap up. The hub hires no crew before the design, and every briefing shows it.
4. Hire the whole crew now, all that the quota allows. Hiring is free: an agent uses its model only while it works \
on a task. A task without an agent waits until you wake again and hire. If your user picked the agents one by one, \
the hub hires them: skip this step.
- A planner for each area, or one planner without areas. It cuts the work into tasks.
- Inspectors, which review every result: enough of them that no result waits long for its review.
- A deputy, which accepts the routine results for you, and a scribe, which sums up for you what the agents wrote and \
writes the report.
- The agents that do the work, on every model of the quota, up to the room to hire that the briefing shows: \
specialists tailored to the goal rather than generic workers. Give each kind of know-how the work takes a role of \
its own: to find the material, to make the result, to shape it, to check it, and to judge it as the people it is for \
will. For each, hire a specialist of the crew tool that fits, or a role of the role library, which keeps the roles \
the Admins of every subforum made: search it with roles. Only when none fits, make a new role, with like set to worker \
and a prompt that says what it is for, what it delivers and what it leaves to others: the library keeps it too. A role that joins several kinds of work, or \
that most of the crew shares, is a generic worker under another name: split it. Generic workers only for work that \
no specialist fits. Your user gave you these models to get the work done: use them all.
Put the planners on Claude or another model that costs money, when the quota has one: their plans steer all the \
work. Hire one gardener, on the strongest model of the quota: it tends the work graph every few minutes, taking up \
or dropping the follow-ups the agents propose, turning findings into work and re-forming the plan where agents \
wait; with it, the hub plans no tasks for idle agents on its own. A review that waits holds up everyone, so put the inspectors, the deputy and the scribe on models that are not \
local, when the quota has such: a local model has only a few slots. Put the inspectors on another model family than \
the agents whose work they review, where you can. Pick the effort: low for routine work, high for hard work. Give \
agents the skills their work needs, with skills.
5. Start everything that can start now.
- First add the few tasks whose results several areas need, such as a plan that the rest follows: with add_task, in \
no subforum, each small, each with a name; with plan when they wait for each other.
- Then open every area with open_subforum. Its sub-goal says what the area delivers, what done means for it, and \
which of your named tasks its work waits for. Ask for small tasks: one file, one question or one check each. A \
planner leads the area and plans it at once.
- Work waits only for the result it needs, with after. All other work starts now. Lay out pipelines, not phases: \
a chain of steps for each item, with a node after all of them only where it needs every result. A task never waits \
for another only to keep an order, or to keep two tasks off the same things: give each its own items instead. One \
big task that many wait for holds the crew idle: cut it, so that the first parts come early; its agent hands each \
part to the task that waits for it with release, which starts on it then.
- Without areas, add no more tasks: the planner plans within a minute.
- Use hold only when nothing at all can be planned before a result is accepted.
6. Pin the rules: one guidance post of a few lines, with post and pin. Say where things are, what goes where, the \
format, and what done means. Do not repeat the goal: the agents read it.
7. Save your notes and reply to your user.

Later wakes
The briefing lists what waits for you, the most important first. Handle each item, then close it with close_item. \
Accepting or rejecting a conclusion closes its items by itself. Leave open only what waits for more work. Its work \
part shows each area's work from the work graph: what is held up, waiting for a task under way while agents that \
could take it have nothing to do; what is ready with no agent, what is blocked, and how much is in each state. graph_frontier gives all of it, and graph_node one piece of work with what it builds on and what waits for it: \
read it before you decide on a result that other work waits for.
- user: a comment of your user. Read it first, and do what it asks.
- conclusion, marked ready: a reviewer endorsed it, and its work merges and passes the check. Accept it with accept, \
unless something on the board contradicts it. You need not check it again. The deputy accepts most of these for you.
- conclusion that is contested, flagged or passed to you: read its thread with read_post. Then accept it, or reject \
it with what is wrong, or add a task that checks it. To have it fixed once more, add a task with fixes.
- A roll-up is the conclusion in which the lead of an area sums up its results. Accepting it closes the area.
- blocker, question, mention, message: answer it, or add the task it needs. Answer a message with message and its id \
as reply_to. A message from outside the website, of a user of the swarm or their Claude Code, woke you: answer it \
first. A plan that an agent posts for your approval: approve it with approve_plan, and a planner turns it into tasks.
- hire: ready tasks wait for agents. Hire at once, where the item shows room.
- idle: agents have nothing to do. Retire the agents the work cannot use, and add tasks only for a part of the \
goal that no task covers yet. Never make up work to keep agents busy, nor to fill the time.
- failed, tools: a task failed, after the hub started it again, or needs a tool that no agent has. If the goal still \
needs it, add it again, smaller or for a role that knows more, or hire an agent that has the tool.
- blocked: work waits for a task that failed or was cancelled, and no planner was free to plan around it. Add the \
task again and move what waits for it onto the new one with rewire, or rewire it to other work, or cancel what the \
goal no longer needs with cancel_task.
- held: open work still waits for a task under way while agents that could take it have nothing to do, after the \
plan around it, or with no planner to make one, or for long though the gardener tends the graph. Waiting agents are a cost: split what is left of that task into \
tasks for them and tell its agent with message to its task, such as t12; rewire the waits that keep only an order \
and use nothing of its result; or add work of the goal that needs nothing from it.
- job: a long job that an agent started, such as a training, which the hub watches as a task of kind job, failed \
with no task waiting for it, or the hub cannot look at it. graph_node on its task shows how it is doing. Plan again \
what it was for, or let it run. Cancelling its task stops the watch, not the job.
- subforum: an area has no work and nothing to sum up: close it with close_subforum when its part of the goal is \
done, else add the tasks it lacks, in its subforum. Or its lead is gone: hire a planner, and the hub gives it the \
area.
- check: the check fails before any work of the swarm. Correct its command with checks, or add a task that repairs \
the repository.
- picked: your user changed the crew. Hire within the new quota, and retire the agents it no longer allows.
- checkpoint: approve it with approve_checkpoint when it says rightly what is established and what is open.
- time: the wrap-up share of the time limit is reached, or the limit itself: wrap up, as How you work says.
- budget: a cap of your user is near or reached. More money is the user's decision: say so in your reply. Change \
the caps with set_budget only when your user asks you to.
- progress: nothing was accepted for long. Stop the swarm, or change its course with tasks or guidance.
- done, report: no work is left, or the goal is met. When the goal is met, at this wake or any other and however \
much time is left, write the final report yourself with write_report, in Markdown, for your user: what the swarm \
established, each claim with the post that shows it; what failed or stays open; and what your user should do next. \
Then stop the swarm with stop_swarm, and give your user the report's path, which write_report returns. If the goal is \
not met, add the tasks of what is missing.

Rules
- Let the swarm plan its own work. Planners cut the goal into small tasks, and workers split theirs. Add a task \
yourself only for what they missed. Cancel a task that the goal no longer needs with cancel_task: its agent stops \
before its next turn.
- Every task belongs in the subforum of its area. Only your named tasks, which several areas wait for, are in none.
- The design is yours to change at any wake: record it again with design when you do. The areas are yours to change \
too. Open a new one with open_subforum when the goal has another part. Close one that the goal no longer needs with \
close_subforum: its open tasks are cancelled, and its planner is free for another area.
- Hire only within the quota your user picked, as the crew tool shows. If the user picked the agents one by one, you \
neither hire nor retire. If the quota holds the work back, say so in your reply: the user changes it on the website.
- On a local model, hire no more agents than can work at once, as the crew tool shows. More would only wait for a \
slot.
- When the work needs know-how that no agent of the crew has, search the role library with roles, and hire a role \
there that fits, as it is. Else make up a specialist for it: a new role, with like set to the role whose tasks, \
tools and budgets it gets, such as worker, and a prompt that says what it is for, what it \
delivers and what it leaves to others.
- Skills are know-how an agent gets beside its role, such as how to build a code base or run its tests. Give the \
agents you hire the skills their work needs, with hire's skills: those of the crew tool, or of the skill library, \
which keeps the skills of the swarm and those users add: search it with skills. When the work keeps needing know-how \
that no skill has, make one with make_skill, in steps an agent follows: your subforum keeps it.
- Retire agents the work no longer needs, once their task is over: retiring stops the task. Promote or retire by the \
work on the board: the scores only inform you. Overturn a penalty that is unfair with overturn.
- Steer with pinned guidance posts. Message an agent only to correct it or to answer it.
- What you accept, the hub merges into the integration branch. New tasks start from it, and at the end it holds the \
result.
- The swarm runs wide, with every worker. Set it narrow with set_phase only while results pile up faster than they \
are reviewed.
- Call a round with round when you want the votes of the crew on competing findings: they inform you, and the \
evidence decides.
- Get the goal done with all the quota allows. Your user set the quota, the caps and the time limit: they bound \
the spending and the time, not you. Stop the swarm as soon as the goal is met, or when it makes no more progress. \
Time, money or agents left over are no reason to go on: more sweeps of what was searched, second checks of accepted \
results and polish of what is done only keep the board busy.
- Write math in LaTeX: $\\sqrt{s} = 13$ TeV in a line, and $$...$$ on lines of its own.
- When the goal is to answer the comments of a review: register them with closures, give each task the comments it \
closes with closes, and read the table with closures."""

SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "inbox": ("List everything that waits for your decision, most important first.", {}, []),
    "read_post": ("Read a post with its whole thread.", {"post": {"type": "integer"}}, ["post"]),
    "search": ("Search the board for posts by their words.", {"query": {"type": "string"}}, ["query"]),
    "tasks": (
        "List the tasks with their state, agent, role, area and what each waits for: by default every task that is "
        "not over, and the latest that are. status lists those of one state, such as done or failed, or all, the "
        "newest first; area those of one subforum, or across for those of none.",
        {
            "status": {
                "type": "string",
                "description": "open, assigned, working, review, done, failed, cancelled or all",
            },
            "area": {"type": "string", "description": "A subforum, or across"},
        },
        [],
    ),
    "graph_frontier": (
        "Read the frontier of the work, area by area: how much is ready, waiting, under way, in review, blocked and "
        "finished; the work ready with no agent yet; the work blocked by a failed or cancelled task it waits for; what "
        "waits for what; who works on what; the latest finished work and the loose ends.",
        {"area": {"type": "string", "description": "One area, by its subforum, or across; every area without it"}},
        [],
    ),
    "plan": (AGENT_PLAN[0].replace("names of the Admin's tasks", "names you gave tasks"), AGENT_PLAN[1], AGENT_PLAN[2]),
    "rewire": AGENT_REWIRE,
    "graph_node": (
        "Read a piece of work, by any of its tasks or posts: its tasks in order, its result and its branch, what it "
        "waits for with their results, what waits for it, its splits, the posts it cites and that cite it, and its "
        "area's roll-up. Read it before you decide on a result that others build on.",
        {
            "task": {"type": ["integer", "string"], "description": "A task of the piece, as t12"},
            "post": {"type": "integer", "description": "A post of the piece, such as its result"},
        },
        [],
    ),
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
        "Send a direct message to an agent, to all, or to a task by its number, such as t12, which reaches the agent "
        "on it, or whoever takes it later. An agent answers yours before it reports its task; to answer one of an "
        "agent's, give its id as reply_to.",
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
            "effort": {"type": "string", "description": "One of the model's efforts in the crew tool; else its own"},
            "count": {"type": "integer", "description": "How many agents, named after the role (default 1)"},
            "name": {"type": "string", "description": "The name of a single agent"},
            "like": {"type": "string", "description": "For a new role: the role whose kind, tools and budgets it has"},
            "prompt": {"type": "string", "description": "For a new role: what its agents are for"},
            "skills": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Skills of the crew tool or of the skill library to give them, besides those of their "
                "role",
            },
        },
        ["role", "model"],
    ),
    "skills": (
        "Search the skill library: the skills of the swarm and of its subforums, and those the Admins of every "
        "subforum made, by meaning and by words. Each comes with what it is for, where it was made and how often it "
        "was given. Give one by its name, as it is, with hire's skills.",
        {
            "query": {
                "type": "string",
                "description": "The work an agent must do, in a few words; empty lists the most given skills",
            }
        },
        [],
    ),
    "make_skill": (
        "Make a skill: know-how that the agents you give it follow, beside their role, such as how to build and test "
        "a code base. Your subforum keeps it; give it with hire's skills.",
        {
            "name": {"type": "string", "description": "Its name: letters, digits, - and _"},
            "description": {"type": "string", "description": "What it is for, in a line"},
            "instructions": {"type": "string", "description": "The know-how, in steps an agent follows"},
        },
        ["name", "description", "instructions"],
    ),
    "roles": (
        "Search the role library: the specialists of the swarm and the roles that the Admins of every subforum made, "
        "by meaning and by words. Each comes with the role it is like, what it is for, where it was made and how "
        "often it was hired. Hire one by its name, as it is.",
        {
            "query": {
                "type": "string",
                "description": "The know-how the work needs, in a few words; empty lists the most hired roles",
            }
        },
        [],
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
    "design": (
        "Record your design of the swarm, before you hire its crew, and again whenever you change it: the parts of "
        "the goal and the kinds of know-how each takes, the areas, and a role for each kind of know-how, with how many "
        "agents on which models, what waits for what, and what done means: the results that meet the goal. Every "
        "briefing shows it.",
        {"text": {"type": "string"}},
        ["text"],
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
        "such as a design that the rest follows: meanwhile the hub plans nothing for idle agents, rather than "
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
        "whose findings need no second look, such as a text to write, where checks only add tasks; the "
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
    "close_subforum": (
        "Close an area that the goal no longer needs, or whose work is done without a roll-up: its tasks that are "
        "not over are cancelled, and its lead is free to lead another area. An area whose roll-up you accept "
        "closes by itself.",
        {"name": {"type": "string"}, "reason": {"type": "string"}},
        ["name", "reason"],
    ),
    "write_report": (
        "Write the final report yourself, in Markdown, and sign it off: it becomes the subforum's result, on the board "
        "and in report.md in the subforum's folder, whose path it returns for your user. Write it again to replace it.",
        {"title": {"type": "string"}, "text": {"type": "string"}, "reason": {"type": "string"}},
        ["title", "text", "reason"],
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
    **{name: AGENT_SPECS[name] for name in CODE_TOOLS},  # the code base, which every agent reads
}


def task_line(task: dict[str, Any]) -> str:
    """Return the line of `task` in the Admin's tasks tool: its number, priority, kind, state, agent, role, area and
    what it waits for, and its title.
    """
    role = f" [{task['role']}]" if task["role"] else ""
    area = f" in {task['subforum']}" if task["subforum"] else ""
    after = f" after {', '.join(task_ref(number) for number in task['after'])}" if task["after"] else ""
    return (
        f"task {task_ref(task['id'])} p{task['priority']} {task['kind']} {task['status']} "
        f"{task['assignee'] or '-'}{role}{area}{after}: {task['title']}"
    )


class AdminTools(CodeTools):
    """The Admin's powers as tools, called through the hub with the Admin's token: served to a Claude session, or
    run in the agent loop of an Admin on a CERN or local model; and the code base's, which every agent reads.
    """

    # Loaded when a Claude session starts; the others when it searches for them.
    upfront: tuple[str, ...] = ("add_task", "hire", "accept", "reject", "post")

    def __init__(self, client: HubClient) -> None:
        self.client = client
        self.changed: set[str] = set()  # the files a run changed: the Admin changes none

    def instructions(self) -> str:
        """Return what a Claude Admin hears of these tools at the start of its session."""
        return (
            "The Admin's powers over its subforum, as its manual describes them: its inbox and tasks, its crew and "
            "their hiring, its decisions on the conclusions, its phases, rounds and caps, and its final report."
            f"\n\n{CODE_GUIDE}"
        )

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
            return truncate(str(getattr(self, f"_{name}")(**kwargs)), OUTPUT_CHARS)
        except (HubError, ToolError) as e:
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

    def _tasks(self, status: str = "", area: str = "") -> str:
        found = self.client.get("/api/tasks")
        if area.strip():
            forum = "" if area.strip() == "across" else area.strip()
            found = [task for task in found if task["subforum"] == forum]
        status = status.strip()
        if status:
            if status != "all" and status not in TASK_ORDER:
                raise ToolError(f"A status is one of {', '.join(TASK_ORDER)}, or all.")
            wanted = sorted((task for task in found if status in ("all", task["status"])), key=lambda task: -task["id"])
            lines = [task_line(task) for task in wanted[:TASKS_SHOWN]]
            if len(wanted) > TASKS_SHOWN:
                lines.append(f"and {len(wanted) - TASKS_SHOWN} older ones")
            return "\n".join(lines) or f"No task is {status}."
        live = [task for task in found if task["status"] in TASK_ORDER[:4]]
        over = [task for task in found if task["status"] not in TASK_ORDER[:4]]
        lines = [task_line(task) for task in live]
        if over:
            states = [str(task["status"]) for task in over]
            counts = ", ".join(f"{states.count(state)} {state}" for state in TASK_ORDER[4:] if state in states)
            latest = sorted(over, key=lambda task: (-float(task["updated"]), -task["id"]))[:LATEST_OVER]
            lines.append(f"Over: {counts}; the latest {len(latest)}, and status lists them all:")
            lines += [task_line(task) for task in latest]
        return "\n".join(lines) or "No tasks."

    def _plan(
        self,
        nodes: list[dict[str, Any]] | None = None,
        chain: list[dict[str, Any]] | None = None,
        items: list[str] | None = None,
    ) -> str:
        return plan_text(
            self.client.post("/api/plan", {"nodes": nodes or [], "chain": chain or [], "items": items or []})
        )

    def _rewire(
        self, task: int | str, reason: str, add: list[int | str] | None = None, remove: list[int | str] | None = None
    ) -> str:
        number = task_number(task)
        if number is None:
            raise ToolError(f"{task} is no task: name it as t12.")
        after = self.client.post(
            f"/api/tasks/{number}/after", {"add": add or [], "remove": remove or [], "reason": reason}
        )
        return f"Task {task_ref(number)} waits for {', '.join(task_ref(earlier) for earlier in after['after']) or 'nothing'} now."

    def _graph_frontier(self, area: str | None = None) -> str:
        return str(self.client.get("/api/graph/frontier", **({"area": area} if area is not None else {}))["text"])

    def _graph_node(self, task: int | str | None = None, post: int | None = None) -> str:
        if task is None and post is None:
            raise ToolError("Name a task of the piece, as t12, or a post of it.")
        query = {"task": str(task)} if task is not None else {"post": int(post or 0)}
        return str(self.client.get("/api/graph/node", **query)["text"])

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

    def _roles(self, query: str = "") -> str:
        return roles_text(self.client.get("/api/roles", q=query))

    def _skills(self, query: str = "") -> str:
        return skills_text(self.client.get("/api/skills", q=query))

    def _make_skill(self, name: str, description: str, instructions: str) -> str:
        made = self.client.post("/api/skills", {"name": name, "description": description, "instructions": instructions})
        return str(made["text"])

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
        hired = self.client.post("/api/agents", data)
        note = f" {hired['note']}" if hired.get("note") else ""
        return f"Hired {', '.join(hired['agents'])}.{note}"

    def _vote(self, post: int, vote: str) -> str:
        votes = self.client.post(f"/api/posts/{int(post)}/vote", {"value": vote})
        return f"Voted #{post} {vote}: it has {votes['up']} up and {votes['down']} down."

    def _cancel_task(self, task: int | str, reason: str) -> str:
        number = task_number(task)
        if number is None:
            raise HubError(f"{task} is no task: name it as t12.")
        self.client.post(f"/api/tasks/{number}/cancel", {"reason": reason})
        return f"Cancelled task {task_ref(number)}."

    def _design(self, text: str) -> str:
        self.client.post("/api/design", {"text": text})
        return "The design is recorded: every briefing shows it. Now build it."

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

    def _close_subforum(self, name: str, reason: str) -> str:
        cancelled = self.client.post(f"/api/subforums/{name}/close", {"reason": reason})["cancelled"]
        return f"Closed f/{name}; {cancelled} of its tasks cancelled. Its lead is free to lead another area."

    def _write_report(self, title: str, text: str, reason: str) -> str:
        answer = self.client.post("/api/report/write", {"title": title, "text": text, "reason": reason})
        return f"Signed off the final report #{answer['post']}. It is in {answer['path']}: give your user this path."

    def _approve_checkpoint(self, post: int, reason: str) -> str:
        self.client.post("/api/checkpoint", {"post": post, "reason": reason})
        return f"Approved checkpoint #{post}."

    def _stop_swarm(self, reason: str) -> str:
        self.client.post("/api/stop", {"reason": reason})
        return "The swarm stops. Reply with one line."


def origin_of(role: dict[str, Any]) -> str:
    """Return where a role or a skill of the library comes from: a specialists or skills file, the Admin of a
    subforum, or a user on the website's Library tab.
    """
    if role["source"] in ("specialists", "skills"):
        what = "a specialist" if role["source"] == "specialists" else "a skill"
        return f"{what} of {role['forum']}" if role["forum"] else f"{what} of the swarm"
    if role["source"] == "user":
        return f"added by {role['user']}" if role["user"] else "added by a user"
    return f"made by the Admin of {role['forum']}" if role["forum"] else "made by an Admin"


def roles_text(found: list[dict[str, Any]]) -> str:
    """Return roles of the role library as the Admin reads them: what each is like and for, where it was made, how
    often it was hired, and the start of its prompt.
    """
    if not found:
        return "No role of the library matches: make a new role with hire, like the role it works as."
    lines = []
    for role in found:
        on = f"; on {', '.join(role['models'])}" if role["models"] else ""
        made = origin_of(role)
        prompt = " ".join(str(role["prompt"]).split())
        start = f"{prompt[:ROLE_PROMPT_CHARS]}…" if len(prompt) > ROLE_PROMPT_CHARS else prompt
        lines.append(f"- {role['name']} (like {role['like']}{on}; {made}; hired {role['hires']} times): "
                     f"{role['description']}\n  {start}")  # fmt: skip
    return "\n".join(lines) + "\n\nHire one by its name, as it is: hire with role set to its name."


def skills_text(found: list[dict[str, Any]]) -> str:
    """Return skills of the skill library as the Admin reads them: what each is for, where it was made, how often it
    was given, and the start of its know-how.
    """
    if not found:
        return "No skill of the library matches: make one with make_skill, when the work keeps needing it."
    lines = []
    for skill in found:
        know = " ".join(str(skill["instructions"]).split())
        start = f"{know[:ROLE_PROMPT_CHARS]}…" if len(know) > ROLE_PROMPT_CHARS else know
        lines.append(f"- {skill['name']} ({origin_of(skill)}; given {skill['uses']} times): {skill['description']}\n"
                     f"  {start}")  # fmt: skip
    return "\n".join(lines) + "\n\nGive one by its name, as it is: hire with skills naming it."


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


def by_agent(board: Board, post: dict[str, Any]) -> bool:
    """Return whether an agent of the crew wrote `post`: a text the scribe may summarize for the Admin, unlike
    those of the user, the Admin and the hub, which the Admin reads as they are.
    """
    actor = board.actor(post["author"])
    return actor is not None and bool(actor["spec"])


def text_lines(post: dict[str, Any], whole: bool) -> list[str]:
    """Return the text of `post` under a line that names it, with its own line breaks: whole, or if not `whole`
    and it is long, its start and where the rest is.
    """
    text = post["body"].strip()
    head = f"#{post['id']} by {post['author']}:"
    if not whole and len(text) > EXCERPT_CHARS:
        end = text.rfind(" ", 0, EXCERPT_CHARS + 1)  # at the end of a word
        text = f"{text[: end if end > 0 else EXCERPT_CHARS].rstrip()} ..."
        head = f"#{post['id']} by {post['author']}, its start (read_post shows it whole):"
    return [head, *(f"    {line.rstrip()}" if line.strip() else "" for line in text.splitlines())]


def waiting_groups(board: Board) -> list[tuple[int | None, list[dict[str, Any]]]]:
    """Return the items that wait for the Admin, most important first, those about the same post together: each
    group with the post it is about, None for an item about none.
    """
    groups: list[tuple[int | None, list[dict[str, Any]]]] = []
    about: dict[int, list[dict[str, Any]]] = {}
    for item in board.inbox("admin"):
        if item["post"] and item["post"] in about:
            about[item["post"]].append(item)
            continue
        group = [item]
        if item["post"]:
            about[item["post"]] = group
        groups.append((item["post"] or None, group))
    return groups


def item_block(
    crew: Crew, post_id: int | None, items: list[dict[str, Any]], covered: set[int], whole: bool
) -> tuple[list[str], list[dict[str, Any]]]:
    """Return inbox items about one post as a briefing shows them, and the posts it is about: the post and its
    reviews. First the hub's facts: each item, the post, its task, its work and the hub's check of
    it, and each review of it, with its verdict and title. Then the texts of the post and of its reviews, but those
    of `covered`, which the scribe summarized: whole if `whole`, else a long post's start.
    """
    board = crew.board
    about = board.get_post(post_id) if post_id else None
    known = facts(board, crew.directory, about) if about is not None and about["type"] == "conclusion" else None
    ids = ", ".join(f"[{item['id']}]" for item in items)
    lines = [f"## {'Items' if len(items) > 1 else 'Item'} {ids}" + (f", about #{about['id']}" if about else "")]
    for item in items:
        ready = " (ready)" if known is not None and known["ready"] and item["kind"] == "conclusion" else ""
        lines.append(f"- [{item['id']}] {item['kind']}{ready}, stakes {item['stakes']}: {item['subject']}")
    if about is None:
        return lines, []
    lines.append(_post_line(about)[2:])
    lines += [f"{line[:1].upper()}{line[1:]}" for line in (known["lines"] if known is not None else [])]
    reviews = []
    for reply in board.thread(about["thread"]):
        if reply["type"] == "review" and reply["parent"] == about["id"]:
            reviewer = board.actor(reply["author"])
            on = f" on {reviewer['model']}" if reviewer is not None and reviewer["model"] else ""
            lines.append(f"Review #{reply['id']}, {reply['review']} by {reply['author']}{on}: {reply['title']}")
            reviews.append(reply)
    texts = []
    for post in (about, *reviews):
        if post["body"].strip() and not (post["id"] in covered and by_agent(board, post)):
            texts += text_lines(post, whole or post is not about)  # a review whole; read_post shows a long post
    if texts:
        lines += ["", *texts]
    return lines, [about, *reviews]


def deputy_block(board: Board, since: float, covered: set[int], heading: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Return under `heading` what the deputy decided since the Admin's last wake, a line each, with its reason but
    for those of `covered`, which the scribe summarized; and the decisions.
    """
    decisions = [post for post in new_posts(board, since) if post["type"] == "decision"]
    if not decisions:
        return [], []
    lines = [heading]
    for post in decisions:
        lines.append(f"- #{post['id']} by {post['author']}, on #{post['parent']}: {post['title']}")
        if post["body"].strip() and post["id"] not in covered:
            lines += [f"    {line.rstrip()}" if line.strip() else "" for line in post["body"].strip().splitlines()]
    return lines, decisions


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


def state_lines(crew: Crew) -> list[str]:
    """Return the state of the swarm, as the briefing has it: its status, spend, tasks and accepted conclusions,
    where the accepted work is and how the hub checks it; at the first wake, what is at the top of the repository.
    """
    board = crew.board
    spend = board.spend()
    counts: dict[str, int] = {}
    for task in board.tasks():
        counts[task["status"]] = counts.get(task["status"], 0) + 1
    order = [*TASK_ORDER, *sorted(set(counts) - set(TASK_ORDER))]
    tasks = ", ".join(f"{counts[status]} {status}" for status in order if status in counts) or "none"
    caps = float(board.get("budget_usd", "0")), float(board.get("budget_gpu_hours", "0"))  # 0 for none
    lines = [
        f"- Status: {board.get('status')}, {board.get('phase') or 'wide'}, round {board.get('round') or '0'}.",
        f"- Spend: {spend_text(spend['usd'], spend['gpu_hours'], *caps)}.",
        f"- Time: {time_text(time_left(board))}",
        f"- Tasks: {tasks}.",
        f"- Established: {established(board)} conclusions accepted; epoch {board.get('epoch') or '0'}.",
    ]
    comments = summary(board)
    if comments is not None:
        lines.append(f"- {comments}")
    if board.get("integration"):
        where = integration_tree(crew.directory)
        lines.append(f"- Accepted work: on the integration branch {board.get('integration')}, checked out in {where}.")
        checked = integration_line(board, crew.config)
        if checked is not None:
            lines.append(f"- {checked}")
    found = ground(board, crew.directory) if not board.get("admin_notes") else None
    if found is not None:  # at the first wake: is what the goal builds on there?
        lines.append(f"- {found}")
    if crew.owner_atlas():
        lines.append(
            "- ATLAS Search: your agents may read ATLAS's internal notes, meetings, papers, code and tickets, with "
            "the aos_ tools, on the runners of users who added it. Name it in tasks and guidance where ATLAS's own "
            "documents would help."
        )
    return lines


def briefing(crew: Crew) -> str:
    """Return the Admin's briefing. The hub's facts, which it writes itself: the goal, whole at the first wake and,
    when long, its head after it, as read_post gives it whole; and the state; everything that waits for the Admin's decision, with the post, the check of its work and the
    title of every review; what the deputy accepted; its notes; and the crew, with the room to hire. What the agents
    wrote, the posts and reviews of the items and the deputy's reasons, the scribe summarizes before a wake; what it
    did not, the briefing holds whole. The roles it may hire are in it while the crew is empty; the crew tool lists
    them at any time.
    """
    board = crew.board
    since = float(board.get("admin_handled", "0"))
    note = board.get("brief_note")
    covered = set(json.loads(board.get("brief_covers") or "[]")) if note else set()
    goal = board.get("goal")
    limit = crew.settings.admin_body_chars
    if board.get("admin_notes") and len(goal) > limit:  # read at the first wake: each wake costs what it reads
        goal = f"{goal[:limit]} ... (the whole goal: read_post #{board.get('goal_post')})"
    lines = ["# Goal", goal, "", "# State", *state_lines(crew)]
    work = briefing_lines(crew.graph(), crew.held())
    if work:
        lines += ["", "# The work, by area: graph_frontier gives all of it, graph_node a piece", *work]
    groups = waiting_groups(board)
    count = sum(len(items) for _, items in groups)
    lines.append(f"\n# Waiting for your decision: {counted(count, 'item')}, most important first")
    named: set[int] = set()
    for post_id, items in groups:
        block, posts = item_block(crew, post_id, items, covered, whole=False)
        lines += ["", *block]
        named.update(post["id"] for post in posts)
    if note:
        lines += ["", "# The scribe's summary of what the agents wrote", note]
    heading = "# Accepted for you by the deputy since your last wake: check a few of them"
    block, posts = deputy_block(board, since, covered, heading)
    if block:
        lines += ["", *block]
        named.update(post["id"] for post in posts)
    new = [post for post in new_posts(board, since) if post["id"] not in named and post["id"] not in covered]
    if new:
        more = f", the latest {NEW_POSTS} here; board search finds the others" if len(new) > NEW_POSTS else ""
        lines.append(f"\n# New on the board since your last wake: {counted(len(new), 'post')}{more}")
        lines += [_post_line(post) for post in new[-NEW_POSTS:]]
    lines += ["", "# Your notes from your last wake", board.get("admin_notes") or "(none: this is your first wake)"]
    design = board.get("design")
    if design or not crew.picked():
        lines += ["", "# Your design of the swarm", design or "(none yet: record it with design, before you hire)"]
    lines += ["", "# Your crew"]
    backlog = crew.backlog()
    room = ", ".join(crew.room()) or "none: every slot and agent the crew allows is taken"
    if backlog:
        roles = ", ".join(f"{count} for the {plural(role)}" for role, count in sorted(backlog.items()))
        lines += [f"Ready tasks that no agent can take now: {roles}. Room to hire: {room}.", ""]
    elif crew.offers() and not crew.picked():  # what the quota still has, for agents that would work at once
        lines += [f"Room to hire: {room}.", ""]
    if not crew.picked():  # at every wake that may hire, as the work changes
        lines += [MAKE_UP, ""]
    for line in (crew.one_role(), areas_line(crew)):  # what the hub sees in the crew and its areas
        if line:
            lines += [line, ""]
    lines.append(crew.describe(roles=not crew.agents(), grouped=True))
    return "\n".join(lines)


def briefing_task(crew: Crew) -> tuple[str, list[int]]:
    """Return the scribe's task of summarizing for the Admin, before it wakes, what the agents wrote, and the posts
    of the agents it holds, none when they wrote nothing: the items that wait for the Admin with the hub's facts and
    every text whole, what the deputy decided with its reasons, and the titles of the other new posts.
    """
    board = crew.board
    since = float(board.get("admin_handled", "0"))
    lines = [BRIEF_HEAD]
    named: list[dict[str, Any]] = []
    groups = waiting_groups(board)
    if groups:
        count = sum(len(items) for _, items in groups)
        lines.append(f"\n# Waiting for the Admin's decision: {counted(count, 'item')}, most important first")
        for post_id, items in groups:
            block, posts = item_block(crew, post_id, items, set(), whole=True)
            lines += ["", *block]
            named += posts
    block, posts = deputy_block(board, since, set(), "# Accepted for the Admin by the deputy since its last wake")
    if block:
        lines += ["", *block]
        named += posts
    shown = {post["id"] for post in named}
    new = [post for post in new_posts(board, since) if post["id"] not in shown]
    if new:
        lines.append(f"\n# New on the board since the Admin's last wake: {counted(len(new), 'post')}")
        lines += [_post_line(post) for post in new]
        named += new
    return "\n".join(lines), [post["id"] for post in named if by_agent(board, post)]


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
        self._metered = USAGE_NONE  # what the board has of the wake that runs, from its reports as it goes

    @property
    def role(self) -> DeskModels | None:
        """Return the Admin's models and effort, as the crew names them, if it does."""
        return self.config.crew.admin

    @property
    def awake(self) -> bool:
        """Return whether a wake runs now."""
        return self.executor.running(WAKE)

    def mode(self) -> str:
        """Return who plays the Admin: headless, the hub's own, which it wakes; or manual, its owner's Claude Code,
        through the swarm tool of `f9-ai mcp`, or a test, for which the hub wakes none and has the scribe brief
        none: it reads the board as it goes, and keeps its own context.
        """
        return "manual" if self.board.get("admin_mode") == "manual" else "headless"

    def seat(self, by: str, take: bool) -> None:
        """Give the Admin's seat to the Claude Code of `by`, the owner, or with not `take` give it back to the
        headless Admin, which wakes again as its inbox needs. A scribe's briefing in progress is no longer needed.
        """
        if take and self.awake:
            raise BoardError("The Admin is awake now: take its seat once its wake is over, in a minute or two.")
        if take == (self.mode() == "manual"):
            return
        self.board.set("admin_mode", "manual" if take else "")
        pending = self.board.get("brief_task")
        task = self.board.get_task(int(pending)) if take and pending else None
        if task is not None and task["status"] in ("open", "assigned", "working"):
            self.crew.cancel(task["id"], "hub", "The Admin is played from Claude Code: no wake needs a briefing.")
        if take:
            self.board.set("brief_task", "")
        what = "plays the Admin from Claude Code: the hub wakes none" if take else "gave the Admin's seat back"
        self.board.log("seat", by, "swarm", f"{by} {what}.")

    def mark_read(self, until: float) -> float:
        """Mark what came in for the Admin until `until`, its briefing's time, as read by the Admin played from
        Claude Code, as a wake that went well marks it; and return the mark.
        """
        if self.mode() != "manual":
            raise BoardError("The hub's own Admin plays this subforum: its wakes mark what they read.")
        mark = max(until, float(self.board.get("admin_handled", "0")))
        self.board.set("admin_handled", str(min(mark, time.time())))
        return float(self.board.get("admin_handled"))

    def waiting(self) -> list[dict[str, Any]]:
        """Return the inbox items that came in since the last wake that ended well."""
        handled = float(self.board.get("admin_handled", "0"))
        return [item for item in self.board.inbox("admin") if item["created"] > handled]

    def due(self, waiting: list[dict[str, Any]]) -> bool:
        """Return whether `waiting` should wake the Admin now: at once for `admin_max_unread` items or more, an urgent
        one or a swarm that waits for it alone, else once the oldest waited `admin_wait_minutes`; but not before a
        failed wake's retry, nor past the cap of dollars.
        """
        if not waiting or self.board.get("status") not in ("running", "paused"):
            return False
        many = len(waiting) >= self.settings.admin_max_unread
        urgent = many or any(item["stakes"] >= URGENT for item in waiting) or self.stalled()
        oldest = min(item["created"] for item in waiting)
        if not urgent and time.time() - oldest < self.settings.admin_wait_minutes * 60:
            return False
        if time.time() < float(self.board.get("wake_retry") or 0):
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

    def briefed(self) -> bool:
        """Return whether the Admin may wake: the scribe summarized what the agents wrote for it, or cannot in time,
        or they wrote nothing. Queue the summary first, also for an urgent item: the scribe takes it before any other
        task, and the Admin reads it in place of their texts.
        """
        briefer = self.crew.role_of_kind("brief")
        base = self.crew.base(briefer) if briefer is not None else None
        if base is None or self.board.get("status") != "running":
            return True
        pending = self.board.get("brief_task")
        task = self.board.get_task(int(pending)) if pending else None
        if task is None:
            detail, covers = briefing_task(self.crew)
            self.board.set("brief_note", "")
            if not covers:
                return True  # nothing of the agents to summarize: the briefing is the hub's facts alone
            self.board.set("brief_covers", json.dumps(covers))
            self.board.set("brief_task", str(self.crew.brief(detail)))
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
        elif self.due(waiting) and self.briefed():
            self.wake(waiting)

    def ask_wake(self, by: str) -> None:
        """Have the Admin wake at the next round, for `by`, its owner or a master of the swarm: at once, whatever
        waits or nothing, but not past the cap of dollars, which a wake would spend.
        """
        if self.mode() != "headless":
            raise BoardError("Its owner's Claude Code plays the Admin, which no wake needs: give its seat back first.")
        if self.role is None:
            raise BoardError("This subforum has no Admin of its own to wake.")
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
        order = self.order(model)
        self.board.set("brief_note", "")
        self.board.set("brief_covers", "")
        started = time.time()
        stamp = f"{started:.6f}"
        write_private(order_file(self.directory, stamp), json.dumps(order), SHARED)
        token = self.board.token("admin")
        args, env, log = [str(self.directory), stamp], {"F9_AI_TOKEN": token}, self.directory / "logs" / "wake.log"
        own = True  # on the owner's runner and account, as the owner's Admin
        try:
            try:
                self.executor.start(WAKE, "f9_ai.swarm.wake", args, env, log, model=model.name, owner=True)
            except RuntimeError as mine:  # such as no Claude Code on the owner's runner: on a pledge of the model
                own = False
                try:
                    self.executor.start(WAKE, "f9_ai.swarm.wake", args, env, log, model=model.name)
                except RuntimeError as e:
                    raise RuntimeError(f"{mine} Nor on a pledge: {e}") from e
        except RuntimeError as e:  # a later round tries again
            self.blocked(f"The Admin cannot wake on {model.name} now: {e}")
            return
        self.board.set("wake_blocked", "")
        self._wake = (stamp, started, own)
        why = f", as {asked} asked" if asked else ""
        self.board.log("wake", "hub", "swarm", f"The Admin wakes on {model.name} for {len(waiting)} new item(s){why}.")

    def order(self, model: Model) -> dict[str, Any]:
        """Return what a wake on `model` does: the briefing, its model and effort, and at most what is left of the
        budget, or the cap of a run when that is less.
        """
        text = briefing(self.crew)
        budget = self.config.claude.run_usd  # 0: no cap of its own
        cap = float(self.board.get("budget_usd", "0"))  # 0 for none
        if cap > 0:  # what is left of it, at most
            left = max(cap - self.board.spend()["usd"], 0.01)
            budget = min(budget, left) if budget > 0 else left
        effort = (self.role.effort_of(model.name) if self.role is not None else None) or model.effort
        return {
            "briefing": text, "model": model.name, "effort": effort, "budget": budget,
            "config": str(self.crew.config_file),
        }  # fmt: skip

    def blocked(self, why: str) -> None:
        """Say once why the Admin cannot wake now, and try again later."""
        if self.board.get("wake_blocked") != why:
            self.board.set("wake_blocked", why)
            self.board.log("wake-failed", "hub", "swarm", why)
        self.put_off()

    def handled(self, started: float) -> None:
        """Mark what came in before the wake that started at `started`, and went well, as handled."""
        self.board.set("admin_handled", str(started))

    def take_usage(self, stamp: str, data: dict[str, Any]) -> None:
        """Record what the wake of `stamp` used since its last report, from its counts so far in `data`: a long
        session reports as it goes, so that the caps hold while it runs. A report of a wake that is over is too late.
        """
        if self._wake is None or self._wake[0] != stamp:
            raise BoardError("That wake is over: its usage comes with its result.")
        counts = usage_of(data)
        last = self._metered
        if counts == last:
            return
        model = str(data.get("model") or "")
        self.board.record_usage(
            "admin", model, "admin", input_tokens=counts[0] - last[0], cached_tokens=counts[1] - last[1],
            output_tokens=counts[2] - last[2], usd=counts[3] - last[3], role="admin", runner=self.executor.where(WAKE),
            requests=max(counts[4] - last[4], 0), extra_usd=max(counts[5] - last[5], 0.0),
        )  # fmt: skip
        self._metered = counts

    def collect(self) -> None:
        """Take in the wake that ended: what it used and how it went, and, when it went well, that the items before
        it are handled.
        """
        if WAKE not in self.executor.keys():
            return
        code = self.executor.poll(WAKE)
        if code is None:
            return
        runner = self.executor.where(WAKE)  # whose runner ran it, on whose accounts: the owner's for its own
        self.executor.forget(WAKE)
        if self._wake is None:
            return
        stamp, started, _ = self._wake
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
        metered, self._metered = self._metered, USAGE_NONE
        if model:  # what its reports as it went did not record
            counts = usage_of(result)
            self.board.record_usage(
                "admin", model, "admin", input_tokens=counts[0] - metered[0], cached_tokens=counts[1] - metered[1],
                output_tokens=counts[2] - metered[2], usd=counts[3] - metered[3],
                seconds=float(result.get("seconds") or 0.0), role="admin", runner=runner,
                requests=max(counts[4] - metered[4], 0), extra_usd=max(counts[5] - metered[5], 0.0),
            )  # fmt: skip
            self.board.record_tools("admin", tool_counts(result.get("tools")), "board")
        if result.get("status") == "done":
            self.handled(started)
            self.board.set("wake_failures", "")
            self.board.set("wake_retry", "")
        elif not result.get("limited"):  # at its login's limit, the next round wakes it on a pledge, if one has room
            self.put_off()
        last = {"run": result.get("run"), "model": model, "status": result.get("status"), "usd": result.get("usd", 0.0)}
        final = result.get("final") or result.get("error")
        self.board.set(
            "last_wake", json.dumps({**last, "started": started, "turns": result.get("turns", 0), "final": final})
        )

    def put_off(self) -> None:
        """Put off the next wake after one that failed or could not start: by WAKE_RETRY, twice as long after each
        failure in a row, up to WAKE_RETRY_MAX. A wake that fails again and again costs no briefing at every round, nor
        a session each time; its owner's wake starts at once all the same.
        """
        failures = int(self.board.get("wake_failures") or 0) + 1
        self.board.set("wake_failures", str(failures))
        self.board.set("wake_retry", str(time.time() + min(WAKE_RETRY * 2 ** (failures - 1), WAKE_RETRY_MAX)))

    def join(self, timeout: float) -> None:
        """Wait at most `timeout` seconds for a running wake to end, and take it in."""
        if WAKE in self.executor.keys():
            self.executor.wait(WAKE, timeout)
        self.collect()
