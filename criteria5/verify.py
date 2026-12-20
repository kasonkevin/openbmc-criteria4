#!/usr/bin/env python3
"""Read-only validation of complete, current-boot C5 run evidence."""
import argparse, json, pathlib, sys

def rows(p):
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

class Reject(Exception): pass

def need(cond,msg):
    if not cond:
        raise Reject(msg)

def one(es,event):
    xs=[e for e in es if e["event"]==event]
    need(len(xs)==1,f"{event}: expected 1, saw {len(xs)}")
    return xs[0]

def order(*vals):
    need(list(vals)==sorted(vals),f"timestamps out of order: {vals}")

def within(a,b,th=15):
    delta=b-a
    need(0 <= delta <= th,f"{delta:.3f}s outside 0–{th}s")
    return round(delta,3)

class Checker:
    def __init__(self,p,boot):
        self.p=p
        need((p/"boot-id.txt").read_text().strip()==boot,"boot ID mismatch")
        ms=rows(p/"markers.jsonl")
        self.m={m["marker"]:m for m in ms}
        need(len(ms)==len(self.m),"duplicate case markers")
        need(self.m["case_end"]["ok"],"runner reported a failure")
        order(self.t("case_begin"),self.t("case_end"),self.t("cleanup_done"))
        need((p/"cursor-before.txt").read_text().strip()!=(p/"cursor-after.txt").read_text().strip(),"missing fresh journal cursor")
        prior=rows(p/"events-before.jsonl")
        floor=max((e["id"] for e in prior),default=-1)
        self.e=[e for e in rows(p/"events.jsonl") if e["id"]>floor]
        self.j=rows(p/"journal.jsonl")
        # journalctl exports underscore boot IDs without UUID separators.
        need(all(r.get("_BOOT_ID","").replace("-","")==boot.replace("-","") for r in self.j),"journal includes a different boot")
    def t(self,n):
        return self.m[n]["t"]
    def event(self,start,end,unit=None):
        low,high=self.t(start),self.t(end)
        return sorted((e for e in self.e if low <= e["tick"] <= high and (unit is None or unit==e["unit"])),key=lambda e:e["tick"])
    def no_restart(self,es):
        need(not any(e["event"] in ("restart_attempt","retry_limit_reached") for e in es),"unexpected restart or retry limit event")
    def journal(self,start,end):
        return [r for r in self.j if self.t(start)<=int(r["__MONOTONIC_TIMESTAMP"])/1e6<=self.t(end)]
    def properties(self,name):
        return dict(l.split("=",1) for l in (self.p/(name+".properties")).read_text().splitlines())
    def baseline(self):
        need(self.t("baseline_end")-self.t("baseline_start") >= 30,"short healthy window")
        samples=[]
        for r in self.journal("baseline_start","baseline_end"):
            if r.get("_SYSTEMD_UNIT")!="criterion5.service":
                continue
            try: v=json.loads(r.get("MESSAGE",""))
            except (ValueError,TypeError): continue
            if isinstance(v,dict) and all(k in v for k in ("bmcweb.service","redfish","host-console-monitor.service","CPU_Temp")):
                samples.append(v)
        expected={"bmcweb.service","host-console-monitor.service"}
        good=[v for v in samples if all(v[k]=="active" for k in expected) and v["redfish"]=="HTTP_200_valid" and isinstance(v["CPU_Temp"],(int,float)) and not isinstance(v["CPU_Temp"],bool)]
        need(len(good)>=6 and len(good)==len(samples),f"healthy samples {len(good)}/{len(samples)}")
        need(not self.event("baseline_start","baseline_end"),"unexpected monitor event in healthy probe window")
        return {"valid_samples":len(good)}
    def dbus(self):
        for key in ("provider_off","provider_on","provider_end"):
            need(self.m[key]["dbus"]=="active","D-Bus did not remain active")
        need(self.m["provider_off"]["provider"]=="inactive" and self.m["provider_end"]["provider"]=="active","wrong provider state")
        need(self.t("provider_on")-self.t("provider_off")>=30,"provider hold shorter than 30s")
        es=self.event("provider_off","provider_end","CPU_Temp")
        self.no_restart(self.event("provider_off","provider_end","openbmc-cpu-temp-monitor.service"))
        need(len(es)==2,"expected exactly one probe error and one recovery")
        a,b=one(es,"probe_error"),one(es,"recovered")
        float(b["detail"])
        return {"detect_s":within(self.t("provider_off"),a["tick"]),"recover_after_restore_s":within(self.t("provider_on"),b["tick"])}
    def disposable(self):
        checks=[]
        for i in (1,2,3):
            s,e=f"crash{i}_start",f"crash{i}_end"
            before,after=self.m[s],self.m[e]
            need(after["state"]=="active" and int(after["pid"])>1 and before["pid"]!=after["pid"],"expected recovered process with a new PID")
            es=self.event(s,e,"health-demo.service")
            need(len(es)==3,"expected exactly fail, restart attempt, recovery")
            a,r,b=(one(es,v) for v in ("failed","restart_attempt","recovered"))
            order(a["tick"],r["tick"],b["tick"])
            need(b["detail"]=="functional","disposable recovery was not functionally verified")
            checks.append({"detect_s":within(self.t(s),a["tick"]),"recover_after_detection_s":within(a["tick"],b["tick"])})
            if i<3: order(self.t(e),self.t(f"crash{i+1}_start"))
        return checks
    def safeguards(self):
        need(self.m["persistent_end"]["state"]=="failed","persistent test unit did not remain failed")
        need(self.m["persistent_restore_end"]["state"]=="active","persistent test unit did not restore")
        es=self.event("persistent_start","persistent_end","health-demo.service")
        a,r,x=(one(es,v) for v in ("failed","restart_attempt","retry_limit_reached"))
        need(len(es)==3 and "retry limit reached" in x["detail"],"expected exactly one explicit retry limit event")
        order(a["tick"],r["tick"],x["tick"])
        wait=self.t("persistent_end")-r["tick"]
        need(wait>=60,f"retry observation only {wait:.2f}s")
        recovered=one(self.event("persistent_restore","persistent_restore_end","health-demo.service"),"recovered")
        need(recovered["detail"]=="functional","no verified recovery resetting this episode")
        off=self.event("offlist_start","offlist_end","health-control.service")
        one(off,"failed"); self.no_restart(off)
        need(len(off)==1 and self.m["offlist_end"]["state"]=="failed","off-list unit behavior incorrect")
        need(self.m["intentional_stopped"]["state"]=="inactive" and self.m["intentional_end"]["state"]=="inactive","intentional stop did not remain inactive")
        need(self.t("intentional_end")-self.t("intentional_stopped")>=15,"intentional stop observation under 15 seconds")
        need(not self.event("intentional_start","intentional_end","health-demo.service"),"unexpected intentional stop alert")
        order(self.t("persistent_end"),self.t("persistent_restore"),self.t("persistent_restore_end"),self.t("offlist_start"),self.t("offlist_end"),self.t("intentional_start"))
        return {"restart_limit_detail":x["detail"],"no_second_restart_s":round(wait,3),"offlist_restarts":0,"intentional_events":0}
    def redfish(self):
        a,b=self.properties("before"),self.properties("after")
        for props in (a,b):
            need(props["Restart"]=="no" and props["SocketState"]=="inactive" and props["ActiveState"]=="active","systemd restart/socket requirements not met")
            need(props["NormalMonitorState"]=="inactive" and props["IsolatedMonitorState"]=="active","unexpected monitor instance during Redfish fault")
            need(props["NRestarts"].isdigit(),"NRestarts evidence is missing")
        need(a["NRestarts"]==b["NRestarts"],"systemd automatic restart counter changed")
        need(int(a["MainPID"])>1 and int(b["MainPID"])>1 and a["MainPID"]!=b["MainPID"],"expected different nonzero MainPID")
        need(a["InvocationID"] and b["InvocationID"] and a["InvocationID"]!=b["InvocationID"],"expected different nonempty InvocationID")
        need(self.m["redfish_probe"]["result"]=="HTTP_200_valid","no successful functional recovery probe")
        es=self.event("redfish_fault","redfish_fault_end","bmcweb.service")
        need(len(es)==3,"expected precisely one Redfish failure, restart, and verified recovery")
        f,r,g=(one(es,v) for v in ("failed","restart_attempt","recovered"))
        order(f["tick"],r["tick"],g["tick"])
        need(g["detail"]=="functional","monitor recovery was not functional")
        j=self.journal("redfish_fault","redfish_fault_end")
        need(not any("Scheduled restart job" in str(row.get("MESSAGE","")) for row in j),"systemd scheduled an automatic restart")
        return {"detect_s":within(self.t("redfish_fault"),f["tick"]),"recover_after_detection_s":within(f["tick"],g["tick"]),"Restart":a["Restart"],"NRestarts_before_after":[a["NRestarts"],b["NRestarts"]],"pid_before_after":[a["MainPID"],b["MainPID"]]}

