SENDER_ENV_FILE ?= .envrc

.PHONY: start
start:
	@exec conda run --no-capture-output -n sender sender serve --env-file "$(SENDER_ENV_FILE)" $(ARGS)
