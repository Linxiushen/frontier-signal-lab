"""Train and score a depth mixer on the native GPT-NeoX residual stream."""
import argparse
from collections import deque
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import sys
import time
import zipfile


PROTOCOL = Path(__file__).resolve().parents[1] / "research/protocols/pythia-depth-bank-v1.json"
BLOCK = 65


def load(path):
    return json.loads(Path(path).read_bytes())


def save(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def documents(archive, model, final):
    from tokenizers import Tokenizer
    tokenizer = Tokenizer.from_file(str(model / "tokenizer.json"))
    with zipfile.ZipFile(archive) as z:
        for name in sorted(z.namelist()):
            match = re.fullmatch(r"inaugural/(\d{4})-[^/]+\.txt", name)
            if not match:
                continue
            year = int(match[1])
            if (final and not 2001 <= year <= 2025) or (not final and year > 1997):
                continue
            raw = z.read(name)
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
            tokens = tokenizer.encode(text, add_special_tokens=False).ids
            blocks = [tokens[i:i + BLOCK] for i in range(0, len(tokens) - BLOCK + 1, BLOCK)]
            yield year, blocks[:8] if final else blocks


def configure(seed):
    import torch
    torch.manual_seed(seed)
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    torch.use_deterministic_algorithms(True)


def make_model(path, mode):
    import torch
    from torch import nn
    from transformers import GPTNeoXForCausalLM

    model = GPTNeoXForCausalLM.from_pretrained(str(path), dtype=torch.float32, local_files_only=True,
                                               attn_implementation="eager")
    model.config.use_cache = False
    if mode == "dense":
        return model
    if mode not in ("full", "last2"):
        raise ValueError(mode)
    layers = model.gpt_neox.layers
    width = model.config.hidden_size

    class DepthMixer(nn.Module):
        def __init__(self):
            super().__init__()
            self.query = nn.Parameter(torch.zeros(len(layers) - 1, width))
            self.gate = nn.Parameter(torch.zeros(len(layers) - 1))
            self.history = deque(maxlen=2 if mode == "last2" else len(layers))
            self.forward_ns = 0

        def hook(self, index):
            def mix(layer, args):
                start = time.perf_counter_ns()
                if index == 0:
                    self.history.clear()
                hidden = args[0]
                self.history.append(hidden)
                if index:
                    candidates = torch.stack(tuple(self.history))
                    normalized = nn.functional.rms_norm(candidates, (width,), eps=1e-6)
                    logits = (normalized * self.query[index-1]).sum(dim=-1) / math.sqrt(width)
                    mixed = (logits.softmax(dim=0).unsqueeze(-1) * candidates).sum(dim=0)
                    hidden = hidden + self.gate[index-1].tanh() * (mixed-hidden)
                if index == len(layers)-1:
                    self.history.clear()
                self.forward_ns += time.perf_counter_ns() - start
                return (hidden, *args[1:])
            return mix

    mixer = DepthMixer()
    model.add_module("residual_depth_mixer", mixer)
    for i, layer in enumerate(layers):
        layer.register_forward_pre_hook(mixer.hook(i))
    return model


def train(model_dir, root, case):
    import torch
    import transformers
    from activation_cost_probe import memory_info
    seed_text, budget, mode = case.split("-")
    seed = int(seed_text)
    spec = load(PROTOCOL)["schedule"]
    configure(seed)
    out = root / case
    rng = random.Random(seed)
    start = time.perf_counter()
    blocks = load(root / "train.json")
    model = make_model(model_dir, mode)
    model.train()
    optimizer = torch.optim.AdamW(model.parameters(), lr=spec["learning_rate"], weight_decay=0, foreach=False)
    if optimizer.state:
        raise RuntimeError("Expected empty optimizer state")
    mixer = getattr(model, "residual_depth_mixer", None)
    rows = []
    loop_start = time.perf_counter()
    while True:
        a = time.perf_counter()
        ids = [rng.randrange(len(blocks)) for _ in range(spec["batch"])]
        batch = torch.tensor([blocks[i] for i in ids], dtype=torch.long)
        b = time.perf_counter()
        optimizer.zero_grad(set_to_none=True)
        before_mix = mixer.forward_ns if mixer is not None else 0
        c = time.perf_counter()
        loss = model(input_ids=batch, labels=batch, use_cache=False).loss
        d = time.perf_counter()
        loss.backward()
        e = time.perf_counter()
        optimizer.step()
        f = time.perf_counter()
        nll = loss.detach().item()
        if not math.isfinite(nll):
            raise ValueError("non-finite training loss")
        del batch, loss
        obs_start = time.perf_counter()
        memory = memory_info()
        if memory["peak_bytes"] > 2.25 * 1024**3:
            raise MemoryError("native process exceeded memory budget")
        elapsed = time.perf_counter()
        rows.append(dict(index=len(rows), block_ids=ids, loss=nll, step_s=elapsed-a, elapsed_s=elapsed-loop_start,
                         data_s=b-a, zero_grad_s=c-b, forward_s=d-c, backward_s=e-d, optimizer_s=f-e,
                         mixer_s=(mixer.forward_ns-before_mix)/1e9 if mixer is not None else 0.0,
                         observer_s=elapsed-obs_start, rss_bytes=memory["resident_bytes"]))
        if budget=="token" and len(rows)==spec["token_steps"] or budget=="time" and elapsed-loop_start>=spec["time_loop_seconds"]:
            break
    loop_s = rows[-1]["elapsed_s"]
    if budget == "time" and not 10 <= loop_s <= 15:
        raise TimeoutError(f"time comparison outside preregistered window: {loop_s}")
    training_end = time.perf_counter()
    gate = mixer.gate.detach().abs().max().item() if mixer is not None else 0.
    query = mixer.query.detach().abs().max().item() if mixer is not None else 0.
    torch.save({"case": case, "model": model.state_dict(), "optimizer": optimizer.state_dict(),
                "torch_rng": torch.get_rng_state(), "batch_rng": rng.getstate()}, out / "ckpt.pt")
    after_save = time.perf_counter()
    memory = memory_info()
    save(out / "train.json", dict(case=case, mode=mode, seed=seed, pid=os.getpid(), steps=rows,
         train_blocks=len(blocks), loop_s=loop_s, load_and_setup_s=loop_start-start,
         checkpoint_save_s=after_save-training_end, peak_bytes=memory["peak_bytes"], memory_backend=memory["backend"],
         query_max_abs=query, gate_max_abs=gate, mixer_parameters=sum(p.numel() for p in mixer.parameters()) if mixer is not None else 0,
         model_parameters=sum(p.numel() for p in model.parameters()), torch_version=torch.__version__,
         transformers_version=transformers.__version__, threads=torch.get_num_threads(), interop_threads=torch.get_num_interop_threads()))


def final(model_dir, root, archive):
    import torch
    from activation_cost_probe import memory_info
    configure(1701)
    seal = load(root / "training-seal.json")
    order = load(PROTOCOL)["schedule"]["order"]
    if set(seal["checkpoints"]) != set(order):
        raise RuntimeError("all twelve endpoints must be sealed before opening final data")
    opened = time.time_ns()
    held = list(documents(archive, model_dir, final=True))
    if [y for y,_ in held] != list(range(2001,2026,4)) or not all(b for _,b in held):
        raise ValueError("incomplete final document inventory")
    endpoints = {}
    with torch.inference_mode():
        for case in ["initial", *order]:
            mode = "dense" if case=="initial" else case.split("-")[2]
            model = make_model(model_dir, mode).eval()
            checkpoint = model_dir / "model.safetensors" if case=="initial" else root / case / "ckpt.pt"
            sha = digest(checkpoint)
            if case != "initial":
                if sha != seal["checkpoints"][case]:
                    raise ValueError("checkpoint changed after sealing")
                snapshot = torch.load(checkpoint, map_location="cpu", weights_only=True)
                if snapshot["case"] != case or not snapshot["optimizer"]["state"]:
                    raise ValueError("incomplete endpoint")
                model.load_state_dict(snapshot["model"], strict=True)
                del snapshot
            docs = []
            for year, blocks in held:
                total = targets = 0
                for i in range(0,len(blocks),2):
                    batch = torch.tensor(blocks[i:i+2],dtype=torch.long)
                    count = batch.shape[0] * (batch.shape[1]-1)
                    nll = model(input_ids=batch, labels=batch, use_cache=False).loss.item()
                    if not math.isfinite(nll):
                        raise ValueError("non-finite final loss")
                    total += nll*count
                    targets += count
                docs.append(dict(year=year, targets=targets, nll_sum=total))
            count = sum(d["targets"] for d in docs)
            endpoints[case] = dict(documents=docs, targets=count, nll=sum(d["nll_sum"] for d in docs)/count,
                                   checkpoint_sha256=sha)
            del model
            import gc
            gc.collect()
    save(root / "final.json",dict(endpoints=endpoints,holdout_open_ns=opened,peak_bytes=memory_info()["peak_bytes"],
                                  pid=os.getpid(),sha256_corpus=digest(archive)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("prepare","train","final"))
    parser.add_argument("model",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("argument")
    a = parser.parse_args()
    # Workers report their own PID. On Windows the venv launcher can have another PID.
    marker = a.output / ("prepare-pid.txt" if a.role=="prepare" else "final-pid.txt" if a.role=="final" else a.argument+"/pid.txt")
    marker.write_text(str(os.getpid()),encoding="ascii")
    if a.role == "train":
        train(a.model,a.output,a.argument)
    elif a.role == "prepare":
        train_docs = list(documents(Path(a.argument),a.model,final=False))
        save(a.output/"train.json",[b for _,blocks in train_docs for b in blocks])
        save(a.output/"train-documents.json",[{ "year":y,"blocks":len(bs)} for y,bs in train_docs])
    else:
        final(a.model,a.output,Path(a.argument))


if __name__ == "__main__":
    main()
