"""Run the frozen Pythia CPU study in fresh, bounded processes; refuse an existing output."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import psutil

from pythia_depth_bank import PROTOCOL, digest, load, save


CAP = 2_415_919_104
FREE_FLOOR = 1024 ** 3
WORKER = Path(__file__).with_name("pythia_depth_bank.py").resolve()


def supervise(python, model, root, role, argument, deadline):
    folder = root / argument if role=="train" else root
    prefix = "" if role=="train" else role+"-"
    env = {**os.environ,"TRANSFORMERS_OFFLINE":"1","HF_HUB_OFFLINE":"1","HF_HUB_DISABLE_TELEMETRY":"1",
           "PYTHONDONTWRITEBYTECODE":"1","OMP_NUM_THREADS":"2","MKL_NUM_THREADS":"2",
           "OPENBLAS_NUM_THREADS":"2","TOKENIZERS_PARALLELISM":"false","CUDA_VISIBLE_DEVICES":""}
    env.pop("PYTHONPATH",None)
    command = [str(python),"-B",str(WORKER),role,str(model),str(root),str(argument)]
    samples = []
    observer_ns = 0
    started = time.perf_counter()
    with (folder / (prefix+"worker.log")).open("xb") as log:
        proc = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        leader = psutil.Process(proc.pid)
        try:
            while proc.poll() is None:
                obs = time.perf_counter_ns()
                usage = {}
                try:
                    live = [leader,*leader.children(recursive=True)]
                except psutil.NoSuchProcess:
                    live = []
                for p in live:
                    try:
                        usage[p.pid] = p.memory_info().rss
                    except psutil.NoSuchProcess:
                        pass
                age = time.perf_counter()-started
                samples.append({"s":age,"rss":usage})
                if sum(usage.values())>CAP or shutil.disk_usage(root).free<FREE_FLOOR:
                    raise RuntimeError("resource limit reached")
                if time.perf_counter()>deadline or age>(360 if role=="final" else 180):
                    raise TimeoutError("worker or suite time limit reached")
                observer_ns += time.perf_counter_ns()-obs
                time.sleep(0.05)
            if proc.returncode:
                raise RuntimeError(f"{role}/{argument} exited {proc.returncode}; see {log.name}")
        finally:
            if proc.poll() is None:
                for child in reversed(leader.children(recursive=True)):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
                proc.kill()
                proc.wait(timeout=5)
            wall_s = time.perf_counter()-started
            save(folder/(prefix+"rss.json"),samples)
    actual = int((folder/(prefix+"pid.txt")).read_text())
    if role!="prepare" and actual not in {pid for sample in samples for pid in sample["rss"]}:
        raise RuntimeError("native worker PID missing from observer samples")
    return {"actual_pid":actual,"launcher_pid":proc.pid,"wall_s":wall_s,
            "tree_peak_rss":max(sum(sample["rss"].values()) for sample in samples),
            "samples":len(samples),"parent_observer_s":observer_ns/1e9}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("worker_python",type=Path)
    parser.add_argument("model",type=Path)
    parser.add_argument("archive",type=Path)
    parser.add_argument("output",type=Path)
    a=parser.parse_args()
    root=a.output.resolve()
    model=a.model.resolve()
    archive=a.archive.resolve()
    python=a.worker_python.resolve()
    start=time.perf_counter()
    deadline=start+1800
    spec=load(PROTOCOL)
    root.mkdir(parents=True,exist_ok=False)
    try:
        files={"weights":model/"model.safetensors","config":model/"config.json",
               "tokenizer":model/"tokenizer.json","corpus":archive}
        hashes={key:digest(path) for key,path in files.items()}
        expected={k:spec["model"][k+"_sha256"] for k in ("weights","config","tokenizer")}
        expected["corpus"]=spec["source"]["sha256"]
        if hashes!=expected:
            raise ValueError("asset hash mismatch")
        order=spec["schedule"]["order"]
        prep=supervise(python,model,root,"prepare",archive,deadline)
        save(root/"prepare-job.json",prep)
        save(root/"plan.json",dict(order=order,asset_sha256=hashes,prepared_wall_s=time.perf_counter()-start,
                                   protocol_sha256=digest(PROTOCOL)))
        completed={}
        for case in order:
            folder=root/case
            folder.mkdir()
            job=supervise(python,model,root,"train",case,deadline)
            train=load(folder/"train.json")
            if train["pid"]!=job["actual_pid"]:
                raise ValueError("worker receipt PID mismatch")
            if train["peak_bytes"]>CAP:
                raise MemoryError("native high-water exceeded cap")
            before=time.perf_counter()
            completed[case]=digest(folder/"ckpt.pt")
            job.update(checkpoint_sha256=completed[case],checkpoint_hash_s=time.perf_counter()-before,
                       finished_ns=time.time_ns())
            save(folder/"job.json",job)
        save(root/"training-seal.json",dict(created_ns=time.time_ns(),checkpoints=completed))
        final=supervise(python,model,root,"final",archive,deadline)
        final["suite_elapsed_s"]=time.perf_counter()-start
        save(root/"final-job.json",final)
        if final["suite_elapsed_s"]>1800:
            raise TimeoutError("suite time exceeded")
    except BaseException as exc:
        save(root/"failure.json",{"when_ns":time.time_ns(),"error":repr(exc)})
        raise
    finally:
        manifest={p.relative_to(root).as_posix():digest(p) for p in sorted(root.rglob("*")) if p.is_file()}
        save(root/"manifest.json",manifest)


if __name__ == "__main__":
    main()
