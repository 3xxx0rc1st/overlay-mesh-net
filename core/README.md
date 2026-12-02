# Core (`meshcore`)

Ядро проекта: описывает overlay-сеть (Nebula поверх AmneziaWG) на списке хостов, проверяет конфигурацию,
хранит реестр сетей и хостов и отдаёт всё это внешним модулям через JSON-CLI.
Core не зависит от Docker, от `lab/` и от конкретной реализации API.

Предложение по взаимодействию Local Agent с Control API (на согласовании, код агента ещё не написан): [`docs/agent-contract.md`](docs/agent-contract.md).

Состояние: готовы модели, проверка конфигурации, хранилище, интерфейс backend, CLI и `AnsibleBackend`
(развёртывание на реальных хостах, см. [`../automation/README.md`](../automation/README.md)).

## Установка и запуск

Нужны Python ≥ 3.10 и PyYAML. Для `AnsibleBackend` ещё `ansible-core` (`pip install ansible-core`) и клиент `ssh` на контроллере; для `transport: amneziawg` также `git` и Go (подробности в [`../automation/README.md`](../automation/README.md)).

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
| `nebula.port`, `nebula.mtu` | порт (4242) и MTU (1300) Nebula |
| `amneziawg.port`, `amneziawg.subnet`, `amneziawg.mtu` | порт (51820), подсеть underlay (`10.67.0.0/24`) и MTU (1420) |
| `hosts[]` | `name`, `address` (IP или DNS), `roles` (`lighthouse`, `relay`, `node`; по умолчанию `node`), `overlay_ip`, `awg_ip` (обязателен при `amneziawg`, запрещён при `direct`), `ssh` |
| `hosts[].ssh` | `user` (`root`), `port` (22), `key_file` — путь к ключу **на контроллере**, `become` (по умолчанию `true`, если `user` не `root`) |

Проверки: неизвестные поля запрещены; имена, адреса, `overlay_ip` и `awg_ip` уникальны и лежат в своих подсетях;
`amneziawg.subnet` не пересекается с `overlay_cidr`; `nebula.mtu` ≤ `amneziawg.mtu` − 60 (Nebula идёт внутри AmneziaWG);
минимум два хоста и один `lighthouse`. Хабы (`lighthouse`/`relay`) должны быть достижимы по `address`; клиенты (`node`)
могут быть за NAT, их `address` нужен только для SSH.
Все ошибки возвращаются разом, с путём до поля (`hosts[1].overlay_ip`).

**Секреты.** В конфигурации их быть не может: любое поле с именем вроде `password`, `token`, `psk`,
`private_key` отклоняется с кодом `secret_in_config` (значение в ответ не попадает). SSH — только по ключу
(`ssh.key_file`). Ключи сети (Nebula CA, ключи AmneziaWG) будут генерироваться на контроллере и храниться
вне конфигурации с правами `0600`.

## CLI

Всё в stdout — ровно один JSON-документ с полем `contract_version` (`"1.0"`); логи только в stderr, с маскированием
секретов. Данные команды получают из файла или из stdin (`--file -`), не из аргументов. Коды возврата:
`0` — успех, `2` — ожидаемая ошибка (`{"error": {"code", "message", "details"?}}`), `3` — операция выполнена, но результат
отрицательный (`check` не пройден, `deploy` не удался), `1` — непредвиденная.

| Команда | Что делает |
|---|---|
| `validate --file PATH\|-` | проверить конфигурацию, ничего не сохраняя |
| `network create --file PATH\|-` | сохранить новую сеть |
| `network list` / `network show NAME` | список сетей / конфигурация сети |
| `network delete NAME` | удалить конфигурацию (развёрнутые на хостах сервисы не затрагиваются) |
| `host add NETWORK --file PATH\|-` | добавить хост (объект из `hosts[]`); сеть проверяется целиком |
| `host remove NETWORK HOST` | убрать хост из конфигурации (на самом хосте ничего не удаляется) |
| `check NETWORK` | SSH-доступность и системные требования хостов; ничего не меняет |
| `deploy NETWORK [--dry-run] [--detach]` | развернуть сеть (check → deploy → ожидание готовности); `--detach` запускает в фоне и сразу возвращает запись `pending` |
| `status NETWORK` | фактическое состояние: `running`/`degraded`/`stopped`/`unknown` для сети и каждого хоста (службы, handshake, связность, срок сертификата) |
| `down NETWORK [--host HOST ...]` | остановить службы Core на всех хостах или на выбранных; конфигурация, ключи и сертификаты остаются |
| `decommission NETWORK HOST [--detach]` | полностью вывести доступный хост: очистка, отзыв сертификатов, удаление из сети, применение на остальных хостах |
| `revoke NETWORK HOST [--detach]` | то же без обращения к хосту: для потерянного, скомпрометированного или недоступного узла |
| `operation show NETWORK HOST` | ход и итог последней операции `decommission`/`revoke` над хостом |
| `topology NETWORK` | узлы и связи (overlay, underlay) |
| `deployment list NETWORK` / `deployment show NETWORK [ID]` | записи о развёртываниях; `show` без ID — последнее |

Общие опции: `--state-dir PATH` (иначе `$MESHCORE_STATE_DIR`, иначе `~/.local/state/meshcore`), `-v`;
для `check`/`deploy`/`status`/`topology` ещё `--backend` (сейчас только `ansible`).
Переменные окружения: `MESHCORE_ANSIBLE_DIR` (каталог с плейбуками, по умолчанию `automation/ansible` репозитория),
`MESHCORE_ANSIBLE_PLAYBOOK` (путь к `ansible-playbook`).

