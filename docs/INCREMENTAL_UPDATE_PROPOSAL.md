# Incremental update proposal

## Summary

Replace the current full-ZIP in-app update with a content-addressed incremental update. Keep the existing GitHub Releases download path, SHA-256 verification, staging, robocopy exclusion list and restart helper. Add a per-file install manifest at build time, generate small delta bundles for the latest releases, and fall back to the full ZIP whenever a delta cannot be safely applied.

This is a documentation proposal. No runtime behaviour changes in this PR.

## Why

Measured with real public release assets:

| Version pair | Full ZIP | Delta bundle | Download ratio | Rebuild verification |
| --- | ---: | ---: | ---: | --- |
| v0.2.6-85 → v0.2.7-88 | 146,066,326 B | 23,226,859 B | 15.9% | 1021/1021 files |
| v0.2.7-88 → v0.3.0-89 | 247,246,554 B | 102,998,169 B | 41.7% | 1055/1055 files |
| v0.2.6-85 → v0.3.0-89 | 247,246,554 B | 124,086,649 B | 50.2% | 1055/1055 files |

The v0.3.0-89 bundle is large because that release adds about 102 MB of new OpenVINO model files; those bytes are genuinely new and cannot be removed by any delta algorithm. For ordinary code/UI releases the measured saving is about 84%.

`bsdiff4` is effective on the packaged binary: `APAP-实机.exe` shrinks from 14,704,609 B to a 2,114,863 B patch, and `_internal/base_library.zip` from 1,333,717 B to a 914 B patch.

Two observed release-packaging details make path-based diffing unsafe: the ZIP root folder name changed between v0.2.6-85 and v0.2.7-88, and `THIRD-PARTY/` was renamed to `LICENSES/`. The delta planner must normalise the top-level directory and index old files by content SHA-256, not by path.

## Proposed format

Each release publishes the existing full ZIP plus delta bundles for the latest three stable bases:

```text
AzurPromilia-AutoPilot-vX.Y.Z-N.zip
delta-vX.Y.Z-N--vA.B.C-M.zip
```

A delta bundle is a ZIP containing an `apap-delta-v1` manifest plus payload files. Every target file has one record:

```json
{
  "path": "AzurPromilia-AutoPilot/_internal/base_library.zip",
  "size": 1333717,
  "sha256": "…",
  "op": "patch",
  "old_path": "AzurPromilia-AutoPilot/_internal/base_library.zip",
  "base_sha256": "…",
  "payload": "patches/0007.bin",
  "payload_sha256": "…",
  "payload_compressed": true
}
```

Operations:

| op | Meaning | Download |
| --- | --- | --- |
| `copy_self` | Same path and same hash; reuse local file | none |
| `copy_from` | Same content exists elsewhere in the old package | none |
| `patch` | Rebuild from a matching old file with bsdiff | small patch |
| `add` | Genuinely new file, zlib-compressed | yes |
| `delete` | Old-only file; remove at install time | none |

## Build-side changes

1. `tools/build_desktop.py`: after PyInstaller, write `_internal/install-manifest.json` with `{path, size, sha256}` for installed program files, excluding user-data paths. Take the version from `skibo/runtime_identity.make_build_info()` instead of a hard-coded constant.
2. Add `tools/build_delta.py`: normalise both ZIP roots, build a SHA-256 index of the base bundle, emit delta operations for the latest three bases, and produce `delta-<target>--<base>.zip`.
3. Release assets: keep the full ZIP and attach delta assets. List SHA-256 for every asset.
4. Dependency: `bsdiff4==1.4.4` (BSD). Update `NOTICE` and `LICENSES` accordingly.

## Client-side changes

1. `skibo/github_update.py`
   - `check_github_updates()` recognises delta assets and returns `update_strategy`, `delta_asset`, `full_asset`, `estimated_bytes`, `base_version`.
   - `UpdateDownloader` keeps the current host/path whitelist, GitHub `digest` verification, `.part` write, progress and cancel behaviour.
   - Add `DeltaApplier`: verify `base_manifest_digest`, verify each patch base hash, rebuild into staging, verify every target SHA-256.
2. `skibo/server/app.py`: `/api/updates/check` returns both strategies and sizes; `/api/updates/download` stays as-is; `/api/updates/apply` dispatches to delta or full apply.
3. Frontend update panel: show incremental and full sizes, default to incremental, report fallback clearly.
4. Keep the current robocopy `/XD` and `/XF` exclusion lists unchanged. Maps, configs, routes, records, logs and download caches must never be overwritten.

## Rollback and safety

Fall back to the full ZIP when:

- no delta asset matches the local version;
- `_internal/install-manifest.json` is missing (older installs);
- a base file hash does not match;
- any rebuilt target hash does not match;
- delta payload is larger than 80% of the full ZIP;
- path traversal or malformed manifest is detected.

All current protections remain: HTTPS host whitelist, official repo download path, GitHub asset digest, staged extraction, per-file SHA-256, path containment checks, and user-data exclusions.

## Acceptance criteria

- All three measured version pairs rebuild to byte-identical target trees.
- A simulated user `config.json`, map PNG and record file remain unchanged after install.
- Negative tests for wrong base hash, corrupted payload, path traversal and oversized delta all fall back to full update.
- `APAP-实机.exe` patch stays below 3 MB and `base_library.zip` patch below 10 KB for representative releases.

## Verification method

The measurements were produced by:

1. Downloading the public release ZIPs and comparing local SHA-256 with the GitHub API asset `digest`.
2. Building a SHA-256 manifest for every file in both ZIPs, normalising the top-level directory.
3. Generating delta operations and rebuilding every target file into staging.
4. Applying the staged tree with the same exclusion set used by the current update helper.
5. Verifying all target hashes and the unchanged user-data fixtures.
