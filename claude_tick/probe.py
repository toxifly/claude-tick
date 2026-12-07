"""One shell probe per host per poll: local hosts run bash, remote ones ssh."""
import re
import shlex
import subprocess

from .watch import errors_pattern

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
MAX_NEW_BYTES = 4_000_000

# Prints "<processes> <cpu seconds> <processes on a GPU>" for the process trees under
# the root pids in argv[1] (GPU compute pids in argv[2]), counting reaped children
# (cutime/cstime) so short-lived workers still show.
TREE_CPU = (
    'import os,sys\n'
    'roots={int(x) for x in sys.argv[1].split()}\n'
    'gpu={int(x) for x in sys.argv[2].split()}\n'
    'kids,cpu,hz={},{},os.sysconf("SC_CLK_TCK")\n'
    'for p in os.listdir("/proc"):\n'
    ' if not p.isdigit(): continue\n'
    ' try: s=open("/proc/"+p+"/stat").read()\n'
    ' except OSError: continue\n'
    ' f=s[s.rfind(")")+2:].split()\n'
    ' kids.setdefault(int(f[1]),[]).append(int(p)); cpu[int(p)]=sum(map(int,f[11:15]))/hz\n'
    'seen,todo=set(),[r for r in roots if r in cpu]\n'
    'while todo:\n'
    ' p=todo.pop()\n'
    ' if p not in seen: seen.add(p); todo+=kids.get(p,[])\n'
    'print(len(seen),round(sum(cpu[p] for p in seen),2),len(seen&gpu))\n'
)


def _q(s):
    return shlex.quote(str(s))


def patterns(w):
    return [p for p in (w.get("fail"), w.get("done"), errors_pattern(w), w.get("progress")) if p]


def build_script(watches, offsets, gpu, inbox_since):
    """watches: [(index, watch dict)] for one host. Every output line starts with @@."""
    out = ["export LC_ALL=C", f"TREE_CPU={_q(TREE_CPU)}",
           'GP=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null | tr "\\n" " ")']
    for i, w in watches:
        if w.get("log"):
            f, off = _q(w["log"]), offsets.get(i)
            out.append(f'S=$(stat -c %s {f} 2>/dev/null || echo -1); '
                       f'M=$(stat -c %Y {f} 2>/dev/null || echo 0); echo "@@{i} log $S $M"')
            if patterns(w) and off is not None:
                off = int(off)
                out.append(f'if [ "$S" -ge {off} ]; then O={off}; else O=0; echo "@@{i} rotated"; fi; '
                           f'[ "$S" -gt "$O" ] && tail -c +$((O+1)) {f} | head -c $(( S-O < {MAX_NEW_BYTES} ? S-O : {MAX_NEW_BYTES} )) '
                           f'| grep -a -E -- {_q("|".join(patterns(w)))} | tail -n 40 | sed "s/^/@@{i} hit /"')
        if w.get("activity"):
            out.append(f'A=$(shopt -s nullglob; stat -c %Y {w["activity"]} 2>/dev/null | sort -n | tail -n 1); '
                       f'echo "@@{i} act ${{A:-0}}"')
        out.append('R=""')
        if w.get("tmux"):
            t = _q("=" + w["tmux"])
            out.append(f'if tmux has-session -t {t} 2>/dev/null; then echo "@@{i} tmux 1"; '
                       f'R="$R $(tmux list-panes -s -t {t} -F "#{{pane_pid}}" 2>/dev/null)"; else echo "@@{i} tmux 0"; fi')
        if w.get("pgrep"):
            out.append(f'P=$(pgrep -x {_q(w["pgrep"])}); [ -n "$P" ] && echo "@@{i} pgrep 1" || echo "@@{i} pgrep 0"; R="$R $P"')
        if w.get("tmux") or w.get("pgrep"):
            out.append(f'[ -n "${{R// /}}" ] && echo "@@{i} cpu $(python3 -c "$TREE_CPU" "$R" "$GP" 2>/dev/null)"')
        if w.get("inbox"):
            out.append(f'find {_q(w["inbox"])} -maxdepth 1 -type f -newermt @{int(inbox_since)} '
                       f'-printf "@@{i} new %f\\n" 2>/dev/null | head -n 20')
    if gpu:
        out.append('nvidia-smi --query-gpu=index,utilization.gpu --format=csv,noheader,nounits '
                   '2>/dev/null | sed "s/^/@@gpu /"')
    out.append("echo @@end")
    return "\n".join(out) + "\n"


def run(host, script, timeout=60):
    cmd = ["bash", "-s"] if host in ("", "local", None) else SSH + [host, "bash -s"]
    try:
        p = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    return p.stdout if "@@end" in p.stdout else None


LINE = re.compile(r"^@@(\S+) (\S+) ?(.*)$")


def parse(text):
    """{index: {"log": (size, mtime), "act": mtime, "cpu": (procs, seconds, procs on a GPU), "hit": [...],
    "new": [...], "tmux"/"pgrep": bool, "rotated": bool}, "gpu": [(idx, util)]}"""
    res = {"gpu": []}
    for line in text.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        key, kind, rest = m.groups()
        if key == "gpu":
            a, _, b = (kind + " " + rest).partition(",")
            try:
                res["gpu"].append((a.strip(), int(b.strip())))
            except ValueError:
                pass
            continue
        d = res.setdefault(int(key), {"hit": [], "new": []})
        if kind == "log":
            size, mtime = rest.split()
            d["log"] = (int(size), int(mtime))
        elif kind == "rotated":
            d["rotated"] = True
        elif kind in ("hit", "new"):
            d[kind].append(rest)
        elif kind == "act":
            d["act"] = int(rest or 0)
        elif kind == "cpu":
            parts = rest.split()
            if len(parts) == 3:
                d["cpu"] = (int(parts[0]), float(parts[1]), int(parts[2]))
        elif kind in ("tmux", "pgrep"):
            d[kind] = rest.strip() == "1"
    return res
