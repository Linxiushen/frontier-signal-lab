"""Run one frozen phase of the ARC-Easy prompt-selection protocol on a local CPU."""
import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
from pathlib import Path
import sys
import time
from urllib.request import urlopen

PROTOCOL = Path(__file__).resolve().parents[1] / "research/protocols/arc-prompt-budget-v1.json"
PIN = "210d026faf9955653af8916fad021475a3f00453"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def write(path, value):
    with path.open("x", encoding="utf8", newline="\n") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def read(path):
    return json.loads(path.read_bytes())


def order(key, indices):
    return sorted(indices, key=lambda i: hashlib.sha256(f"{key}/{i}".encode()).hexdigest())


def verify_source(data, name, expected):
    require(hashlib.sha256(data).hexdigest() == expected, f"evaluator bytes changed: {name}")


def preflight(spec, model, raw, split):
    package = Path(importlib.util.find_spec("lm_eval").origin).parent
    for name, expected in spec["harness_sha256"].items():
        verify_source((package/name).read_bytes(),name,expected)
    scorer = (package/"api/task.py").read_bytes()
    altered = scorer.replace(b"pred_norm = np.argmax(", b"pred_norm = np.argmin(", 1)
    require(altered != scorer, "negative control could not locate normalized predictor")
    try:
        verify_source(altered,"api/task.py",spec["harness_sha256"]["api/task.py"])
    except ValueError as exc:
        write(raw/(split+"-guard.json"), {"mutation":"argmax to argmin", "rejected":True, "message":str(exc),
                                           "mutant_sha256":hashlib.sha256(altered).hexdigest()})
    else:
        raise RuntimeError("altered scorer was accepted")
    for name, expected in spec["model_files"].items():
        require(digest(model/name)==expected,"unexpected local model asset "+name)


def load_panel_data(split, spec, raw):
    import pyarrow.parquet as parquet

    file = raw/(split+".parquet")
    url = f"https://huggingface.co/datasets/allenai/ai2_arc/resolve/{PIN}/ARC-Easy/{split}-00000-of-00001.parquet"
    with urlopen(url, timeout=30) as response:
        contents = response.read(1_000_001)
    require(len(contents)<=1_000_000, "data asset exceeds bound")
    with file.open("xb") as stream:
        stream.write(contents)
    require(digest(file) == spec["dataset_files"][split]["sha256"],"unexpected split digest")
    table = parquet.read_table(file)
    require(table.num_rows == spec["dataset_files"][split]["rows"],"unexpected number of documents")
    indices = order(split,range(table.num_rows))
    width = spec["rows_per_seed"][split]
    panels = {}
    for i,seed in enumerate(spec["seeds"]):
        ids = indices[i*width:(i+1)*width]
        panels[seed] = list(zip(ids,table.take(ids).to_pylist(),strict=True))
    return panels


