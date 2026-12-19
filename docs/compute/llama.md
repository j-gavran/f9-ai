# Building llama.cpp

The local models run in `llama-server` from [llama.cpp](https://github.com/ggml-org/llama.cpp). One build on
ceph serves every pc, so it must run on all their CPUs and GPUs.

## Why a portable build

The pcs differ, in their CPUs and their GPUs: some CPUs have AVX-512 and some only AVX2, and the GPUs are of more
than one CUDA architecture. `f9-ai check` lists the GPU of each pc of `hosts`, and on a pc
`nvidia-smi --query-gpu=name,compute_cap --format=csv` gives its compute capability: 7.5 is the architecture
`sm_75`, 8.9 is `sm_89`.

A default build (`GGML_NATIVE=ON`) is tuned for the machine that compiles it. Built on a pc with AVX-512, it dies
at once with `Illegal instruction` on a pc without, and its CUDA code covers only that pc's GPU. The portable build
turns the native tuning off, keeps the CPU at AVX2, which every pc has, and compiles the CUDA kernels for the
architecture of every kind of GPU among the pcs. The CPU code hardly matters, because every layer of the model runs
on the GPU (`-ngl 99`).

## Build

The build is llama.cpp release **b13019** (December 2026), from its checkout on ceph,
`/ceph/grid/home/atlas/jang/local_llm/llama.cpp`, at that tag. A new model can need a newer llama.cpp:
Qwen4-35B-A3B's architecture, `qwen4exp`, came in b12977, and NVIDIA's 24 GB build of Nemotron 3.5 Bolt keeps a
number of experts for each layer, which b10455 could not read
(`key nemotron_h_moe.expert_used_count has wrong type arr but expected type u32`).

To build another release, move the checkout to its tag, then build on a pc with the CUDA toolkit in `/opt/cuda`
(`ls /opt/cuda/bin/nvcc` tells), into a build directory on local disk, with the architectures of the pcs' GPUs:

```bash
src=/ceph/grid/home/atlas/jang/local_llm/llama.cpp
git -C $src fetch --tags origin && git -C $src checkout b13019    # the release to build
archs="75;89"   # the CUDA architectures of the pcs' GPUs, by compute capability: 7.5 is 75, 8.9 is 89
mkdir -p /data0/$USER/llama-build && cd /data0/$USER/llama-build
cmake -S $src -B . -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CUDA_COMPILER=/opt/cuda/bin/nvcc -DGGML_CUDA=ON -DGGML_CUDA_NCCL=OFF \
  -DGGML_NATIVE=OFF -DGGML_AVX=ON -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON -DGGML_BMI2=ON -DGGML_AVX512=OFF \
  -DCMAKE_CUDA_ARCHITECTURES="$archs" -DBUILD_SHARED_LIBS=OFF \
  -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
  -DGGML_CUDA_FA_QUANTS="q4_0-q4_0;q8_0-q8_0;f16-f16;bf16-bf16;q8_0-q4_0"
ninja -j 30 llama-server
```

`GGML_CUDA_FA_QUANTS` names the pairs of key and value cache types whose FlashAttention kernels for generating
are compiled: llama.cpp's four, and q8_0-q4_0, the caches of Qwen3.8-27B. Without its kernel, a
server converts its whole cache to f16 at every token it generates, and says so once in its log: `no
FlashAttention vector kernel compiled for K/V types q8_0-q4_0, converting K and V to f16 instead (slow)`. A model
with other cache types needs its pair added here.

It takes about 5 minutes on 32 threads. The binary is static, apart from the CUDA runtime that every pc has in
`/opt/cuda`. Check that it holds every architecture:

```bash
/opt/cuda/bin/cuobjdump --list-elf bin/llama-server | grep -o "sm_[0-9]*" | sort | uniq -c
```

## Install

Try a new build before you install it, from a folder of its own on ceph. Check it on one pc of each kind of CPU and
GPU, by the pc's ssh name in `hosts`:

```bash
new=/ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable-new
mkdir -p $new && cp bin/llama-server $new/
ssh PC $new/llama-server --list-devices
```

A new llama.cpp can change how a chat template, or the tool calls in it, is read, and the memory a model takes. So
measure every model with it: copy `config.yaml`, set `server.binary` in the copy to the new build, and run
[`f9-ai benchmark --config COPY MODEL ...`](../start/commands.md#f9-ai-benchmark) with the models you use. Each must
say `ok` for its tool calls and take less GPU memory than its `vram_mib`, and should be as fast as with the build in
use. The benchmark runs each model where the GPU is free, so that no server of F9 AI runs next to the one it measures.

Then put it in place with a rename: `cp` onto the binary of a running server fails with "Text file busy", and a
rename leaves that server its binary. The build before is not kept: to go back, build its release again.

```bash
dir=/ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable
cp $new/llama-server $dir/llama-server.new && mv $dir/llama-server.new $dir/llama-server && rm -r $new
```

`server.binary` in `config.yaml` points there.

!!! warning "Servers keep the binary they started with"
    A running server keeps its binary loaded, so a new build reaches a pc only when its server next starts.
    F9 AI takes any process of the configured binary for one of its servers, so install a new build
    under the same path, or stop the running servers first.

## Upgrade

```bash
cd /ceph/grid/home/atlas/jang/local_llm/llama.cpp
git pull
```

then build and install as above, and rerun the [measurements](models.md#measured) of the models you use with
`f9-ai benchmark`: a new llama.cpp can change the memory a model takes, and the `vram_mib` of each model must stay
above it.

## A newer build, for Muse Glimmer 1.5

Muse Glimmer 1.5 runs on llama.cpp **b13502**, which its entries name as their `binary`:
`/ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable-b13502/llama-server`. b13019 serves it too, as fast for one
agent, but with its draft model it takes 0.35 GB more of the GPU: its one slot of 1M ran out of memory on b13019,
and two agents at once wrote 15% slower. The other models stay on b13019 until they are measured on a newer build.

It is built as above, from a worktree of the checkout at the tag, so that the checkout stays at b13019, with the
build number set and the web page of the server taken from the source rather than downloaded:

```bash
git -C $src worktree add --detach /data0/$USER/llama-src-b13502 b13502
cmake -S /data0/$USER/llama-src-b13502 -B /data0/$USER/llama-build-b13502 ... \
  -DLLAMA_BUILD_NUMBER=13502 -DLLAMA_USE_PREBUILT_UI=OFF   # the flags above, then these
```

## Unsloth's build, for Inkling 2

Inkling 2 Mini runs on Unsloth's own release of llama.cpp, such as **b12651-mix-c7059d6**: Unsloth merged the pull
requests of its looped layers, its attention and its DSpark draft model into it, and publishes the merged source with
it; its git branch alone does not have them. Upstream llama.cpp has them now, but reads only files in its own
layout: Unsloth's files of November 21, which the model's entry in `config.yaml` explains, stop b13019 at
`check_tensor_dims: tensor 'blk.24.attn_q.weight' not found`. So `inkling-2-mini` and
`inkling-2-mini-long-context` run on Unsloth's build, which their `binary` in `config.yaml` names. Build it the same
way, from that source, with the web page of the server left out (`-DLLAMA_USE_PREBUILT_UI=OFF`: the build would
fetch it, and fails on a source archive). Unpack each release into a folder of its own: the CUDA part of the build
compiles every `.cu` file in its folders, so a release unpacked over another also builds the files it dropped.

```bash
tag=b12651-mix-c7059d6
url=https://github.com/unslothai/llama.cpp/releases/download/$tag
src=/ceph/grid/home/atlas/jang/local_llm/llama.cpp-unsloth
new=/data0/$USER/llama-src-unsloth-$tag
cd /data0/$USER && curl -LO $url/llama.cpp-source-$tag.tar.gz && curl -LO $url/llama-prebuilt-sha256.json
grep -c "$(sha256sum llama.cpp-source-$tag.tar.gz | cut -d' ' -f1)" llama-prebuilt-sha256.json  # 1 or more
mkdir -p $new && tar xzf llama.cpp-source-$tag.tar.gz -C $new --strip-components=1
mkdir -p /data0/$USER/llama-build-unsloth-$tag && cd /data0/$USER/llama-build-unsloth-$tag
cmake -S $new -B . -G Ninja ...  # the flags of the build above, and -DLLAMA_USE_PREBUILT_UI=OFF
ninja -j 30 llama-server
```

It takes about 8 minutes on 32 threads. Unsloth's releases differ in speed: b12651-mix-c7059d6 generates 1.45
times as fast as b12588-mix-c0c3de8 on a 4090, with the same files and settings. So measure a new one against the
build in use (`bin/llama-server` with the model's `args`), then install it as above, with its source next to it:

```bash
cp bin/llama-server $src/portable/llama-server.new && mv $src/portable/llama-server.new $src/portable/llama-server
rsync -a --delete --exclude /portable $new/ $src/   # the source of the build in use
```

With Unsloth's files in upstream's layout, the model can go back to the build above, by dropping its `binary`, once
they are measured there: on Unsloth's build they took 0.3 GB more and ran out of memory at 30k.

## Download a model

The model files live on ceph in the layout of their Hugging Face repositories, so the source of each is
clear from its path. All current models are public:

```bash
cd /ceph/grid/home/atlas/jang/local_llm
repo=Qwen/Qwen3-Embedding-0.6B-GGUF
file=Qwen3-Embedding-0.6B-Q8_0.gguf
mkdir -p $repo
curl -L -C - -o $repo/$file.part "https://huggingface.co/$repo/resolve/main/$file" && mv $repo/$file.part $repo/$file
```

`-C -` resumes a download that broke off. Then add the model to `config.yaml`, see
[Adding a model](models.md#adding-a-model).
