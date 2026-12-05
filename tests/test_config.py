from pathlib import Path

import pytest
import yaml
from conftest import BASE

from f9_ai.agents.claude import ClaudeModel
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import DEFAULT_PATH, check_effort, load_config, nearest_effort
from f9_ai.swarm.crew import efforts_of
from f9_ai.swarm.resources import efforts_text
from f9_ai.swarm.roles import CrewFile


def test_repo_config_loads():
    config = load_config(DEFAULT_PATH)
    names = ["pc02", "pc04", "pc10", "pc11", "pc12", "pc13", "pc14", "pc16", "pc17", "pc18"]
    assert [host.name for host in config.hosts] == names
    served = {}
    for host in config.make_hosts():
        served[host.name] = list(host.servers)
    big = [
        "Qwen3.8-27B",
        "Qwen3.8-27B-long-context",
        "Qwen4-35B-A3B",
        "Qwen4-35B-A3B-long-context",
        "gemma-4-31b",
        "gemma-4-26b-a4b",
        "glm-4.7-flash",
        "nemotron-3.5-bolt-74b-a9b",
        "nemotron-3.5-bolt-74b-a9b-long-context",
        "inkling-2-mini",
        "inkling-2-mini-long-context",
    ]  # one at a time
    assert "qwen3.8-27b-dynamic-v31" not in config.models  # now Qwen3.8-27B
    assert "nanbeige4.3-33b" not in config.models  # commented out, for now
    for name in big:  # two options of a model: two agents at once, or one with the longest context
        if name.endswith("-long-context"):
            plain, long = config.models[name.removesuffix("-long-context")], config.models[name]
            assert isinstance(plain, LocalModel) and isinstance(long, LocalModel) and plain.file == long.file
            parallel = [model.args[model.args.index("--parallel") + 1] for model in (plain, long)]
            assert parallel == ["2", "1"] and plain.agents_per_slot == long.agents_per_slot == 1, name
    small = ["granite-docling-258m", "qwen3-embedding-0.6b", "qwen3-reranker-0.6b"]
    assert served == {
        "pc02": small, "pc04": big, "pc10": small, "pc11": small, "pc12": big, "pc13": big, "pc14": big,
        "pc16": big, "pc17": big, "pc18": big,
    }  # fmt: skip  # the 8 GB cards embed, rerank and read PDFs alone
    assert config.models["qwen3-embedding-0.6b"].hosts == ["pc11", "pc10", "pc02"] and "qwen3.5-9b" not in config.models
    caches = {}
    for host in config.make_hosts():
        qwen = host.servers.get("Qwen3.8-27B")
        command = qwen.settings()["command"] if qwen is not None else []
        if "--cache-ram" in command:
            caches[host.name] = command[command.index("--cache-ram") + 1]
    assert caches == dict.fromkeys(["pc04", "pc12", "pc13", "pc14", "pc16", "pc17", "pc18"], "16384")
    for host in config.make_hosts():  # a port of its own for each server of a pc
        ports = [server.model.port for server in host.servers.values()]
        assert len(ports) == len(set(ports)), host.name
    firsts = [config.models[name].hosts[0] for name in big]
    # Models starting together load on different pcs, as far as there are pcs: but pc17 and pc12, whose owners use them.
    assert set(firsts) == {"pc04", "pc13", "pc14", "pc16", "pc18"}
    assert all(config.models[name].hosts[-2:] == ["pc17", "pc12"] for name in big[1:])  # pc17 late, its owner's too
    assert not any("maya" in name for name in config.models)  # Project Maya is no longer supported
    assert list(config.roles) == ["planner", "gardener", "inspector", "deputy", "scribe", "worker"]
    kinds = {name: role.kinds for name, role in config.roles.items()}
    assert kinds == {
        "planner": ["dispatch", "lead"], "gardener": ["tend"], "inspector": ["review"], "deputy": ["decide", "moderate"],
        "scribe": ["summary", "brief"], "worker": ["work"],
    }  # fmt: skip
    assert all(role.description for role in config.roles.values())  # each role's profile says what it does
    assert all(found.description and found.prompt for found in config.specialists.values())  # as each specialist's
    assert config.crew == CrewFile(None, [])  # each subforum's owner picks its crew on the website
    assert "crew" not in config.files and "pledge" not in yaml.safe_load(DEFAULT_PATH.read_text())
    model = config.model("Qwen3.8-27B")  # on the hosts' own llama.cpp, with JSON in its arguments
    assert isinstance(model, LocalModel)
    command = model.command(config.hosts[0].server.binary)
    assert command[:3] == [config.hosts[0].server.binary, "--model", model.file]
    assert '{"reasoning_effort":"high"}' in command  # JSON braces survive the placeholder filling
    for local in config.local_models():  # slots of their own: a shared pool fails every request when it runs out
        assert local.binary or ("--kv-unified" not in local.args and "--parallel" in local.args)  # llama.cpp's
    assert isinstance(config.model("claude-haiku-5.5"), ClaudeModel)
    assert config.state_dir == Path("~/.local/state/f9-ai").expanduser()
    raw = yaml.safe_load(DEFAULT_PATH.read_text())
    assert [name for name, entry in raw["models"].items() if "effort" not in entry] == []  # set for each model
    qwen_model = config.models["Qwen3.8-27B"]
    assert (qwen_model.effort, config.models["qwen3-embedding-0.6b"].effort) == ("medium", None)
    assert config.agent.models == ["Qwen4-35B-A3B"] and config.agent.compact_at == 0.9
    embedder = config.models["qwen3-embedding-0.6b"]  # the board's posts and tasks by meaning, on the small cards alone
    assert isinstance(embedder, LocalModel) and embedder.kind == "embedding" and "--embedding" in embedder.args
    qwen = next(host for host in config.make_hosts() if host.name == "pc13").servers["Qwen3.8-27B"]
    assert qwen.settings()["contexts"] == [[147456, 24300], (131072, 23700), (114688, 23150), (98304, 22600)]
    assert qwen_model.args[qwen_model.args.index("--parallel") + 1] == "2"  # two agents at once, MTP drafting for each


