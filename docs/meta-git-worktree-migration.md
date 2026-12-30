# Git lower migration and rollback

## Runtime layout

- `/data/meta-git/repos/root.git`: root `anifin-meta` object database.
- `/data/meta-git/repos/<year>.git`: annual metadata object databases.
- `/data/meta-git/worktrees/<commit>-<id>`: immutable generation containing the
  root Git checkout and annual checkouts projected into their public metadata
  paths. Annual checkouts use sparse patterns that omit image payloads while
  retaining `.anifin-stat` files.
- `/data/meta-git/worktree`: symlink to the active generation and the only Git
  lower passed to the main, quarter, and followed-library FUSE views.
- `/data/.anifin-overlay/upper`: persistent writable upper, preserved on every
  metadata migration and lower update.
- `/data/meta-git/state.json`: active root commit and annual metadata/media
  gitlink state used by the API and image stat resolver.

Git operations use `git --git-dir=<repo> --work-tree=<generation>` with a
generation-private index. The root repository's `meta/*` gitlinks are excluded
from the public sparse checkout; annual repositories supply their files at the
same public paths used by Jellyfin. Media repositories stay blobless and their
image objects continue to download only after an image stat is requested.

## Migration

On first startup, the supervisor runs `ensure_image_base` before mounting FUSE.
The embedded root base and annual blobless repositories seed `/data/meta-git`.
The image's `builtin_meta` tree already is the base commit's worktree, so the
initial `/data/meta-git/worktree` symlink points at it directly without copying
or fetching blobs. The first successful online sync copies that tree into a
generation and checks out only the Git diff from the base commit; if it fails,
the image lower stays active. If an older image did not contain annual Git
bases, the packaged `builtin_meta` tree remains the offline base while the
first successful online sync fetches annual commits and publishes a complete
generation.

When old `/data/meta-official` exists, the new runtime reuses its root and
annual Git object stores where they contain the required commits. It never
copies `versions/current` delta files into the Git generation. After the new
base or synced generation and state file are durable,
`/data/meta-official` is atomically moved to a timestamped directory under
`/data/.anifin-rollback/`. The upper and legacy data-import marker are left in
place. Confirm the new install before deleting the archive.

If the image base commit changes, the new root repository is seeded from that
image's base. A new generation is prepared from the new base and all available
annual gitlinks. The old active generation remains pointed to until the new
generation is ready. If checkout or FUSE remount fails, the previous symlink
and readable tree remain active. The upper is never reset.

## Rollback

For an application release that expects the retired layout:

1. Stop the application so no metadata sync is running.
2. Move the archived `meta-official-<timestamp>` directory back to
   `/data/meta-official` (preserve the archive name until the rollback is
   verified).
3. Install the previous application release and restart it.
4. Confirm `meta-official/current`, the old state file, the upper contents, and
   the Jellyfin libraries before deleting `/data/meta-git`.

For a failed metadata update while staying on the new release, no app rollback
is needed: failed preparation leaves `/data/meta-git/worktree` on the previous
generation. A FUSE remount timeout restores the previous symlink and requests a
second remount to it.

## Test and release checks

- Root checkout replaces and deletes files and empty directories without
  lower whiteout devices.
- Annual gitlink updates replace only the changed annual tree; deleted works
  disappear, other years remain, and image payloads stay absent while stat
  sidecars remain visible.
- Blobless root/year fetches retain retry behavior. Offline startup uses the
  image base or the last active generation.
- FUSE gets one lower plus upper for the main, current-quarter, and followed
  views. Series aggregation, quarter switching, and upper copy-up/deletion
  behavior remain covered by their existing tests.
- FUSE hides a work directory (category/quarter/work) and top-level series
  directory when the work is absent from the Git lower, even if upper still
  contains stale files; upper data is never deleted, and additions inside a
  lower-present work remain visible.
- Fault injection at checkout and FUSE remount keeps the prior generation
  readable. Migration tests preserve upper and archive legacy metadata.
- CI LPK and Docker builds include root and annual blobless base repositories
  under `/app/meta_git/base.git` and `/app/meta_git/years/`.
- On production, verify `/api/meta/sync` reports the active root and annual
  commits, `/api/meta/storage/layers` shows one Git lower, and no
  `meta-official/versions/current` path is active.

Production acceptance additionally checks the stale `百姓贵族 第二季 (2023)`
directory and `e1392f184b9a` library item are absent, Jellyfin has no duplicate
Series, Demon Slayer S04/S05 remain readable, image stat still downloads media
on demand, and `/api/about` reports the new app version.
