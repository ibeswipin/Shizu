#!/usr/bin/env bash
# Shizu Installer — Step-by-step interactive setup
set -Eeuo pipefail
umask 077

# Colors
if [[ -t 1 ]]; then
    BOLD=$'\e[1m' AMBER=$'\e[38;5;214m' RED=$'\e[31m' GREEN=$'\e[32m' CYAN=$'\e[36m' DIM=$'\e[2m' RESET=$'\e[0m'
else
    BOLD='' AMBER='' RED='' GREEN='' CYAN='' DIM='' RESET=''
fi

step() { printf '\n%s==>%s %s%s%s\n' "$AMBER" "$RESET" "$BOLD" "$1" "$RESET"; }
info() { printf '%s%s%s\n' "$CYAN" "$1" "$RESET"; }
ok() { printf '%s✓%s %s\n' "$GREEN" "$RESET" "$1"; }
die() { printf '%sError:%s %s\n' "$RED" "$RESET" "$1" >&2; exit 1; }
warn() { printf '%sWarning:%s %s\n' "$AMBER" "$RESET" "$1" >&2; }

# Авторизовать sudo один раз. Запрашивает пароль, если терминал интерактивен.
ensure_sudo() {
    if [[ $EUID -eq 0 ]]; then
        return 0
    fi
    command -v sudo >/dev/null 2>&1 || return 1
    if sudo -n true 2>/dev/null; then
        return 0
    fi
    if [[ -t 0 && -t 2 ]]; then
        info "Требуются права root. Введите пароль sudo:"
        sudo -v && return 0
    fi
    return 1
}

# Выполнить команду через sudo, запрашивая пароль при необходимости.
# Возвращает код команды; неудача не останавливает установщик.
try_sudo() {
    if [[ $EUID -eq 0 ]]; then
        "$@"
    elif ensure_sudo; then
        sudo "$@"
    else
        return 1
    fi
}

# Мягкий вариант: печатает предупреждение вместо ошибки (для необязательных шагов)
run_sudo() {
    if try_sudo "$@"; then
        return 0
    fi
    warn "Команда не выполнена: $*"
    return 0
}

trap 'printf "\n%sInstallation failed at line %s.%s Fix the error above and run bash install.sh again.\n" "$RED" "$LINENO" "$RESET" >&2' ERR
trap 'printf "\n%sInterrupted.%s A Shizu service created before the interruption keeps running. Its name is in .installer/state.json: systemctl status <service_name>\n" "$AMBER" "$RESET" >&2; exit 130' INT

case "$(uname -s)" in
    Linux|Darwin) ;;
    *) die 'Only Linux and macOS are supported.' ;;
esac

# Auto-detect project root
SHIZU_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$SHIZU_ROOT"

# Handle --help early
if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
    cat <<EOF
Usage: bash install.sh [OPTIONS]

Step-by-step interactive installer for Shizu.

Options:
  --help, -h     Show this help
  --reinstall    Reinstall without resetting Telegram session or backup.key
  --remove       Remove everything except Telegram session (backup.key preserved)
  --run          Just run Shizu
  --update       Check for GitHub updates (current branch)
  --no-start     Prepare dependencies only, do not start the service
  --dry-run      Show the exact actions without changing the system

Without options: runs interactive step-by-step installer.
EOF
    exit 0
fi

# State file for tracking installation progress
STATE_FILE="$SHIZU_ROOT/.installer/state.json"
mkdir -p "$SHIZU_ROOT/.installer"

# Per-clone systemd service name. It is generated once by the Python installer
# (shizu_<folder>_<suffix>.service) and persisted in this folder's
# .installer/state.json, so multiple Shizu clones can run as separate services
# on one server. The shell never invents or changes the name.
get_service_name() {
    local state saved
    state=$(load_state)
    saved=$(echo "$state" | grep '^service_name=' | cut -d= -f2- || true)
    if [[ -n "$saved" ]]; then
        echo "$saved"
    else
        echo "shizu_<folder>_<suffix>.service (назначается при установке)"
    fi
}