Запись о развёртывании: `id`, `state` (`pending` → `running` → `succeeded`/`failed`), `dry_run`, `created_at`,
`started_at`, `finished_at`, `result` (итог по хостам) или `error`. Для сети одновременно идёт не более одного развёртывания
(`deployment_in_progress`); запись, процесс которой исчез, при чтении помечается `failed` (`process_lost`).

Коды ошибок: `invalid_input`, `invalid_config`, `secret_in_config`, `network_exists`, `network_not_found`,
`host_exists`, `host_not_found`, `state_error`, `backend_unavailable`, `backend_error`, `deployment_in_progress`,
`deployment_not_found`, `host_unreachable`, `operation_not_found`, `internal_error`.

### Остановка и вывод из эксплуатации

**`down`** останавливает Nebula, underlay и firewall (в таком порядке) и отключает их автозапуск, чтобы хост не
вернулся в сеть сам после перезагрузки. Конфигурация, ключи и сертификаты не трогаются; `deploy` запускает службы снова.
Повтор безопасен: отсутствующая служба — не ошибка (`not_installed`). Ответ: `down.state` — `succeeded`, `partial` или
`failed`, плюс состояние каждого хоста (`stopped`, `failed`, `unreachable`); код возврата `3`, если успех не полный.

**`decommission`** (хост доступен) и **`revoke`** (хост недоступен или его уже нет в конфигурации) выполняют шаги по
порядку; каждый идемпотентен, ход записан в журнале `$STATE/decommissions/<сеть>/<хост>.json` (один на хост):

| шаг | decommission | revoke |
|---|---|---|
| 1 | `purge`: на хосте останавливаются службы, удаляются интерфейсы, таблица nftables и правило ufw, созданные Core, unit-файлы, конфигурация, ключи, сертификаты, бинарники и кэш; на контроллере читаются отпечатки сертификатов хоста | `collect`: только чтение отпечатков его сертификатов на контроллере, к хосту никто не подключается |
| 2 | `registry`: хост убирается из конфигурации (сеть без него должна оставаться корректной: нельзя убрать единственный `lighthouse`) | то же; шаг пропускается (`skipped`), если хоста в конфигурации уже нет |
| 3 | `revoke`: отпечатки заносятся в `keys/<сеть>/nebula/revoked.json`, файлы хоста на контроллере удаляются | то же |
| 4 | `propagate`: `deploy` оставшихся хостов (новая топология и `pki.blocklist`) | то же |

Если выводимый хост недоступен, `decommission` завершается ошибкой `host_unreachable` и ничего не меняет, а в журнале
остаётся причина; если на хосте CA другой сети, очистка отменяется до удаления чего-либо. `revoke` хост не очищает:
если он вернётся в строй, службы на нём продолжат работать, но остальные хосты его уже не примут.

Итог — `state`: `succeeded`; `partial` (хост убран из сети и отозван, но часть оставшихся хостов не применила
конфигурацию: blocklist дойдёт до них при следующем `deploy`, либо повторите команду); `failed` (сбой на шаге `purge`/`collect`,
`registry` или `revoke`: повторный запуск продолжит с него). Код возврата `3` для `partial` и `failed`. Повтор после
успеха возвращает `already_done: true`. Если хоста уже нет в конфигурации и есть журнал, команда продолжает или
сообщает об операции, записанной в журнале (например, `decommission` после `revoke` ответит ключом `revoke`). Операции
берут ту же блокировку сети, что и `deploy` (`deployment_in_progress`).

**`--detach`** проверяет всё, что можно проверить сразу (сеть и хост существуют, сеть без хоста корректна, сеть не занята),
создаёт журнал в состоянии `pending`, запускает фоновый процесс и возвращает ответ со статусом и `id` операции; после этого
следить за ходом можно командой `operation show` (состояния `pending` → `in_progress` → `succeeded`/`partial`/`failed`,
шаги, `error`). Журнал процесса, который исчез, при чтении становится `failed` с `error.code = process_lost`; повторная команда
продолжит с места сбоя. Лог процесса: `$STATE/logs/<id>.log`. Недоступность хоста у `decommission --detach` обнаруживается
уже в фоне и видна как `failed` с `error.code = host_unreachable`.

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
  keys.py          параметры обфускации AmneziaWG на контроллере (0600)
  inventory.py     модель сети -> Ansible Inventory (без секретов)
  topology.py      топология из конфигурации
  deployments.py   записи о развёртываниях и блокировка «одно развёртывание на сеть»
  redact.py        маскирование секретов в логах и выводе
  errors.py        MeshError(code, message, details)
  revocation.py    список отозванных сертификатов Nebula (blocklist) на контроллере
  decommission.py  вывод хоста: шаги, журнал, повторный запуск
  backends/base.py интерфейс Backend (check_hosts, deploy, status, topology, down, purge_host) и типы результатов
  backends/ansible.py  AnsibleBackend: запуск ansible-playbook, разбор результатов
  cli.py           JSON-CLI
```

Логика запуска Ansible в моделях не живёт: она целиком в `backends/ansible.py` и `automation/ansible/`.
Хранилище работает на Linux/macOS (WSL подходит): используется `fcntl`. Тесты содержимого Ansible
(`test_ansible_content.py`, около 40 с) выполняются, если в `PATH` есть `ansible-playbook`, иначе пропускаются.
