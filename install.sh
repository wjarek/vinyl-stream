#!/usr/bin/env bash
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
config_dir=/etc/vinyl-stream
installed_config="$config_dir/config.json"
unit_dir=/etc/systemd/system

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

if [[ "${1:-}" == --help ]]; then
    echo "Usage: sudo ./install.sh [CONFIG.json]"
    echo "Omit CONFIG.json to reuse /etc/vinyl-stream/config.json on upgrade."
    exit 0
fi

(( $# <= 1 )) || die "Usage: sudo ./install.sh [CONFIG.json]"
(( EUID == 0 )) || die "Run the installer with sudo."
[[ "$(uname -s)" == Linux ]] || die "Run the installer on the Linux audio host."
for binary in python3 arecord sox systemctl; do
    [[ -x "/usr/bin/$binary" ]] || die "Install $binary before continuing."
done

config="${1:-$installed_config}"
settings="$(/usr/bin/python3 "$source_dir/vinyl_config.py" "$config")"
{
    IFS= read -r service_user
    IFS= read -r fifo_group
    IFS= read -r fifo
} <<< "$settings"

uid="$(id -u "$service_user")" || die "Create the configured service_user first."
(( uid != 0 )) || die "The service account must have a nonzero UID."
getent group audio >/dev/null || die "Create the audio group first."
getent group "$fifo_group" >/dev/null || die "Create the configured fifo_group first."
[[ "$(systemctl show --property=LoadState --value owntone.service)" == loaded ]] ||
    die "Install and configure owntone.service first."

[[ -d "$(dirname -- "$fifo")" ]] || die "Create the FIFO parent directory and add it to OwnTone's library."
if [[ -L "$fifo" || ( -e "$fifo" && ! -p "$fifo" ) ]]; then
    die "Refusing to replace an existing file or symlink at $fifo."
fi
if [[ ! -p "$fifo" ]]; then
    mkfifo -m 0660 -- "$fifo"
    chown -h -- "$service_user:$fifo_group" "$fifo"
fi

install -d -m 0755 "$config_dir" "$unit_dir/vinyl-stream.service.d"
if [[ ! "$config" -ef "$installed_config" ]]; then
    install -m 0640 -o root -g "$fifo_group" -- "$config" "$installed_config"
fi
chown -- "root:$fifo_group" "$installed_config"
chmod 0640 -- "$installed_config"

install -m 0644 "$source_dir/vinyl_config.py" /usr/local/bin/
install -m 0755 "$source_dir/vinyl-monitor.py" "$source_dir/select-homepods.py" /usr/local/bin/
sed -e "s/@SERVICE_USER@/$service_user/g" -e "s/@FIFO_GROUP@/$fifo_group/g" \
    "$source_dir/vinyl-stream.service.in" > "$unit_dir/vinyl-stream.service"
install -m 0644 "$source_dir/vinyl-recover.service" "$unit_dir/"
install -m 0644 "$source_dir/vinyl-stream.service.d/recovery.conf" "$unit_dir/vinyl-stream.service.d/"
systemctl daemon-reload

echo "Installed vinyl-stream with $installed_config"
echo "Start and enable it with: sudo systemctl enable --now vinyl-stream.service"
echo "If it is already running, apply the changes with: sudo systemctl restart vinyl-stream.service"
