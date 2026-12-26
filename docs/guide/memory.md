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
