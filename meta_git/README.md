# Metadata Git lower

`base.git` and the blobless annual repositories under `years/` are embedded in
the image. At startup they seed `/data/meta-git/repos`; Git checks out the root
commit and annual gitlinks into a generation under `/data/meta-git/worktrees`.
The `worktree` symlink names the active generation. FUSE merges that one
read-only lower with `/data/.anifin-overlay/upper`.

Updates fetch root and annual commits, keep image files sparse so `.anifin-stat`
can trigger media downloads on demand, and build a new generation using private
indexes. The worktree symlink is switched atomically. The old generation stays
available until FUSE confirms its remount; a timeout restores the old symlink.

The runtime state is `/data/meta-git/state.json`. The retired
`/data/meta-official` store is moved to `/data/.anifin-rollback/` after the new
lower is durable. Keep that archive through production verification. To roll
back to a release that expects the old layout, stop the app and restore the
archived directory to `/data/meta-official`; the writable upper is unchanged.
After the rollback window, the archive can be deleted.

See [the migration and rollback runbook](../docs/meta-git-worktree-migration.md)
for operations and acceptance checks.
