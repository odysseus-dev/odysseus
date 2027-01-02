#!/bin/sh
# Lets an Odysseus container start models on the computer it runs on, over SSH.
# Cookbook shows the command that runs this on the computer itself:
#   sh -c "$(docker exec CONTAINER cat /app/docker/connect-this-computer.sh)" odysseus CONTAINER
set -eu

container=${1:?container id missing}
say() { printf '%s\n' "$*"; }
ask() {
    printf '%s [Y/n] ' "$1"
    read -r answer < /dev/tty || answer=n
    case "$answer" in ''|[Yy]*) return 0 ;; *) return 1 ;; esac
}
as_root() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi; }
install_package() {
    if command -v apt-get >/dev/null 2>&1; then as_root apt-get install -y "$1"
    elif command -v dnf >/dev/null 2>&1; then as_root dnf install -y "$1"
    elif command -v pacman >/dev/null 2>&1; then as_root pacman -S --noconfirm "$2"
    elif command -v zypper >/dev/null 2>&1; then as_root zypper --non-interactive install "$2"
    elif command -v apk >/dev/null 2>&1; then as_root apk add "$1"
    elif command -v brew >/dev/null 2>&1; then brew install "$2"
    else say "Please install $2, then run this command again."; return 1
    fi
}
ssh_is_on() { ssh-keyscan -T 3 127.0.0.1 2>/dev/null | grep -q .; }
# Runs as the owner of the key, which is the user Odysseus runs as.
odysseus_connects() {
    owner=$($docker exec "$container" stat -c %u:%g /app/.ssh/id_ed25519) || return 1
    ssh_error=$($docker exec -u "$owner" "$container" ssh -o BatchMode=yes -o ConnectTimeout=5 \
        -o StrictHostKeyChecking=no "$(id -un)@host.docker.internal" "echo ok" 2>&1 >/dev/null)
}
container_subnets() {
    for network in $($docker inspect -f '{{range .NetworkSettings.Networks}}{{.NetworkID}} {{end}}' "$container" 2>/dev/null); do
        $docker network inspect -f '{{range .IPAM.Config}}{{println .Subnet}}{{end}}' "$network" 2>/dev/null || true
    done
}
allow_in_ufw() {
    for subnet in $subnets; do as_root ufw allow from "$subnet" to any port 22 proto tcp || return 1; done
}

if [ -n "${SUDO_USER:-}" ]; then
    say "Please run this without sudo in front, so models run as you and not as root."
    exit 1
fi
docker=docker
$docker inspect "$container" >/dev/null 2>&1 || docker="sudo docker"

key=$($docker exec "$container" cat /app/.ssh/id_ed25519.pub)
case "$key" in ssh-ed25519\ *) ;; *) say "Odysseus has no SSH key yet. Copy the command from Cookbook again."; exit 1 ;; esac

if ! ssh_is_on; then
    say "Odysseus reaches this computer over SSH, which is off."
    ask "Turn it on?" || { say "Nothing was changed."; exit 1; }
    if [ "$(uname -s)" = Darwin ]; then
        sudo systemsetup -setremotelogin on >/dev/null 2>&1 || true
        if ! ssh_is_on; then
            say "Open System Settings > General > Sharing and turn on Remote Login. Waiting..."
            tries=0
            until ssh_is_on; do
                tries=$((tries + 1))
                [ "$tries" -lt 60 ] || { say "Remote Login is still off. Run this command again when it is on."; exit 1; }
                sleep 3
            done
        fi
    else
        command -v sshd >/dev/null 2>&1 || [ -x /usr/sbin/sshd ] || install_package openssh-server openssh
        as_root systemctl enable --now ssh 2>/dev/null || as_root systemctl enable --now sshd 2>/dev/null \
            || as_root service ssh start || true
        sleep 1
        ssh_is_on || { say "SSH did not start. Turn it on, then run this command again."; exit 1; }
    fi
fi

if ! command -v tmux >/dev/null 2>&1 && ask "Install tmux? Cookbook needs it to keep models running."; then
    install_package tmux tmux || true
fi

umask 077
mkdir -p "$HOME/.ssh"
keys="$HOME/.ssh/authorized_keys"
touch "$keys"
if ! grep -qxF "$key" "$keys"; then
    if [ -s "$keys" ] && [ -n "$(tail -c 1 "$keys")" ]; then printf '\n' >> "$keys"; fi
    printf '%s\n' "$key" >> "$keys"
fi
chmod 700 "$HOME/.ssh"
chmod 600 "$keys"
if command -v restorecon >/dev/null 2>&1; then restorecon -R "$HOME/.ssh" 2>/dev/null || true; fi

id -un | $docker exec -i "$container" sh -c 'umask 022; cat > /app/data/cookbook_this_computer'
say "Checking that Odysseus can reach this computer..."
ssh_error=
if ! odysseus_connects; then
    connected=
    case "$ssh_error" in
        *"timed out"*|*"refused"*|*"No route to host"*)
            say "SSH is on, but Odysseus cannot reach it from its container. A firewall on this computer is the usual cause."
            subnets=$(container_subnets)
            if [ -n "$subnets" ] && grep -qi '^ENABLED=yes' "${UFW_CONF:-/etc/ufw/ufw.conf}" 2>/dev/null; then
                say "The ufw firewall is on. Odysseus needs this rule:"
                for subnet in $subnets; do say "  sudo ufw allow from $subnet to any port 22 proto tcp"; done
                if ask "Add it?" && allow_in_ufw && odysseus_connects; then connected=1; fi
            else
                say "Allow port 22 (TCP) from the Docker network of Odysseus:" ${subnets:-"see docker network inspect"}
            fi ;;
        *"Permission denied"*) say "SSH answered but did not accept the key of Odysseus. Check that sshd_config allows key logins for $(id -un)." ;;
    esac
    if [ -z "$connected" ]; then
        if [ -n "$ssh_error" ]; then say "$ssh_error"; fi
        say "Not connected yet. Cookbook keeps trying and connects by itself once this is fixed."
        exit 1
    fi
fi
say "Done. Go back to Cookbook, it connects by itself."
say "To undo this later, remove the odysseus-cookbook line from ~/.ssh/authorized_keys."
