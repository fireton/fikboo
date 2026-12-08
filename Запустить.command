#!/bin/bash

find_python() {
    local candidate
    for candidate in python3 python3.14 python3.13 python3.12 \
        /opt/homebrew/bin/python3 /usr/local/bin/python3 \
        /opt/homebrew/opt/python@*/bin/python3.* /usr/local/opt/python@*/bin/python3.*; do
        if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
            PYTHON="$candidate"
            return 0
        fi
    done
    return 1
}

find_brew() {
    local candidate
    for candidate in brew /opt/homebrew/bin/brew /usr/local/bin/brew; do
        if command -v "$candidate" >/dev/null 2>&1; then
            BREW="$candidate"
            return 0
        fi
    done
    return 1
}

install_homebrew() {
    local installer
    echo 'Homebrew не найден. Сейчас откроется его официальный установщик.'
    echo 'Он может попросить нажать Enter и ввести пароль входа в Mac.'
    echo 'При вводе пароля символы не отображаются — это нормально.'
    installer=$(/usr/bin/curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh) || return 1
    [ -n "$installer" ] || return 1
    /bin/bash -c "$installer"
}

ensure_python() {
    find_python && return 0
    echo 'Подходящий Python не найден. Установлю Python 3.13 через Homebrew.'
    echo 'Нужен интернет; первый запуск может занять несколько минут.'
    if ! find_brew; then
        if ! install_homebrew; then
            echo 'Установка Homebrew не завершена. Проверьте интернет и повторите запуск.'
            return 1
        fi
        if ! find_brew; then
            echo 'Не удалось найти Homebrew после установки. Скопируйте это сообщение тому, кто дал вам программу.'
            return 1
        fi
    fi
    if ! "$BREW" install python@3.13; then
        echo 'Не удалось установить Python через Homebrew. Скопируйте ошибку выше тому, кто дал вам программу.'
        return 1
    fi
    local prefix
    prefix=$("$BREW" --prefix python@3.13) || return 1
    PYTHON="$prefix/bin/python3.13"
    if ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
        echo 'Python установлен, но не запускается. Скопируйте ошибку выше тому, кто дал вам программу.'
        return 1
    fi
}

main() {
    cd -- "$(dirname -- "$0")" || return 1
    ensure_python || return 1
    "$PYTHON" start.py "$@"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
    result=$?
    printf '\nНажмите Enter, чтобы закрыть окно…'
    read -r answer
    exit "$result"
fi
