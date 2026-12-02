#!/usr/bin/env python3
"""Deterministic pilot corpus generator for Archx-Dataset.

Emits a SMALL, self-contained batch of Python generation tasks (prompt +
canonical solution + check harness) as ONE JSONL file. No content is ever
committed to Git — everything is derived from (templates, seed) at runtime.

Usage:
    python tools/pilot/generate_corpus.py --run-id pilot-123 --n 5 \
        --out staging/code.generation_scratch/pilot-123
    python tools/pilot/generate_corpus.py --selftest --n 5

--selftest runs every generated sample's check.py in a local subprocess and
fails loudly if any does not pass (exit 0). Content never leaves staging/.
"""
import argparse
import hashlib
import json
import random
import re
import string
import subprocess
import sys
from pathlib import Path

CATEGORY = "code.generation_scratch"

WORDS = ["harbor", "lantern", "quartz", "meadow", "cinder", "walnut", "falcon",
         "pepper", "willow", "marble", "granite", "nectar", "oyster", "tundra",
         "vortex", "zephyr", "anchor", "beacon", "cobalt", "dagger"]


def jdump(obj):
    return json.dumps(obj, indent=2, sort_keys=True)


# ---------- sample templates ----------
# Each builder returns dict(sample_id, template, params, prompt, solution, check).

def t_affine(rng, sid):
    a, b = rng.randint(2, 9), rng.randint(3, 17)
    xs = [rng.randint(-5, 9) for _ in range(5)]
    cases = [(x, a * x + b) for x in xs]
    name = "affine"
    prompt = (f"Problem: Write a Python function `affine(x)` that returns {a}*x + {b} "
              f"for any integer x. Implement it at module level. Input is a single int; "
              f"return the exact int result.")
    solution = f"def affine(x):\n    \"\"\"Return {a}*x + {b}.\"\"\"\n    return {a} * x + {b}\n"
    check = CHECK_TEMPLATE.replace("{fname}", name).replace("{cases}", repr(cases))
    return sid, "affine", dict(a=a, b=b, xs=xs), prompt, solution, check


def t_clamp(rng, sid):
    lo, hi = sorted(rng.sample(range(-10, 30), 2))
    vals = [rng.randint(lo - 15, hi + 15) for _ in range(6)]
    cases = [((v, lo, hi), min(max(v, lo), hi)) for v in vals]
    prompt = (f"Problem: Write a Python function `clamp(v, lo, hi)` that clamps the integer "
              f"v into the inclusive range [lo, hi] and returns it. For this task, always "
              f"call it with lo={lo} and hi={hi}.")
    solution = f"def clamp(v, lo, hi):\n    \"\"\"Clamp v into [lo, hi].\"\"\"\n    return lo if v < lo else (hi if v > hi else v)\n"
    check = CHECK_TEMPLATE.replace("{fname}", "clamp").replace("{cases}", repr(cases))
    return sid, "clamp", dict(lo=lo, hi=hi, vals=vals), prompt, solution, check


def t_sum_squares(rng, sid):
    n = rng.randint(4, 12)
    cases = [(n, sum(i * i for i in range(1, n + 1))), (1, 1), (3, 14)]
    prompt = ("Problem: Write a Python function `sum_squares(n)` that returns "
              "the sum of squares 1^2 + 2^2 + ... + n^2 for a positive integer n.")
    solution = ("def sum_squares(n):\n    \"\"\"Return 1^2 + ... + n^2.\"\"\"\n"
                "    total = 0\n    for i in range(1, n + 1):\n        total += i * i\n    return total\n")
    check = CHECK_TEMPLATE.replace("{fname}", "sum_squares").replace("{cases}", repr(cases))
    return sid, "sum_squares", dict(n=n), prompt, solution, check


def t_count_vowels(rng, sid):
    s = " ".join(rng.choice(WORDS) for _ in range(rng.randint(2, 4)))
    cases = [(s, sum(1 for c in s.lower() if c in "aeiou")), ("", 0), ("SKY", 0)]
    prompt = ("Problem: Write a Python function `count_vowels(s)` that returns the number "
              "of vowels (a, e, i, o, u, case-insensitive) in the string s.")
    solution = ("def count_vowels(s):\n    \"\"\"Count vowels a/e/i/o/u, case-insensitive.\"\"\"\n"
                "    return sum(1 for c in s.lower() if c in 'aeiou')\n")
    check = CHECK_TEMPLATE.replace("{fname}", "count_vowels").replace("{cases}", repr(cases))
    return sid, "count_vowels", dict(s=s), prompt, solution, check


