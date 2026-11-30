# Корневой Makefile: тонкий делегат в lab/.
# Любая цель, не описанная здесь, передаётся в lab/Makefile без изменений,
# поэтому прежние команды (make docker-up, make up, make nebula-up ...) работают из корня.
# Переменные командной строки (DPI_MODE=..., NETEM=...) пробрасываются автоматически.

.DEFAULT_GOAL := help
.PHONY: help

help:
	@$(MAKE) --no-print-directory -C lab help

.DEFAULT:
	@$(MAKE) --no-print-directory -C lab $@
