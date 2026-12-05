# Security policy

## Supported versions

Only the latest release receives fixes.

## Reporting a vulnerability

Please report a vulnerability privately through GitHub: on the repository page, open the Security tab and choose "Report a vulnerability". Do not open a public issue for it.

Include the version, what you expected, what happened and a way to reproduce it. A seed from the simulator is ideal if the problem is a broken invariant.

You can expect an acknowledgement within a week. This is a small project maintained by one person, so fix times vary with severity.

## Scope

In scope: a way to execute a write without a matching approval, to execute one twice, to bypass the fencing epoch, to read the binding key from logs, spans or errors, or to make tool output act as an instruction.

The [threat model](docs/threat-model.md) lists the assumptions and the known limits; a finding that falls inside a documented limit is still welcome as a report but is not a new vulnerability.
