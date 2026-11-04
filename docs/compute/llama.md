# Building llama.cpp

The local models run in `llama-server` from [llama.cpp](https://github.com/ggml-org/llama.cpp). One build on
ceph serves every pc, so it must run on all their CPUs and GPUs.

## Why a portable build

The pcs differ:

| Pcs | CPU | GPU | CUDA architecture |
|---|---|---|---|
| pc10, pc11 | AMD Ryzen 9 3900X (Zen 2): AVX2, no AVX-512 | RTX 2060 SUPER, 8 GB | `sm_75` (Turing) |
| pc12 to pc18 | AMD Ryzen 9 7900X (Zen 4): AVX-512 | RTX 4090, 24 GB | `sm_89` (Ada) |

A default build (`GGML_NATIVE=ON`) is tuned for the machine that compiles it. Built on pc12, it uses
AVX-512, and on pc10 it dies at once with `Illegal instruction`; its CUDA code covers only the 4090. The
portable build turns the native tuning off, keeps the CPU at AVX2, which every pc has, and compiles the
CUDA kernels for both architectures. The CPU code hardly matters, because every layer of the model runs
on the GPU (`-ngl 99`).

## Build

On any pc with the CUDA toolkit in `/opt/cuda` (pc18 has it), from the llama.cpp checkout on ceph, into a
build directory on local disk:

```bash
src=/ceph/grid/home/atlas/jang/local_llm/llama.cpp
cd /data0/$USER/llama-build
cmake -S $src -B . -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CUDA_COMPILER=/opt/cuda/bin/nvcc -DGGML_CUDA=ON -DGGML_CUDA_NCCL=OFF \
  -DGGML_NATIVE=OFF -DGGML_AVX=ON -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON -DGGML_BMI2=ON -DGGML_AVX512=OFF \
  -DCMAKE_CUDA_ARCHITECTURES="75;89" -DBUILD_SHARED_LIBS=OFF \
  -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF
ninja -j 30 llama-server
```

It takes about 4.5 minutes on pc18's 32 threads. The binary is static, apart from the CUDA runtime that
every pc has in `/opt/cuda`. Check that it holds both architectures:

```bash
/opt/cuda/bin/cuobjdump --list-elf bin/llama-server | grep -o "sm_[0-9]*" | sort | uniq -c
```

## Install

```bash
cp bin/llama-server /ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable/llama-server
```

`server.binary` in `config.yaml` points there. Check it on one pc of each kind before you rely on it:

```bash
ssh f9pc10.ijs.si /ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable/llama-server --list-devices
ssh f9pc13.ijs.si /ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable/llama-server --list-devices
```

!!! warning "Servers keep the binary they started with"
    A running server keeps its binary loaded, so a new build reaches a pc only when its server next starts.
    The swarm takes any process of the configured binary for one of its servers, so install a new build
    under the same path, or stop the running servers first.

## Upgrade

```bash
cd /ceph/grid/home/atlas/jang/local_llm/llama.cpp
git pull
```

then build and install as above, and rerun the [measurements](models.md#measured) of the models you use:
a new llama.cpp can change the memory a model takes, and the `vram_mib` of each model must stay above it.

## Download a model

The model files live on ceph in the layout of their Hugging Face repositories, so the source of each is
clear from its path. All current models are public:

```bash
cd /ceph/grid/home/atlas/jang/local_llm
repo=google/gemma-4-E4B-it-qat-q4_0-gguf
file=gemma-4-E4B_q4_0-it.gguf
mkdir -p $repo
curl -L -C - -o $repo/$file.part "https://huggingface.co/$repo/resolve/main/$file" && mv $repo/$file.part $repo/$file
```

`-C -` resumes a download that broke off. Then add the model to `config.yaml`, see
[Adding a model](models.md#adding-a-model).
