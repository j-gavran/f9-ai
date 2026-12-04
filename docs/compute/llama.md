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

The build is llama.cpp release **b12189** (November 2026), from its checkout on ceph,
`/ceph/grid/home/atlas/jang/local_llm/llama.cpp`, at that tag. A new model can need a newer llama.cpp: NVIDIA's
24 GB build of Nemotron 3.5 Bolt keeps a number of experts for each layer, which the build before, b10455,
could not read (`key nemotron_h_moe.expert_used_count has wrong type arr but expected type u32`).

To build another release, move the checkout to its tag, then build on a pc with the CUDA toolkit in `/opt/cuda`
(`ls /opt/cuda/bin/nvcc` tells), into a build directory on local disk, with the architectures of the pcs' GPUs:

```bash
src=/ceph/grid/home/atlas/jang/local_llm/llama.cpp
git -C $src fetch --tags origin && git -C $src checkout b12189    # the release to build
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

It takes about 3.5 minutes on 32 threads. The binary is static, apart from the CUDA runtime that every pc has in
`/opt/cuda`. Check that it holds every architecture:

```bash
/opt/cuda/bin/cuobjdump --list-elf bin/llama-server | grep -o "sm_[0-9]*" | sort | uniq -c
```

## Install

Keep the build before, to go back to, and put the new one in place with a rename: `cp` onto the binary of a
running server fails with "Text file busy", and a rename leaves that server its binary.

```bash
dir=/ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable
cp $dir/llama-server $dir/llama-server.b10455     # the build before, by its release
cp bin/llama-server $dir/llama-server.new && mv $dir/llama-server.new $dir/llama-server
```

`server.binary` in `config.yaml` points there. A new llama.cpp can change how a chat template, or the tool calls
in it, is read, so run a small task on every model before you rely on it, each on a pc of its own
(`f9-ai run --model NAME --host PC "..."`), and read the memory each takes in `f9-ai check`. Check it on one pc
of each kind of CPU and GPU before you rely on it, by the pc's ssh name in `hosts`:

```bash
ssh PC /ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable/llama-server --list-devices
```

!!! warning "Servers keep the binary they started with"
    A running server keeps its binary loaded, so a new build reaches a pc only when its server next starts.
    F9 AI takes any process of the configured binary for one of its servers, so install a new build
    under the same path, or stop the running servers first.

## Upgrade

```bash
cd /ceph/grid/home/atlas/jang/local_llm/llama.cpp
git pull
```

then build and install as above, and rerun the [measurements](models.md#measured) of the models you use:
a new llama.cpp can change the memory a model takes, and the `vram_mib` of each model must stay above it.

## A newer build, for Qwen4

Qwen4-35B-A3B needs a llama.cpp newer than b12189: its architecture, `qwen4exp`, with its engram, a table of 11
GB that it looks n-grams of the text up in, and its MTP head. It runs on release **b12977** (December 2026), in
`llama.cpp/portable-b12977/llama-server`, which its `binary` in `config.yaml` names; the other models keep b12189
until each is measured on the newer build. Build it as above, with the same flags, from a worktree of the checkout
on ceph at that tag, so that the checkout itself stays at the build in use:

```bash
src=/ceph/grid/home/atlas/jang/local_llm/llama.cpp
git -C $src fetch --tags origin && git -C $src worktree add /data0/$USER/llama-src-b12977 b12977
mkdir -p /data0/$USER/llama-build-b12977 && cd /data0/$USER/llama-build-b12977
cmake -S /data0/$USER/llama-src-b12977 -B . -G Ninja ...   # the flags of the build above
ninja -j 30 llama-server
mkdir -p $src/portable-b12977 && cp bin/llama-server $src/portable-b12977/
```

## Unsloth's build, for Inkling 2

Inkling 2 Mini needs code that upstream llama.cpp does not have yet: its looped layers, its attention and its
DSpark draft model. Unsloth merges those pull requests into a release of its own, such as **b12651-mix-c7059d6**,
and publishes the merged source with it; its git branch alone does not have them. So `inkling-2-mini` and
`inkling-2-mini_long_context` run on its own build, which their `binary` in `config.yaml` names. Build it the same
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
build in use (`bin/llama-server` with the model's `args`), then install it as above, keeping the build before,
with its source next to it:

```bash
cp $src/portable/llama-server $src/portable/llama-server.b12588-mix-c0c3de8   # the build before, by its release
cp bin/llama-server $src/portable/llama-server.new && mv $src/portable/llama-server.new $src/portable/llama-server
rsync -a --delete --exclude /portable $new/ $src/   # the source of the build in use
```

Once upstream llama.cpp has what Inkling 2 needs, the model can go back to the build above, by dropping its
`binary`.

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
