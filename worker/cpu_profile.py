#!/usr/local/bin/python3
"""Select a packaged CPU backend using only local kernel CPU flags.

No remote arguments, executable paths, or shell commands are accepted.
Libraries are isolated by build directory; exec preserves signals and PID.
"""
import os
import platform
import sys
from pathlib import Path

REQUIRED = frozenset({"sse4_2", "avx", "avx2", "fma", "f16c", "bmi2"})


def cpu_profile(arch, cpuinfo, force_baseline=False):
    if arch not in {"x86_64", "amd64"}:
        return "optimized"
    # All advertised logical CPUs must support the optimized instructions.
    # Linux's AVX flag implies the OS has enabled the relevant extended state.
    sets = [set(line.split(":", 1)[1].split())
            for line in cpuinfo.splitlines()
            if line.split(":", 1)[0].strip() == "flags" and ":" in line]
    return ("optimized" if not force_baseline and sets
            and all(REQUIRED <= flags for flags in sets) else "baseline")


def local_cpu_profile():
    try:
        info = Path("/proc/cpuinfo").read_text()
    except OSError:
        info = ""
    return cpu_profile(platform.machine(), info,
                       os.getenv("WORKER_CPU_PROFILE") == "baseline")


def main():
    profile = local_cpu_profile()
    root = Path("/opt/simpleai") / profile
    if sys.argv[1:] == ["--simpleai-cpu-profile"]:
        print(profile)
        return
    env = dict(os.environ, LD_LIBRARY_PATH=str(root))
    binary = str(root / "llama-server")
    os.execve(binary, [binary, *sys.argv[1:]], env)


if __name__ == "__main__":
    main()
