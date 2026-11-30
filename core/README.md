# Core (`meshcore`)

Ядро проекта: описывает overlay-сеть (Nebula поверх AmneziaWG) на списке хостов, проверяет конфигурацию,
хранит реестр сетей и хостов и отдаёт всё это внешним модулям через JSON-CLI.
Core не зависит от Docker, от `lab/` и от конкретной реализации API.

Состояние: готовы модели, проверка конфигурации, хранилище, интерфейс backend и CLI. Backend'ы
(`AnsibleBackend`, `LabBackend`) и команды `check`/`deploy`/`status`/`topology` появятся на следующих этапах.

## Установка и запуск

Нужны Python ≥ 3.10 и PyYAML (больше ничего).

```bash
pip install ./core            # даёт команду meshcore
# либо без установки, из корня репозитория:
PYTHONPATH=core python3 -m meshcore --help
make core-test                # тесты
```

## Конфигурация сети

YAML (JSON тоже подходит). Полный пример: [`examples/network.example.yaml`](examples/network.example.yaml).

| Поле | Назначение |
|---|---|
| `version` | версия схемы, сейчас `1` |
| `name` | имя сети: `a-z`, `0-9`, `-`, до 32 символов |
| `overlay_cidr` | IPv4-подсеть overlay, например `100.64.0.0/16` |
| `transport` | `amneziawg` (по умолчанию: Nebula внутри AmneziaWG) или `direct` |
| `nebula.port`, `amneziawg.port`, `amneziawg.subnet` | порты (4242 / 51820) и подсеть underlay (по умолчанию `10.67.0.0/24`) |
| `hosts[]` | `name`, `address` (IP или DNS), `roles` (`lighthouse`, `relay`, `node`; по умолчанию `node`), `overlay_ip`, `awg_ip` (обязателен при `amneziawg`, запрещён при `direct`), `ssh` |
| `hosts[].ssh` | `user` (`root`), `port` (22), `key_file` — путь к ключу **на контроллере**, `become` (по умолчанию `true`, если `user` не `root`) |

Проверки: неизвестные поля запрещены; имена, адреса, `overlay_ip` и `awg_ip` уникальны и лежат в своих подсетях;
`amneziawg.subnet` не пересекается с `overlay_cidr`; минимум два хоста и один `lighthouse`.
Все ошибки возвращаются разом, с путём до поля (`hosts[1].overlay_ip`).

**Секреты.** В конфигурации их быть не может: любое поле с именем вроде `password`, `token`, `psk`,
`private_key` отклоняется с кодом `secret_in_config` (значение в ответ не попадает). SSH — только по ключу
(`ssh.key_file`). Ключи сети (Nebula CA, ключи AmneziaWG) будут генерироваться на контроллере и храниться
вне конфигурации с правами `0600`.

## CLI

Всё в stdout — ровно один JSON-документ с полем `contract_version` (`"1.0"`); логи только в stderr, с маскированием
секретов. Данные команды получают из файла или из stdin (`--file -`), не из аргументов. Коды возврата:
`0` — успех, `2` — ожидаемая ошибка (`{"error": {"code", "message", "details"?}}`), `1` — непредвиденная.

| Команда | Что делает |
|---|---|
| `validate --file PATH\|-` | проверить конфигурацию, ничего не сохраняя |
| `network create --file PATH\|-` | сохранить новую сеть |
| `network list` / `network show NAME` | список сетей / конфигурация сети |
| `network delete NAME` | удалить конфигурацию (развёрнутые на хостах сервисы не затрагиваются) |
| `host add NETWORK --file PATH\|-` | добавить хост (объект из `hosts[]`); сеть проверяется целиком |
| `host remove NETWORK HOST` | убрать хост из конфигурации (на самом хосте ничего не удаляется) |

Общие опции: `--state-dir PATH` (иначе `$MESHCORE_STATE_DIR`, иначе `~/.local/state/meshcore`), `-v`.

Коды ошибок: `invalid_input`, `invalid_config`, `secret_in_config`, `network_exists`, `network_not_found`,
`host_exists`, `host_not_found`, `state_error`, `internal_error`.

```bash
meshcore validate --file core/examples/network.example.yaml
meshcore network create --file core/examples/network.example.yaml
echo '{"name":"node3","address":"198.51.100.23","overlay_ip":"100.64.0.13","awg_ip":"10.67.0.13"}' \
  | meshcore host add demo-mesh --file -
```

## Устройство

```
meshcore/
  models.py        данные: Network, Host, SshAccess, Role, Transport (без ввода-вывода)
  config.py        YAML → модель, строгая проверка, запрет секретов
  state.py         хранилище конфигураций: атомарная запись, 0700/0600, flock
  redact.py        маскирование секретов в логах и выводе
  errors.py        MeshError(code, message, details)
  backends/base.py интерфейс Backend (check_hosts, deploy, status, topology) и типы результатов
  cli.py           JSON-CLI
```

Логика запуска Ansible в моделях не живёт: она будет целиком в `backends/ansible.py` и `automation/ansible/`.
Хранилище работает на Linux/macOS (WSL подходит): используется `fcntl`.
