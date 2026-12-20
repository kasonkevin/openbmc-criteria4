#!/usr/bin/env python3
"""Serial functional acceptance runner for the isolated OpenBMC demo Pi."""
import contextlib, datetime, fcntl, json, os, pathlib, re, signal, subprocess, sys, time

P = pathlib.Path
CTL = "systemctl"
MON, DEMO, WEB = "criterion5.service", "c5-demo-validation.service", "c5-web-validation.service"
BMC, SOCK, BUS, TEMP = "bmcweb.service", "bmcweb.socket", "dbus.service", "openbmc-cpu-temp-monitor.service"
HEALTH, CONTROL = "health-demo.service", "health-control.service"
PIN = P("/run/criterion5.pin")
OVERRIDE = P("/run/systemd/system/bmcweb.service.d/99-c5-verification-loopback.conf")
LIVE_PIN = P("/etc/criterion5-redfish.pin")
ROOT = P("/home/root/c5-demo")
C5 = "/usr/bin/criterion5"
BOOT = P("/proc/sys/kernel/random/boot_id")
HELPER = """import os, sys, time
from pathlib import Path
name, path = sys.argv[1], Path(sys.argv[2])
beat = Path('/run') / name / 'heartbeat'
tmp = beat.with_suffix('.tmp')
while True:
    if (path/(name+'.once')).exists():
        (path/(name+'.once')).unlink()
        sys.exit(1)
    if (path/(name+'.persistent')).exists():
        sys.exit(1)
    tmp.write_text(f'{os.getpid()} {os.environ["INVOCATION_ID"]} {time.monotonic()}\\n')
    tmp.replace(beat)
    time.sleep(.3)
"""
SOCKET = """import os,socket
s=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
s.bind(('127.0.0.1',18080))
s.listen(32)
fd=s.detach()
if fd!=3:
    os.dup2(fd,3)
    os.close(fd)
os.set_inheritable(3,True)
env=dict(os.environ,LISTEN_PID=str(os.getpid()),LISTEN_FDS='1',LISTEN_FDNAMES='bmcweb_443_https_auth')
os.execve('/usr/bin/bmcweb',['/usr/bin/bmcweb','daemon'],env)
"""

def call(*args, ok=True, timeout=30):
    x = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if ok and x.returncode:
        raise RuntimeError(f"{args[0]} {args[1:]}: {x.stderr.strip()} (exit {x.returncode})")
    return x.stdout.strip()

def prop(unit, *keys):
    vals = dict(l.split("=", 1) for l in call(CTL,"show",unit,*(s for k in keys for s in ("-p",k))).splitlines())
    if any(k not in vals for k in keys):
        raise RuntimeError(f"{unit}: missing properties {set(keys)-vals.keys()}")
    return vals

def active(unit):
    return call(CTL,"is-active",unit,ok=False)

def need(cond, message):
    if not cond:
        raise RuntimeError(message)

def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()

def probe(port):
    # Use the already-enrolled local certificate pin without exposing it in evidence.
    script = "import runpy,signal,sys; m=runpy.run_path('/usr/bin/criterion5'); signal.signal(signal.SIGALRM,m['expired']); print(m['redfish'](int(sys.argv[1]),open(sys.argv[2]).read().strip()))"
    return call("/usr/bin/python3","-I","-c",script,str(port),str(LIVE_PIN))

def isolated():
    for family in ("-4","-6"):
        need(not any(x.startswith("default ") for x in call("ip",family,"route").splitlines()), "Default route present; use the isolated demo Pi only")

def normal():
    for u in (MON,BMC,SOCK,BUS,TEMP):
        need(active(u)=="active", f"{u} is not active after cleanup")
    need(not PIN.exists() and not OVERRIDE.exists(), "Temporary test configuration remains")
    need(prop(BMC,"Restart","DropInPaths")=={"Restart":"no","DropInPaths":""}, "Unexpected bmcweb restart or drop-in setting")
    need(probe(443)=="HTTP_200_valid", "Normal Redfish functional check failed")