def t_reverse_words(rng, sid):
    words = rng.sample(WORDS, rng.randint(3, 6))
    s = " ".join(words)
    cases = [(s, " ".join(s.split()[::-1])), ("a", "a"), ("x y z", "z y x")]
    prompt = ("Problem: Write a Python function `reverse_words(s)` that reverses the order "
              "of whitespace-separated words in s (single spaces) and returns them joined "
              "by single spaces.")
    solution = ("def reverse_words(s):\n    \"\"\"Reverse word order.\"\"\"\n"
                "    return ' '.join(s.split()[::-1])\n")
    check = CHECK_TEMPLATE.replace("{fname}", "reverse_words").replace("{cases}", repr(cases))
    return sid, "reverse_words", dict(words=words), prompt, solution, check


def t_is_sorted(rng, sid):
    xs = rng.sample(range(-20, 40), 6)
    if rng.random() < 0.5:
        xs = sorted(xs)
    cases = [(list(xs), list(xs) == sorted(xs)), ([3, 1, 2], False), ([1, 2, 2, 5], True)]
    prompt = ("Problem: Write a Python function `is_sorted_asc(xs)` that returns True iff "
              "the list xs is non-decreasing (each element <= next), else False.")
    solution = ("def is_sorted_asc(xs):\n    \"\"\"True iff xs is non-decreasing.\"\"\"\n"
                "    return all(xs[i] <= xs[i + 1] for i in range(len(xs) - 1))\n")
    check = CHECK_TEMPLATE.replace("{fname}", "is_sorted_asc").replace("{cases}", repr(cases))
    return sid, "is_sorted_asc", dict(xs=xs), prompt, solution, check


def t_second_largest(rng, sid):
    xs = rng.sample(range(-50, 100), 7)
    cases = [(list(xs), sorted(set(xs))[-2]), ([10, 20], 10), ([1, 2, 3], 2)]
    prompt = ("Problem: Write a Python function `second_largest(xs)` that returns the "
              "second largest DISTINCT value in xs (all elements pairwise distinct).")
    solution = ("def second_largest(xs):\n    \"\"\"Second largest distinct value.\"\"\"\n"
                "    return sorted(set(xs))[-2]\n")
    check = CHECK_TEMPLATE.replace("{fname}", "second_largest").replace("{cases}", repr(cases))
    return sid, "second_largest", dict(xs=xs), prompt, solution, check


def t_gcd(rng, sid):
    a, b = rng.randint(21, 360), rng.randint(21, 360)

    def gcd_ref(x, y):
        while y:
            x, y = y, x % y
        return x

    cases = [(a, b, gcd_ref(a, b)), (17, 5, 1), (48, 36, 12)]
    prompt = ("Problem: Write a Python function `gcd_calc(a, b)` that returns the greatest "
              "common divisor of the positive integers a and b (Euclidean algorithm or equivalent).")
    solution = ("def gcd_calc(a, b):\n    \"\"\"Greatest common divisor.\"\"\"\n"
                "    while b:\n        a, b = b, a % b\n    return a\n")
    check = CHECK_TEMPLATE.replace("{fname}", "gcd_calc").replace("{cases}", repr([((a, b), e) for (a, b, e) in cases]))
    return sid, "gcd_calc", dict(a=a, b=b), prompt, solution, check


def t_fizzbuzz(rng, sid):
    n = rng.randint(16, 99)

    def fb(k):
        if k % 15 == 0:
            return "FizzBuzz"
        if k % 3 == 0:
            return "Fizz"
        if k % 5 == 0:
            return "Buzz"
        return str(k)

    cases = [(n, fb(n)), (3, "Fizz"), (5, "Buzz"), (15, "FizzBuzz"), (7, "7")]
    prompt = ("Problem: Write a Python function `fizzbuzz_word(n)` that returns 'FizzBuzz' if n "
              "is divisible by 15, 'Fizz' if divisible by 3, 'Buzz' if divisible by 5, else the "
              "decimal string of n.")
    solution = ("def fizzbuzz_word(n):\n    \"\"\"Classic fizzbuzz rule.\"\"\"\n"
                "    if n % 15 == 0:\n        return 'FizzBuzz'\n"
                "    if n % 3 == 0:\n        return 'Fizz'\n"
                "    if n % 5 == 0:\n        return 'Buzz'\n"
                "    return str(n)\n")
    check = CHECK_TEMPLATE.replace("{fname}", "fizzbuzz_word").replace("{cases}", repr(cases))
    return sid, "fizzbuzz_word", dict(n=n), prompt, solution, check


