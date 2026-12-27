# Memory and privacy

## `<private>` spans

Wrap words you never want stored in `<private>...</private>`. The span is removed
before any record is written: session prompt and note, `memory add`, `lesson add`, and every
free-text field of the committed event log. Removed, not masked: neither the text nor its
length survives. Every command that left a span out says `private span(s) stripped`, on stderr when
it has no line of its own for it; over MCP the reply says it.

Malformed marks fail closed:

- an unclosed `<private>` strips to the end of the text;
- spans nest: `<private>a<private>b</private>c</private>d` keeps only `d`;
- a stray `</private>` (its opening lost) strips everything before it;
- a mark cut off before its `>` (`keep <private word` and then a new line, another `<` or the end)
  is still a mark.

Tags are case-insensitive and tolerate inner blanks. Only the bare word is a mark: a tag that says
more, such as `<private/header.h>` or `<private key>`, is ordinary text and is stored. The function is
`ddflow.core.redact.strip_private`; it runs before the redaction profile.

## Command output and the caller's environment

A command's output is stored (a gate's tail, a CI result, a repro bundle), and a traceback can print
the whole environment. While `[log].redact_builtin_shapes` is on, the values of the caller's
variables are masked in it: those named like a secret (`[gates].secret_name_patterns`) or an identity
(`ACCOUNT`, `ORG`, `ORGANIZATION`, `TENANT`, `EMAIL`, `UUID` as a word of the name), and any value
that is a UUID. A secret-named value is masked however short it is, unless it is a switch word
(`true`, `off`, ...); otherwise paths and values under 8
characters are left, and so is a UUID in a session id variable (`..._SESSION_ID`). Cloud account ids are
also matched by their shape, the rule `.gitleaks.toml` runs. The event-log commit runs no hooks, so
it applies `[enforce].event_secrets` itself: under `block`, a shard with a new line that looks like a
credential is left out, and the note names the shard and line.
