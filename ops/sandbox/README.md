# Isolated Python runner

This directory contains the fixed gVisor broker and container entrypoints. It is not a host Python execution tool.

- Install execute.py with LF newlines as /usr/local/libexec/ling-sandbox/execute, root:root, mode 0755. The shebang uses Python isolated mode.
- /etc/ling-sandbox.json is root-owned and contains only the immutable Docker image ID. User requests cannot select another image or runtime.
- Keep runsc and its gvisor-bin sidecars together. The dedicated Docker runtime is ling-runsc. Do not change the default runtime or restart the existing NapCat container.
- Native tool switches and sandbox.enabled block new requests. The broker enforces its hard caps independently.
- Every job is an ephemeral non-root container with network disabled and no production mounts. Its Python subprocesses remain in that container.
- Tests live in tests/test_sandbox.py, tests/test_storage.py and p4/harness-20261104. Recorded image/runtime hashes and actual isolation results are required before replacing the installed broker or image.

## Image v2 (2026-11-07)

- `build_image.py download` then `build_image.py build <tag>` on the server, from an ignored stage folder holding this directory's runner.py, exporter.py, extract_fonts.py and matplotlibrc.
- Wheels come only from the Tsinghua PyPI mirror and are checked one by one against pypi.org's sha256 (`requirements.lock`). jieba ships only an sdist: its sdist hash is checked, then it is built into a pure-Python wheel locally.
- graphviz and fontconfig are Debian trixie packages for the same pinned base. A throwaway container of that base downloads them with `apt-get install --download-only`, so apt checks the repository signatures. The file hashes are in `debs.lock`. The image itself is built with `--network=none`.
- Fonts: the Simplified Chinese faces of the server's Noto Sans/Serif CJK collections are extracted at build time (`extract_fonts.py`) into `/usr/local/share/fonts/noto/`. matplotlib defaults to Noto Sans CJK SC (`matplotlibrc`).
- Isolation results for the current image are in `review/sandbox-v2-20261107/isolation-v2.json` on the server:
  - Chinese renders in matplotlib and graphviz;
  - all libraries import;
  - archive mounts are 9p `ro`, and other chats' folders are not visible;
  - network connects fail;
  - GIF, 30000-px long images and text outputs export.

## Archive (phase 1 of docs/sandbox-design-20261107.md)

- Two ext4 images, `/var/lib/ling-sandbox/archive-common.img` (收藏夹) and `archive-chats.img` (all chats). Each is 5 GiB and sparse.
  - They are mounted from fstab at `/var/lib/ling-sandbox/archive/{common,chats}` with `loop,nosuid,nodev,noexec,nofail`.
  - The mount roots are owned by ubuntu: the plugin writes, and only after its save gate passes.
- The broker bind-mounts `common` and `chats/<sha256(chat)[:16]>` read-only at `/work/keep/common` and `/work/keep/chat`. A missing, symlinked or escaping folder becomes the root-owned empty `/var/lib/ling-sandbox/empty`.
- The save gate needs `file` and ClamAV (`apt install clamav clamav-freshclam`). The freshclam service keeps signatures fresh, and scanning runs on demand only (about 10 s and up to about 1 GB of memory per file).

To withdraw the capability, turn off ling_python or sandbox.enabled. Do not delete production configuration or chat databases. Artifact cleanup is limited to the plugin's sandbox_results directories. Archive files are Ling's own; she manages them through ling_storage.

## Task sandbox (phase 2, docs/sandbox-phase2-plan-20261108.md)

- `install_job.sh <stage folder>` installs the broker (job.py), the egress proxy (job_proxy.py), the job image and the systemd units. It can be run again and only reloads Docker.
- The two firewall rules for `br-lingjobs` must stay ahead of the rule that opens port 22 to every source. The installer inserts them first.
- `job_isolation_test.py <source folder> <report> [names]` is the server isolation test. It uses test-only chats and cleans up after itself.
