# The bind step prepends shell-quoted target and mount_id assignments.
set -euo pipefail
: "${target:?}" "${mount_id:?}"
if ! mountpoint -q "$target"; then exit 0; fi
if [[ "$(findmnt -nro ID -M "$target")" != "$mount_id" ]]; then
  echo "Refusing to unmount a replacement mount" >&2
  exit 1
fi
sudo umount -- "$target"
