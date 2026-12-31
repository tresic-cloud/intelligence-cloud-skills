# Intelligence Cloud skills

> These skills work only with an Intelligence Cloud account and are provided as is, without support. Commands and files may change between versions.

| Skill | For | Runs in |
|---|---|---|
| [Your calls](plugins/ic/README.md) (`/ic`) | People who use Intelligence Cloud: ask about your own calls, tasks and alerts. Read-only | Claude Code; as a [desktop extension](https://docs.intelligence.cloud/use-ai/access), Claude chat on a Mac or Windows computer |
| [Admin skill](plugins/ic-admin/README.md) (`/ic-admin`) | A partner's administrators: set up, change, check and quote customers | Claude Code |

```
/plugin marketplace add tresic-cloud/intelligence-cloud-skills
```

Then install the one you need:

```
/plugin install ic@intelligence-cloud
/plugin install ic-admin@intelligence-cloud
```

See `LICENSE`. Use of the Intelligence Cloud API is governed by the API and SDK Terms at
https://docs.intelligence.cloud/terms/api and by your agreement with Tresic or with your provider.
