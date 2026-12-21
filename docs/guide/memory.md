# Memory and privacy

## `<private>` spans

Wrap words you never want stored in `<private>...</private>`. The span is removed
before any record is written: session prompt and note, `memory add`, `lesson add`, and every
free-text field of the committed event log. Removed, not masked: neither the text nor its
length survives. The command says `N private span(s) stripped`.

Malformed marks fail closed:

- an unclosed `<private>` strips to the end of the text;
- spans nest: `<private>a<private>b</private>c</private>d` keeps only `d`;
- a stray `</private>` (its opening lost) strips everything before it.

Tags are case-insensitive and tolerate inner blanks. The function is
`ddflow.core.redact.strip_private`; it runs before the redaction profile.