def exclusive_daemon(expected):
    need(active(MON)=="inactive" and active(expected)=="active", "Normal monitor reactivated or isolated monitor stopped")

def isolated_watch(expected, seconds):
    stop=time.monotonic()+seconds
    while time.monotonic() < stop:
        exclusive_daemon(expected)
        time.sleep(min(1,max(0,stop-time.monotonic())))
    exclusive_daemon(expected)

def ensure_free(*units):
    for u in units:
        for _ in range(10):
            if prop(u,"LoadState")["LoadState"]=="not-found":
                break
            time.sleep(.4)
        else:
            raise RuntimeError(f"Test unit {u} already exists")

def journal_cursor():
    txt=call("journalctl","-b","-n","1","--show-cursor","--no-pager","-o","cat")
    m=re.search(r"(?m)^-- cursor: (.+)$", txt)
    need(m,"Unable to establish journal cursor")
    return m.group(1)

class Case:
    def __init__(self, out, kind, n):
        self.path = out / f"{kind}-{n}"
        self.path.mkdir()
        self.global_path = out/"timeline.jsonl"
        self.kind, self.n = kind,n
        self.name = self.path.name
        self.cursor = journal_cursor()
        self.write("cursor-before.txt",self.cursor+"\n")
        self.before=call(C5,"--evidence")
        self.write("events-before.jsonl",self.before+"\n")
        self.write("boot-id.txt",BOOT.read_text())
        self.mark("case_begin")
    def write(self,name,s):
        (self.path/name).write_text(s)
    def mark(self,label,**fields):
        rec={"case":self.name,"marker":label,"t":time.monotonic(),"utc":utc(),**fields}
        raw=json.dumps(rec,sort_keys=True)+"\n"
        for target in (self.path/"markers.jsonl",self.global_path):
            with target.open("a") as m:
                m.write(raw)
        print(f"{self.name} {label} {rec['t']:.2f} {rec['utc']}",flush=True)
    def finish(self,error):
        self.mark("case_end",ok=error is None)
        # Use a current-boot cursor plus exact monotonic case boundaries in the validator.
        opts=("-b","--after-cursor="+self.cursor,"--no-pager")
        filters=tuple(s for u in (MON,DEMO,WEB,BMC,SOCK,BUS,TEMP,HEALTH,CONTROL) for s in ("-u",u))
        self.write("journal.jsonl",call("journalctl",*opts,"-o","json",*filters)+"\n")
        self.write("journal-utc.txt",call("journalctl",*opts,"-o","short-iso-precise","--utc",*filters)+"\n")
        self.write("events.jsonl",call(C5,"--evidence")+"\n")
        self.write("cursor-after.txt",journal_cursor()+"\n")

def start_monitor(unit, isolated_web=False):
    args=["systemd-run","--unit="+unit,"-p","Restart=no","-p","RuntimeMaxSec=360s",C5,"--demo"]
    if isolated_web:
        args.append("--isolated-web")
    call(*args)
    need(active(unit)=="active",f"{unit} did not start")

def restore_test_units(units):
    for u in units:
        call(CTL,"stop",u,ok=False)
        call(CTL,"reset-failed",u,ok=False)
        need(active(u) in ("inactive","unknown"),f"{u}: test unit still active")

