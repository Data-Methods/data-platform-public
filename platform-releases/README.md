# Release Manifests

Each Platform Release has one Release Manifest here, `<Platform Version>.json`, tagged
`platform-release/<Platform Version>`. `dp-instance prepare --to <Platform Version>` reads it.
A published manifest and its tag never change.

| Field | Meaning |
| --- | --- |
| `schema_version` | `4`. A `dp-instance` that reads an older one names the release before it to upgrade with; a newer one names `dp-instance self update`. |
| `platform_version` | The Platform Version, `YYYY.N.P`; a Candidate Manifest's is `YYYY.N.P-rc.N`. |
| `dp_instance` | The exact `dp-instance` the release runs: `{"repo", "commit", "version"}`. An older one stops, naming `dp-instance self update --to <version>`. |
| `templates` | Each template the release names, by Template Repository Key: `{"repo", "commit", "version"}`. `repo` says where to fetch `commit`, `version` is its Template Version. The template's release notes are in that commit, `docs/releases/<Platform Version>.md`. |

A candidate names the Development Repository of each template built at its cut and of
`dp-instance`; publishing names each Release Repository at the same commits. The run-time
order isn't written: `dp-instance` computes it on every run from the components' declarations.

Every Platform Version is a required stop; fix releases never are. An instance moves to the
next Platform Version from any release of its current one.
