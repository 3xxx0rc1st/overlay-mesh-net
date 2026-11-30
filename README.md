# overlay-mesh-net

Проект состоит из двух независимых частей:

| Каталог | Назначение | Статус |
|---|---|---|
| [`lab/`](lab/README.md) | исследовательская лаборатория: netns + nftables + имитация DPI, Nebula и AmneziaWG в Docker | работает, перенесена без изменений логики |
| [`core/`](core/README.md), [`automation/`](automation/README.md) | Core: развёртывание и управление overlay-сетями на реальных хостах через Ansible | модели, конфигурация, хранилище, CLI и `AnsibleBackend` готовы; `LabBackend` — следующий этап |

Core не зависит ни от Docker, ни от `lab/`. Lab не зависит от Core.

## Core

```bash
make core-test                                                 # unit-тесты Core
PYTHONPATH=core python3 -m meshcore validate --file core/examples/network.example.yaml
PYTHONPATH=core python3 -m meshcore network create --file core/examples/network.example.yaml
PYTHONPATH=core python3 -m meshcore check demo-mesh     # нужен ansible-core и доступ по SSH к хостам
```

Формат конфигурации, CLI и устройство: [`core/README.md`](core/README.md).

## Lab

Все прежние команды работают из корня репозитория: корневой `Makefile` передаёт цель в `lab/`.

```bash
make docker-up     # = make -C lab docker-up
make up
make test
make docker-down
```

Подробности, топология, параметры и сценарии экспериментов: [`lab/README.md`](lab/README.md).
Машинный JSON-контракт лаборатории: [`lab/docs/control-contract.md`](lab/docs/control-contract.md).

Unit-тесты лаборатории (стенд запускать не нужно):

```bash
python3 -m unittest discover -s lab/tests -v
```

## Для интеграторов API

Лаборатория запускается из каталога `lab/`. Вызов вида
`docker compose exec -T stand python3 ./scripts/control.py <cmd> --json`
по-прежнему работает, если рабочая директория (`cwd`) процесса — `<repo>/lab`.
Внутри контейнера путь `./scripts/control.py` не изменился: `lab/` монтируется в `/stand`.
