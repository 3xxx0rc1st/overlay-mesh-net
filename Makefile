# Корневой Makefile.
#   core-*  — цели Core (Python, без Docker);
#   всё остальное — тонкий делегат в lab/: любая цель, не описанная здесь, передаётся в lab/Makefile
#   без изменений, поэтому прежние команды (make docker-up, make up, make nebula-up ...) работают из корня.
# Переменные командной строки (DPI_MODE=..., NETEM=...) пробрасываются автоматически.

.DEFAULT_GOAL := help
.PHONY: help core-test

help:
	@echo "Core (из корня репозитория, Docker не нужен):"
	@echo "  make core-test     unit-тесты Core"
	@echo
	@echo "Lab (цели передаются в lab/Makefile):"
	@$(MAKE) --no-print-directory -C lab help

core-test:
	@PYTHONPATH=core python3 -B -m unittest discover -s core/tests -v

.DEFAULT:
	@$(MAKE) --no-print-directory -C lab $@
