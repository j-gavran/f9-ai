#!/bin/bash
# Start GLM-5.3-Flash in Project Maya on this pc, as the swarm's server of model $2 on port $1, by Maya's config $3,
# such as maya-maya-xs-iq1_s.json: $2 is the name it reports to the swarm's probes. Maya's code is on ceph, the model
# on the pc's own disk, as its config names them; the pc's own config, log and slot caches go to a folder of the
# user's own for the model in /tmp, not into Maya's folder on ceph. The swarm's supervisor stops it, with its
# engine, as it stops a llama.cpp server.
set -eu
maya=/ceph/grid/home/atlas/jang/local_llm/maya
port=$1
name=$2
own=/tmp/f9-swarm-maya-$(id -un)-$name
mkdir -p -m 700 "$own/slots"
"$maya/project-maya/.venv/bin/python" - "$maya/project-maya/$3" "$own" "$port" "$name" <<'EOF'
import json
import sys

source, own, port, name = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
with open(source) as f:
    config = json.load(f)
config.update({"log": f"{own}/maya.log", "port": port, "model_name": name})
with open(f"{own}/config.json", "w") as f:
    json.dump(config, f, indent=1)
EOF
# The slot caches on local disk, no update checks, and 8 GB of the pc's free RAM left to others, not Maya's 6.
export STRATA_GLM_SLOT_DIR="$own/slots" MAYA_UPDATE_CHECK=0 MAYA_GLM_RAM_HEADROOM_GB="${MAYA_GLM_RAM_HEADROOM_GB:-8}"
cd "$maya/project-maya"
exec .venv/bin/python maya.py --config "$own/config.json" --port "$port"