@contextlib.contextmanager
def demo(c):
    ensure_free(HEALTH,CONTROL,DEMO,WEB)
    need(not PIN.exists(),"Unexpected transient pin already exists")
    helper = c.path/"workload.py"
    helper.write_text(HELPER)
    paused = made_pin = False
    spawned = []
    try:
        paused = True
        call(CTL,"stop",MON)
        with PIN.open("x") as f:
            made_pin = True
            f.write(LIVE_PIN.read_text())
        for unit in (HEALTH,CONTROL):
            name=unit.removesuffix(".service")
            spawned.append(unit)
            call("systemd-run","--unit="+unit,"-p","Restart=no","-p","StartLimitIntervalSec=0","-p","RuntimeDirectory="+name,
                 "/usr/bin/python3","-I",str(helper),name,str(c.path))
            need(active(unit)=="active",f"{unit} did not start")
        spawned.append(DEMO)
        start_monitor(DEMO)
        isolated_watch(DEMO,9)
        yield
        exclusive_daemon(DEMO)
    finally:
        try:
            restore_test_units([u for u in (DEMO,HEALTH,CONTROL) if u in spawned])
        finally:
            for name in ("health-demo.once","health-demo.persistent","health-control.once"):
                (c.path/name).unlink(missing_ok=True)
            if made_pin:
                PIN.unlink(missing_ok=True)
            if paused:
                call(CTL,"start",MON)

def baseline(c):
    c.mark("baseline_start")
    time.sleep(31)
    c.mark("baseline_end")

def dbus(c):
    need(active(BUS)=="active" and active(TEMP)=="active","D-Bus test requires an active bus/provider")
    ask_restore = False
    try:
        ask_restore = True
        call(CTL,"stop",TEMP)
        c.mark("provider_off",dbus=active(BUS),provider=active(TEMP))
        for _ in range(30):
            need(active(BUS)=="active" and active(TEMP)=="inactive","D-Bus/provider state changed during hold")
            time.sleep(1)
        call(CTL,"start",TEMP)
        ask_restore = False
        c.mark("provider_on",dbus=active(BUS),provider=active(TEMP))
        time.sleep(16)
        c.mark("provider_end",dbus=active(BUS),provider=active(TEMP))
    finally:
        if ask_restore:
            call(CTL,"start",TEMP)

def disposable(c):
    with demo(c):
        for i in range(1,4):
            c.mark(f"crash{i}_start",pid=prop(HEALTH,"MainPID")["MainPID"])
            (c.path/"health-demo.once").touch(exist_ok=False)
            isolated_watch(DEMO,31)
            c.mark(f"crash{i}_end",state=active(HEALTH),pid=prop(HEALTH,"MainPID")["MainPID"])

def safeguards(c):
    with demo(c):
        c.mark("persistent_start")
        (c.path/"health-demo.persistent").touch(exist_ok=False)
        isolated_watch(DEMO,80)
        c.mark("persistent_end",state=active(HEALTH))
        (c.path/"health-demo.persistent").unlink()
        call(CTL,"start",HEALTH)
        c.mark("persistent_restore")
        isolated_watch(DEMO,16)
        c.mark("persistent_restore_end",state=active(HEALTH))
        c.mark("offlist_start")
        (c.path/"health-control.once").touch(exist_ok=False)
        isolated_watch(DEMO,16)
        c.mark("offlist_end",state=active(CONTROL))
        c.mark("intentional_start")
        call(CTL,"stop",HEALTH)
        c.mark("intentional_stopped",state=active(HEALTH))
        isolated_watch(DEMO,16)
        c.mark("intentional_end",state=active(HEALTH))

def web_props(c,phase):
    vals=prop(BMC,"Restart","NRestarts","MainPID","InvocationID","ActiveState","DropInPaths")
    vals["SocketState"]=active(SOCK)
    vals["NormalMonitorState"]=active(MON)
    vals["IsolatedMonitorState"]=active(WEB)
    c.write(phase+".properties", "".join(f"{k}={v}\n" for k,v in vals.items()))
    return vals

