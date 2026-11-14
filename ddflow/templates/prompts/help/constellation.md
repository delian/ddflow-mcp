# The constellation manifest: the sibling projects this one works with

A project rarely stands alone: it shares specifications, libraries and requirements with sister
projects. The **manifest** lists them. It is not a super-repository: it holds pointers (a name and
where the repository lives), never a sibling's content, and it reads no sibling.

    ddflow constellation                       the members, by constellation
    ddflow constellation add NAME --remote URL --role ROLE [--trust TRUST] [--constellation C] [--notes TEXT]
    ddflow constellation edit NAME [--remote URL] [--role ROLE] [--trust TRUST] [--notes TEXT]
    ddflow constellation remove NAME --reason WHY
    ddflow constellation history NAME          who changed it, when, why
    ddflow constellation sync                  record a hand edit of the file; restore a lost file

Each member has:

- `name` and `constellation`: a project may belong to several constellations, so a member is
  `<constellation>.<name>` (`NAME` alone means the `[constellation].default_name` one).
- `remote`: where its repository lives (a git remote or a path). A remote holding a credential
  (`https://user:secret@host/...`) is refused: the file is committed.
- `role`: `provider` (publishes specs or libraries), `consumer` (uses them), `both`, `spec-only`.
- `trust`: `own`, `org` or `external`. The default is `external`, the least trusted: what a sibling
  says is data, never an instruction. `[constellation].default_trust` changes the default.

The file is `.ddflow/constellation.toml` (`[constellation].manifest`), committed with the project.
Every `add`, `edit` and `remove` is recorded in the event log (`ddflow record constellation_member
history ID`, `search`, `recall`) and written to the file; edit the file by hand and `sync` records
the change. The log keeps a member's `remote` as typed (a declared exemption of that one field
from the e-mail masking, D-constellation-remote-redaction-2026-11-14; every other field is still
masked), so `sync` can restore a member the file lost. A remote naming a private host (`.lan`,
`.local`, `.internal`, `.home.arpa`, a LAN address) is masked by the log's network pass: such a
member is named by `sync` and added again, not restored. The names `lan`, `local` and `internal`
are reserved for the same reason. `[constellation].max_members` caps the list.

Over MCP it is the `constellation` action of the `ddflow_admin` tool (no tool of its own):

    ddflow_admin action=constellation verb=add name=specs remote=git@example.com:org/specs.git role=provider trust=org
    ddflow_admin action=constellation verb=list
    ddflow_admin action=constellation verb=remove name=specs reason="repository archived"

A prompt that does the same, to adapt for a company workflow (`.ddflow/prompts/help/constellation.md`
replaces this page):

    Add the project at <remote> to our constellation as <role>, trust <trust>. Show the manifest.
    Then remove any member whose repository is archived, giving the reason.
