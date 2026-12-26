from pathlib import Path

import pytest
import yaml
from conftest import BASE

from f9_ai.agents.claude import ClaudeModel
from f9_ai.cli.benchmark import PORT as BENCHMARK_PORT
from f9_ai.compute import strata_server
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import DEFAULT_PATH, check_effort, load_config, nearest_effort
from f9_ai.swarm.crew import efforts_of
from f9_ai.swarm.resources import efforts_text
from f9_ai.swarm.specs import AdminModel, CrewFile


def test_repo_config_loads():
    config = load_config(DEFAULT_PATH)
    names = ["pc02", "pc04", "pc10", "pc11", "pc12", "pc13", "pc14", "pc16", "pc17", "pc18"]
    assert [host.name for host in config.hosts] == names
    served = {}
    for host in config.make_hosts():
        served[host.name] = list(host.servers)
    big = [
        "Qwen3.8-27B-72k-2-slots",
        "Qwen3.8-27B-144k",
        "Qwen4-35B-A3B-96k-2-slots",
        "Qwen4-35B-A3B-192k",
        "gemma-4-31b-64k",
        "gemma-4-26b-a4b-256k",
        "glm-4.7-flash-99k-2-slots",
        "nemotron-3.5-bolt-74b-a9b-128k-2-slots",
        "nemotron-3.5-bolt-74b-a9b-256k",
        "inkling-2-mini-64k-2-slots",
        "inkling-2-mini-192k",
        "Muse-Glimmer-1.5-30B-Q4-256k-2-slots",
        "Muse-Glimmer-1.5-30B-Q4-256k-3-slots",
        "Muse-Glimmer-1.5-30B-Q4-1M",
        "Muse-Glimmer-1.5-30B-Q5-96k-2-slots",
        "Muse-Glimmer-1.5-30B-Q5-256k",
        "NemoChonk-Nano-95B-A7B-128k-2-slots",
        "NemoChonk-Nano-95B-A7B-256k",
    ]  # one at a time
    assert "qwen3.8-27b-dynamic-v31" not in config.models  # now Qwen3.8-27B-72k-2-slots
    assert "nanbeige4.3-33b" not in config.models  # commented out, for now
    strata = [
        "NemoChonk-Nano-95B-A7B-Compact-256k-strata",
        "NemoChonk-Nano-95B-A7B-Compact-1M-strata",
        "NemoChonk-Nano-95B-A7B-Ultra-256k-strata",
        "NemoChonk-Nano-95B-A7B-Ultra-1M-strata",
    ]
    assert [name for name in config.models if name.endswith("-strata")] == strata
    for name in strata:  # Strata's server, started by our launcher: on the pcs whose 64 GB of RAM a user may take
        model = config.models[name]
        context = 1048576 if name.endswith("-1M-strata") else 262144
        assert isinstance(model, LocalModel) and model.context == context and model.ram_mib
        assert model.binary and model.binary.endswith("/f9_ai/compute/strata_server.py")
        assert model.gpu_process == model.args[model.args.index("--engine") + 1]
        assert set(model.hosts) == {"pc04", "pc12", "pc14", "pc16", "pc17", "pc18"}
        options = strata_server.parse(model.command("/opt/llama-server")[1:])
        assert (options.port, options.alias, options.ctx_size) == (model.port, name, context)
        assert options.engine_args[:4] == ["--model", model.file, "--ctx", "{context}"]  # for the launcher to fill in
    for name in big:  # a name says the context of an agent, and -2-slots or -3-slots for as many agents at once
        model = config.models[name]
        assert isinstance(model, LocalModel) and model.agents_per_slot == 1, name
        slots = int(model.args[model.args.index("--parallel") + 1])
        tokens = int(model.args[model.args.index("-c") + 1]) // slots // 1024
        context = f"{tokens // 1024}M" if tokens % 1024 == 0 else f"{tokens}k"
        assert name.endswith(f"-{context}-{slots}-slots" if slots > 1 else f"-{context}") and slots in (1, 2, 3), name
    # NemoChonk: two agents at once, or one with 256k: past about 300k it loses the task
    chonk = [config.models[name] for name in big if name.startswith("NemoChonk")]
    assert [model.args[model.args.index("--parallel") + 1] for model in chonk] == ["2", "1"]
    assert len({model.file for model in chonk}) == 1 and all(model.ram_mib for model in chonk)
    for model in chonk:  # not pc13, which gives each user 25 GB of RAM: the server hung there
        assert model.hosts[0] == "pc04" and "pc13" not in model.hosts
    fits = [name for name in big if not name.startswith(("NemoChonk", "Muse"))]  # Muse crashes on pc13's GPU
    large = big + strata
    small = ["granite-docling-258m", "qwen3-embedding-4b", "qwen3-reranker-0.6b"]
    assert served == {
        "pc02": small, "pc04": large, "pc10": small, "pc11": small, "pc12": large, "pc13": fits, "pc14": large,
        "pc16": large, "pc17": large, "pc18": large,
    }  # fmt: skip  # the 8 GB cards embed, rerank and read PDFs alone
    assert config.models["qwen3-embedding-4b"].hosts == ["pc11", "pc10", "pc02"] and "qwen3.5-9b" not in config.models
    caches = {}
    for host in config.make_hosts():
        qwen = host.servers.get("Qwen3.8-27B-72k-2-slots")
        command = qwen.settings()["command"] if qwen is not None else []
        if "--cache-ram" in command:
            caches[host.name] = command[command.index("--cache-ram") + 1]
    assert caches == {
        **dict.fromkeys(["pc04", "pc12", "pc14", "pc16", "pc17", "pc18"], "16384"),
        "pc13": "4096",  # it gives each user 25 GB of RAM in all
    }
    for host in config.make_hosts():  # a port of its own for each server of a pc
        ports = [server.model.port for server in host.servers.values()]
        assert len(ports) == len(set(ports)), host.name
    assert BENCHMARK_PORT not in [model.port for model in config.local_models()]  # no agent comes to a benchmark
    firsts = [config.models[name].hosts[0] for name in big]
    # Models starting together load on different pcs, as far as there are pcs: but pc17 and pc12, whose owners use them.
    assert set(firsts) == {"pc04", "pc13", "pc14", "pc16", "pc18"}
    assert all(config.models[name].hosts[-2:] == ["pc17", "pc12"] for name in big[1:])  # pc17 late, its owner's too
    assert not any("maya" in name for name in config.models)  # Project Maya is no longer supported
    assert "roles" not in yaml.safe_load(DEFAULT_PATH.read_text())  # an agent does what its task says
    assert "skills" not in yaml.safe_load(DEFAULT_PATH.read_text())  # the library of skills is on the website
    assert config.crew == CrewFile(None, [])  # each subforum's owner picks its crew on the website
    assert "crew" not in config.files and "pledge" not in yaml.safe_load(DEFAULT_PATH.read_text())
    model = config.model("Qwen3.8-27B-72k-2-slots")  # on the hosts' own llama.cpp, with JSON in its arguments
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
    qwen_model = config.models["Qwen3.8-27B-72k-2-slots"]
    assert (qwen_model.effort, config.models["qwen3-embedding-4b"].effort) == ("medium", None)
    assert config.agent.models == ["Qwen4-35B-A3B-96k-2-slots"] and config.agent.compact_at == 0.9
    embedder = config.models["qwen3-embedding-4b"]  # the board's posts and tasks by meaning, on the small cards alone
    assert isinstance(embedder, LocalModel) and embedder.kind == "embedding" and "--embedding" in embedder.args
    qwen = next(host for host in config.make_hosts() if host.name == "pc13").servers["Qwen3.8-27B-72k-2-slots"]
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
    local = load_config(config_file(crew={**crew, "admin": {"model": "m", "effort": "high"}})).crew.admin
    assert local is not None and (local.model, local.effort) == ("m", "high")  # an Admin on a local model too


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


