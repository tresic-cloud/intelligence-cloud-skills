# Intelligence Cloud

> Provided as is, without support. It works only with your own Intelligence Cloud user account. Not available to healthcare
> organizations.

Ask Claude about your own business calls: find a call, see what you talked about last time, check open tasks and alerts,
and see what customers are calling about. It only reads. Type `/ic`, or just ask.

## Install

In Claude Code, or the Code tab of the Claude desktop app, on your own computer. You need
[uv](https://docs.astral.sh/uv/getting-started/installation/), a small free tool that fetches the rest.

```
/plugin marketplace add tresic-cloud/intelligence-cloud-skills
/plugin install ic@intelligence-cloud
/reload-plugins
```

For Claude chat on a Mac or Windows computer, with nothing else to install, use the desktop extension instead:
https://docs.intelligence.cloud/use-ai/access

Then type `/ic`. The first time, a window tells you what keeping an API key on this computer means and asks you
to accept it. Then you create a key on the API Keys page (Full access, 90 days), paste it into a private window, and
confirm that the account is yours.

## Updates

Turn on automatic updates once: type `/plugin`, open **Marketplaces**, choose **intelligence-cloud**, then **Enable
auto-update**. Without it, Claude says when a new version is out and installs it when you say yes.

## Your key and your calls

- The key stays in your computer's keychain and is sent only to the Intelligence Cloud service. It never goes in the chat. Other
  programs you run on the computer, Claude Code included, could read it: use a computer you trust.
- A key lasts at most 90 days. Claude reminds you from 14 days before.
- No call content is saved on your computer by the skill. Your conversation, answers included, stays in your Claude history.
- It works only when the disk is encrypted (FileVault or BitLocker).
- To stop: remove the plugin and revoke your key at https://app.intelligence.cloud/api-keys.

## Licence

See `LICENSE`. Use of the API is governed by https://docs.intelligence.cloud/terms/api and by your agreement with your
provider.
