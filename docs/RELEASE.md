# Сборка релиза

Сборка PyInstaller должна выполняться в той же операционной системе и для
той же архитектуры, для которой нужен релиз: PyInstaller не является
кросс-компилятором. Например, Linux-сборка запускается на Linux и не
создаёт Windows `.exe`. Для Windows выполните те же шаги в Windows
окружении. Готовая сборка использует формат `onedir`.

## Подготовка окружения

Используйте поддерживаемый Python 3.10+ (рекомендуется Python 3.12) и
чистое виртуальное окружение:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
python -m pip install -r requirements-dev.txt
```

В PowerShell активация окружения:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
python -m pip install -r requirements-dev.txt
```

`mysql-connector-python` должен быть установлен именно в том окружении, из
которого запускается PyInstaller: spec-файл собирает динамически
загружаемые модули драйвера и прекращает сборку, если драйвер отсутствует.
На Linux/macOS при необходимости используйте `python3`; в Windows —
`py -3.12` вместо `python`.

## Тесты и пакетирование

Из корня репозитория выполните тесты и соберите каталог приложения с
документацией:

```bash
python -m pytest
python tools/build_release.py
```

Скрипт запускает `PMailServerConsole.spec`, затем создаёт в `dist/releases`
архив `P_Mail_Server_console-<os>-<архитектура>.zip` и файл с его SHA-256.
В архив входят onedir-приложение, `config.example.json`, README, документы
и Windows-скрипты управления Firewall. Каталоги `build/` и `dist/`
генерируются и игнорируются Git.

Можно собрать только каталог PyInstaller вручную:

```bash
python -m PyInstaller --clean --noconfirm PMailServerConsole.spec
```

Результат находится в `dist/PMailServerConsole/`. Конфигурация-пример
копируется рядом с исполняемым файлом; статические файлы и SQL-файл
упаковываются внутрь onedir-каталога.

## Первый запуск собранной версии

1. Распакуйте ZIP в каталог, где у пользователя есть права записи.
2. Скопируйте `config.example.json` рядом с исполняемым файлом как
   `config.json`.
3. Измените пароли ящиков и `webui.admin_password`; задайте необходимые
   параметры БД и интеграций.
4. Запустите `PMailServerConsole` (Windows: `PMailServerConsole.exe`).
5. Откройте URL `Web console:` из консоли.

В PyInstaller-сборке конфигурация по умолчанию ищется рядом с EXE, а
относительные пути к письмам, архивам и SQLite привязаны к каталогу EXE.
Не запускайте приложение из каталога, доступного на запись всем
пользователям компьютера, если там находится конфигурация с секретами.

## Выпуск новой версии

В репозитории пока нет централизованного номера версии/тега, поэтому
локальная сборка скрипта именуется по целевой ОС и архитектуре. Перед
публикацией выберите согласованный тег версии, выполните тесты для целевой
платформы, проверьте SHA-256, секреты и состав архива. Публикация GitHub
Release выполняется workflow `.github/workflows/windows-onedir.yml` при
отправке тега, начинающегося с `v` (например, `v1.0.0`): workflow создаёт
GitHub Release, если его ещё нет, и прикладывает ZIP со сборкой Windows
(включая `PMailServerConsole.exe`) и файл SHA-256. Сборки по ветке и вручную
по-прежнему доступны как артефакты запуска Actions. Локальная сборка и
`tools/build_release.py` ничего не загружают на GitHub.
