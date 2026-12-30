# docker-backup

`docker-backup` puts **one Docker app** back to an earlier [restic](https://restic.net) backup: its data, the exact image version it ran then, or both. If that didn't help, `docker-backup revert` undoes it, and the app is back as it was.

It's made for a NixOS server whose containers are declared with `virtualisation.oci-containers` (Docker, one systemd service `docker-<Name>` each). One Python file, standard library only.

```
docker-backup                                                   asks which app, which backup, and what
docker-backup restore <app> version --backup 2027-01-03         only the version, the data stays
docker-backup restore <app> data                                --backup 2027-01-03   only the data, the version stays
docker-backup restore <app> both                                --backup 2027-01-03
docker-backup restore <app> version --image <name@sha256:...>   a version that isn't in a backup
docker-backup revert [app] [data|version]                       undo the last restore, or only that half of it
docker-backup unpin <app>                                       let it update again
docker-backup status                                            apps held at a version, restores that can be reverted
docker-backup list [app]                                        the backups and what the app ran in each, and its version changes
docker-backup files <app> [--backup ...]                        copy the data from a backup to a separate folder
docker-backup clean <app>                                       delete what was set aside
docker-backup versions                                          what every container runs, as JSON
```

## How it works

1. **Fetch first.** The data from the backup, the old image and the new system configuration are fetched and built while the app still runs.
2. **Set aside, don't delete.** The app is stopped, its folders are moved to `<aside>/<time>-<app>/before`, and the ones from the backup take their place.
3. **Hold the version.** The exact image is written to `container-versions.json` in the NixOS repository, applied and committed. The app stays there until `unpin`.
4. **Check** that the container runs, and is healthy if it has a health check.

If a step fails, everything is put back. After a power cut, `revert` finishes the job. `revert` undoes what the restore changed: for data, it deletes the restored folders and moves the old ones back; for a version, it returns to the same image as before, also when `:latest` has moved since then. The two are independent: after a version change, `revert` leaves the data as it is now, unless `--data-too` is given.

## What it needs

- `docker` (with the containerd image store, where an image's id is its registry digest), `systemctl`, `nix`, `git`, `du` and `cp` in `PATH`.
- **`restic-r2`**: restic with the repository and password already set. Backups have the tag `nightly` and hold the whole appdata folder, plus the output of `docker-backup versions` as a file, written just before each backup. Without that file only the data can be restored.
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

A JSON file, given as the first argument: `python3 docker-backup.py config.json <command>`.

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
| `busy_units` | systemd services (with timers) it must not run together with |
| `root` | `true`: refuse to run as another user |
| `health_seconds`, `steady_seconds` | how long to wait for the container, and how long it must run without a restart |

## Tests

```
python3 test_docker_backup.py
```

With fake `docker`, `restic-r2`, `systemctl` and `server-rebuild` in a temporary folder: every command, a failure and a power cut at the main steps, repeated restores, and a `:latest` that moved in between.

## License

MIT, see [LICENSE](LICENSE).
