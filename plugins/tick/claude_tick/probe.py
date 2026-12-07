"""Run remote.py on a host (locally or over ssh) and return its JSON."""
import json
import subprocess
from pathlib import Path

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
SOURCE = Path(__file__).with_name("remote.py").read_text()


def run(host, spec, timeout=90):
    """None when the host can't be reached or the probe fails."""
    cmd = ["python3", "-"] if host == "local" else SSH + [host, "python3 -"]
    program = f"{SOURCE}\nmain(json.loads({json.dumps(spec)!r}))\n"
    try:
        p = subprocess.run(cmd, input=program, capture_output=True, text=True, timeout=timeout)
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return None
