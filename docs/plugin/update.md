# Managing Updates

Keep your plugins up to date with the latest features and security patches.

## Checking for Updates

Check all installed plugins against the marketplace in a single request
(`POST /app/marketplace/plugins/updates`, authenticated with your API key —
run `xcli login` first).

Only **installable** versions are ever proposed: approved by the security
pipeline and not yanked. "Latest" is the highest version number (stable
releases first), not the most recently published one.

```bash title="Check Updates"
xcli plugin update check
```

| Status | Meaning |
|---|---|
| `up to date` | The installed version is the latest installable one. |
| `update available` | A newer installable version exists. |
| `yanked — update required` | The installed version was withdrawn (e.g. a security issue): update now. |
| `withdrawn — downgrade required` | The installed version is no longer approved and the newest installable one is older: `apply` moves back to it. |
| `not on marketplace` | Local plugin, or not visible with your API key. |
| `key not allowed` | Your key is bound to another deployment project. |

## Applying Updates

The `update apply` command allows you to update a single plugin or your entire fleet.

### Update a Single Plugin

```bash
xcli plugin update apply my-plugin
```

### Update All Plugins

```bash
xcli plugin update apply --all
```

### Safe Updates (Dry Run)

See which plugins would be updated and to what versions without actually downloading anything.

```bash
xcli plugin update apply --all --dry-run
```

### Integrity checks

Every update is verified before anything is written to disk:

1. the HMAC signature of the archive (your signing key);
2. the code fingerprint: the marketplace checks that the code downloaded from
   GitHub is exactly the code its pipeline validated, and returns it in
   `X-Merkle-Root`; xcli refuses the update if it differs from the
   fingerprint announced by the update check.

If the download or a check fails, the previous version is restored. The
fingerprint is recorded in `.xcore-registry.json` (`merkle_root`).

### Targeting a Version

```bash
xcli plugin update apply my-plugin --version 2.0.0
```

!!! warning "Breaking Changes"
    `xcli plugin update apply` prints the first line of each newer version's changelog before installing.
    Always review the changelog on the marketplace before updating critical plugins. You can view the latest info using `xcli plugin marketplace info`.

## Service extensions

The same commands exist for marketplace service extensions:

```bash
xcli service update check
xcli service update apply --all
```
