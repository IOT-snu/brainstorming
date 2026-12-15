"""Copy number macros from a generated numbers.tex into the report's \\newcommand block.
    python3 revision/tools/sync_macros.py <numbers.tex> <report.tex> [--write]
Prints every macro whose value changes, macros the report defines that numbers.tex lacks, and new ones."""
import re, sys

PAT = re.compile(r"\\newcommand\{\\([A-Za-z]+)\}\{((?:[^{}]|\{[^{}]*\})*)\}")
gen = dict(PAT.findall(open(sys.argv[1]).read()))
src = open(sys.argv[2]).read()
rep = dict(PAT.findall(src))
changed = []
def sub(m):
    k, v = m.group(1), m.group(2)
    if k in gen and gen[k] != v:
        changed.append((k, v, gen[k]))
        return "\\newcommand{\\%s}{%s}" % (k, gen[k])
    return m.group(0)
out = PAT.sub(sub, src)
for k, a, b in changed:
    print(f"CHANGE {k}: {a}  ->  {b}")
print("report-only (not regenerated):", sorted(k for k in rep if k not in gen and k[0].isupper() and len(k) > 3))
print("generated, not in report:", sorted(k for k in gen if k not in rep))
if "--add" in sys.argv:          # insert generated macros the report lacks, after its last generated one
    missing = [k for k in gen if k not in rep]
    last = None
    for m in PAT.finditer(out):
        if m.group(1) in gen:
            last = m
    if missing and last is not None:
        block = "".join("\n\\newcommand{\\%s}{%s}" % (k, gen[k]) for k in sorted(missing))
        out = out[:last.end()] + block + out[last.end():]
        print("added", len(missing))
if "--write" in sys.argv:
    open(sys.argv[2], "w").write(out); print("written")
