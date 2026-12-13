# Symbol-Outline Size Report (ISS-021)

## Question

How much smaller is an `outline` observation than a full `view` observation
for the same real file, using identical tool plumbing (including the
observation byte cap machinery)?

## Method

Measured with `CoreToolRegistry` rooted at the repository root
(`D:\Coding-Agent-Runtime`):

```python
from pathlib import Path
from codeagent.tools import CoreToolRegistry

reg = CoreToolRegistry(Path("."))
for p in ["src/codeagent/tools.py", "src/codeagent/runner.py", "src/codeagent/sandbox.py"]:
    view = reg.execute("view", {"path": p})
    outline = reg.execute("outline", {"path": p})
    print(p, len(view.output.encode()), len(outline.output.encode()))
```

Sizes are UTF-8 byte lengths of the tool `output` strings. Ratio is
`outline_bytes / view_bytes`.

## Results

| File | View bytes | Outline bytes | Ratio | Symbols listed |
|------|-----------:|--------------:|------:|---------------:|
| `src/codeagent/tools.py` | 16,434 | 1,078 | 0.0656 | 25 |
| `src/codeagent/runner.py` | 9,049 | 292 | 0.0323 | 6 |
| `src/codeagent/sandbox.py` | 13,511 | 742 | 0.0549 | 18 |

## Interpretation

- Outline observations are **3–7% of full-view size** (a ~15–31× reduction)
  on these files, while still listing every class/function/method with its
  1-based line range.
- The ratio grows with symbol count (tools.py has the most symbols and the
  largest ratio), so files with very many small symbols will see less than
  the maximum saving — but the outline remains far cheaper than viewing
  whole bodies.
- Line ranges come from the Python AST (`end_lineno`), starting at the
  decorator line when a definition is decorated; unparseable Python falls
  back to a regex extractor, and non-Python files use a generic regex
  extractor (start line only).

## Acceptance Criteria

- [x] Outline output correctly lists symbols with line ranges.
- [x] Outline-to-full size ratio documented for three files (this report).
