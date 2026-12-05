.PHONY: test train
test:
	docker compose run --rm app python -m pytest -q
train:
	docker compose run --rm app python -m src.train