def test_defaults_and_host_overrides(config_file):
    hosts = [{"name": "a", "ssh": "a.example"}, {"name": "b", "ssh": "b.example", "server": {"python": "python3.12"}}]
    config = load_config(config_file(hosts=hosts))
    first, second = config.hosts
    assert (first.server.python, second.server.python) == ("python3", "python3.12")
    assert first.server.others_max_mib == 500  # the jobs of others a server may share a GPU with
    model = config.model("m")
    assert isinstance(model, LocalModel)
    assert model.command("/opt/llama-server") == [
        "/opt/llama-server",
        "--model",
        "/m.gguf",
        "--alias",
        "m",
        "--port",
        "8080",
    ]
    assert (model.kind, model.vram_mib) == ("chat", 0)
    assert config.agent.mode == "read"
    assert config.tools.guard is True
    assert config.claude.run_usd == 0.0  # no cap of its own: tasks, subagents and wakes have theirs


def test_relative_state_dir_is_next_to_the_config(config_file, tmp_path):
    config = load_config(config_file(state_dir="state"))
    assert config.state_dir == tmp_path.resolve() / "state"


def models(**changes: dict) -> dict:
    result = {}
    for name, entry in BASE["models"].items():
        result[name] = {**entry, **changes.get(name, {})}
    return result


def test_the_crew_file_offers_every_local_model_unless_an_entry_names_it(config_file):
    claude = [{"model": "claude", "effort": "low"}, {"model": "claude", "effort": "high"}]
    crew = {"models": ["local", {"model": "m", "agents": 2}, *claude]}
    config = load_config(config_file(crew=crew))
    offers = [(offer.model, offer.effort, offer.agents) for offer in config.crew.models]
    assert offers == [("small", None, None), ("m", None, 2), ("claude", "low", None), ("claude", "high", None)]
    assert config.crew.admin is None


def test_all_in_the_crew_file_offers_every_model_an_agent_runs_on_once(config_file):
    config = load_config(config_file(crew={"models": ["all"]}))
    assert [(offer.model, offer.agents) for offer in config.crew.models] == [
        ("m", None),
        ("small", None),
        ("claude", None),
    ]
    crew = {"models": [{"model": "claude", "agents": 2}, "local", "all"]}  # an entry of its own holds; once each
    config = load_config(config_file(crew=crew))
    assert [(offer.model, offer.agents) for offer in config.crew.models] == [
        ("claude", 2),
        ("m", None),
        ("small", None),
    ]
    other = load_config(config_file(models=models(small={"kind": "embedding"}), crew={"models": ["all"]}))
    assert [offer.model for offer in other.crew.models] == ["m", "claude"]  # never a model no agent runs on
    local = load_config(config_file(crew={"models": ["local"]}))
    assert [offer.model for offer in local.crew.models] == ["m", "small"]  # local: the local models alone


