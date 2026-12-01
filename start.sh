#!/usr/bin/env bash
# Запуск мастера на Linux и Mac:  bash start.sh
cd "$(dirname "$0")" || exit 1

PY=""
# сначала проверенные версии: у слишком новых Python нужные пакеты бывают без готовых сборок
for c in python3.12 python3.13 python3.11 python3.10 python3 python; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3,10) else 1)' 2>/dev/null; then
        PY="$c"
        break
    fi
done

if [ -z "$PY" ]; then
    echo
    echo "Не найден Python 3.10 или новее. Он нужен для работы программы."
    echo
    echo "Что сделать:"
    echo "  Ubuntu/Debian:  sudo apt install python3 python3-venv python3-pip"
    echo "  Mac:            brew install python"
    echo "  Или скачайте с https://www.python.org/downloads/"
    echo "Потом запустите  bash start.sh  заново."
    exit 1
fi

if [ ! -x .venv/bin/python ]; then
    echo "Готовлю рабочую папку программы. Это делается один раз, подождите..."
    "$PY" -m venv .venv || {
        echo
        echo "Не удалось создать рабочую папку. На Ubuntu/Debian поставьте пакет:  sudo apt install python3-venv"
        exit 1
    }
fi

exec .venv/bin/python wizard.py "$@"