def t_max_diff(rng, sid):
    xs = [rng.randint(-40, 60) for _ in range(6)]
    cases = [(list(xs), max(xs) - min(xs)), ([5], 0), ([1, 9], 8)]
    prompt = ("Problem: Write a Python function `max_diff(xs)` that returns the difference "
              "between the maximum and minimum values in the non-empty list xs.")
    solution = ("def max_diff(xs):\n    \"\"\"max(xs) - min(xs).\"\"\"\n"
                "    return max(xs) - min(xs)\n")
    check = CHECK_TEMPLATE.replace("{fname}", "max_diff").replace("{cases}", repr(cases))
    return sid, "max_diff", dict(xs=xs), prompt, solution, check


CHECK_TEMPLATE = '''import sys

def fail(msg):
    sys.stderr.write("PILOTCHECK-FAIL: " + str(msg) + "\\n")
    sys.exit(1)

try:
    from impl import {fname}
except Exception as e:
    fail("import impl: %s" % e)

cases = {cases}
for i, (args, expected) in enumerate(cases):
    if not isinstance(args, tuple):
        args = (args,)
    try:
        got = {fname}(*args)
    except Exception as e:
        fail("case %d raised: %s" % (i, e))
    if got != expected:
        fail("case %d: got %r expected %r" % (i, got, expected))
print("PILOTCHECK-OK")
'''

TEMPLATES = [t_affine, t_clamp, t_sum_squares, t_count_vowels, t_reverse_words,
             t_is_sorted, t_second_largest, t_gcd, t_fizzbuzz, t_max_diff]


def build_samples(seed: int, n: int):
    rng = random.Random(seed)
    picks = [rng.randrange(len(TEMPLATES)) for _ in range(n)]
    samples = []
    for i, t_idx in enumerate(picks):
        sid, template, params, prompt, solution, check = TEMPLATES[t_idx](rng, f"pilot-{i:04d}")
        samples.append(dict(sample_id=sid, category=CATEGORY, template=template,
                            params=params, seed=seed, prompt=prompt,
                            solution=solution, check=check))
    return samples


def selftest(samples):
    import tempfile, os
    ok = True
    with tempfile.TemporaryDirectory() as td:
        for s in samples:
            impl = Path(td) / f"{s['sample_id']}_impl.py"
            chk = Path(td) / f"{s['sample_id']}_check.py"
            impl.write_text(s["solution"])
            chk.write_text(s["check"])
            runner_dir = Path(td) / f"{s['sample_id']}_dir"
            runner_dir.mkdir()
            (runner_dir / "impl.py").write_text(s["solution"])
            (runner_dir / "check.py").write_text(s["check"])
            r = subprocess.run([sys.executable, "check.py"], cwd=runner_dir,
                               capture_output=True, text=True, timeout=30)
            status = "PASS" if r.returncode == 0 and "PILOTCHECK-OK" in r.stdout else "FAIL"
            print(f"  selftest {s['sample_id']} ({s['template']}): {status}")
            if status != "PASS":
                ok = False
                print(r.stderr[:500])
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", default="pilot-local")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--out", default=None, help="staging dir; writes corpus.jsonl inside")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{5,80}$", args.run_id):
        ap.error("run-id must be 6-81 chars [A-Za-z0-9._-]")
    seed = args.seed if args.seed is not None else abs(hash((args.run_id, "archx-pilot-v1"))) % (2**31)
    samples = build_samples(seed, args.n)

    if args.selftest:
        if not selftest(samples):
            print("SELFTEST: FAILED")
            return 1
        print(f"SELFTEST: {len(samples)}/{len(samples)} samples pass locally")
        if args.out is None:
            return 0

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    corpus = out_dir / "corpus.jsonl"
    with corpus.open("w") as fh:
        for s in samples:
            fh.write(json.dumps(s, ensure_ascii=False, sort_keys=True) + "\n")
    h = hashlib.sha256(corpus.read_bytes()).hexdigest()
    print(f"generate_corpus: wrote {len(samples)} samples to {corpus} (sha256 {h[:16]}…)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
