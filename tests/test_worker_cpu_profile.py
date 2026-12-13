"""CPU selection regression tests; no host mutation or model downloads."""
import runpy
from pathlib import Path

select = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                           "worker/llama-server-launcher.py"))["cpu_profile"]
MODERN = "flags : sse4_2 avx avx2 fma f16c bmi2\n"


def test_modern_x86_selects_optimized():
    assert select("x86_64", MODERN * 2) == "optimized"


def test_legacy_or_mixed_cpu_uses_baseline():
    assert select("x86_64", "flags : sse2\n") == "baseline"
    assert select("x86_64", MODERN + "flags : sse4_2 avx\n") == "baseline"
    assert select("x86_64", MODERN.replace("bmi2", "")) == "baseline"
    assert select("x86_64", "") == "baseline"


def test_local_override_and_arm():
    assert select("x86_64", MODERN, True) == "baseline"
    assert select("aarch64", "", True) == "optimized"