def test_the_crew_file_names_the_admins_claude_model(config_file):
    crew = {"admin": {"model": "claude", "effort": "high"}, "models": ["local"]}
    config = load_config(config_file(crew=crew))
    assert config.crew.admin == AdminModel("claude", "high")
    assert list(config.files) == ["crew"]


def test_another_crew_file_replaces_that_of_the_config_and_a_bad_one_names_itself(config_file, tmp_path):
    path = config_file(crew={"admin": {"model": "claude"}, "models": ["local"]})
    other = tmp_path / "mine.yaml"
    other.write_text("admin:\n  model: claude\n  effort: high\nmodels: [m]\n")
    config = load_config(path, {"crew": other})
    assert (config.crew.admin, config.files["crew"]) == (AdminModel("claude", "high"), other)
    with pytest.raises(ValueError, match=r"The crew file .*nope.yaml does not exist"):
        load_config(path, {"crew": tmp_path / "nope.yaml"})
    other.write_text("admin: [unclosed\n")
    with pytest.raises(ValueError, match=r"In the crew file .*mine.yaml: while parsing"):
        load_config(path, {"crew": other})


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"colour": "blue"}, "Unknown key"),
        ({"agent": {"max_step": 3}}, r"Unknown key\(s\) max_step in agent"),
        ({"agent": {"mode": "root"}}, "agent.mode"),
        ({"agent": {"model": "m"}}, r"Unknown key\(s\) model in agent"),
        ({"roles": {"w": {}}}, r"Unknown key\(s\) roles at the top of the config"),
        ({"specialists": "specialists.yaml"}, r"Unknown key\(s\) specialists at the top of the config"),
        ({"crew": {"agents": []}}, r"In the crew file .*crew.yaml: Unknown key\(s\) agents at the top"),
        ({"crew": {"models": {"m": 1}}}, "models of the crew must be a list"),
        ({"crew": {"models": ["nope"]}}, r"models\[0\] names nope, which is not in models"),
        ({"crew": {"models": [{"model": "m", "seats": 2}]}}, r"Unknown key\(s\) seats in models\[0\]"),
        ({"crew": {"models": [{"model": "m", "agents": 0}]}}, "allows 0 agents"),
        ({"swarm": {"check_before": "pytest -q"}}, r"Unknown key\(s\) check_before in swarm"),
        ({"crew": {"models": [{"model": "m", "effort": "max"}]}}, r"models\[0\].effort 'max' does not suit m"),
        (
            {"crew": {"models": ["claude", {"model": "claude", "effort": "low"}]}},
            "claude is in the crew's models 2 times",
        ),
        (
            {"models": models(small={"kind": "embedding"}), "crew": {"models": ["small"]}},
            "names small, an embedding model, which no agent runs on",
        ),
        ({"crew": {"admin": {"model": "nope"}}}, "admin.model names nope, which is not in models"),
        (
            {"models": models(small={"kind": "embedding"}), "crew": {"admin": {"model": "small"}}},
            "admin.model names small: the Admin runs on a Claude, local chat or CERN model",
        ),
        (
            {
                "models": models(m={"efforts": ["none", "low"], "effort": "low"}),
                "crew": {"admin": {"model": "m", "effort": "none"}},
            },
            "admin.effort 'none' is none of Claude Code's efforts",
        ),
        ({"crew": {"admin": {"models": ["claude"]}}}, r"Unknown key\(s\) models in admin"),
        ({"crew": {"admin": {"model": "claude", "effort": "huge"}}}, "admin.effort 'huge' does not suit claude"),
        ({"skills": "skills.yaml"}, r"Unknown key\(s\) skills at the top of the config"),  # on the website now
        ({"agent": {"models": "m"}}, "agent.models must be a list"),
        ({"agent": {"models": ["claude"]}}, "agent.models names claude, which is not a local chat model"),
        ({"swarm": {"agent_turns": 0}}, "swarm.agent_turns, agent_tokens and agent_minutes must be positive"),
        ({"swarm": {"agent_mode": "root"}}, "swarm.agent_mode is one of"),
        ({"swarm": {"compact_tokens": 1000}}, "swarm.compact_tokens must be at least"),
        ({"swarm": {"budget_usd": -1}}, "swarm.budget_usd must not be negative, 0 for no cap"),
        ({"swarm": {"news_similarity": 1.5}}, "swarm.news_similarity is a closeness in meaning, above 0 and at most 1"),
        ({"swarm": {"post_every": -1}}, "swarm.post_every must be 0, which turns it off, or more"),
        ({"swarm": {"body_chars": 3000, "admin_body_chars": 2000}}, "admin_body_chars must be at least body_chars"),
        ({"tools": {"guard": "yes"}}, "tools.guard"),
        ({"hosts": []}, "non-empty list"),
        ({"hosts": [{"name": "a"}]}, r"Invalid hosts\[0\]"),
        ({"hosts": [{"name": "a", "ssh": "x"}, {"name": "a", "ssh": "y"}]}, "appears twice"),
        ({"ssh": {"option": []}}, "in ssh"),
        ({"server": {"binary": "b", "idle_timeout": 0}}, "idle_timeout must be positive"),
        ({"models": {}}, "at least one model"),
        ({"models": models(m={"args": "--jinja"})}, "args, hosts and bulk_hosts must be lists"),
        ({"models": models(m={"hosts": ["a", "z"]})}, "names z, which is not in hosts"),
        ({"models": models(small={"kind": "embedding", "bulk_hosts": ["z"]})}, "names z, which is not in hosts"),
        ({"models": models(small={"kind": "embedding", "bulk_hosts": ["b"]})}, "bulk_hosts must leave out its hosts"),
        ({"models": models(m={"bulk_hosts": ["b"]})}, "no embedding model, which alone takes bulk_hosts and dims"),
        ({"models": models(small={"kind": "embedding", "dims": -1})}, "dims must not be negative"),
        ({"models": models(small={"port": 8080})}, "both use port 8080 on b"),
        ({"daemon": {"endpoint_port": 8081}}, "models.small uses port 8081, daemon.endpoint_port"),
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
