"""Supervise the two immutable scoring phases; supply an interpreter with lm-eval and HFLM."""
import argparse
import os
from pathlib import Path
import subprocess
import time

import psutil

from arc_prompt_budget import PROTOCOL, read, write


def phase(command, split, raw, limits, env):
    start=time.monotonic()
    observed=0.0
    rss_peak=samples=0
    reason=None
    with (raw/f"{split}.log").open("xb") as log:
        with subprocess.Popen(command,stdout=log,stderr=subprocess.STDOUT,env=env,
                              creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as proc:
            tree=None
            while proc.poll() is None:
                tick=time.monotonic()
                try:
                    if tree is None:
                        tree=psutil.Process(proc.pid)
                    members=[tree,*tree.children(recursive=True)]
                except psutil.NoSuchProcess:
                    if proc.poll() is None:
                        raise
                    observed+=time.monotonic()-tick
                    break
                rss=0
                for member in members:
                    try:
                        rss+=member.memory_info().rss
                    except psutil.NoSuchProcess:
                        continue
                rss_peak=max(rss_peak,rss)
                samples+=1
                used=sum(f.stat().st_size for f in raw.iterdir() if f.is_file())
                if rss>limits["sampled_process_tree_rss_cap_bytes"]:
                    reason="RSS cap"
                elif tick-start>limits["max_wall_seconds_per_phase"]:
                    reason="wall cap"
                elif used>limits["max_artifact_bytes"]:
                    reason="artifact cap"
                observed+=time.monotonic()-tick
                if reason:
                    for member in reversed(members):
                        try:
                            member.kill()
                        except psutil.NoSuchProcess:
                            pass
                    proc.wait(timeout=10)
                    break
                time.sleep(.15)
    stats=dict(split=split,elapsed_s=time.monotonic()-start,peak_tree_rss_bytes=rss_peak,samples=samples,
               observer_s=observed,exit_code=proc.returncode,stopped_for=reason,
               artifacts_bytes=sum(f.stat().st_size for f in raw.iterdir() if f.is_file()))
    write(raw/f"{split}-job.json",stats)
    if reason or proc.returncode:
        raise RuntimeError(f"{split} stopped; see {raw / (split+'.log')}")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("python",type=Path)
    parser.add_argument("model",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--bootstrap",type=Path,help="Optional environment-specific Python path setup before executing the runner")
    args=parser.parse_args()
    raw=args.output.resolve()
    raw.mkdir(parents=True,exist_ok=False)
    runner=Path(__file__).resolve().with_name("arc_prompt_budget.py")
    limits=read(PROTOCOL)["resources"]
    env={**os.environ,"HF_HUB_OFFLINE":"1","HF_DATASETS_OFFLINE":"1","TRANSFORMERS_OFFLINE":"1",
         "TOKENIZERS_PARALLELISM":"false","HF_HUB_DISABLE_TELEMETRY":"1","PYTHONIOENCODING":"utf-8",
         "OMP_NUM_THREADS":"2","MKL_NUM_THREADS":"2","TQDM_DISABLE":"1"}
    for split in ("validation","test"):
        cmd=[str(args.python.resolve()),"-B"]
        if args.bootstrap:
            cmd.extend([str(args.bootstrap.resolve())])
        cmd.extend([str(runner),split,str(args.model.resolve()),str(raw)])
        phase(cmd,split,raw,limits,env)


if __name__=="__main__":
    main()
