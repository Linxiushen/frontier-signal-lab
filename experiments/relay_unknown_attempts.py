"""Compare process-local admission with durable reservations for unacknowledged calls."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
from threading import Thread
import time

from relay_restart_admission import CHILD, Fixture, MemorySampler, make_body, psutil, quantiles, relay_process, wait_for


HEAD = "12de6fac36c156a03f1ee98a1288a0726dfb15bd"
EXPERIMENTS = Path(__file__).resolve().parent


def save(path, data):
    raw = json.dumps(data, indent=2, ensure_ascii=False).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def bootstrap(arm, epoch):
    setup = ""
    if epoch == 2:
        setup += "os.environ.pop(providers.MODELS['kimi'].key_env)\n"
    if arm == "durable":
        setup += f"sys.path.insert(0,{str(EXPERIMENTS)!r})\nfrom relay_unknown_policy import guarded_type\nrelay.Relay = guarded_type(relay)\n"
    return CHILD.replace("relay.main()", setup + "relay.main()")


def run(arm, repo, work):
    work.mkdir()
    fixture, sampler = Fixture(), MemorySampler()
    service = ThreadingHTTPServer(("127.0.0.1", 0), fixture.handler())
    endpoint = f"http://127.0.0.1:{service.server_port}/chat/completions"
    service_thread = Thread(target=service.serve_forever)
    observer = Thread(target=sampler.run)
    api, offers, waves, first = [], [], [], []
    end_times, start_times, states = {}, {}, {}
    database = work / "relay.sqlite"
    data = {"arm":arm, "api":api, "offers":offers, "waves":waves, "jobs":fixture.jobs}
    start = time.perf_counter_ns()
    service_thread.start()
    observer.start()
    def stored():
        if arm != "durable":
            return None
        with closing(sqlite3.connect(database)) as db:
            return db.execute("SELECT turn_id, attempt FROM outstanding_attempts ORDER BY 1,2").fetchall()

    try:
        for epoch in (1, 2, 3):
            with relay_process(repo, work, endpoint, api, sampler, child=bootstrap(arm, epoch)) as client:
                def completed(session):
                    return wait_for(lambda: client.request(session)[1]["turns"][-1]["state"] == "done")
                def observe():
                    for offer in offers:
                        k = (offer.get("turn"), offer.get("attempt"))
                        if offer["code"] != 202 or k in end_times:
                            continue
                        row = client.request(offer["session"])[1]["turns"][0]
                        if row["attempt"] == k[1] and row["state"] != "pending":
                            end_times[k], states[k] = api[-1]["end_ns"], row["state"]
                if epoch == 1:
                    session = client.session()
                    seed = make_body(arm,"warm-seed","deepseek")
                    status, turn = client.request(session+"/turns",seed)
                    assert status == 202
                    completed(session)
                    cont = make_body(arm,"warm-continuation","kimi",turn["id"])
                    status, prompt = client.request(session+"/turns",cont)
                    assert status == 409 and prompt["confirm_history_required"]
                    assert client.request(session+"/turns",{**cont,"confirm_history":True})[0] == 202
                    completed(session)
                    assert [x["content"] for x in fixture.jobs[-1]["body"]["messages"]] == ["warm-seed","warm-seed reply","warm-continuation"]
                    assert not stored()
                else:
                    observe()
                    old = first[0]
                    count = len(fixture.jobs)
                    assert client.request(old["session"]+"/turns",old["body"]) == (202,{"id":old["turn"]})
                    assert client.request(old["session"]+"/turns",{**old["body"],"prompt":"changed"})[0] == 409
                    if epoch == 2:
                        b = first[1]
                        url = f"{b['session']}/turns/{b['turn']}/retry"
                        assert client.request(url,{"attempt":1})[0] == 409
                        assert client.request(url,{"attempt":1,"confirm_retry":True})[0] == 400
                    assert len(fixture.jobs) == count
                for slot in range(4):
                    retry = epoch > 1 and slot == 0
                    if retry:
                        target = first[epoch]
                        session = target["session"]
                        route = f"{session}/turns/{target['turn']}/retry"
                        payload = {"attempt":1,"confirm_retry":True}
                    else:
                        session = client.session()
                        model = ("deepseek","kimi","minimax","deepseek")[slot] if epoch == 1 else "deepseek"
                        route = session+"/turns"
                        payload = make_body(arm,f"held-{epoch}-{slot}",model)
                    before = len(fixture.jobs)
                    code, reply = client.request(route,payload)
                    offer = dict(epoch=epoch,slot=slot,session=session,retry=retry,code=code,
                                 start_ns=api[-1]["start_ns"],end_ns=api[-1]["end_ns"])
                    offers.append(offer)
                    if code == 202:
                        wait_for(lambda: len(fixture.jobs) == before+1)
                        turn_id = reply["id"]
                        attempt = 2 if retry else 1
                        if retry:
                            assert turn_id == target["turn"]
                        offer.update(turn=turn_id,attempt=attempt)
                        start_times[turn_id,attempt] = offer["start_ns"]
                        if epoch == 1:
                            first.append(dict(session=session,turn=turn_id,body=payload))
                    elif code == 503:
                        rows = client.request(session)[1]["turns"]
                        assert (retry and len(rows)==1 and rows[0]["attempt"]==1 and rows[0]["state"]=="failed") or (not retry and not rows)
                    else:
                        raise AssertionError((code,reply))
                if epoch == 1:
                    a = first[0]
                    assert client.request(f"{a['session']}/turns/{a['turn']}/stop",{"attempt":1})[0] == 200
                    observe()
                probe = client.session()
                code,_ = client.request(probe+"/turns",make_body(arm,f"overflow-{epoch}","deepseek"))
                assert code == 503 and not client.request(probe)[1]["turns"]
                waves.append(dict(epoch=epoch, pid=client.pid, outstanding=fixture.active, reservations=stored()))
                if epoch == 3:
                    fixture.release.set()
                    wait_for(lambda: fixture.active == 0)
                    def all_observed():
                        observe()
                        return len(end_times)==len(start_times)
                    wait_for(all_observed)
                    recovery = client.session()
                    code,_ = client.request(recovery+"/turns",make_body(arm,"after-provider-drain","deepseek"))
                    if code == 202:
                        completed(recovery)
                    else:
                        assert code == 503 and not client.request(recovery)[1]["turns"]
                    assert client.request(recovery+"/turns", make_body(arm,"demo-after-drain","demo",
                        client.request(recovery)[1]["revision"]))[0] == 202
                    completed(recovery)
                    data.update(after_drain=code, after_drain_reservations=stored())
        data["finished_workload_ns"] = time.perf_counter_ns()
    finally:
        fixture.release.set()
        service.shutdown()
        service_thread.join()
        service.server_close()
        sampler.stop.set()
        observer.join()
        data.update(start_ns=start, rss=sampler.rows,sampler_cpu_ns=sampler.cpu_ns,
                    observations=[dict(turn=k[0],attempt=k[1],state=states[k],observed_ns=v) for k,v in end_times.items()])
        begin_save = time.perf_counter_ns()
        trace_hash = save(work/"trace.json",data)
        trace_ms = (time.perf_counter_ns()-begin_save)/1e6
    counts = Counter(states.values())
    elapsed = (data["finished_workload_ns"]-start)/1e9
    rss=max(row[3] or 0 for row in sampler.rows)
    driver=max(row[1] for row in sampler.rows)
    output = dict(arm=arm, offered=len(offers), admitted=len(start_times), terminal=dict(counts), waves=[w["outstanding"] for w in waves],
                  peak=fixture.peak, post_drain=data["after_drain"], elapsed_s=elapsed, completed_per_s=counts["done"]/elapsed,
                  api_latency=quantiles([(e["end_ns"]-e["start_ns"])/1e6 for e in api]),
                  terminal_observation_latency=quantiles([(end_times[k]-t)/1e6 for k,t in start_times.items()]),
                  relay_rss_peak=rss, driver_and_peer_rss_peak=driver, samples=len(sampler.rows), sampler_cpu_ns=sampler.cpu_ns,
                  api_body_bytes=[sum(e[k] for e in api) for k in ("request_bytes","response_bytes")],
                  peer_body_bytes=[sum(j[k] for j in fixture.jobs) for k in ("request_bytes","response_bytes_attempted")],
                  peer_calls=len(fixture.jobs), trace_sha256=trace_hash, trace_write_ms=trace_ms, trace_bytes=(work/"trace.json").stat().st_size)
    save(work/"metrics.json",output)
    assert len({w["pid"] for w in waves})==3 and all("finished_ns" in j for j in fixture.jobs)
    assert len(offers)==12 and len(api)<=180 and elapsed<=60 and max(rss,driver)<=256*1024**2
    return output


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("relay",type=Path)
    p.add_argument("output",type=Path)
    args=p.parse_args()
    repo=args.relay.resolve()
    assert subprocess.check_output(["git","-C",str(repo),"rev-parse","HEAD"],text=True).strip()==HEAD
    assert not subprocess.check_output(["git","-C",str(repo),"status","--porcelain"]) and psutil.__version__=="7.2.2"
    args.output.mkdir(exist_ok=False)
    save(args.output/"environment.json",dict(relay=HEAD,python=sys.version,sqlite=sqlite3.sqlite_version,
        platform=platform.platform(),psutil=psutil.__version__,seed="uuid5-NAMESPACE_URL(arm/prompt)"))
    for arm in ("baseline","durable"):
        print(json.dumps(run(arm,repo,args.output/arm)),flush=True)


if __name__ == "__main__":
    main()
