# Constellations

A constellation is a set of sister projects that share specifications, libraries, requirements
or integration documents. ddflow records the set in a committed manifest and, in later steps,
the specs, change requests and baselines that cross the project boundary (decision
`D-constellation`, `docs/ddflow/decisions/constellation.md`).

## The manifest

`.ddflow/constellation.toml` lists the members, one `[[member]]` each:

```toml
[[member]]
constellation = "payments"      # optional; [constellation].default_name when left out
name = "specs"
remote = "git@example.com:org/specs.git"
role = "provider"               # provider | consumer | both | spec-only
trust = "org"                   # own | org | external (default external)
```

It is not a super-repository: it holds pointers, never a sibling's content, and nothing reads a
sibling yet. A project may belong to several constellations: list the same name under each.
`remote` never holds a credential (such a value is refused: the file is committed).

## Changing it

```
ddflow constellation add specs --remote git@example.com:org/specs.git --role provider --trust org
ddflow constellation edit specs --trust own
ddflow constellation edit payments.specs --trust own   # or --constellation payments
ddflow constellation remove specs --reason "repository archived"
ddflow constellation history specs
ddflow constellation sync        # after a hand edit of the file
```

Over MCP: `ddflow_admin action=constellation verb=<verb> name=... `. Each change is an event
(`def.recorded`, `def.updated`, `def.retired` of the record kind `constellation_member`), so
history, `ddflow search`, `ddflow recall` and the `ddflow://records/constellation_member`
resources work with no code of their own. The log redacts e-mail-shaped text, so an ssh remote
is whole in the file only; `sync` does not restore such a member from the log.

## Knobs

| knob | default | meaning |
| --- | --- | --- |
| `[constellation].manifest` | `.ddflow/constellation.toml` | the file, inside the project |
| `[constellation].default_name` | `default` | the constellation a member joins when none is named |
| `[constellation].default_trust` | `external` | the trust a new member gets |
| `[constellation].max_members` | `100` | the most live members |

Set them in `.ddflow/config.toml`, with `ddflow config`, or per organisation.