# Handle command-line options
case "${1:-}" in
    --reinstall) REINSTALL=1; shift ;;
    --remove) FULL_REMOVE_KEEP_SESSION=1; shift ;;
    --run) SKIP_INSTALL=1; shift ;;
    --update) CHECK_UPDATE=1; shift ;;
    --no-start) NO_START=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
esac

# Load previous state
load_state() {
    if [[ -f "$STATE_FILE" ]]; then
        python3 -c "
import json, sys, os
state_file = sys.argv[1]
try:
    with open(state_file) as f:
        data = json.load(f)
    for k, v in data.items():
        print(f'{k}={v}')
except:
    pass
" "$STATE_FILE"
    fi
}

save_state() {
    if [[ -n "${DRY_RUN:-}" ]]; then
        return 0
    fi
    python3 -c "
import json, sys, os
data = {}
if os.path.exists('$STATE_FILE'):
    try:
        with open('$STATE_FILE') as f:
            data = json.load(f)
    except:
        pass
data.update($1)
os.makedirs(os.path.dirname('$STATE_FILE'), exist_ok=True)
with open('$STATE_FILE', 'w') as f:
    json.dump(data, f, indent=2)
"
}

# Stop, disable and remove only the Shizu units this project owns
# (this clone's suffixed unit plus any legacy name). Verifies each removal on
# disk and returns the number of units that could NOT be removed, so callers
# never report a false success when sudo was refused.
remove_owned_units() {
    local unit name dir failed=0
    for dir in /etc/systemd/system "$HOME/.config/systemd/user"; do
        [[ -d "$dir" ]] || continue
        for unit in "$dir"/shizu*.service; do
            [[ -f "$unit" ]] || continue
            grep -q "Description=Shizu Telegram userbot" "$unit" || continue
            grep -qF "$SHIZU_ROOT" "$unit" || continue
            name=$(basename "$unit")
            if [[ "$dir" == /etc/* ]]; then
                try_sudo systemctl stop "$name" 2>/dev/null || true
                try_sudo systemctl disable "$name" 2>/dev/null || true
                try_sudo rm -f "$unit" || true
                try_sudo systemctl daemon-reload 2>/dev/null || true
            else
                timeout 5 systemctl --user stop "$name" 2>/dev/null || true
                timeout 5 systemctl --user disable "$name" 2>/dev/null || true
                rm -f "$unit"
                timeout 5 systemctl --user daemon-reload 2>/dev/null || true
            fi
            if [[ -f "$unit" ]]; then
                warn "Не удалось удалить $unit (нужны права root)"
                printf '  Выполните вручную: sudo systemctl stop %s && sudo systemctl disable %s && sudo rm -f %s && sudo systemctl daemon-reload\n' \
                    "$name" "$name" "$unit" >&2
                failed=$((failed + 1))
            else
                ok "Удалён принадлежащий юнит: $name ($dir)"
            fi
        done
    done
    return $failed
}

# Check if already installed
check_existing() {
    local state
    state=$(load_state)
    if [[ -n "$state" ]] && [[ -z "${REINSTALL:-}" ]] && [[ -z "${FULL_REMOVE:-}" ]] && [[ -z "${SKIP_INSTALL:-}" ]] && [[ -z "${CHECK_UPDATE:-}" ]] && [[ -z "${DRY_RUN:-}" ]]; then
        return 0
    fi
    return 1
}

# Show main menu for existing installation
show_main_menu() {
    local service_name
    service_name=$(get_service_name)
    step "Shizu уже установлен. Что сделать?"
    echo "  1) Переустановить (без сброса сессии Telegram)"
    echo "  2) Удалить всё (но сохранить сессию Telegram)"
    echo "  3) Удалить всё (удаляет всё кроме исходного кода)"
    echo "  4) Пропустить установку и просто запустить"
    echo "  5) Проверить обновления с GitHub (текущая ветка)"
    echo "  6) Показать имя системного сервиса ($service_name)"
    echo "  7) Выход"
    while true; do
        read -rp "Выбор [1-7]: " choice
        case "$choice" in
            1) REINSTALL=1; return 0 ;;
            2) FULL_REMOVE_KEEP_SESSION=1; return 0 ;;
            3) FULL_REMOVE_ALL=1; return 0 ;;
            4) SKIP_INSTALL=1; return 0 ;;
            5) CHECK_UPDATE=1; return 0 ;;
            6) echo "Сервис: $service_name"
               echo "System: systemctl status $service_name ; journalctl -u $service_name -f"
               echo "User:   systemctl --user status $service_name ; journalctl --user -u $service_name -f"
               continue ;;
            7) exit 0 ;;
            *) echo "Неверный выбор" ;;
        esac
    done
}

# Stage 1: Choose user
stage_user() {
    step "Этап 1/5: Выбор пользователя для запуска сервиса"
    echo "  1) root (не рекомендуется)"
    echo "  2) Текущий пользователь ($USER)"
    echo "  3) Создать нового системного пользователя"
    while true; do
        read -rp "Выбор [1-3]: " choice
        case "$choice" in
            1) SERVICE_USER_MODE="root"; SERVICE_USER="root"; break ;;
            2) SERVICE_USER_MODE="current"; SERVICE_USER="$USER"; break ;;
            3) SERVICE_USER_MODE="create"
               read -rp "Имя нового пользователя: " newuser
               [[ -n "$newuser" ]] || { echo "Имя не может быть пустым"; continue; }
               SERVICE_USER="$newuser"
               break ;;
            *) echo "Неверный выбор" ;;
        esac
    done
    save_state "{\"service_user_mode\":\"$SERVICE_USER_MODE\",\"service_user\":\"$SERVICE_USER\"}"
    ok "Пользователь: $SERVICE_USER (режим: $SERVICE_USER_MODE)"
}

# Create shizu-term user and a sudoers rule for terminal sandboxing.
#
# The sandbox runs commands as $term_user via "sudo -n -u $term_user" from the
# bot's service user, so the only right that must ever be granted is the
# service user running commands AS $term_user. Granting anything to $term_user
# itself would hand every sandboxed command a path to root, because that user
# executes untrusted commands by design.
create_term_user() {
    local term_user="shizu-term"
    local run_user="${1:-}"

    step "Настройка пользователя песочницы терминала..."

    # Create the user if we have root or sudo access
    if id -u "$term_user" >/dev/null 2>&1; then
        ok "Пользователь $term_user уже существует"
    elif [[ $EUID -eq 0 ]]; then
        useradd -r -s /usr/sbin/nologin "$term_user"
        ok "Создан пользователь $term_user"
    elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
        sudo useradd -r -s /usr/sbin/nologin "$term_user"
        ok "Создан пользователь $term_user"
    else
        warn "Не удалось создать пользователя $term_user (нужны права root)"
        info "Вы можете создать его позже: sudo useradd -r -s /usr/sbin/nologin $term_user"
        return 0
    fi

    # Sudoers: the service user may run commands only as $term_user, never
    # the other way round. root needs no rule; without a known service user
    # no rule is written and any legacy over-broad rule is removed.
    local sudoers_file="/etc/sudoers.d/shizu-$term_user"
    local rule=""
    if [[ -n "$run_user" && "$run_user" != "root" ]]; then
        rule="$run_user ALL=(shizu-term) NOPASSWD: ALL"
    fi

    local tmp
    tmp=$(mktemp)
    if [[ -n "$rule" ]]; then
        printf '%s\n' "$rule" > "$tmp"
        if command -v visudo >/dev/null 2>&1 && ! visudo -cf "$tmp" >/dev/null 2>&1; then
            warn "Правило sudoers не прошло проверку visudo и не было установлено"
            rm -f "$tmp"
            return 0
        fi
    fi
    chmod 0440 "$tmp"

    if [[ $EUID -eq 0 ]]; then
        if [[ -n "$rule" ]]; then
            install -m 0440 "$tmp" "$sudoers_file"
            ok "Правило sudoers: $sudoers_file ($run_user → только $term_user)"
        elif [[ -f $sudoers_file ]]; then
            rm -f "$sudoers_file"
            ok "Удалено избыточное правило sudoers: $sudoers_file"
        fi
    elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
        if [[ -n "$rule" ]]; then
            sudo install -m 0440 "$tmp" "$sudoers_file"
            ok "Правило sudoers: $sudoers_file ($run_user → только $term_user)"
        elif sudo test -f "$sudoers_file"; then
            sudo rm -f "$sudoers_file"
            ok "Удалено избыточное правило sudoers: $sudoers_file"
        fi
    fi
    rm -f "$tmp"
}

# Stage 2: Choose Python version
stage_python() {
    step "Этап 2/5: Выбор версии Python"
    # Detect available versions
    local available=()
    for v in 3.14 3.13 3.12 3.11; do
        if command -v "python$v" >/dev/null 2>&1; then
            available+=("$v")
        fi
    done
    
    echo "  1) Авто — самая новая доступная (по умолчанию: ${available[0]:-3.14})"
    echo "  2) Python 3.14"
    echo "  3) Python 3.13"
    echo "  4) Python 3.12"
    echo "  5) Python 3.11"
    while true; do
        read -rp "Выбор [1-5]: " choice
        case "$choice" in
            1) PYTHON_VER="auto"; break ;;
            2) PYTHON_VER="3.14"; break ;;
            3) PYTHON_VER="3.13"; break ;;
            4) PYTHON_VER="3.12"; break ;;
            5) PYTHON_VER="3.11"; break ;;
            *) echo "Неверный выбор" ;;
        esac
    done
    save_state "{\"python_version\":\"$PYTHON_VER\"}"
    ok "Python: $PYTHON_VER"
}

# Stage 3: Web or terminal
stage_interface() {
    step "Этап 3/5: Способ регистрации в Telegram"
    echo "  1) Веб-интерфейс (через браузер)"
    echo "  2) Терминал (QR-код / код / 2FA)"
    while true; do
        read -rp "Выбор [1-2]: " choice
        case "$choice" in
            1) INTERFACE_MODE="web"; break ;;
            2) INTERFACE_MODE="terminal"; break ;;
            *) echo "Неверный выбор" ;;
        esac
    done
    save_state "{\"interface_mode\":\"$INTERFACE_MODE\"}"
    ok "Режим: $INTERFACE_MODE"
}

# Stage 4: Create systemd service
stage_systemd() {
    step "Этап 4/5: Настройка системного сервиса"
    
    local sudo_available=0
    if [[ $EUID -eq 0 ]]; then
        sudo_available=1
    elif command -v sudo >/dev/null 2>&1 && sudo -n -v 2>/dev/null; then
        sudo_available=1
    fi
    
    if [[ "$SERVICE_USER_MODE" == "root" && $EUID -ne 0 ]]; then
        warn "Запуск от root требует sudo"
    fi
    
    if [[ $sudo_available -eq 0 && "$SERVICE_USER_MODE" != "current" ]]; then
        echo "  sudo недоступен. Варианты:"
        echo "    1) User-level systemd сервис (без sudo, запускается при логине пользователя)"
        echo "    2) Только ручной запуск (bash start.sh)"
        echo "    3) Пропустить systemd"
        while true; do
            read -rp "Выбор [1-3]: " choice
            case "$choice" in
                1) SYSTEMD_MODE="user"; break ;;
                2) SYSTEMD_MODE="manual"; break ;;
                3) SYSTEMD_MODE="skip"; break ;;
                *) echo "Неверный выбор" ;;
            esac
        done
    else
        echo "  1) Системный systemd сервис (требует sudo)"
        echo "  2) User-level systemd сервис (без sudo)"
        echo "  3) Только ручной запуск"
        while true; do
            read -rp "Выбор [1-3]: " choice
            case "$choice" in
                1) SYSTEMD_MODE="system"; break ;;
                2) SYSTEMD_MODE="user"; break ;;
                3) SYSTEMD_MODE="manual"; break ;;
                *) echo "Неверный выбор" ;;
            esac
        done
    fi
    save_state "{\"systemd_mode\":\"$SYSTEMD_MODE\"}"
    ok "Systemd: $SYSTEMD_MODE"
}

# Stage 5: Confirmation
stage_confirm() {
    step "Этап 5/5: Подтверждение"
    echo "  Пользователь: $SERVICE_USER ($SERVICE_USER_MODE)"
    echo "  Python: $PYTHON_VER"
    echo "  Интерфейс: $INTERFACE_MODE"
    echo "  Systemd: $SYSTEMD_MODE"
    echo ""
    read -rp "Всё верно? Начать установку? [y/N]: " confirm
    [[ "${confirm,,}" == "y" || "${confirm,,}" == "yes" ]] || die "Отменено пользователем"
    save_state "{\"confirmed\":True}"
}

# Run Python installer with collected options
run_python_installer() {
    step "Запуск Python установщика..."
    
    # This clone's persisted service name; scripts/install.py has the final word
    # (it may adopt the owned unit from disk if the saved value is stale).
    local service_name
    service_name=$(get_service_name)
    info "Service name from state: $service_name (final name is set by the installer)"
    
    # Bootstrap uv
    if command -v uv >/dev/null 2>&1; then
        SHIZU_UV="$(command -v uv)"
    elif [[ -x "$SHIZU_ROOT/.installer/bin/uv" ]]; then
        SHIZU_UV="$SHIZU_ROOT/.installer/bin/uv"
    else
        step 'Downloading uv'
        mkdir -p .installer/bin
        if command -v curl >/dev/null 2>&1; then
            curl --fail --location --silent --show-error https://astral.sh/uv/install.sh -o .installer/uv-install.sh
        elif command -v wget >/dev/null 2>&1; then
            wget -q https://astral.sh/uv/install.sh -O .installer/uv-install.sh
        else
            die 'curl or wget is required to download uv.'
        fi
        UV_UNMANAGED_INSTALL="$SHIZU_ROOT/.installer/bin" sh .installer/uv-install.sh
        SHIZU_UV="$SHIZU_ROOT/.installer/bin/uv"
    fi
    
    export UV_PYTHON_INSTALL_DIR="$SHIZU_ROOT/.installer/python"
    export UV_CACHE_DIR="$SHIZU_ROOT/.installer/cache"
    
    local args=()
    args+=(--non-interactive)
    [[ "$PYTHON_VER" != "auto" ]] && args+=(--python "$PYTHON_VER") || args+=(--auto)
    [[ "$INTERFACE_MODE" == "terminal" ]] && args+=(--no-web)
    [[ -n "$INTERFACE_MODE" ]] && args+=(--interface-mode "$INTERFACE_MODE")
    [[ -n "$SYSTEMD_MODE" ]] && args+=(--systemd-mode "$SYSTEMD_MODE")
    [[ "$SYSTEMD_MODE" == "skip" ]] && args+=(--skip-systemd)
    [[ -n "${DRY_RUN:-}" ]] && args+=(--dry-run)

    # The per-clone service name lives in .installer/state.json and is managed
    # entirely by scripts/install.py; the shell never passes or invents it.
    
    # Pass service user info
    case "$SERVICE_USER_MODE" in
        root) args+=(--root) ;;
        create) args+=(--create-user "$SERVICE_USER") ;;
        current) args+=(--service-user "$SERVICE_USER") ;;
    esac
    
    exec python3 "$SHIZU_ROOT/scripts/shizu_installer.py" "${args[@]}"
}

# Wipe this clone's install artifacts: systemd unit, venv, installer state, caches,
# and the database. The database is archived, not deleted: recovery stays possible
# through the encrypted backups in the backup chat (.restoredb) plus the recovery
# key, and through the local archive as a fallback. Telegram session files
# (shizu.session, telethon_sessions.*) and config.ini are never touched, so the
# reinstall logs in silently from the existing session. The per-clone service
# name is captured before the state wipe and restored, so the folder keeps its
# identity.
reinstall_cleanup() {
    local saved_service
    saved_service=$(get_service_name)

    step "Переустановка: служба, venv, база данных и кэши сбрасываются (сессия Telegram и ключ восстановления сохраняются)..."
    # Fail before touching anything else: a leftover unit would keep pointing at
    # the venv we are about to delete.
    if ! remove_owned_units; then
        die "Не удалось удалить systemd-юнит этой папки. Удалите его вручную (команда выше) и повторите установку, либо запустите установщик с доступом к sudo."
    fi

    # Reset the database; keep the old copy as a local fallback archive
    if [[ -f "$SHIZU_ROOT/db.json" ]]; then
        mkdir -p "$SHIZU_ROOT/data"
        local db_archive
        db_archive="$SHIZU_ROOT/data/db.pre-reinstall-$(date +%s).json"
        mv "$SHIZU_ROOT/db.json" "$db_archive"
        ok "База данных сброшена. Старая копия: $db_archive"
    else
        info "База данных уже отсутствует"
    fi

    # The recovery key must survive: encrypted chat backups are unreadable without it
    if [[ -f "$HOME/.config/shizu/backup.key" || -f "$SHIZU_ROOT/backup.key" ]]; then
        ok "Ключ восстановления (backup.key) сохранён"
    else
        warn "Ключ восстановления не найден — старые шифрованные бэкапы восстановить будет нельзя"
    fi

    # Remove venv and installer (if exist)
    if [[ -d "$SHIZU_ROOT/.venv" || -d "$SHIZU_ROOT/.installer" || -d "$SHIZU_ROOT/.venv.next" || -n "$(ls -A "$SHIZU_ROOT"/.venv.old.* 2>/dev/null)" ]]; then
        rm -rf "$SHIZU_ROOT/.venv" "$SHIZU_ROOT/.installer" "$SHIZU_ROOT/.venv.next"
        for old in "$SHIZU_ROOT"/.venv.old.*; do [[ -d "$old" ]] && rm -rf "$old"; done
        ok "Виртуальные среды удалены"
    else
        info "Виртуальные среды уже удалены"
    fi

    # Remove caches (if exist)
    if find . -type d -name "__pycache__" -print -quit 2>/dev/null | grep -q .; then
        find . -type d -name "__pycache__" -exec rm -rf {} +
        rm -rf .cache/ .ruff_cache
        rm -f shizu.log* shizu.log.* .python pip-log.txt pip-delete-this-directory.txt
        ok "Кэш удалён"
    else
        info "Кэш уже удалён"
    fi

    # Restore only the per-clone service name (a suffixed shizu_*.service)
    if [[ "$saved_service" =~ ^shizu_.+\.service$ ]]; then
        mkdir -p "$SHIZU_ROOT/.installer"
        save_state "{\"service_name\":\"$saved_service\"}"
        ok "Имя сервиса сохранено: $saved_service"
    fi

    info ""
    info "Как вернуть базу после переустановки:"
    info "  1. Shizu войдёт в Telegram по сохранённой сессии — вводить код не нужно."
    info "  2. Найдите последний файл *.shizu-backup в вашем чате бэкапов."
    info "  3. Ответьте на этот файл командой .restoredb — база восстановится"
    info "     (для этого нужен сохранённый ключ backup.key)."
    info "  Запасной вариант: вернуть архив из data/db.pre-reinstall-*.json в db.json вручную."
}

# Handle reinstall / update / remove
handle_existing() {
    local service_name
    service_name=$(get_service_name)
    show_main_menu

    if [[ -n "${FULL_REMOVE_KEEP_SESSION:-}" ]]; then
        step "Удаление всего (сессия Telegram сохраняется)..."
        read -rp "Точно удалить ВСЁ кроме сессии Telegram? [yes/NO]: " confirm
        [[ "$confirm" == "yes" ]] || die "Отменено"

        remove_owned_units || warn "Часть юнитов не удалена (нужны права root). Выполните показанные команды вручную."

        # Remove venv and installer (if exist)
        if [[ -d "$SHIZU_ROOT/.venv" || -d "$SHIZU_ROOT/.installer" || -d "$SHIZU_ROOT/.venv.next" || -n "$(ls -A "$SHIZU_ROOT"/.venv.old.* 2>/dev/null)" ]]; then
            rm -rf "$SHIZU_ROOT/.venv" "$SHIZU_ROOT/.installer" "$SHIZU_ROOT/.venv.next"
            for old in "$SHIZU_ROOT"/.venv.old.*; do [[ -d "$old" ]] && rm -rf "$old"; done
            ok "Виртуальные среды удалены"
        else
            info "Виртуальные среды уже удалены"
        fi

        # Remove config and data (if exist). Preserve backup.key because
        # encrypted backups are unreadable without it, even when keeping session.
        if [[ -f "$SHIZU_ROOT/config.ini" || -d "$SHIZU_ROOT/data" || -d "$SHIZU_ROOT/sessions" || -f "$SHIZU_ROOT/db.json" ]]; then
            rm -rf "$SHIZU_ROOT/config.ini" "$SHIZU_ROOT/data" "$SHIZU_ROOT/sessions" "$SHIZU_ROOT/db.json"
            ok "Конфигурация и данные удалены (включая db.json)"
        else
            info "Конфигурация уже удалена"
        fi

        # Remove installer (if exist)
        if [[ -d "$SHIZU_ROOT/.installer" ]]; then
            rm -rf "$SHIZU_ROOT/.installer"
            ok "Инсталятор удалён"
        else
            info "Инсталятор уже удалён"
        fi

        # Remove caches (if exist)
        if find . -type d -name "__pycache__" -print -quit 2>/dev/null | grep -q .; then
            find . -type d -name "__pycache__" -exec rm -rf {} +
            rm -rf .cache/ .ruff_cache
            rm -f shizu.log* shizu.log.* .python pip-log.txt pip-delete-this-directory.txt
            ok "Кэш удалён"
        else
            info "Кэш уже удалён"
        fi

        ok "Всё удалено, сессия Telegram сохранена"
        exit 0
    fi
    
    if [[ -n "${FULL_REMOVE_ALL:-}" ]]; then
        step "Полное удаление (остаётся только исходный код)..."
        read -rp "Точно удалить ВСЁ кроме исходного кода? [yes/NO]: " confirm
        [[ "$confirm" == "yes" ]] || die "Отменено"

        remove_owned_units || warn "Часть юнитов не удалена (нужны права root). Выполните показанные команды вручную."

        # Remove venv and installer (if exist)
        if [[ -d "$SHIZU_ROOT/.venv" || -d "$SHIZU_ROOT/.installer" || -d "$SHIZU_ROOT/.venv.next" || -n "$(ls -A "$SHIZU_ROOT"/.venv.old.* 2>/dev/null)" ]]; then
            rm -rf "$SHIZU_ROOT/.venv" "$SHIZU_ROOT/.installer" "$SHIZU_ROOT/.venv.next"
            for old in "$SHIZU_ROOT"/.venv.old.*; do [[ -d "$old" ]] && rm -rf "$old"; done
            ok "Виртуальные среды удалены"
        else
            info "Виртуальные среды уже удалены"
        fi

        # Remove config and data (if exist)
        if [[ -f "$SHIZU_ROOT/config.ini" || -d "$SHIZU_ROOT/data" || -d "$SHIZU_ROOT/sessions" || -f "$SHIZU_ROOT/backup.key" || -f "$SHIZU_ROOT/db.json" ]]; then
            rm -rf "$SHIZU_ROOT/config.ini" "$SHIZU_ROOT/data" "$SHIZU_ROOT/sessions" "$SHIZU_ROOT/backup.key" "$SHIZU_ROOT/db.json"
            ok "Конфигурация и данные удалены (включая db.json)"
        else
            info "Конфигурация уже удалена"
        fi

        # Remove session files (if exist)
        if [[ -f "$SHIZU_ROOT/shizu.session" || -f "$SHIZU_ROOT/telethon_sessions.key" || -f "$SHIZU_ROOT/telethon_sessions.sqlite3" ]]; then
            rm -f "$SHIZU_ROOT/shizu.session" "$SHIZU_ROOT/telethon_sessions.key" "$SHIZU_ROOT/telethon_sessions.sqlite3"
            ok "Сессии Telegram удалены"
        else
            info "Сессии Telegram уже удалены"
        fi

        remove_owned_units || warn "Часть юнитов не удалена (нужны права root). Выполните показанные команды вручную."

        # Remove installer (if exist)
        if [[ -d "$SHIZU_ROOT/.installer" ]]; then
            rm -rf "$SHIZU_ROOT/.installer"
            ok "Инсталятор удалён"
        else
            info "Инсталятор уже удалён"
        fi

        # Remove caches (if exist)
        if find . -type d -name "__pycache__" -print -quit 2>/dev/null | grep -q .; then
            find . -type d -name "__pycache__" -exec rm -rf {} +
            rm -rf .cache/ .ruff_cache
            rm -f shizu.log* shizu.log.* .python pip-log.txt pip-delete-this-directory.txt
            ok "Кэш удалён"
        else
            info "Кэш уже удалён"
        fi

        ok "Всё удалено, остался только исходный код"
        exit 0
    fi
    
    if [[ -n "${SKIP_INSTALL:-}" ]]; then
        step "Запуск Shizu..."
        exec bash start.sh
    fi
    
    if [[ -n "${CHECK_UPDATE:-}" ]]; then
        step "Проверка обновлений с GitHub..."
        cd "$SHIZU_ROOT"
        local current_branch
        current_branch=$(git branch --show-current 2>/dev/null || echo "main")
        info "Текущая ветка: $current_branch"
        git fetch origin "$current_branch" 2>/dev/null || die "Не удалось получить обновления"
        local behind
        behind=$(git rev-list --count HEAD..origin/"$current_branch" 2>/dev/null || echo "0")
        if [[ "$behind" -gt 0 ]]; then
            info "Доступно обновлений: $behind коммитов"
            read -rp "Обновиться? [y/N]: " confirm
            [[ "${confirm,,}" == "y" ]] || exit 0
            git pull origin "$current_branch" || die "Ошибка обновления"
            ok "Обновлено. Перезапуск установщика..."
            exec "$0"
        else
            ok "Уже актуально"
        fi
        exit 0
    fi
}

# Main
main() {
    if check_existing; then
        handle_existing
    fi

    # Menu option 1 or the --reinstall flag: wipe install artifacts first,
    # keeping the Telegram session and this clone's service name.
    if [[ -n "${REINSTALL:-}" ]]; then
        reinstall_cleanup
    fi

    # Fresh installation
    stage_user
    stage_python
    stage_interface
    stage_systemd
    create_term_user "$SERVICE_USER"
    stage_confirm
    run_python_installer
}

main "$@"