def test_the_specialists_and_the_skills_files_say_whom_the_admin_may_hire_and_what_agents_know(config_file):
    roles = {"worker": {}, "reviewer": {"kinds": ["review"]}}
    specialists = {
        "numerics": {
            "description": "Knows floating point:\n traces where a loss turns NaN.",
            "models": ["claude", "local"],
        },
        "auditor": {"description": "Audits the numbers.", "like": "reviewer", "models": ["small", "small"]},
        "generalist": {"description": "Does anything."},
        "anyone": {"description": "Does anything too.", "models": []},
    }
    skills = {
        "kahan": {"description": "Sum floats exactly.", "instructions": "Use math.fsum.\n", "agents": ["numerics"]}
    }
    config = load_config(config_file(roles=roles, specialists=specialists, skills=skills))
    numerics, auditor = config.specialists["numerics"], config.specialists["auditor"]
    assert (numerics.like, numerics.models) == ("worker", ["claude", "m", "small"])  # local: every local chat model
    assert numerics.description == "Knows floating point: traces where a loss turns NaN."
    assert (auditor.like, auditor.models) == ("reviewer", ["small"])
    assert config.specialists["generalist"].models == ["m", "small", "claude"]  # no models: any an agent runs on
    assert config.specialists["anyone"].models == ["m", "small", "claude"]
    embedding = models(small={"kind": "embedding"})
    other = load_config(config_file(models=embedding, roles=roles, specialists={"g": {"description": "Any."}}))
    assert other.specialists["g"].models == ["m", "claude"]  # never a model no agent runs on
    assert (config.skills["kahan"].agents, config.skills["kahan"].instructions) == (["numerics"], "Use math.fsum.")
    assert list(config.files) == ["crew", "specialists", "skills"]


