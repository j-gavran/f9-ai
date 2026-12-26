# Models on Strata

[Strata](https://github.com/Niko1221/Strata) runs mixture-of-experts models that are larger than the GPU: it keeps the
experts used most on the GPU, others in RAM and, when they do not fit there either, reads the rest from disk. A model
that runs on it has a name ending in `-strata`. For agents nothing else differs: Strata's server answers at the same
addresses as llama.cpp's, and F9 AI starts, watches and stops it as any other server.

## How it fits in

Strata has an engine, a program of its own, for each family of models, and one server in Python in front of them all. A
model of Strata is an entry of `config.yaml` whose `binary` is F9 AI's launcher, `f9_ai/compute/strata_server.py`. The
launcher takes llama.cpp's options for the name, address, context and slots, writes the server's run config in
F9 AI's folder on the pc, and becomes the server:

| Option | Meaning |
|---|---|
| `--engine` | the program of the model's engine; the entry names it as its `gpu_process` too, since it is what runs on the GPU |
| `--alias`, `--host`, `--port`, `-c`, `--parallel` | as llama.cpp's |
| `--tokenizer` | the folder with the model's tokenizer and chat template |
| `--env` | a variable for the server and the engine, `NAME=VALUE`; may be repeated |
| `--` | what follows goes to the engine, with the model's file, since each engine names its options its own way; `{context}` in it becomes the context |

The server's log is `server-PORT.log` in F9 AI's folder on the pc, as for every model, and the engine's own is
`strata-PORT.log` next to it.

Strata's models run only on the pcs with 64 GB of RAM that let a user take most of it, so not on pc13, which gives each
user 25 GB: a server that needs more hangs there as it loads. Each entry says with `ram_mib` how much its server needs.

NemoChonk's engine takes RAM in two parts. It pins `--ram-gib` of experts, those that are not on the GPU first, and
then fills the RAM that is free with more of them, down to `NCX_RAM_KEEP_GIB`. The entries set that to 14, so that the
server stays clear of the `min_ram_available_mib` at which F9 AI stops it for the pc's owner. The context lies on the
GPU and grows as it fills, to 5 GB at 500k, and moves as many experts to RAM. So an entry of 512k pins more: with too
little, the engine reads experts from ceph again and again.

The contexts are 256 tokens short of 256k and 512k. From 262,144 tokens on, and again from 524,288, the engine searches
the context in smaller steps, whatever is in it, and reads prompts slower: 4,600 tok/s instead of 6,100 at 240k, and
1,200 instead of 3,000 at 500k.

## NemoChonk

Mistral's NemoChonk-Nano-95B-A7B-Preview has 95B parameters, far more than a GPU of 24 GB holds. But each of its 28
MoE layers has 512 experts, of which 10 work on a token: 6.7B parameters, so most of the model sits idle at any one
token. Strata has two packs of it, and each has an entry with 256k and one with 512k:

| Pack | Size | Its next word is the original model's | Writes |
|---|---|---|---|
| Compact | 38.2 GB | 94.6% of the time | 161 to 182 tok/s |
| Ultra | 50.7 GB | 98.3% | 95 to 112 tok/s |

The agreement is from the packs' model card. Until December 2026 the model ran on llama.cpp, in Unsloth's UD-Q4_K_XL of
53.4 GB, with the experts of 23 layers in RAM. There it wrote 64 to 75 tok/s, and took 17 minutes to load from ceph
instead of six to eight.

The model decides with its first token whether to think, and the longer its context, the more often it answers without,
and wrongly. So the entries set `STRATA_NEMOCHONK_THINK_FIRST=1`, a switch of [our fork](#the-installation): Strata's
server then ends each prompt in `[THINK]`, unless thinking is off. Asked ten times in each of three wordings for three
codes hidden in its context, it gave all three:

| Context | Pack | Left to itself | Made to think |
|---|---|---|---|
| 240k | Compact | 24 of 30 | 30 of 30 |
| 240k | Ultra | 28 of 30 | 29 of 30 |
| 500k | Compact | 14 of 30 | 28 of 30 |
| 500k | Ultra | 20 of 30 | 23 of 30 |

At 125k it was right every time either way. A miss at 500k mostly names one of the codes, and takes numbers of the text
for the others: for work that needs all of so long a context, have the agent write down what it finds as it reads.

## The installation

It is on ceph, in `/ceph/grid/home/atlas/jang/local_llm/strata`, a git checkout of the branch `nemochonk-fixes` of
[our fork](https://github.com/j-gavran/Strata): version 0.2.44 with two changes for NemoChonk. `git log` there says
which version runs. Of the source it holds only what the server needs, and next to it, outside git, what is built:

- `engines/`: the engines, with the CUDA and C++ libraries they load
- `terminal/`: Strata's server
- `venv/`: the Python that runs the server, with the packages it pins

The engines are built from source for the 4090s, on a pc with the CUDA toolkit in `/opt/cuda`, on local disk:

```bash
git clone --depth 3 --branch nemochonk-fixes https://github.com/j-gavran/Strata.git /data0/$USER/strata-src
cmake -S /data0/$USER/strata-src/engine/src/nemochonk -B /data0/$USER/strata-nemochonk -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=89 -DCMAKE_CXX_FLAGS="-march=x86-64-v2" \
  -DCMAKE_EXE_LINKER_FLAGS="-static-libstdc++ -static-libgcc"
cmake --build /data0/$USER/strata-nemochonk -j 12 --target ncx
```

The program it makes, `ncx`, goes to `engines/` as `strata-nemochonk`, the name by which Strata's server knows it.

The engine of another family is built the same way from its folder in `engine/src`. The changes of the fork:

- **The engine reads the pack's experts without read-ahead.** Strata opens NemoChonk's pack for reading from end to end,
  but reads its experts in order of use, so that from ceph four fifths of what arrived was read ahead in vain. Told so,
  the system reads them about three times as fast.
- **`STRATA_NEMOCHONK_THINK_FIRST=1` makes the server open [NemoChonk's thinking](#nemochonk)**. Without it the server
  works as Strata's own.

A new version of Strata is merged into the fork's branch, and goes into a folder of its own next to this one, where it
is tried with a copy of `config.yaml` that points there. Then `git pull` and the new engines bring this one up to it.

## Adding a model

1. See in Strata's own list whether it runs the model, and in which files: an engine reads its own packs, or the GGUF
   files it names.
2. Build the engine of its family, unless `engines/` has it, and copy it there.
3. Put the model's files on ceph, with its tokenizer.
4. Add an entry under `models` in `config.yaml`, as those there: the launcher as `binary`, the engine as `--engine` and
   `gpu_process`, `ram_mib`, and a name ending in the context of an agent and `-strata`.
5. Measure it with [`f9-ai benchmark NAME`](../start/commands.md#f9-ai-benchmark), as every model.
