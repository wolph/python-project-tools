# python-project-tools

The tooling that releases the Python packages and keeps the files their
repositories share the same.

## Language

**Community file**:
A file in a package repository that tells contributors or their tools how to work there, such as the AI policy, the contribution guide or the agent instructions.
_Avoid_: shared file, boilerplate

**Template**:
The source text of a community file or a shared block, kept in this package.
_Avoid_: master copy

**Whole file**:
A community file whose complete text comes from one template.
_Avoid_: managed file

**Shared block**:
The part of a community file between two markers that is the same in every repository.
_Avoid_: universal file, common section

**Own part**:
The text of a community file outside its shared blocks, which belongs to the repository.
_Avoid_: repo-specific section, custom part

**Agent instructions**:
The community file that an AI agent reads before it works in a repository.
_Avoid_: agent rules, AI guidelines

**Target style**:
The style the agent instructions ask of new and changed code, whether or not the existing code follows it.
_Avoid_: house style, historic style
