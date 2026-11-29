# Release Manifests

Each Platform Release has one Release Manifest here, `<Platform Version>.json`, tagged
`platform-release/<Platform Version>`. `dp-instance prepare --to <Platform Version>` reads it.
A published manifest and its tag never change.

| Field | Meaning |
| --- | --- |
| `schema_version` | `3`. |
| `platform_version` | The Platform Version, `YYYY.N` or `YYYY.N.P`. |
| `interface` | The contract number the release's components speak. A `dp-instance` that doesn't read it stops in one line naming the version that does. |
| `dp_instance` | `{"minimum": "<version>"}`: the oldest `dp-instance` that runs the release, the one its candidate ran. An older one stops, naming `dp-instance self update --to <version>`. Absent, no version is refused. |
| `sources` | Each template the release covers and its exact release commit. The template's release notes are in that commit, `docs/releases/<Platform Version>.md`. |
| `versions` | Each template's Template Version, keyed as `sources`. Optional: `dp-instance status` reads each repository's version from the repository. |
| `order` | The repositories in the order they run. An instance without a repository skips it. |

A manifest at schema version 2 names no `interface`: its release speaks contract number 1.

Every Platform Version is a required stop; fix releases never are. An instance moves to the
next Platform Version from any release of its current one.
