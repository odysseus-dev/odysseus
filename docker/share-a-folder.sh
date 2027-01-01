#!/bin/sh
# Shares a folder of this computer with an Odysseus container, or stops sharing.
# The Workspace window shows the command that runs this on the computer itself:
#   sh -c "$(docker exec CONTAINER cat /app/docker/share-a-folder.sh)" odysseus CONTAINER
set -eu

container=${1:?container id missing}
say() { printf '%s\n' "$*"; }
answer() { printf '%s' "$1"; read -r reply < /dev/tty || reply=; }

docker=docker
$docker inspect "$container" >/dev/null 2>&1 || docker="sudo docker"
label() { $docker inspect "$container" --format "{{index .Config.Labels \"com.docker.compose.$1\"}}"; }

install=$(label project.working_dir)
project=$(label project)
files=$(label project.config_files)
if [ -z "$files" ] || [ ! -f "$install/docker/host-workspace.yml" ]; then
    say "Could not find the Odysseus folder on this computer. Update Odysseus, start it with docker compose up -d, then copy the command again."
    exit 1
fi

say "Odysseus runs in Docker and only sees its own files. You can share one folder with it."
say "The agent can then read, change and delete everything in that folder, including any passwords or keys kept there."
answer "Folder to share, or none to stop sharing [$HOME]: "
folder=${reply:-$HOME}
case "$folder" in '~') folder=$HOME ;; '~/'*) folder=$HOME/${folder#??} ;; esac

overlay=docker/host-workspace.yml
list=
old_ifs=$IFS; IFS=,
for file in $files; do
    file=${file#"$install/"}
    [ "$file" = "$overlay" ] || list="$list${list:+:}$file"
done
IFS=$old_ifs

if [ "$folder" = none ]; then
    folder=
else
    folder=$(cd "$folder" 2>/dev/null && pwd -P) || { say "That folder does not exist. Nothing was changed."; exit 1; }
    case "$folder" in
        /) say "The whole disk cannot be shared. Choose a folder in it. Nothing was changed."; exit 1 ;;
        *[\'\":]*) say "That folder has a quote or colon in its name, which Docker cannot use. Nothing was changed."; exit 1 ;;
    esac
    if [ "$folder" = "$(cd "$HOME" && pwd -P)" ] && [ "$(getenforce 2>/dev/null || true)" = Enforcing ]; then
        say "SELinux does not allow sharing a whole home folder. Choose a folder inside it. Nothing was changed."
        exit 1
    fi
    list="$list:$overlay"
    answer "Share $folder and restart Odysseus? [y/N] "
    case "$reply" in [Yy]*) ;; *) say "Nothing was changed."; exit 0 ;; esac
fi

cd "$install"
touch .env
backup=$(mktemp ./.env.backup.XXXXXX)
cp -p .env "$backup"
{
    grep -vE '^[[:space:]]*(COMPOSE_FILE|ODYSSEUS_HOST_WORKSPACE_DIR)[[:space:]]*=' "$backup" || true
    printf "COMPOSE_FILE='%s'\n" "$list"
    [ -z "$folder" ] || printf "ODYSSEUS_HOST_WORKSPACE_DIR='%s'\n" "$folder"
} > .env
unset COMPOSE_FILE ODYSSEUS_HOST_WORKSPACE_DIR
if ! $docker compose -p "$project" up -d --no-deps odysseus; then
    cat "$backup" > .env
    rm -f "$backup"
    $docker compose -p "$project" up -d --no-deps odysseus || true
    say "Docker could not share that folder, so the old settings are back. The reason is shown above."
    exit 1
fi
rm -f "$backup"
if [ -z "$folder" ]; then say "Done. Nothing on this computer is shared any more."; exit 0; fi
owner=$($docker compose -p "$project" exec -T odysseus id -u odysseus 2>/dev/null || true)
if [ "$(uname -s)" = Linux ] && [ -n "$owner" ] && [ "$owner" != "$(id -u)" ]; then
    say "Your files belong to user $(id -u) but Odysseus runs as $owner, so it may not be able to change them. To fix that, add PUID=$(id -u) and PGID=$(id -g) to $install/.env and run docker compose up -d there."
fi
say "Done. Go back to Odysseus, new chats start in $folder."
say "To stop sharing, run the same command and type none."
