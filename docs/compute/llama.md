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

Every model but those [on Strata](strata.md) runs on one build of llama.cpp's `master`, at commit **e87e6459**
(build 13761, 28 December 2026), not on a release: F9 AI follows master, and moves to its newest commit when its
maintainers decide to. A new model can need a newer llama.cpp: Qwen4-35B-A3B's architecture, `qwen4exp`, came in
b12977, NVIDIA's 24 GB build of Nemotron 3.5 Bolt keeps a number of experts for each layer, which b10455 could not read
(`key nemotron_h_moe.expert_used_count has wrong type arr but expected type u32`), and Muse Glimmer 1.5's one slot
of 1M ran out of memory on b13019, as its draft model took 0.35 GB more there.

The checkout on ceph fetches from [our fork](https://github.com/j-gavran/llama.cpp) as `origin`, whose master has no
changes of ours, and from llama.cpp itself as `upstream`. GitHub moves the fork's master to llama.cpp's newest commit
with **Sync fork** on its page, so press it before an update.

Build a commit of master from a worktree of the checkout on ceph, `/ceph/grid/home/atlas/jang/local_llm/llama.cpp`,
on a pc with the CUDA toolkit in `/opt/cuda` (`ls /opt/cuda/bin/nvcc` tells), on local disk, with the
architectures of the pcs' GPUs:

```bash
src=/ceph/grid/home/atlas/jang/local_llm/llama.cpp
git -C $src fetch origin master
rev=$(git -C $src rev-parse --short=8 FETCH_HEAD)   # master's newest commit, the one to build
archs="75;89"   # the CUDA architectures of the pcs' GPUs, by compute capability: 7.5 is 75, 8.9 is 89
git -C $src worktree add --detach /data0/$USER/llama-src-$rev $rev
cmake -S /data0/$USER/llama-src-$rev -B /data0/$USER/llama-build-$rev -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CUDA_COMPILER=/opt/cuda/bin/nvcc -DGGML_CUDA=ON -DGGML_CUDA_NCCL=OFF \
  -DGGML_NATIVE=OFF -DGGML_AVX=ON -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON -DGGML_BMI2=ON -DGGML_AVX512=OFF \
  -DCMAKE_CUDA_ARCHITECTURES="$archs" -DBUILD_SHARED_LIBS=OFF \
  -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
  -DGGML_CUDA_FA_QUANTS="q4_0-q4_0;q8_0-q8_0;f16-f16;bf16-bf16;f8_e4m3-f8_e4m3;q8_0-q4_0" \
  -DLLAMA_BUILD_NUMBER=$(git -C $src rev-list --count $rev) -DLLAMA_USE_PREBUILT_UI=OFF
ninja -C /data0/$USER/llama-build-$rev -j 30 llama-server
```

`GGML_CUDA_FA_QUANTS` names the pairs of key and value cache types whose FlashAttention kernels for generating
are compiled: llama.cpp's five, and q8_0-q4_0, the caches of Qwen3.8-27B, Qwen4-35B-A3B and Muse Glimmer 1.5. Without
its kernel, a server converts its whole cache to f16 at every token it generates, and says so once in its log: `no
FlashAttention vector kernel compiled for K/V types q8_0-q4_0, converting K and V to f16 instead (slow)`. A model
with other cache types needs its pair added here. `LLAMA_BUILD_NUMBER` is the number `llama-server --version` shows,
the count of master's commits up to the one built, as llama.cpp numbers its releases, and
`LLAMA_USE_PREBUILT_UI=OFF` takes the server's web page from the source instead of downloading it.

It takes about 5 minutes on 32 threads. The binary is static, apart from the CUDA runtime that every pc has in
`/opt/cuda`. Check that it holds every architecture:

```bash
/opt/cuda/bin/cuobjdump --list-elf /data0/$USER/llama-build-$rev/bin/llama-server | grep -o "sm_[0-9]*" | sort | uniq -c
```

Once it is installed, remove the worktree: `git -C $src worktree remove /data0/$USER/llama-src-$rev`.

## Install

Try a new build before you install it, from a folder of its own on ceph. Check it on one pc of each kind of CPU and
GPU, by the pc's ssh name in `hosts`:

```bash
new=/ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable-new
mkdir -p $new && cp /data0/$USER/llama-build-$rev/bin/llama-server $new/
ssh PC $new/llama-server --list-devices
```

A new llama.cpp can change how a chat template, or the tool calls in it, is read, and the memory a model takes. So
measure every model with it: copy `config.yaml`, set `server.binary` in the copy to the new build, and run
[`f9-ai benchmark --config COPY MODEL ...`](../start/commands.md#f9-ai-benchmark) with every chat model. Each must
say `ok` for its tool calls and take less GPU memory than its `vram_mib`, and should be as fast as its
[measurements](models.md#measured). The benchmark runs each model where the GPU is free, so that no server of F9 AI
runs next to the one it measures. The models that no agent runs on, such as the embedding model, give the same
answers on a good build: compare a few of theirs with the build in use's.

Then put it in place with a rename: `cp` onto the binary of a running server fails with "Text file busy", and a
rename leaves that server its binary. The build before is not kept: to go back, build its commit again.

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

When F9 AI's maintainers decide to move, build master's newest commit, which
`git ls-remote https://github.com/ggml-org/llama.cpp refs/heads/master` names, once our fork is synced to it, and
install it as above. One build
serves every model: a model that needs a newer llama.cpp moves them all to it, so that only one build is ever kept.

## Inkling 2 Mini's files

Unsloth's repository of Inkling 2 Mini keeps two layouts of the same weights. Its files of November 23, at its top
level, are in upstream llama.cpp's layout, and these are the ones the model runs with. Its files of November 21, in
`Old_Support/` and as `dspark-Inkling-2-Mini-Q8_0_Old.gguf`, deleted from ceph on 19 December, are in the layout of
Unsloth's own release of llama.cpp, b12651-mix-c7059d6, which alone reads them: upstream llama.cpp stops at
`check_tensor_dims: tensor 'blk.24.attn_q.weight' not found`. On b13512, the files of November 23 take 0.6 to 2.3 GB
less of the GPU than those of November 21 took on Unsloth's build, and write 1.2 to 1.35 times as fast.

## Download a model

The model files live on ceph in the layout of their Hugging Face repositories, so the source of each is
clear from its path. All current models are public:

```bash
cd /ceph/grid/home/atlas/jang/local_llm
repo=Qwen/Qwen3-Embedding-4B-GGUF
file=Qwen3-Embedding-4B-Q5_K_M.gguf
mkdir -p $repo
curl -L -C - -o $repo/$file.part "https://huggingface.co/$repo/resolve/main/$file" && mv $repo/$file.part $repo/$file
```

`-C -` resumes a download that broke off. Then add the model to `config.yaml`, see
[Adding a model](models.md#adding-a-model).