def test_other_swarm_files_replace_those_of_the_config_and_a_bad_one_names_itself(config_file, tmp_path):
    path = config_file(roles={"worker": {}}, specialists={"numerics": {"description": "Floats.", "models": ["m"]}})
    other = tmp_path / "mine.yaml"
    other.write_text("tester:\n  description: Writes tests.\n  models: [small]\n")
    config = load_config(path, {"specialists": other})
    assert (list(config.specialists), config.files["specialists"]) == (["tester"], other)
    with pytest.raises(ValueError, match=r"The crew file .*nope.yaml does not exist"):
        load_config(path, {"crew": tmp_path / "nope.yaml"})
    other.write_text("tester: [unclosed\n")
    with pytest.raises(ValueError, match=r"In the specialists file .*mine.yaml: while parsing"):
        load_config(path, {"specialists": other})


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"colour": "blue"}, "Unknown key"),
        ({"agent": {"max_step": 3}}, r"Unknown key\(s\) max_step in agent"),
        ({"agent": {"mode": "root"}}, "agent.mode"),
        ({"agent": {"model": "m"}}, r"Unknown key\(s\) model in agent"),
        ({"roles": {"w": {"models": ["m"]}}}, r"Unknown key\(s\) models in roles.w"),
        ({"roles": {"w": {"kinds": ["admin"]}}}, "roles.w.kinds names 'admin', which is not one of work"),
        ({"roles": {"w": {"kinds": "work"}}}, "roles.w.kinds must be a list of the kinds of tasks it takes"),
        ({"roles": {"w": {"rank": "helper"}}}, "roles.w.rank 'helper' is not one of member, staff, lead"),
        ({"roles": {"w": {"mode": "root"}}}, "roles.w.mode 'root'"),
        ({"roles": {"w": {"max_turns": 0}}}, "roles.w: max_turns, task_tokens and task_minutes must be positive"),
        ({"roles": {"all": {}}}, "Role name 'all' must be"),
        ({"roles": {"x y": {}}}, "Role name 'x y' must be"),
        ({"crew": {"agents": []}}, r"In the crew file .*crew.yaml: Unknown key\(s\) agents at the top"),
        ({"crew": {"models": {"m": 1}}}, "models of the crew file must be a list"),
        ({"crew": {"models": ["nope"]}}, r"models\[0\] names nope, which is not in models"),
        ({"crew": {"models": [{"model": "m", "seats": 2}]}}, r"Unknown key\(s\) seats in models\[0\]"),
        ({"crew": {"models": [{"model": "m", "agents": 0}]}}, "allows 0 agents"),
        ({"swarm": {"check_before": "pytest -q"}}, r"swarm.check_before must name the test files to run as \{tests\}"),
        ({"swarm": {"test_files": "test_(.py"}}, "swarm.test_files is not a regular expression"),
        ({"crew": {"models": [{"model": "m", "effort": "max"}]}}, r"models\[0\].effort 'max' does not suit m"),
        (
            {"crew": {"models": ["claude", {"model": "claude", "effort": "low"}]}},
            "claude is in the crew's models 2 times",
        ),
        (
            {"models": models(small={"kind": "embedding"}), "crew": {"models": ["small"]}},
            "names small, an embedding model, which no agent runs on",
        ),
        (
            {"models": models(small={"kind": "embedding"}), "crew": {"admin": {"models": ["small"]}}},
            "admin runs on models agents run on, and small is not one",
        ),
        ({"crew": {"admin": {"models": []}}}, "models must be a non-empty list"),
        ({"crew": {"admin": {"models": ["claude"], "effort": "huge"}}}, "admin.effort 'huge' does not suit claude"),
        ({"crew": {"helper": {"models": ["claude"]}}}, "helper: F9 AI has no helpers any more"),
        (
            {"roles": {"worker": {}}, "specialists": {"worker": {"description": "x", "models": ["m"]}}},
            "Specialist worker has the name of a role of the config",
        ),
        (
            {"roles": {"worker": {}}, "specialists": {"s": {"description": "x", "models": ["m"], "like": "boss"}}},
            "s.like names boss, which is not a role of the config",
        ),
        (
            {"roles": {"worker": {}}, "specialists": {"s": {"description": " ", "models": ["m"]}}},
            "s needs a description",
        ),
        (
            {"roles": {"worker": {}}, "specialists": {"s": {"description": "x", "models": "m"}}},
            "models of specialist s must be a list of models, or left out for any model",
        ),
        (
            {"roles": {"worker": {}}, "specialists": {"s": {"description": "x", "models": ["nope"]}}},
            "s.models names nope, which is not in models",
        ),
        (
            {"roles": {"worker": {}}, "specialists": {"s": {"description": "x", "models": ["m"], "tools": "all"}}},
            r"Unknown key\(s\) tools in s",
        ),
        (
            {"roles": {"worker": {}}, "specialists": {"admin": {"description": "x", "models": ["m"]}}},
            "Specialist name 'admin' must be",
        ),
        (
            {
                "models": models(small={"kind": "embedding"}),
                "roles": {"worker": {}},
                "specialists": {"s": {"description": "x", "models": ["small"]}},
            },
            "s.models names small, an embedding model",
        ),
        (
            {"roles": {"worker": {}}, "skills": {"k": {"description": "x", "instructions": "y", "agents": ["boss"]}}},
            "k.agents names boss, which is neither a role of the config, nor a specialist, nor admin",
        ),
        (
            {"roles": {"worker": {}}, "skills": {"k": {"description": "x", "instructions": ""}}},
            "Skill k needs a description and instructions",
        ),
        (
            {"roles": {"worker": {}}, "skills": {"k": {"description": "x", "instructions": "y", "agents": "worker"}}},
            "agents of skill k must be a list",
        ),
        ({"roles": {"worker": {}}, "skills": {"k y": {"description": "x", "instructions": "y"}}}, "Skill name 'k y'"),
        ({"agent": {"models": "m"}}, "agent.models must be a list"),
        ({"agent": {"models": ["claude"]}}, "agent.models names claude, which is not a local chat model"),
        ({"swarm": {"admin_max_unread": 0}}, "admin_max_unread must be positive"),
        ({"swarm": {"budget_usd": -1}}, "swarm.budget_usd must not be negative, 0 for no cap"),
        ({"swarm": {"news_similarity": 1.5}}, "swarm.news_similarity is a closeness in meaning, above 0 and at most 1"),
        ({"swarm": {"round_posts": -1}}, "swarm.post_every, max_splits and round_posts must be 0"),
        ({"swarm": {"body_chars": 3000, "admin_body_chars": 2000}}, "admin_body_chars must be at least body_chars"),
        ({"tools": {"guard": "yes"}}, "tools.guard"),
        ({"hosts": []}, "non-empty list"),
        ({"hosts": [{"name": "a"}]}, r"Invalid hosts\[0\]"),
        ({"hosts": [{"name": "a", "ssh": "x"}, {"name": "a", "ssh": "y"}]}, "appears twice"),
        ({"ssh": {"option": []}}, "in ssh"),
        ({"server": {"binary": "b", "idle_timeout": 0}}, "idle_timeout must be positive"),
        ({"models": {}}, "at least one model"),
        ({"models": models(m={"args": "--jinja"})}, "args and hosts must be lists"),
        ({"models": models(m={"hosts": ["a", "z"]})}, "names z, which is not in hosts"),
        ({"models": models(small={"port": 8080})}, "both use port 8080 on b"),
        ({"models": models(m={"family": ""})}, "models.m.family must be set"),
        ({"models": models(m={"kind": "vision"})}, "kind 'vision'"),
        ({"models": models(m={"backend": "cloud"})}, "backend 'cloud'"),
        ({"models": models(claude={"id": ""})}, "family and id must be set"),
        ({"models": models(claude={"effort": "huge"})}, "models.claude.effort 'huge' is not one of low, medium"),
        ({"models": models(m={"effort": "max"})}, "models.m.effort 'max' is not one of low, medium, high"),
        (
            {"models": models(m={"efforts": ["low", "xhigh"], "effort": "medium"})},
            "models.m.effort 'medium' is not one of low, xhigh",
        ),
        ({"models": models(m={"efforts": []})}, "models.m.efforts must be a list of the efforts its chat template"),
        ({"models": models(m={"efforts": "high"})}, "models.m.efforts must be a list"),
        ({"models": models(m={"efforts": [False, "low"]})}, "models.m.efforts must be names: quote off and on"),
        ({"agent": {"effort": "medium"}}, r"Unknown key\(s\) effort in agent"),
        ({"claude": {"run_usd": -1}}, "claude.run_usd must be 0, for no cap, or more"),
        ({"models": models(m={"agents_per_slot": 0})}, "models.m.agents_per_slot must be 1 or more"),
        ({"server": {"binary": "b", "min_ram_available_mib": -1}}, "min_ram_available_mib must be 0, for no check"),
    ],
)
def test_invalid_configs_are_rejected(config_file, change, message):
    with pytest.raises(ValueError, match=message):
        load_config(config_file(**change))


