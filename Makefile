SENDER_ENV_FILE ?= .envrc

.PHONY: start
# Run Sender directly so Ctrl+C can drain its in-flight request before exit.
start:
	@hook="$$(conda shell.posix hook)" && eval "$$hook" && conda activate sender && \
		exec sender serve --env-file "$(SENDER_ENV_FILE)" $(ARGS)
