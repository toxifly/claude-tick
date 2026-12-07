"""One shell probe per host per poll: local hosts run bash, remote ones ssh."""
import re
import shlex
import subprocess

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
MAX_NEW_BYTES = 4_000_000


def _q(s):
    return shlex.quote(str(s))


def build_script(watches, offsets, gpu, inbox_since):
    """watches: [(index, watch dict)] for one host. Every output line starts with @@."""
    out = ["export LC_ALL=C"]
    for i, w in watches:
        if w.get("log"):
            f, off = _q(w["log"]), offsets.get(i)
            pattern = "|".join(p for p in (w.get("done"), w.get("fail")) if p)
            out.append(f'S=$(stat -c %s {f} 2>/dev/null || echo -1); '
                       f'M=$(stat -c %Y {f} 2>/dev/null || echo 0); echo "@@{i} log $S $M"')
            if pattern and off is not None:
                off = int(off)
                out.append(f'if [ "$S" -ge {off} ]; then O={off}; else O=0; echo "@@{i} rotated"; fi; '
                           f'[ "$S" -gt "$O" ] && tail -c +$((O+1)) {f} | head -c $(( S-O < {MAX_NEW_BYTES} ? S-O : {MAX_NEW_BYTES} )) '
                           f'| grep -a -E -- {_q(pattern)} | tail -n 20 | sed "s/^/@@{i} hit /"')
        if w.get("activity"):
            out.append(f'A=$(shopt -s nullglob; stat -c %Y {w["activity"]} 2>/dev/null | sort -n | tail -n 1); '
                       f'echo "@@{i} act ${{A:-0}}"')
        if w.get("tmux"):
            out.append(f'tmux has-session -t {_q("=" + w["tmux"])} 2>/dev/null && echo "@@{i} tmux 1" || echo "@@{i} tmux 0"')
        if w.get("pgrep"):
            out.append(f'pgrep -x {_q(w["pgrep"])} >/dev/null && echo "@@{i} pgrep 1" || echo "@@{i} pgrep 0"')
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
    """Return {index: {"log": (size, mtime), "rotated": bool, "hit": [...], ...}, "gpu": [(idx, util)]}."""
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
        elif kind in ("tmux", "pgrep"):
            d[kind] = rest.strip() == "1"
    return res
