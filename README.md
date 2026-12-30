# server-restore

`server-restore` puts **one Docker app** back to an earlier [restic](https://restic.net) backup: its data, the exact image version it ran then, or both. If that didn't help, `server-restore revert` undoes it, and the app is back as it was. It does the same with **any file or folder** in the backup, also outside the apps' data.

It's made for a NixOS server whose containers are declared with `virtualisation.oci-containers` (Docker, one systemd service `docker-<Name>` each). One Python file, standard library only.

## Version, data or both?

Each is restored and undone on its own: changing one leaves the other alone.

| Choose | When |
|---|---|
| `version` | The app is broken since an update. **Try this first:** nothing saved in the app is lost |
| `both` | The same, but the old version can't read the data any more, because the newer one has changed it. What was saved after the backup is lost |
| `data` | Something was deleted or damaged in the app, and no update is to blame |

## An app broke after an update

As root on the server:

1. **Look first:** `server-restore list PeaNUT` shows what the app runs now, and every backup with the version it ran then. The last backup before each update is marked:

   ```
   PeaNUT runs now: 5.23.0 (9c1b22d0)

   Backups, and what it ran then:
     7d0e9a12  2027-01-04 04:00 Mon  5.23.0 (9c1b22d0)
     51c3f8aa  2027-01-03 04:00 Sun  5.22.0 (43cfdfc8)  <- last before the change to 5.23.0 (9c1b22d0)
     c02b7716  2027-01-02 04:00 Sat  5.22.0 (43cfdfc8)
   ```

   An image that doesn't state a version shows when it was built. The code in brackets tells two builds apart.
2. **Restore:** `server-restore`. It asks for the app, the backup (with the same marks) and what to restore, shows what will happen, and changes nothing until you type `yes`.
3. **Did it help?**
   - **Yes:** the app stays on the old version and isn't updated. When a fixed version is out: `server-restore unpin PeaNUT`.
   - **No, the old version doesn't start or complains about its data:** `server-restore revert PeaNUT`, then restore `both`.
   - **No, the update wasn't the problem:** `server-restore revert PeaNUT`.
4. **When all is well:** `server-restore clean PeaNUT` deletes the data that was set aside. After that, the restore can't be reverted.

## A file or folder

Give its whole path instead of an app's name. It can be a single file in an app's data, or anything else in the backup:

```
server-restore list /etc/app/app.conf                        # what each backup has there. For a folder: also what's in it
server-restore restore /etc/app/app.conf --backup 2027-01-03
server-restore revert /etc/app/app.conf                      # undo it
```

- **What's there now is set aside,** and comes back with `revert`. A restored folder becomes exactly as in the backup: files made since then go away (`revert` brings them back).
- **What uses it is stopped meanwhile and started again:** the app whose data it's in, and the services in the setting `units`. It says which before you type `yes`. Anything else that uses the file, you restart yourself.
- **It refuses** a folder that's only partly in the backup (such as `/var/lib`), since the rest of it would disappear, and all the apps at once.
- **If the same files were restored twice in different ways** (an app, and a file in it), the newest has to be reverted first. It says so.

## Commands

`<app>` is a container's name, with capitals. Where it says `<app or path>`, a file or folder works too.

| Command | What |
|---|---|
| `server-restore` | asks what to restore |
| `server-restore restore <app> version --backup 2027-01-03` | only the version, from that day's backup. Without `--backup`: the latest |
| `server-restore restore <app> data --backup 2027-01-03` | only the data |
| `server-restore restore <app> both --backup 2027-01-03` | both |
| `server-restore restore <path> --backup 2027-01-03` | a file or folder |
| `server-restore restore <app> version --image <name@sha256:...>` | this exact version, such as a `from` line in `list` |
| `server-restore revert [app or path]` | undo the last restore |
| `server-restore revert <app> data` or `version` | undo only that half |
| `server-restore revert <app> --data-too` | after a version change: also go back to the data from before it |
| `server-restore unpin <app>` | update again: takes the newest version now. Can be reverted |
| `server-restore status` | apps held at a version, and restores that can be reverted |
| `server-restore list [app or path]` | the backups, what the app ran in each and its version changes, or what each has at the path |
| `server-restore files <app or path> --backup 2027-01-03` | puts a copy in a separate folder and changes nothing else: to look or compare first |
| `server-restore clean <app or path>` | deletes what was set aside |
| `server-restore versions` | what every container runs, as JSON, for the backup |

`--yes` skips the question.

## What happens to the data

| | Restore | Revert |
|---|---|---|
| **`data`** | The current folder is moved aside, not deleted, and the backup's folder takes its place. What was saved after that backup is gone from the app, but still in the folder set aside. | The folder set aside comes back. **The restored one is deleted, with everything saved since the restore.** |
| **`version`** | The app gets the exact version that ran at the time of the backup. The data stays (a copy is set aside). | The version from before the restore, often `:latest`: the same image as then, not a newer one. **The data stays as it is now**, unless you add `--data-too`. |

- **If a step fails,** everything is put back by itself. After a power cut in the middle, `status` says `UNFINISHED`: run `server-restore revert <app>`.
- **Restored more than once?** Each `revert` undoes one restore, the newest first. `revert <app> data` undoes the newest one that changed the data.
- **Old versions are downloaded again** from where they came from. If the maker has deleted one, the restore stops before changing anything.
- **The containers' env files** aren't touched. They can be restored by their path.
- It refuses to run during a backup or update, or within 15 minutes before one. To change a version, the NixOS repository must have no uncommitted changes.

## How it works

1. **Fetch first.** The data from the backup, the old image and the new system configuration are fetched and built while the app still runs.
2. **Set aside, don't delete.** The app is stopped, its folders are moved to `<aside>/<time>-<app>/before`, and the ones from the backup take their place.
3. **Hold the version.** The exact image is written to `container-versions.json` in the NixOS repository, applied and committed. The app stays there until `unpin`.
4. **Check** that the container runs, and is healthy if it has a health check.

## What it needs

- `docker` (with the containerd image store, where an image's id is its registry digest), `systemctl`, `nix`, `git`, `du` and `cp` in `PATH`.
- **`restic-r2`**: restic with the repository and password already set. Backups have the tag `nightly` and hold the whole appdata folder, plus the output of `server-restore versions` as a file, written just before each backup. Without that file only the data can be restored.
- **`server-rebuild build|switch`**: builds or applies the NixOS configuration.
- The NixOS configuration must read `container-versions.json` (`{"<Name>": "<name@sha256:...>"}`) and let it win over the container's `image`:

  ```nix
  options.virtualisation.oci-containers.containers = lib.mkOption {
    type = lib.types.attrsOf (lib.types.submodule ({ name, ... }: {
      options.image = lib.mkOption { apply = image: held.${name} or image; };
    }));
  };
  ```
- The aside folder on the same file system as appdata.

## Settings

A JSON file, given as the first argument: `python3 server-restore.py config.json <command>`.

| Key | What |
|---|---|
| `apps` | `{"<Name>": {"image": "<its normal image>", "folders": ["<folder in appdata>"]}}` |
| `appdata` | the folder with every app's data |
| `aside`, `files` | where replaced data is set aside, and where `files` puts copies |
| `repo` | the NixOS repository, with `container-versions.json` |
| `system` | the flake attribute of the system, such as `path:/etc/nixos#nixosConfigurations.server` |
| `git` | the git command, as a list (for example through `runuser`, if the repository belongs to another user) |
| `history` | text file with every version change |
| `versions` | where the output of `versions` is in the backups |
| `cache` | folder for what the backups say about versions, so `list` is quick |
| `excludes` | folders in appdata that aren't in the backups. An app whose whole folder is listed is never restored from one |
| `units` | optional, `{"<path>": ["<service>"]}`: what to stop and start when that path, or something in it, is restored |
| `busy_units` | systemd services (with timers) it must not run together with |
| `root` | `true`: refuse to run as another user |
| `health_seconds`, `steady_seconds` | how long to wait for the container, and how long it must run without a restart |

## Emergency: if the tool itself doesn't work

```bash
systemctl stop docker-<Name>
mv <appdata>/<folder> <somewhere on the same disk>/<folder>-before
restic-r2 snapshots                                          # pick an id
restic-r2 restore <id> --include <appdata>/<folder> --target /
systemctl start docker-<Name>
```

For the version, put the exact image in `container-versions.json`, such as `{ "Gitea": "gitea/gitea@sha256:..." }`, then run `server-rebuild` and commit. To undo: stop the container, delete the restored folder, move the old one back, set the file to `{}`, run `server-rebuild` and start the container.

## Tests

```
python3 test_server_restore.py
```

With fake `docker`, `restic-r2`, `systemctl` and `server-rebuild` in a temporary folder: every command, a failure and a power cut at the main steps, repeated restores, files and folders, and a `:latest` that moved in between.

## License

MIT, see [LICENSE](LICENSE).
