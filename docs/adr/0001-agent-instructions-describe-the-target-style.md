# Agent instructions describe the target style

The shared block of `AGENTS.md` asks for things most of the existing code
doesn't do: a docstring on every function with tests included, an annotation
on every variable and one commit format for all packages. When the block was
written in December 2026, test functions had a docstring in 0 to 20% of the
cases in 9 of the 12 packages, and 8 to 28% of the assignments carried an
annotation in all but two of the packages measured. The block describes the
style the maintainer chose for new code instead of the style the code has, and
it is limited to new and changed code so a fix doesn't turn into a sweep.

## Considered options

- Describe the style of the code from before 2025: short commit subjects
  without a prefix, a docstring on 11 to 35% of the functions and annotations
  in a few of the packages. That style was the starting point, and the line
  length, the quotes, the f-strings, the module imports and the plain pytest
  functions come from it. For commits, annotations and docstrings the
  maintainer chose the stricter form instead.
- Describe only what all existing code already does. Rejected because the
  block would then say nothing about annotations, docstrings or commits.

## Consequences

Existing code that doesn't follow the block is brought in line as separate
work, one pull request per repository and rule. Until then the block and the
code disagree, and the block applies to anything a change touches.
