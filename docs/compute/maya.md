# GLM-5.3-Flash in Project Maya

GLM-5.3-Flash, by Z.ai under the MIT license, has 321B parameters, 18B of them active for each token: far too many
for a 24 GB GPU in llama.cpp. [Project Maya](https://github.com/mw00/project-maya) runs it on one 24 GB GPU and the
pc's RAM. Its Maya-XS quant, 73.4 GB with the experts at about 1.6 bits, keeps the most used experts on the GPU and
the others in RAM it pins, and reads the few that fit neither from the model's files as it goes. By Maya's own
measure, its quants keep 97.7 to 99.2% of the FP8 model's accuracy.

In the swarm it is `glm-5.3-flash-maya-xs`, a local model like the others, on pc12.

## How the swarm runs it

- **Maya's code on ceph, the weights on pc12.** `/ceph/grid/home/atlas/jang/local_llm/maya/project-maya` holds Maya's code, its compiled engine and its
  Python environment. The model, its two GGUF files with Maya's pack of them and the vision encoder, is on pc12's
  own disk, in `/data0/jang/models/Maya-XS-IQ1_S`: the experts that fit in neither the GPU nor the RAM are read from
  the files as it goes, and over the 1 Gb/s link to ceph that was far too slow (below).
- **Its own launcher.** Its entry in `config.yaml` starts `f9_swarm/compute/maya-serve.sh PORT NAME` instead of
  llama-server (`binary`). The launcher writes the pc's own copy of Maya's config into `/tmp/f9-swarm-maya-$USER`,
  with the log and the slot caches there too, rather than into Maya's folder on ceph, and starts Maya's server,
  which loads the engine. Maya reports the model by the swarm's name, so the probes know its server.
- **Its engine is the swarm's.** `project-maya/build/maya` is the process on the GPU; `gpu_process` makes it one of
  the swarm's servers, so that its supervisor does not give the GPU up to it as to someone else's job.
- **The whole GPU and most of the RAM.** It takes the GPU to itself, 23.7 GB with 128k of context, and pins all of
  the pc's free RAM but 8 GB. So it starts only when pc12 has 48 GB of RAM available (`ram_mib`); while it runs, no
  other model starts on pc12, nor the review bot's server.
- **llama.cpp's API.** Its `/health` answers once the engine is up, and `/v1/models`, `/props` and `/slots` tell the
  probes and the agents what llama.cpp's do. It stops after 10 minutes without a client, as the other servers do.
  Its template takes the reasoning effort `low` or `high`, any other is its maximum; the swarm sends `high`.

## Measured

On pc12, started by the swarm:

- It loads in 78 s, its weights from the local disk; it pins 45.7 GB of RAM and fills the GPU.
- 33 to 35 tok/s for one agent at a time, warm; Maya's own figure for one 4090 is 16.6.
- The read-only bug task of the [model tests](llama.md#install): 3 turns, 4 tool calls, 17 s, the bug found.

The same Maya run from ceph on pc17 and pc18, its weights on ceph too, took 12 minutes to load and ran at 1 to
10 tok/s, rising as its expert cache warmed: the experts it reads as it goes came over the pc's 1 Gb/s link. Of
the other pcs with 64 GB of RAM, only pc12, pc14, pc17 and pc18 have the disk space for the weights.

## Setup

This is how it was installed, in November 2026, at Maya's commit `7645ddd`. Maya's setup builds the engine,
downloads the model, about 73 GB, and builds the pack; the first time, it takes about an hour, most of it the
download.

1. On pc12, in `/data0/$USER/maya`, with a home there too, since a batch ssh session cannot read the AFS home:

    ```bash
    mkdir -p /data0/$USER/maya/home /data0/$USER/maya/models && cd /data0/$USER/maya
    git clone https://github.com/mw00/project-maya.git && cd project-maya
    export HOME=/data0/$USER/maya/home PATH=/opt/cuda/bin:$PATH CUDA_HOME=/opt/cuda MAYA_UPDATE_CHECK=0
    export CC=gcc-12 CXX=g++-12 CUDAHOSTCXX=g++-12
    ./maya.sh --yes --download-model --model glm-maya-xs --models-dir /data0/$USER/maya/models --context 131072 \
      --port 8090 --host-compiler g++-12 --draft mtp --drafting on --plain
    ```

    - `g++-12` for all of it: CUDA 13.4 needs it for the CUDA code, and objects of the system's g++ 16 then fail to
      link against g++-12's standard library (`undefined reference to ... _M_replace_cold`).
    - Port 8090: 8080 is qwen-27b's. The DFlash2 drafter is left out: its license is non-commercial.
    - Maya starts at the end; stop it with ++ctrl+c++.

2. Put Maya's folder on ceph, and the model where it stays on pc12, then point Maya's paths at both:

    ```bash
    m=/ceph/grid/home/atlas/jang/local_llm/maya
    rsync -a --exclude '*.log' /data0/$USER/maya/project-maya $m/
    mkdir -p /data0/$USER/models && mv /data0/$USER/maya/models/Maya-XS-IQ1_S /data0/$USER/models/
    rm -f /data0/$USER/models/Maya-XS-IQ1_S/pack/slots/*
    grep -rIl --exclude-dir=build --exclude-dir=build-vision --exclude-dir=.git /data0/$USER/maya $m \
      | xargs sed -i -e "s#/data0/$USER/maya/models#/data0/$USER/models#g" -e "s#/data0/$USER/maya#$m#g"
    sed -i "s#/data0/$USER/maya/models#/data0/$USER/models#g" /data0/$USER/models/Maya-XS-IQ1_S/pack/compat-bf16.json
    ```

    Maya's config, `project-maya/maya-maya-xs-iq1_s.json`, names its engine and the model's files by their paths,
    and the pack's `compat-bf16.json` the first GGUF file; the rest are its environment's scripts.

3. Run a small task on it (`f9-swarm run --model glm-5.3-flash-maya-xs --host pc12 "..."`), then delete
   `/data0/$USER/maya`.

To update Maya, or to change its quant, do the setup again; its own update button stays off
(`MAYA_UPDATE_CHECK=0`).
