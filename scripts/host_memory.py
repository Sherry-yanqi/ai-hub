"""Minimum host RAM for browser and local speech recognition jobs."""

from pathlib import Path
import re


class InsufficientMemory(RuntimeError):
    pass


def require_host_memory(workload):
    try:
        info = Path("/proc/meminfo").read_text(encoding="ascii")
    except FileNotFoundError:
        return  # No Linux procfs on this host.
    match = re.search(r"^MemTotal:\s+(\d+)\s+kB\b", info, re.MULTILINE)
    if match and int(match[1]) < 4 * 1024 * 1024:
        raise InsufficientMemory(
            f"主机 MemTotal 为 {match[1]} KiB，低于 4 GiB，拒绝启动 {workload}"
        )