def evaluate_panel(model, rows, split, seed, candidate, spec):
    from datasets import Dataset, DatasetDict
    from lm_eval import evaluator
    from lm_eval.api.task import ConfigurableTask

    class PanelTask(ConfigurableTask):
        def download(self, dataset_kwargs=None, **kwargs):
            self.dataset = DatasetDict(test=Dataset.from_list([doc for _,doc in rows]))

    name = f"arc_{split}_{seed}_{candidate}"
    start = time.perf_counter()
    task = PanelTask(config={
        "task":name, "dataset_path":"allenai/ai2_arc","dataset_name":"ARC-Easy",
        "output_type":"multiple_choice","test_split":"test","num_fewshot":0,
        "doc_to_text":spec["templates"][candidate], "doc_to_choice":"{{choices.text}}",
        "doc_to_target":"{{choices.label.index(answerKey)}}",
        "metric_list":[{"metric":metric,"aggregation":"mean","higher_is_better":True} for metric in ("acc","acc_norm")],
    })
    task.set_fewshot_seed(seed)
    lengths={}
    for _,doc in rows:
        context=task.doc_to_text(doc)
        choices=task.doc_to_choice(doc)
        require(1<len(choices)<=spec["resources"]["max_options_per_doc"],"choice count outside envelope")
        lengths[doc["id"]]=[len(model.tok_encode(context + " " + choice)) for choice in choices]
        require(max(lengths[doc["id"]])<=spec["resources"]["max_length"],"truncated pair")
    out=evaluator.evaluate(model,{"tasks":{name:task}},bootstrap_iters=0,log_samples=True)
    samples=[]
    for item,(index,doc) in zip(out["samples"][name],rows,strict=True):
        require(item["doc"]["id"]==doc["id"],"sample identity drift")
        context=task.doc_to_text(doc)
        choices=doc["choices"]["text"]
        require([list(pair) for pair in item["arguments"]]==[[context," "+c] for c in choices],"native request changed")
        samples.append(dict(index=index,id=doc["id"],question=doc["question"],choices=choices,
                            gold=doc["choices"]["label"].index(doc["answerKey"]),context=context,
                            lls=[float(response[0]) for response in item["filtered_resps"]],
                            acc=float(item["acc"]),acc_norm=float(item["acc_norm"]),token_lengths=lengths[doc["id"]]))
    metrics=out["results"][name]
    return dict(seed=seed,split=split,candidate=candidate,samples=samples,options=sum(len(x["choices"]) for x in samples),
                accuracy=metrics["acc_norm,none"],accuracy_raw=metrics["acc,none"],elapsed_s=time.perf_counter()-start)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("split",choices=("validation","test"))
    parser.add_argument("model",type=Path)
    parser.add_argument("raw",type=Path)
    args=parser.parse_args()
    raw,split=args.raw,args.split
    spec=read(PROTOCOL)
    require(not list(raw.glob(f"{split}-*.json")) and not (raw/f"{split}.parquet").exists(),"phase already started")
    preflight(spec,args.model,raw,split)
    if split=="test":
        seal=read(raw/"selection.json")
        require(seal["protocol_sha256"]==digest(PROTOCOL) and seal["runner_sha256"]==digest(Path(__file__)),
                "protocol or runner changed after selection")
        require(all(digest(raw/n)==h for n,h in seal["validation_files"].items()),"development seal mismatch")
        write(raw/"terminal-open.json", dict(selection_sha256=digest(raw/"selection.json"),
              validation_files=seal["validation_files"],test_sha256=spec["dataset_files"]["test"]["sha256"],time_ns=time.time_ns()))
    panels=load_panel_data(split,spec,raw)
    all_docs=[doc for panel in panels.values() for _,doc in panel]
    if split=="test":
        for seed in spec["seeds"]:
            all_docs.extend(read(raw/f"validation-{seed}-0.json")["samples"])
    require(len({d["id"] for d in all_docs})==len(all_docs),"duplicate selected ID")
    require(len({d["question"].strip() for d in all_docs})==len(all_docs),"duplicate selected question")
    import torch
    from lm_eval.models.huggingface import HFLM
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    model=HFLM(pretrained=str(args.model.resolve()),backend="causal",device="cpu",dtype="float32",batch_size=4,
               max_length=1024,trust_remote_code=False)
    write(raw/(split+"-env.json"),dict(python=sys.version,versions={n:importlib.metadata.version(n) for n in
          ("lm_eval","transformers","torch","datasets","accelerate","numpy","pyarrow")},device=str(model.device)))
    winners={}
    files={}
    for seed,panel in panels.items():
        menu=[0,*order(seed,range(1,8))]
        candidates=menu if split=="validation" else list(dict.fromkeys(seal["winners"][str(seed)].values()))
        scores={}
        for c in candidates:
            result=evaluate_panel(model,panel,split,seed,c,spec)
            file=raw/f"{split}-{seed}-{c}.json"
            write(file,result)
            files[file.name]=digest(file)
            scores[c]=result["accuracy"]
        if split=="validation":
            winners[str(seed)]={str(b):max(menu[:b],key=scores.__getitem__) for b in spec["budgets"]}
    if split=="validation":
        write(raw/"selection.json",dict(winners=winners,validation_files=files,protocol_sha256=digest(PROTOCOL),
              runner_sha256=digest(Path(__file__)),time_ns=time.time_ns()))


if __name__=="__main__":
    main()
