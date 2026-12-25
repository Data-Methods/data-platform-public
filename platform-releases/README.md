# Release Manifests

Each Platform Release has one Release Manifest, `<Platform Version>.json`, and one notes file,
`<Platform Version>.md`, tagged `platform-release/<Platform Version>`. This folder holds the
current and previous Platform Versions'. Every release's files stay at its tag, such as
`https://github.com/Data-Methods/data-platform-public/tree/platform-release/2026.9.0/platform-releases`,
and `dp-instance` reads each release from its tag. A published manifest and its tag never change.

| Field | Meaning |
| --- | --- |
| `schema_version` | `4`. A `dp-instance` that reads an older one names the release before it to upgrade with; a newer one names `dp-instance self update`. |
| `platform_version` | The Platform Version, `YYYY.N.P`; a Candidate Manifest's is `YYYY.N.P-rc.N`. |
| `dp_instance` | The exact `dp-instance` the release runs: `{"repo", "commit", "version"}`. An older one stops, naming `dp-instance self update --to <version>`. |
| `templates` | Each template the release names, by Template Repository Key: `{"repo", "commit", "version"}`. `repo` says where to fetch `commit`, `version` is its Template Version. |

A candidate names the Development Repository of each template built at its cut and of
`dp-instance`; publishing names each Release Repository at the same commits. The run-time
order isn't written: `dp-instance` computes it on every run from the components' declarations.

Every Platform Version is a required stop; fix releases never are. An instance moves to the
next Platform Version from any release of its current one.
