---
type: Playbook
title: Docker and Makefile pattern
description: Read when setting up or changing a Makefile, Dockerfile, build container, or CI config: the task-runner and CI conventions, single-container Make dispatch, linked-worktree mounts, one pinned build image, standard target names, and the self-documenting `help` pattern
---
## Conventions

- Every project has a task runner (Make by default) and CI configuration.
- CI calls only task-runner targets, so each pipeline step reproduces locally.
- Docker gives a reproducible environment: targets run in the container locally
  and directly inside CI's own container. Any job with `CI` set counts as
  already in the container.

## What this pattern gives you

Every local Make invocation enters one build container. Multiple requested goals
and their dependency graphs share that container. CI, which already runs in the
build image, executes the same targets directly without nesting Docker: a set
`CI` variable selects the direct path before any container detection runs.

```text
Host: make lint-check test
  -> docker compose run --rm build "make lint-check test"

CI/container: make lint-check test
  -> run both recipes directly
```

Adding a target requires only its ordinary recipe. Container dispatch remains
centralized rather than repeated around every target.

## Generic Make dispatcher

Keep the host dispatcher and the real target graph in one Makefile:

```make
SHELL := /bin/bash

export EXPORT_UID := $(shell id -u)
export EXPORT_GID := $(shell id -g)
# A linked worktree's .git file points into this directory outside PWD.
export GIT_COMMON_DIR := $(shell git rev-parse --path-format=absolute --git-common-dir)

RUN_DOCKER := docker compose run --rm build
# Kubernetes CI runners have no /.dockerenv and a cgroup v2 path of `0::/`,
# so check CI first; the sniffing below only covers local containers.
IN_CONTAINER := $(if $(CI),1,$(shell test -f /.dockerenv && echo 1 || \
	grep -qE '(docker|containerd)' /proc/self/cgroup 2>/dev/null && echo 1))

.DEFAULT_GOAL := help

ifeq ($(IN_CONTAINER),)
    REQUESTED_GOALS := $(if $(MAKECMDGOALS),$(MAKECMDGOALS),$(.DEFAULT_GOAL))

    # MAKEOVERRIDES preserves command-line assignments and their escaping.
    CONTAINER_MAKE_ARGUMENTS := $(strip $(MAKEOVERRIDES) IN_CONTAINER=1 $(REQUESTED_GOALS))

    .PHONY: __container_dispatch $(REQUESTED_GOALS)
    $(REQUESTED_GOALS): __container_dispatch ;

    __container_dispatch:
	$(RUN_DOCKER) "make $(CONTAINER_MAKE_ARGUMENTS)"
else
.PHONY: help
help: ## Show available targets
	@grep -E '^[a-zA-Z0-9_.%-]+:.*?## .*$$' $(MAKEFILE_LIST)

.PHONY: check
check: lint-check format-check test ## Run all checks

.PHONY: lint-check
lint-check: ## Check linting
	uv run ruff check .

.PHONY: format-check
format-check: ## Check formatting
	uv run ruff format --check .

.PHONY: test
test: ## Run tests
	uv run pytest

.PHONY: shell
shell: ## Open a shell in the build container
	/bin/bash
endif
```

The semicolon-only rules make each requested host goal depend on one shared
`__container_dispatch` target. Make runs that prerequisite once, even when the
user requests several goals. The real dependency graph is parsed only inside the
container.

`MAKEOVERRIDES` is Make's built-in representation of command-line variable
assignments. Prefer it to scanning `.VARIABLES`: it preserves Make's escaping,
and appending `IN_CONTAINER=1` ensures the inner invocation takes the direct
execution path even if the outer invocation overrode that variable.

Container detection is a heuristic. Under cgroup v2, and on Kubernetes CI
runners, `/proc/self/cgroup` reads `0::/` and `/.dockerenv` is absent, so
sniffing alone would wrap CI targets in `docker compose run` and fail with
`make: docker: No such file or directory`. Checking `CI` first avoids that. In
any other environment detection misses, pass `IN_CONTAINER=1` on the command
line: a command-line assignment overrides the Makefile's, so targets run
directly.

## Linked worktrees

Mount both the working tree and Git's common directory. Mounting only `${PWD}`
works in a normal checkout but breaks Git commands in a linked worktree because
its `.git` file points into the primary checkout.

```yaml
services:
  build:
    image: registry.example.com/org/build-image:2026.2.3
    working_dir: ${PWD}
    volumes:
      - ${PWD}:${PWD}
      - ${GIT_COMMON_DIR}:${GIT_COMMON_DIR}
```

The common-directory mount is read/write by default. Use `:ro` only when no
containerized target needs to modify Git metadata.

## Pinning one image in two files

Hardcode the image in both `docker-compose.yaml` and `.gitlab-ci.yml`, with a CI
job that verifies they stay in sync:

```yaml
# docker-compose.yaml
# NOTE: Keep image in sync with .gitlab-ci.yml (verified by image-sync-check)
services:
  build:
    image: registry.example.com/org/build-image:2026.2.3
```

```yaml
# .gitlab-ci.yml
# NOTE: Keep image in sync with docker-compose.yaml (verified by image-sync-check)
default:
  image: registry.example.com/org/build-image:2026.2.3

image-sync-check:
  stage: check
  script:
    - make image-sync-check
```

```make
.PHONY: image-sync-check
image-sync-check: ## Check Docker Compose and CI use the same image
	@DC_IMAGE=$$(grep -oP 'image:\s*\K\S+' docker-compose.yaml | head -1); \
	CI_IMAGE=$$(grep -oP '^\s+image:\s+\K\S+' .gitlab-ci.yml | head -1); \
	if [ "$$DC_IMAGE" != "$$CI_IMAGE" ]; then \
		echo "ERROR: Docker image mismatch!"; exit 1; \
	fi; \
	echo "Images are in sync."
```

## Behavioral checks

Test the dispatch boundary rather than timing, which varies with image pulls and
package caches:

- Every standalone host goal starts exactly one container.
- Several host goals share one container and preserve their order.
- An invocation without goals forwards the default goal.
- Command-line Make variables reach the inner invocation.
- Container-mode aggregate targets execute every dependency directly.
- Container-mode `shell` opens Bash without invoking Docker.
- With `CI` set, targets run directly without invoking Docker.
- `IN_CONTAINER=1` on the command line runs targets directly.
- `GIT_COMMON_DIR` is absolute so linked-worktree Git commands work.

## Standard targets

Name targets the same way in every project so CI and muscle memory carry over.

| Target | Purpose |
|--------|---------|
| `help` | Print available targets with descriptions |
| `lint` | Run linters and fix issues |
| `lint-check` | Run linters without fixing (for CI) |
| `format` | Format code |
| `format-check` | Check formatting without modifying (for CI) |

## Self-documenting help

Put a `## ` comment after each target name and have `help` grep for it
([marmelab](https://marmelab.com/blog/2016/02/29/auto-documented-makefile.html)).
This sorted, coloured variant replaces the plain `help` above when the output is
read by a person:

```make
.PHONY: lint
lint: ## Run all static analysis
lint: check spell

help: ## Print this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-30s\033[0m %s\n", $$1, $$2}'
```

Prints one line per documented target: `lint    Run all static analysis`.