def main():
    p=argparse.ArgumentParser()
    p.add_argument("suite",type=pathlib.Path)
    p.add_argument("--case",choices=("baseline","dbus","disposable","safeguards","redfish"))
    args=p.parse_args()
    suite=args.suite
    selected=[args.case] if args.case else ["baseline","dbus","disposable","safeguards","redfish"]
    names=[f"{kind}-{i}" for i in (1,2,3) for kind in selected]
    try:
        boot=(suite/"boot-id.txt").read_text().strip()
        timeline=rows(suite/"timeline.jsonl")
        boundary=[r for r in timeline if r["marker"] in ("case_begin","cleanup_done")]
        need([(r["case"],r["marker"]) for r in boundary]==[(name,m) for name in names for m in ("case_begin","cleanup_done")],"wrong case count/order or overlapping/unfinished case")
        ts=[r["t"] for r in boundary]
        need(all(a<b for a,b in zip(ts,ts[1:])),"test boundaries not strictly monotonic")
        out={}
        for name in names:
            c=Checker(suite/name,boot)
            out[name]=getattr(c,name.rsplit("-",1)[0])()
        print(json.dumps({"status":"PASS","boot_id":boot,"cases":out},indent=2))
    except (OSError,ValueError,KeyError,TypeError,Reject) as err:
        print(f"FAIL / INSUFFICIENT EVIDENCE: {locals().get('name','suite')}: {err}",file=sys.stderr)
        return 2
    return 0

if __name__=="__main__":
    raise SystemExit(main())
