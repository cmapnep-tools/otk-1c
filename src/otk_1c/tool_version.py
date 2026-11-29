"""Read an external tool version for reproducible reports."""
import re
import subprocess


def tool_version(exe):
    """Номер версии из `<exe> --version` или «?»."""
    try:
        r = subprocess.run([str(exe), "--version"], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return "?"
    m = re.search(r"\d+(?:\.\d+)+", (r.stdout or r.stderr).decode("utf-8", "replace"))
    return m.group(0) if m else "?"