def test_claude_codes_effort_goes_to_the_nearest_effort_a_model_takes():
    assert nearest_effort(["off", "low", "high", "xhigh"], "medium") == "high"  # the higher of two as near
    assert nearest_effort(["off", "low", "high", "xhigh"], "max") == "xhigh"
    assert nearest_effort(["low", "medium", "high"], "xhigh") == "high"
    assert nearest_effort(["none", "low", "medium", "xhigh"], "high") == "xhigh"
    assert nearest_effort(["low", "high"], "low") == "low"  # its own when it takes it


def test_a_local_model_takes_the_efforts_its_chat_template_names(config_file):
    config = load_config(config_file(models=models(m={"efforts": ["off", "low", "high", "xhigh"], "effort": "high"})))
    model = config.model("m")
    assert isinstance(model, LocalModel) and model.efforts == ["off", "low", "high", "xhigh"]
    check_effort("xhigh", ["m"], config.models, "hire")  # one of its own, which the default list lacks
    with pytest.raises(ValueError, match=r"hire\.effort 'medium' does not suit m, which takes off, low, high, xhigh"):
        check_effort("medium", ["m"], config.models, "hire")
    assert efforts_of(model) == ["off", "low", "high", "xhigh"] and "efforts off, low, high, xhigh, high by" in (
        efforts_text(model)
    )
    small = config.model("small")
    assert isinstance(small, LocalModel) and small.efforts == ["low", "medium", "high"]  # unless it names its own