def redfish(c):
    isolated()
    ensure_free(DEMO,WEB)
    need(not PIN.exists() and not OVERRIDE.exists(),"Transient Redfish config already exists")
    need(probe(443)=="HTTP_200_valid","Normal web not healthy before test")
    paused = made_pin = modified = web_changed = started = False
    (c.path/"loopback.py").write_text(SOCKET)
    try:
        paused = True
        call(CTL,"stop",MON)
        with PIN.open("x") as f:
            made_pin = True
            f.write(LIVE_PIN.read_text())
        OVERRIDE.parent.mkdir(parents=True,exist_ok=True)
        with OVERRIDE.open("x") as f:
            modified = True
            f.write("[Service]\nExecStart=\nExecStart=/usr/bin/python3 -I "+str(c.path/"loopback.py")+"\n")
        web_changed = True
        call(CTL,"stop",SOCK,BMC)
        call(CTL,"daemon-reload")
        call(CTL,"start",BMC)
        time.sleep(3)
        need(active(SOCK)=="inactive" and probe(18080)=="HTTP_200_valid","Isolated functional Redfish setup failed")
        started = True
        start_monitor(WEB,isolated_web=True)
        isolated_watch(WEB,7)
        before=web_props(c,"before")
        need(before["Restart"]=="no" and before["SocketState"]=="inactive" and int(before["MainPID"])>1,
             "Unsafe Redfish fault setup")
        c.mark("redfish_fault")
        call(CTL,"kill","--kill-whom=main","--signal=KILL",BMC)
        isolated_watch(WEB,31)
        c.mark("redfish_probe",result=probe(18080))
        web_props(c,"after")
        c.mark("redfish_fault_end")
    finally:
        try:
            if started:
                restore_test_units([WEB])
        finally:
            try:
                if web_changed:
                    call(CTL,"stop",BMC)
            finally:
                if modified:
                    OVERRIDE.unlink(missing_ok=True)
                    call(CTL,"daemon-reload")
                try:
                    if web_changed:
                        call(CTL,"reset-failed",BMC,ok=False)
                        call(CTL,"start",SOCK,BMC)
                        time.sleep(2)
                finally:
                    if made_pin:
                        PIN.unlink(missing_ok=True)
                    if paused:
                        call(CTL,"start",MON)

def abort(signum,frame):
    # A single interrupt initiates cleanup; ignore repeated signals until restoration completes.
    for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
        signal.signal(sig,signal.SIG_IGN)
    raise InterruptedError(f"Received signal {signum}")

def run_case(out,fn,i):
    normal()
    c=Case(out,fn.__name__,i)
    fault=None
    try:
        fn(c)
    except BaseException as e:
        fault=e
        c.write("error.txt",f"{type(e).__name__}: {e}\n")
    try:
        c.finish(fault)
    finally:
        normal()
        c.mark("cleanup_done")
    if fault is not None:
        raise fault

def main():
    os.umask(0o077)
    need(os.geteuid()==0,"Run on the isolated demo Pi as root")
    need(len(sys.argv) in (2,3),"usage: run.py /home/root/c5-demo/NEW_RUN_DIR [baseline|dbus|disposable|safeguards|redfish]")
    raw=P(sys.argv[1])
    out=raw.resolve()
    need(out.parent==ROOT.resolve() and re.fullmatch(r"[A-Za-z0-9_-]+",out.name),"Pick a new simple output directory directly under /home/root/c5-demo")
    cases={f.__name__:f for f in (baseline,dbus,disposable,safeguards,redfish)}
    selected=list(cases) if len(sys.argv)==2 else [sys.argv[2]]
    need(all(x in cases for x in selected),"Unknown case name")
    isolated()
    fd=os.open("/run/criterion5-validation.lock",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w"):
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        normal()
        out.mkdir(mode=0o700)
        (out/"boot-id.txt").write_text(BOOT.read_text())
        for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
            signal.signal(sig,abort)
        try:
            for i in (1,2,3):
                for name in selected:
                    isolated()
                    run_case(out,cases[name],i)
        finally:
            normal()
    print("SUITE_COLLECTED "+str(out),flush=True)

if __name__=="__main__":
    main()
