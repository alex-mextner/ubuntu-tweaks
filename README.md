# ubuntu-tweaks: archived Ubuntu worktrees

Private recovery snapshots captured on 2026-12-05. These archival refs do not indicate merge, release or deployment.

Original project: github.com/alex-mextner/ubuntu-tweaks

## Restore

Each source payload is a standard gzip-compressed POSIX tar. Extract every numbered part into a new empty directory. The worktree directory preserves the selected source files with exact bytes, modes and symlink strings. Exactly three approved ignored CPython cache payloads are omitted from snapshot04ccfba0a669; its generated_omissions record binds the original receipt, cache headers, corresponding preserved source files and approval. Original raw archives remain locally retained pending cleanup proof. Original Git pointer files remain inert under original-gitfiles; do not activate obsolete absolute paths. The git-metadata and common-metadata directories preserve raw copied state. JSON manifests record the original source identities, all index stages, missing tracked paths, hashes and exact archive members. Source HEAD, index-stage trees and other required Git state are pinned under refs/wip/ubuntu-backup-20261205. Original copied common Git stores remain untouched by this batch.
