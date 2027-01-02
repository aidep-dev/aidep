#!/usr/bin/env python3
"""Block Next.js runs that would use Turbopack.

Turbopack's Apple Silicon binaries leak non-reclaimable MAP_JIT memory
(vercel/next.js#92052) and caused three kernel panics on this Mac on 2026-07-24.
Exit 2 blocks the tool call and returns stderr to Claude.
"""
import json
import os
import re
import sys

try:
    payload = json.load(sys.stdin)
    cmd = payload.get("tool_input", {}).get("command") or ""
    cwd = payload.get("cwd") or os.getcwd()
except (json.JSONDecodeError, TypeError, AttributeError):
    sys.exit(0)  # malformed payload: never block on it

if not isinstance(cmd, str) or not isinstance(cwd, str):
    sys.exit(0)

HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2\s*$", re.S | re.M)  # group 3: shell after the opener
NEXT = re.compile(r"\bnext(@[\w.^~*-]+)?\s+(dev|build)\b")
SEPARATOR = re.compile(r"&&|\|\||[;|\n]|(?<![<>])&(?!>)")
RUNNER = re.compile(
    r"\b(?:npm|pnpm|yarn|bun)(?:\s+-{1,2}[\w-]+(?:[= ]\S+)?)*\s+(?:run(?:-script)?\s+)?([\w:.][\w:.-]*)"
)
CHDIR = re.compile(r"(?:\bcd|\bpushd|--prefix|--cwd|--dir|\s-C)\s+(['\"]?)([^\s'\";&|]+)\1")
# Commands whose quoted arguments are text or a search pattern, never something to run.
TEXT_ONLY = r"(?:git(?:\s+-[cC]\s+\S+)*\s+(?:commit|log|grep|tag)|gh\s+(?:pr|issue)|[ef]?grep|rg)\b"
SEGMENT = re.compile(r"(?:\"(?:\\.|[^\"\\])*\"|'[^']*'|\\.|[^;|&\n])+", re.S)
SUBSTITUTION = re.compile(r"\$\(|`|<\(")
QUOTE_IN_COMMENT = re.compile(r"(?:^|\s)#[^'\"]*['\"]")  # can pair up with one on a later line
PIPED_TO_SHELL = re.compile(r"\|\s*(?:\w+\s+)?(?:\S*/)?(?:ba|z|da)?sh\b")


def drop_mentions(cmd):
    """The command without the parts that only talk about one, like a commit message."""
    if PIPED_TO_SHELL.search(cmd) or any(map(QUOTE_IN_COMMENT.search, cmd.split("\n")[:-1])):
        return cmd

    def body(m):
        fed_to_text = re.search(r"(?:^|[;&|\n])\s*" + TEXT_ONLY + r"[^;&|\n]*$", cmd[: m.start()])
        runs = not m[1] and SUBSTITUTION.search(m[0])
        return "<<." + m[3] if fed_to_text and not runs else m[0]

    def segment(m):
        rest = re.sub(r"'[^']*'|\$\(\s*cat\s*<<\.\s*\)", "", m[0])
        return "" if re.match(r"\s*" + TEXT_ONLY, rest) and not SUBSTITUTION.search(rest) else m[0]

    return SEGMENT.sub(segment, HEREDOC.sub(body, cmd))


def args_after(text, end):
    """The arguments of the command that ends at `end`, up to the next command."""
    rest = text[end:]
    stops = [m.start() for m in (SEPARATOR.search(rest), NEXT.search(rest)) if m]
    return rest[: min(stops, default=len(rest))].strip()


def major(spec):
    """Major version for a spec that names exactly one, else 16: assume current."""
    found = re.fullmatch(r"[\^~=v]*(\d+)(?:\.[\w.+-]*)?", spec)
    return int(found[1]) if found else 16


def next_major(pkg):
    """Turbopack is the default bundler from Next 16. Before that, --webpack is not a flag."""
    deps = {**(pkg.get("devDependencies") or {}), **(pkg.get("dependencies") or {})}
    return major(str(deps.get("next", "")))


def starts_turbopack(text, installed):
    """True if any Next run in the text uses Turbopack. Each run needs its own --webpack."""
    return "--turbo" in text or any(
        "--webpack" not in args_after(text, m.end()) and (major(m[1][1:]) if m[1] else installed) >= 16
        for m in NEXT.finditer(text)
    )


def package(d):
    """The folder's package.json, or {} when there is none to read."""
    try:
        with open(os.path.join(d, "package.json")) as f:
            pkg = json.load(f)
    except (OSError, ValueError):
        return {}
    return pkg if isinstance(pkg, dict) else {}


def turbopack_script():
    """The package.json script this command starts that would run Turbopack, or None.

    Follows a script that calls another script. Arguments passed to a script
    land at the end of its body, which is where npm puts them.
    """
    for d, pkg in packages:
        scripts = pkg.get("scripts")
        calls, seen = [(m[1], args_after(cmd, m.end())) for m in RUNNER.finditer(cmd)], set()
        while calls:
            name, args = calls.pop()
            body = scripts.get(name) if isinstance(scripts, dict) else None
            key = (name, "--webpack" in args)
            if key in seen or not isinstance(body, str):
                continue
            seen.add(key)
            full = f"{body} {args}"
            if starts_turbopack(full, next_major(pkg)):
                return f'{os.path.join(d, "package.json")} script "{name}": {body}'
            calls += [(m[1], args_after(full, m.end())) for m in RUNNER.finditer(full)]
    return None


cmd = drop_mentions(cmd.replace("\\\n", " "))
moves = [os.path.join(cwd, os.path.expanduser(d)) for _, d in CHDIR.findall(cmd)]
packages = [(d, package(d)) for d in [cwd] + moves]
if moves and not packages[0][1]:
    packages.pop(0)  # started outside any project, so only where it moves to counts

# ponytail: pattern match, not a shell parser. Catches direct `next dev/build`,
# pinned forms like `npx next@latest dev`, and any --turbo flag. `npm run dev`
# hides the real command, so the script it names is read from package.json.
# Ceiling: a workspace runner (`turbo run dev`, `pnpm -r dev`) starts scripts in
# packages this never opens.
# A direct run goes by the newest Next of the folders involved. A folder that
# can't be read, like `cd $APP`, counts as 16.
direct = starts_turbopack(cmd, max(next_major(pkg) for _, pkg in packages))
script = None if direct else turbopack_script()

if direct or script:
    print(
        "Blocked: Turbopack leaks MAP_JIT memory on this Mac and has caused "
        "kernel panics (next.js#92052). "
        + (
            f"This starts {script}. Add --webpack to that script, then run it again."
            if script
            else "Re-run with --webpack, e.g. `next dev --webpack` or `next build --webpack`."
        ),
        file=sys.stderr,
    )
    sys.exit(2)
